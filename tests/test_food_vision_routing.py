"""Проверка моделей, которым действительно уходят изображения."""
import json

import httpx
import pytest

from app.config import get_config
from app.llm import client as llm
from app.llm.client import chat_json as real_chat_json
from app.services import food, meals, products, screens

ASTRA = "openai/gpt-6.3-astra"
LUNA = "openai/gpt-6-luna"
PLATE = {"items": [{"name_ru": "гречка", "amount": {"grams_range": [200, 260]}}],
         "overall_confidence": 0.84, "photo_kind": "meal"}


async def test_openrouter_meal_goes_to_realtime_astra_only_after_routing(monkeypatch):
    sent = []

    def respond(request):
        body = json.loads(request.content)
        sent.append((request.url.path, body))
        answer = {"photos": [{"kind": "meal"}]} if len(sent) == 1 else PLATE
        return httpx.Response(200, json={"model": body["model"], "choices": [
            {"message": {"content": json.dumps(answer)}, "finish_reason": "stop"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        monkeypatch.setattr(llm, "_get_client", lambda: http)
        monkeypatch.setattr(llm, "chat_json", real_chat_json)
        result = await meals.parse_images(["QQ=="], "ужин", None, None)
    assert result.items[0].grams_mid == 230
    assert [(url, body["model"]) for url, body in sent] == [
        ("/api/v1/chat/completions", LUNA), ("/api/v1/chat/completions", ASTRA)]
    first, second = [body for _, body in sent]
    assert "temperature" not in second and "provider" not in second
    assert second["response_format"] == {"type": "json_object"}
    assert first["messages"][0]["content"][-1]["image_url"]["detail"] == "low"
    assert "detail" not in second["messages"][0]["content"][-1]["image_url"]
    assert "ужин" in second["messages"][0]["content"][0]["text"]


@pytest.mark.parametrize("kind", ["label", "other"])
@pytest.mark.parametrize("count", [1, 2])
async def test_non_meal_never_reaches_astra(monkeypatch, kind, count):
    calls = []

    async def chat(purpose, messages, model=None, **kw):
        calls.append((purpose, model))
        return {"photos": [{"kind": kind}] * count}, model

    monkeypatch.setattr(llm, "chat_json", chat)
    result = await meals.parse_images(["QQ=="] * count, None, None, None)
    assert result.photo_kind == kind and not result.items
    assert calls == [("photo_kind", LUNA)]


async def test_mixed_album_only_sends_food_frames_and_matching_dishes(monkeypatch):
    calls = []

    async def chat(purpose, messages, model=None, **kw):
        content = messages[0]["content"]
        calls.append((purpose, model, content))
        if purpose == "photo_kind":
            return {"photos": [{"kind": "label", "note": "Продукт 200 г"},
                               {"kind": "meal"}, {"kind": "other"}, {"kind": "meal"}]}, model
        return PLATE, model

    monkeypatch.setattr(llm, "chat_json", chat)
    dish = {"id": 2, "kind": "plate", "name": "Белая", "diameter_cm": 24}
    await meals.parse_images(["QQ==", "Qg==", "Qw==", "RA=="], None, None, None,
                             [None, dish, None, None], groups=[1, 2, 3, 2])
    assert [(p, m) for p, m, _ in calls] == [("photo_kind", LUNA), ("food_vision", ASTRA)]
    content = calls[1][2]
    assert [p["image_url"]["url"].split(",")[1] for p in content if p["type"] == "image_url"] == ["Qg==", "RA=="]
    prompt = content[0]["text"]
    assert "Продукт 200 г" in prompt and "Посуда на фото 1" in prompt
    assert "Приложено 2 фото" in prompt and "фото 1, 2" in prompt


@pytest.mark.parametrize("answer", [None, {}, {"photos": []}, {"photos": [{"kind": "unclear"}]}])
async def test_unreliable_classification_uses_general_vision(monkeypatch, answer):
    calls = []

    async def chat(purpose, messages, model=None, **kw):
        calls.append(model)
        if purpose == "photo_kind":
            if answer is None:
                raise llm.LLMError("unavailable")
            return answer, model
        return PLATE, model

    monkeypatch.setattr(llm, "chat_json", chat)
    assert (await food.parse_photo("QQ==", None, None, None)).items
    assert calls == [LUNA, LUNA]


async def test_unavailable_food_model_reuses_only_selected_images(monkeypatch):
    calls = []

    async def chat(purpose, messages, model=None, **kw):
        if purpose == "photo_kind":
            return {"photos": [{"kind": "label"}, {"kind": "meal"}]}, model
        content = messages[0]["content"]
        calls.append((model, [p["image_url"]["url"].split(",")[1] for p in content if p["type"] == "image_url"]))
        if model == ASTRA:
            raise llm.LLMError("unavailable")
        return PLATE, model

    monkeypatch.setattr(llm, "chat_json", chat)
    assert (await meals.parse_images(["QQ==", "Qg=="], None, None, None)).items
    assert calls == [(ASTRA, ["Qg=="]), (LUNA, ["Qg=="])]


@pytest.mark.parametrize("error", [llm.LLMTimeoutError, llm.LLMLimitError])
@pytest.mark.parametrize("failure", ["photo_kind", "food_vision"])
async def test_timeout_or_quota_stops_album_without_extra_requests(monkeypatch, error, failure):
    calls = []

    async def chat(purpose, messages, model=None, **kw):
        calls.append(model)
        if purpose == failure:
            raise error("stop")
        return {"photos": [{"kind": "meal"}] * 2}, model

    monkeypatch.setattr(llm, "chat_json", chat)
    with pytest.raises(error):
        await meals.parse_images(["QQ==", "Qg=="], None, None, None)
    assert calls == ([LUNA] if failure == "photo_kind" else [LUNA, ASTRA])


async def test_direct_labels_screens_and_text_keep_their_models(monkeypatch):
    calls = []

    async def chat(purpose, messages, model=None, **kw):
        calls.append((purpose, model or get_config().model_text))
        return {}, model

    monkeypatch.setattr(llm, "chat_json", chat)
    await products.parse_label(None, None, "QQ==")
    await screens.parse_screenshot("Qg==", None, None)
    await food.parse_text("обед", None, None)
    assert calls == [("label_parse", LUNA), ("screenshot_parse", LUNA), ("food_text", get_config().model_text)]
    assert all(model != ASTRA for _, model in calls)
