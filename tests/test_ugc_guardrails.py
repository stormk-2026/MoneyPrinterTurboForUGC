import json

import httpx
import pytest

from app.models.ugc_schema import UGCScript, UGCTaskRequest
from app.services.ugc.script_gen import (
    Completion,
    ScriptValidationError,
    generate_script,
    polish_product_brief,
    translate_to_chinese,
    validate_ugc_script,
    word_count,
)


BRIEF = UGCTaskRequest(
    product_name="CleanBoost",
    pain_point="Storage full again?",
    product_clips=["private_recording.mp4"],
)
GOOD = UGCScript(
    hook_text="My phone ran out of space again.",
    body_text="Now I open CleanBoost, look through the biggest videos here and delete the clips I already backed up.",
    cta_text="Try it on your phone today.",
    hook_visual_prompt="Photo of an annoyed college student, phone selfie, soft daylight.",
)


class Responses:
    def __init__(self, *texts):
        self.texts = iter(texts)
        self.calls = []

    def complete(self, messages):
        self.calls.append(messages)
        return Completion(next(self.texts), 17, 9)


def test_valid_first_attempt():
    adapter = Responses(GOOD.model_dump_json())
    stats = {}
    assert generate_script(BRIEF, adapter=adapter, stats=stats) == GOOD
    assert len(adapter.calls) == 1
    assert "private_recording" not in str(adapter.calls)
    assert stats == dict(retries=0, input_tokens=17, output_tokens=9)


def test_retry_recovery_with_specific_feedback():
    bad = GOOD.model_copy(
        update={"hook_text": "why " * 16, "hook_visual_prompt": "short"}
    )
    adapter = Responses(bad.model_dump_json(), GOOD.model_dump_json())
    stats = {}
    assert generate_script(BRIEF, adapter=adapter, stats=stats) == GOOD
    feedback = adapter.calls[1][-1]["content"]
    assert "hook_text has 16 words, expected 6-15" in feedback
    assert "hook_visual_prompt" in feedback
    assert stats == dict(retries=1, input_tokens=34, output_tokens=18)


@pytest.mark.parametrize(
    "claim",
    [
        "100% Guaranteed",
        "miracle  cure",
        "MAKE $10,000 OVERNIGHT",
        "In today’s digital age",
        "Are you tired of",
        "Discover the ultimate",
    ],
)
def test_reject_risky_and_canned_claims(claim):
    bad = GOOD.model_copy(update={"body_text": GOOD.body_text + " " + claim})
    assert any("banned" in error for error in validate_ugc_script(bad))


def test_exhaustion_diagnoses_every_candidate():
    adapter = Responses(
        "broken", "{}", GOOD.model_copy(update={"cta_text": "Now"}).model_dump_json()
    )
    stats = {}
    with pytest.raises(ScriptValidationError) as err:
        generate_script(BRIEF, adapter=adapter, stats=stats)
    assert len(adapter.calls) == 3 and stats["retries"] == 2
    assert "Invalid JSON" in adapter.calls[1][-1]["content"]
    assert "Field required" in adapter.calls[2][-1]["content"]
    assert "Attempt 3: cta_text has 1 words, expected 4-14" in str(err.value)


def test_repair_preserves_literals():
    expected = GOOD.model_copy(
        update={"hook_visual_prompt": GOOD.hook_visual_prompt + ' ",}"'}
    )
    wrapped = "```json\n" + expected.model_dump_json()[:-1] + ",}\n```"
    assert generate_script(BRIEF, adapter=Responses(wrapped)) == expected


@pytest.mark.parametrize("language", ["en", "es", "pt", "de", "fr", "ja"])
def test_offline_samples_use_brief_and_obey_limits(language):
    req = BRIEF.model_copy(update={"language": language, "dry_run": True})
    stats = {}
    script = generate_script(req, adapter=Responses(), stats=stats)
    assert script == generate_script(req)
    assert req.product_name in script.body_text
    assert req.pain_point[:12] in script.hook_text
    assert validate_ugc_script(script, language) == []
    assert stats == dict(retries=0, input_tokens=0, output_tokens=0)
    extreme = req.model_copy(
        update={"product_name": "x " * 40, "pain_point": "why " * 75}
    )
    assert validate_ugc_script(generate_script(extreme), language) == []


def test_japanese_limits_and_latin_contractions():
    assert word_count("J’ai déjà testé ça !", "fr") == 4
    script = GOOD.model_copy(
        update=dict(hook_text="あ" * 12, body_text="あ" * 110, cta_text="あ" * 8)
    )
    assert validate_ugc_script(script, "ja") == []
    script.hook_text = "あ" * 37
    assert "37 characters" in validate_ugc_script(script, "ja")[0]


def test_http_adapter_and_token_estimate(monkeypatch, tmp_path):
    monkeypatch.setenv("MPT_HOME", str(tmp_path))
    monkeypatch.setenv("UGC_LLM_API_KEY", "test-only")
    monkeypatch.setenv("UGC_LLM_BASE_URL", "https://example.invalid/v1/")
    monkeypatch.setenv("UGC_LLM_MODEL", "sample")

    def post(url, headers, json, timeout):
        assert url == "https://example.invalid/v1/chat/completions"
        assert headers["Authorization"] == "Bearer test-only"
        assert json["model"] == "sample"
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={"choices": [{"message": {"content": GOOD.model_dump_json()}}]},
        )

    monkeypatch.setattr(httpx, "post", post)
    stats = {}
    assert generate_script(BRIEF, stats=stats) == GOOD
    assert stats["input_tokens"] > 0 and stats["output_tokens"] > 0


def test_http_error_does_not_expose_credentials(monkeypatch, tmp_path):
    monkeypatch.setenv("MPT_HOME", str(tmp_path))
    monkeypatch.setenv("UGC_LLM_API_KEY", "test-only")

    def denied(url, **kwargs):
        return httpx.Response(
            401, text="invalid key test-only", request=httpx.Request("POST", url)
        )

    monkeypatch.setattr(httpx, "post", denied)
    with pytest.raises(RuntimeError, match="401") as err:
        generate_script(BRIEF)
    assert "test-only" not in str(err.value)


def test_polish_product_brief_retries_banned_phrase_and_returns_chinese():
    bad = json.dumps(
        {
            "pain_point": "Are you tired of boring chatbots?",
            "selling_points": ["Fast replies"],
            "pain_point_zh": "厌倦了无聊的聊天机器人？",
            "selling_points_zh": ["回复快"],
            "recommended_emotion": "frustrated",
        }
    )
    good = json.dumps(
        {
            "pain_point": "My AI chatbot forgot my whole backstory again.",
            "selling_points": [
                "Remembers your full OC lore across chats",
                "Characters post updates on their own feed",
                "Make realistic fake text stories in seconds",
            ],
            "pain_point_zh": "我的 AI 聊天角色又把我设定好的背景剧情全忘了。",
            "selling_points_zh": [
                "跨对话长期记住原创角色设定",
                "角色会在专属动态流里发日常更新",
                "几秒生成逼真的假聊天故事",
            ],
            "recommended_emotion": "frustrated",
        }
    )
    adapter = Responses(bad, good)
    result = polish_product_brief(
        "TalkMaker", "一款免费 AI 角色聊天 App，可以自定义背景人设不失忆", "en", adapter=adapter
    )
    assert len(adapter.calls) == 2
    assert "forgot" in result["pain_point"]
    assert len(result["selling_points"]) == 3
    assert "设定" in result["pain_point_zh"]
    assert len(result["selling_points_zh"]) == 3
    assert result["recommended_emotion"] == "frustrated"

    with pytest.raises(ValueError, match="产品介绍"):
        polish_product_brief("TalkMaker", "短", "en", adapter=adapter)


def test_translate_to_chinese_preserves_keys_and_validates_empty():
    adapter = Responses(
        json.dumps(
            {
                "pain_point": "我的 AI 聊天机器人老是忘设定。",
                "selling_points": "长期记忆人设\n一键做假聊天截图",
            },
            ensure_ascii=False,
        )
    )
    translated = translate_to_chinese(
        {
            "pain_point": "My AI chatbot keeps forgetting lore.",
            "selling_points": "Long-term memory\nInstant fake text stories",
        },
        adapter=adapter,
    )
    assert "忘设定" in translated["pain_point"]
    assert "假聊天截图" in translated["selling_points"]

    with pytest.raises(ValueError, match="需要翻译"):
        translate_to_chinese({"pain_point": "   "}, adapter=adapter)
