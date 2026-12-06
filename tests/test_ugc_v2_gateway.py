"""Boundary tests for lip-sync HTTP. All responses use in-process transports."""

import asyncio

import httpx
import pytest

from app.services.ugc import talking_actor
from app.services.ugc.cost_tracker import Usage
from app.services.ugc.settings import TalkingActor


@pytest.fixture
def submit(tmp_path, monkeypatch):
    audio = tmp_path / "hook.mp3"
    source = tmp_path / "actor.mp4"
    audio.write_bytes(b"voice")
    source.write_bytes(b"video")
    usage = Usage()
    calls = []
    output = tmp_path / "result.mp4"

    def run(handler, **patch):
        cfg = TalkingActor(
            **{
                "endpoint": "https://job.example.test/submit",
                "status_endpoint": "https://job.example.test/status/{job_id}",
                "provider": "async_poll",
                "api_key": "test-secret",
                **patch,
            }
        )

        def record(request):
            calls.append((request.method, str(request.url)))
            return handler(request)

        monkeypatch.setattr(
            talking_actor,
            "AsyncClient",
            lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(record), **kw),
        )
        return talking_actor.request_lipsync(
            cfg,
            audio=audio,
            source=source,
            prompt="selfie",
            duration_sec=3.0,
            output_path=output,
            usage=usage,
        )

    yield run, calls, usage
    assert not output.exists()


@pytest.mark.parametrize(
    "template",
    [
        "https://other.example.test/{job_id}",
        "http://job.example.test/{job_id}",
        "https://job.example.test:8443/{job_id}",
        "https://{job_id}.example.test/path",
        "https://user:pass@job.example.test/{job_id}",
        "https://job.example.test/#{job_id}",
        "https://job.example.test/path",
        "https://job.example.test/{job_id}/{other}",
        "https://job.example.test/{job_id}/{job_id}",
    ],
)
def test_invalid_poll_target_rejected_before_submission(submit, template):
    run, calls, usage = submit
    with pytest.raises(ValueError):
        run(None, status_endpoint=template)
    assert not calls and usage.talking_actor == 0


@pytest.mark.parametrize(
    "job",
    [
        "../private",
        "path%2fsecret",
        "foo?x=y",
        "https://other.test/",
        "",
        123,
        "x" * 129,
    ],
)
def test_job_id_cannot_escape_template(submit, job):
    run, calls, usage = submit
    with pytest.raises(RuntimeError, match="job_id"):
        run(lambda _: httpx.Response(200, json={"job_id": job}))
    assert len(calls) == 1 and usage.talking_actor == 1


def test_never_follow_http_redirects_or_echo_errors(submit):
    run, calls, usage = submit
    with pytest.raises(RuntimeError, match="307") as exc:
        run(
            lambda _: httpx.Response(
                307, headers={"location": "https://other.test/"}, text="test-secret"
            )
        )
    assert "test-secret" not in str(exc.value)
    assert len(calls) == 1 and usage.talking_actor == 0


@pytest.mark.parametrize(
    "reply",
    [
        {"status": "failed", "error": "test-secret"},
        {"status": "completed", "url": "https://other.test/"},
        {"status": "completed", "video_base64": "!"},
        {"status": "completed", "video_base64": "YXNk"},
        {"status": "invalid"},
        ["test-secret"],
    ],
)
def test_poll_rejects_invalid_reply_without_additional_fetches(submit, reply):
    run, calls, usage = submit
    responses = iter([{"job_id": "A-1"}, reply])
    with pytest.raises(RuntimeError) as exc:
        run(lambda _: httpx.Response(200, json=next(responses)))
    assert "test-secret" not in str(exc.value)
    assert calls == [
        ("POST", "https://job.example.test/submit"),
        ("GET", "https://job.example.test/status/A-1"),
    ]
    assert usage.talking_actor == 1


def test_sync_gateway_requires_mp4_header(submit):
    run, calls, _ = submit
    with pytest.raises(RuntimeError, match="ftyp"):
        run(lambda _: httpx.Response(200, content=b"not a video"), provider="gateway")
    assert len(calls) == 1


def test_stream_size_limit_applies_without_content_length(submit, monkeypatch):
    run, _, _ = submit
    monkeypatch.setattr(talking_actor, "MAX_RESPONSE_BYTES", 32)

    async def chunks():
        yield b"a" * 20
        yield b"b" * 20
        pytest.fail("must stop reading over-limit stream")

    with pytest.raises(RuntimeError, match="size limit"):
        run(lambda _: httpx.Response(200, content=chunks()))


def test_deadline_includes_all_polls(submit, monkeypatch):
    run, calls, usage = submit
    monkeypatch.setattr(talking_actor, "POLL_INTERVAL", 0)

    async def respond(request):
        if request.method == "POST":
            return httpx.Response(202, json={"job_id": "A-1"})
        await asyncio.sleep(0.2)
        return httpx.Response(200, json={"status": "pending"})

    with pytest.raises(RuntimeError, match="timed out"):
        run(respond, timeout_sec=1)
    assert 2 <= len(calls) <= 7
    assert usage.talking_actor == 1
