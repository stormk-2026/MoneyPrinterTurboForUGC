import struct
import wave

import pytest

from app.models.ugc_schema import DedupRecipe, UGCScript, UGCTaskRequest
from app.services.ugc.media import ffmpeg
from app.services.ugc.tts_align import _word_times, measure_audio_ms, synthesize_voice


@pytest.fixture
def inputs():
    script = UGCScript(
        hook_text="I used to lose these files every day.",
        body_text="Then I tried this new app and I could find my receipts before I even left the store.",
        cta_text="Try it for yourself.",
        hook_visual_prompt="A person holding a stack of receipts.",
    )
    request = UGCTaskRequest(
        product_name="Scan",
        pain_point="missing files",
        product_clips=["clip.mp4"],
        dry_run=True,
    )
    recipe = DedupRecipe(
        variant_index=1,
        tts_rate_multiplier=1.0,
        hook_motion_direction="zoom_in",
        crop_offset_pct=0.01,
        brightness_delta=0,
        contrast_delta=1,
        product_speed=1.15,
        unique_seed="test",
    )
    return script, request, recipe


@pytest.mark.parametrize("rate", [1.0, 1.05])
def test_two_measured_takes_and_a_real_pause(tmp_path, inputs, rate):
    script, request, recipe = inputs
    recipe.tts_rate_multiplier = rate
    track = synthesize_voice(script, request, recipe, tmp_path)
    assert track.hook_duration_ms == measure_audio_ms(tmp_path / "hook.mp3")
    assert abs(track.hook_duration_ms - 3200 / rate) < 1
    assert track.body_cta_duration_ms == measure_audio_ms(tmp_path / "body_cta.mp3")
    assert abs(track.body_cta_duration_ms - 12000 / rate) < 1
    assert measure_audio_ms(tmp_path / "pause.mp3") == 120
    assert track.visual_switch_ms == track.hook_duration_ms + 120
    total = track.visual_switch_ms + track.body_cta_duration_ms
    assert abs(measure_audio_ms(track.full_voice) - total) <= 1

    hook_count = len(script.hook_text.split())
    assert track.words[0].start_ms == 0
    assert track.words[hook_count - 1].end_ms == track.hook_duration_ms
    assert track.words[hook_count].start_ms == track.visual_switch_ms
    assert track.words[-1].end_ms == total
    assert all(a.end_ms <= b.start_ms for a, b in zip(track.words, track.words[1:]))

    pcm = tmp_path / "check.wav"
    ffmpeg("-i", track.full_voice, "-ac", "1", "-c:a", "pcm_s16le", pcm)
    with wave.open(str(pcm)) as audio:

        def peak(start_ms, end_ms):
            audio.setpos(round(audio.getframerate() * start_ms / 1000))
            raw = audio.readframes(
                round(audio.getframerate() * (end_ms - start_ms) / 1000)
            )
            return max(abs(value) for (value,) in struct.iter_unpack("<h", raw))

        # MP3 can ring slightly on either side of the tone/silence boundary.
        t = track.hook_duration_ms
        assert peak(t - 30, t - 10) > 200
        assert peak(t + 10, t + 110) < 10
        assert peak(t + 130, t + 150) > 200


def test_edge_boundaries_are_local_to_each_take(tmp_path, inputs, monkeypatch):
    script, request, recipe = inputs
    request.dry_run = False
    recipe.tts_rate_multiplier = 0.98
    calls = []
    sample = tmp_path / "edge.mp3"
    ffmpeg("-f", "lavfi", "-i", "sine=sample_rate=24000:duration=3", sample)

    class FakeEdge:
        def __init__(self, text, voice, *, rate, boundary):
            assert (voice, rate, boundary) == (
                "en-US-AriaNeural",
                "-2%",
                "WordBoundary",
            )
            self.text = text
            calls.append(text)

        async def stream(self):
            yield {"type": "audio", "data": sample.read_bytes()}
            for i, word in enumerate(self.text.split()):
                yield {
                    "type": "WordBoundary",
                    "text": word.rstrip("."),
                    "offset": (i * 100 + 20) * 10_000,
                    "duration": 75 * 10_000,
                }

    monkeypatch.setattr("edge_tts.Communicate", FakeEdge)
    track = synthesize_voice(script, request, recipe, tmp_path)
    assert calls == [script.hook_text, f"{script.body_text} {script.cta_text}"]
    assert track.words[0].start_ms == 20
    assert track.words[0].end_ms == 95
    assert (
        track.words[len(script.hook_text.split())].start_ms
        == track.visual_switch_ms + 20
    )
    assert track.words[-1].word == "yourself."
    assert abs(measure_audio_ms(track.full_voice) - 6120) <= 1


def test_partial_boundaries_and_unspaced_text_are_interpolated():
    text = "毎日これで困ってたんだよね。"
    words = _word_times(text, "ja", [{"text": "毎日"}], 2345, 3210)
    assert len(words) > 1 and "".join(w.word for w in words) == text
    assert words[0].start_ms == 3210
    assert words[-1].end_ms == 3210 + 2345


def test_ass_burns_in_safe_area_and_moves_highlight(tmp_path):
    """Exercise real libass, including a working directory with filter metacharacters."""
    from PIL import Image

    from app.models.ugc_schema import WordTimestamp
    from app.services.ugc.media import ffmpeg
    from app.services.ugc.subtitle_tiktok import write_ass

    folder = tmp_path / "demo '[字幕], space"
    folder.mkdir()
    words = [
        WordTimestamp(word="Watch", start_ms=0, end_ms=500),
        WordTimestamp(word="this", start_ms=500, end_ms=1000),
    ]
    path = write_ass(words, folder / "subtitles.ass")
    text = path.read_text(encoding="utf-8-sig")
    for item in (
        "[Script Info]",
        "PlayResX: 1080",
        "PlayResY: 1920",
        ",110,150,460,",
        r"\c&H00E6FF&",
        r"\fscx108\fscy108",
        r"\c&HFFFFFF&",
    ):
        assert item in text
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "color=black:s=1080x1920:r=2:d=1",
        "-vf",
        "ass=subtitles.ass:fontsdir=fonts",
        "-frames:v",
        "2",
        "frame-%d.png",
        cwd=folder,
    )
    centers = []
    for i in (1, 2):
        with Image.open(folder / f"frame-{i}.png") as frame:
            x1, y1, x2, y2 = frame.getbbox()
            assert 110 <= x1 < x2 <= 930
            assert 1340 <= y1 < y2 <= 1500
            yellow = [
                x
                for y in range(y1, y2, 2)
                for x in range(x1, x2, 2)
                if (rgb := frame.getpixel((x, y)))[0] > 200
                and rgb[1] > 170
                and rgb[2] < 80
            ]
            assert yellow
            centers.append(sum(yellow) / len(yellow))
    assert centers[1] > centers[0] + 50


def test_openai_gpt_4o_mini_tts_ignores_edge_voice_name(tmp_path, inputs, monkeypatch):
    import json
    import httpx
    from app.services.ugc.settings import TTS

    script, request, recipe = inputs
    request.dry_run = False
    # Simulate an actor profile with an Edge voice name while TTS is OpenAI.
    request.voice_name = "en-US-AriaNeural"
    sample = tmp_path / "openai.mp3"
    ffmpeg("-f", "lavfi", "-i", "sine=sample_rate=24000:duration=1.5", sample)

    seen = []

    def handler(message):
        assert str(message.url) == "https://tts.example/v1/audio/speech"
        assert message.headers["Authorization"] == "Bearer sk-tts-secret"
        payload = json.loads(message.read())
        seen.append(payload)
        assert payload["model"] == "gpt-4o-mini-tts"
        assert payload["voice"] == "coral"
        assert "instructions" in payload
        return httpx.Response(200, content=sample.read_bytes())

    init = httpx.Client.__init__

    def with_mock(self, *args, **kwargs):
        kwargs.update(transport=httpx.MockTransport(handler), trust_env=False)
        init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", with_mock)
    cfg = TTS(
        provider="openai",
        base_url="https://tts.example/v1",
        model="gpt-4o-mini-tts",
        voice="coral",
        api_key="sk-tts-secret",
    )
    track = synthesize_voice(script, request, recipe, tmp_path, tts_cfg=cfg)
    assert len(seen) == 2
    assert track.hook_duration_ms == pytest.approx(1500, abs=50)
    assert track.words[0].start_ms == 0
    assert track.words[-1].end_ms == track.visual_switch_ms + track.body_cta_duration_ms


def test_tts_missing_key_falls_back_to_edge(tmp_path, inputs, monkeypatch):
    from app.services.ugc.settings import TTS

    script, request, recipe = inputs
    request.dry_run = False
    sample = tmp_path / "edge.mp3"
    ffmpeg("-f", "lavfi", "-i", "sine=sample_rate=24000:duration=1.0", sample)
    called = []

    async def fake_edge(text, voice, rate, path):
        called.append(voice)
        path.write_bytes(sample.read_bytes())
        return []

    monkeypatch.setattr("app.services.ugc.tts_align._edge", fake_edge)
    cfg = TTS(provider="openai", api_key="")
    track = synthesize_voice(script, request, recipe, tmp_path, tts_cfg=cfg)
    assert called == ["en-US-AriaNeural", "en-US-AriaNeural"]
    assert track.hook_duration_ms > 0


def test_edge_uses_configured_multilingual_preset_and_preview_works(
    tmp_path, inputs, monkeypatch
):
    from app.services.ugc.settings import TTS
    from app.services.ugc.tts_align import preview_voice

    sample = tmp_path / "edge.mp3"
    ffmpeg("-f", "lavfi", "-i", "sine=sample_rate=24000:duration=0.8", sample)
    called = []

    async def fake_edge(text, voice, rate, path):
        called.append((voice, text))
        path.write_bytes(sample.read_bytes())
        return []

    monkeypatch.setattr("app.services.ugc.tts_align._edge", fake_edge)
    cfg = TTS(provider="edge", voice="en-US-AvaMultilingualNeural")
    raw = preview_voice(cfg, "en")
    assert len(raw) > 128
    assert called[0][0] == "en-US-AvaMultilingualNeural"


def test_fish_audio_defaults_to_s3_pro_free_model(tmp_path, inputs, monkeypatch):
    import json
    import httpx
    from app.services.ugc.settings import TTS
    from app.services.ugc.tts_align import preview_voice

    sample = tmp_path / "fish.mp3"
    ffmpeg("-f", "lavfi", "-i", "sine=sample_rate=24000:duration=0.6", sample)

    def handler(message):
        assert str(message.url) == "https://api.fish.audio/v1/tts"
        assert message.headers["Authorization"] == "Bearer fish-secret"
        assert message.headers["model"] == "s3-pro-free"
        payload = json.loads(message.read())
        assert payload["reference_id"] == "2324c907b9a94c64ab4afb941e5b3408"
        assert payload["prosody"]["speed"] == 1.0
        return httpx.Response(200, content=sample.read_bytes())

    init = httpx.Client.__init__

    def with_mock(self, *args, **kwargs):
        kwargs.update(transport=httpx.MockTransport(handler), trust_env=False)
        init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", with_mock)
    cfg = TTS(
        provider="fish_audio",
        voice="2324c907b9a94c64ab4afb941e5b3408",
        api_key="fish-secret",
    )
    raw = preview_voice(cfg, "en")
    assert len(raw) > 128


def test_volcengine_v3_seed_tts_streams_and_decodes_mp3(tmp_path, inputs, monkeypatch):
    import base64
    import json
    import httpx
    from app.services.ugc.settings import TTS
    from app.services.ugc.tts_align import preview_voice

    sample = tmp_path / "volc.mp3"
    ffmpeg("-f", "lavfi", "-i", "sine=sample_rate=24000:duration=0.7", sample)
    raw_mp3 = sample.read_bytes()
    half = len(raw_mp3) // 2
    ndjson = "\n".join(
        [
            json.dumps({"code": 0, "message": "", "data": base64.b64encode(raw_mp3[:half]).decode()}),
            json.dumps({"code": 0, "message": "", "data": base64.b64encode(raw_mp3[half:]).decode()}),
            json.dumps({"code": 20000000, "message": "OK", "data": None}),
        ]
    ).encode("utf-8")

    def handler(message):
        assert str(message.url) == "https://openspeech.bytedance.com/api/v3/tts/unidirectional"
        assert message.headers["X-Api-Key"] == "volc-secret-key"
        assert message.headers["X-Api-Resource-Id"] == "seed-tts-2.0"
        body = json.loads(message.read())
        assert body["req_params"]["speaker"] == "en_female_stokie_uranus_bigtts"
        assert body["req_params"]["audio_params"]["format"] == "mp3"
        return httpx.Response(200, content=ndjson)

    init = httpx.Client.__init__

    def with_mock(self, *args, **kwargs):
        kwargs.update(transport=httpx.MockTransport(handler), trust_env=False)
        init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", with_mock)
    cfg = TTS(
        provider="volcengine",
        model="seed-tts-2.0",
        voice="en_female_stokie_uranus_bigtts",
        api_key="volc-secret-key",
    )
    out = preview_voice(cfg, "en")
    assert len(out) > 128


def test_volcengine_seed_tts_3_0_uses_new_volces_streaming_endpoint(
    tmp_path, inputs, monkeypatch
):
    import base64
    import json
    import httpx
    from app.services.ugc.settings import TTS
    from app.services.ugc.tts_align import preview_voice

    sample = tmp_path / "volc3.mp3"
    ffmpeg("-f", "lavfi", "-i", "sine=sample_rate=24000:duration=0.6", sample)
    raw_mp3 = sample.read_bytes()
    ndjson = "\n".join(
        [
            json.dumps({"event": "audio", "audio": base64.b64encode(raw_mp3).decode()}),
            json.dumps({"event": "done"}),
        ]
    ).encode("utf-8")

    def handler(message):
        assert (
            str(message.url)
            == "https://voice.cn-beijing.volces.com/api/v3/text-to-speech/multi_female_lana_del_rey_kelley/streaming"
        )
        assert message.headers["X-Api-Key"] == "volc3-key"
        assert "X-Api-Resource-Id" not in message.headers
        body = json.loads(message.read())
        assert body["model_id"] == "doubao-seed-tts-3.0"
        return httpx.Response(200, content=ndjson)

    init = httpx.Client.__init__

    def with_mock(self, *args, **kwargs):
        kwargs.update(transport=httpx.MockTransport(handler), trust_env=False)
        init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", with_mock)
    cfg = TTS(
        provider="volcengine",
        base_url="https://openspeech.bytedance.com/api/v3/tts/unidirectional",
        model="doubao-seed-tts-3.0",
        voice="multi_female_lana_del_rey_kelley",
        api_key="volc3-key",
    )
    out = preview_voice(cfg, "en")
    assert len(out) > 128
