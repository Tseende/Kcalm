"""Проверка моделей, которым действительно уходят изображения."""
import base64
import io
import json

import httpx
import pytest
from PIL import Image

from app.config import get_config
from app.llm import client as llm
from app.llm.client import chat_json as real_chat_json
from app.llm.client import decisions as real_decisions
from app.services import food, jev, meals, products, screens
from app.storage import repo
from tests.test_hardening import _image
from tests.test_photo_flow import db as db
from tests.test_speed import _jpeg_b64, _size

JEV = "typesafe/jev-1.16"
FLASH = "deepseek/deepseek-v4.1-flash-1214"
LUNA = "openai/gpt-6-luna"
PLATE = {"items": [{"name_ru": "гречка", "amount": {"grams_range": [200, 260]}}],
         "overall_confidence": 0.84, "photo_kind": "meal"}


def _choice(kind, confidence=0.98):
    return {"type": "choice", "choice": kind, "confidence": confidence}


async def test_openrouter_meal_goes_to_flash_1214_only_after_routing(monkeypatch, db):
    sent = []
    uid = repo.create_user(db, 123)
    original = _jpeg_b64((1600, 1200))

    def respond(request):
        body = json.loads(request.content)
        sent.append((request.url.path, body))
        if request.url.path.endswith("/decisions"):
            return httpx.Response(200, json={
                "model": JEV, "answers": {"photo_0": _choice("meal")},
                "usage": {"input_tokens": 890, "output_tokens": 0, "cost": 0.00001869},
            })
        return httpx.Response(200, json={"model": body["model"], "choices": [
            {"message": {"content": json.dumps(PLATE)}, "finish_reason": "stop"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        monkeypatch.setattr(llm, "_get_client", lambda: http)
        monkeypatch.setattr(llm, "chat_json", real_chat_json)
        monkeypatch.setattr(llm, "decisions", real_decisions)
        result = await meals.parse_images([original], "ужин", uid, db)
    assert result.items[0].grams_mid == 230
    assert [(url, body["model"]) for url, body in sent] == [
        ("/api/v1/decisions", JEV), ("/api/v1/chat/completions", FLASH)]
    first, second = [body for _, body in sent]
    assert set(first) == {"model", "state", "questions"}
    assert "ужин" not in str(first)
    question = first["questions"]["photo_0"]
    assert question["type"] == "choice" and set(question["criteria"]) == {"meal", "label", "context", "other"}
    preview = question["instructions"][1]
    assert preview["type"] == "image_url"
    assert _size(preview["image_url"]["url"].split(",")[1]) == (768, 576)
    assert second["temperature"] == 0.1
    assert second["reasoning"] == {"enabled": False}
    assert second["provider"] == {"order": ["DeepSeek"], "allow_fallbacks": False}
    assert second["response_format"] == {"type": "json_object"}
    assert second["messages"][0]["content"][-1]["image_url"]["url"].split(",")[1] == original
    assert "ужин" in second["messages"][0]["content"][0]["text"]
    row = db.execute("SELECT * FROM llm_calls WHERE purpose='photo_kind'").fetchone()
    assert row["model"] == JEV and row["ok"] and row["user_id"] == uid
    assert row["tokens_in"] == 890 and row["tokens_out"] == 0 and row["cost_usd"] == pytest.approx(0.00001869)
    assert llm.used_today(db, uid) == 2


@pytest.mark.parametrize("confidence, expected", [(0.49, [FLASH, LUNA]), (0.50, [FLASH])])
async def test_only_uncertain_meals_get_a_second_opinion(monkeypatch, confidence, expected):
    calls = []

    async def decide(*args, **kwargs):
        return {"photo_0": _choice("meal")}

    async def chat(purpose, messages, model, **kwargs):
        assert purpose == "food_vision"
        calls.append(model)
        return (dict(PLATE, overall_confidence=confidence) if model == FLASH else PLATE), model

    monkeypatch.setattr(llm, "decisions", decide)
    monkeypatch.setattr(llm, "chat_json", chat)
    result = await food.parse_photo(_jpeg_b64((400, 400)), None, None, None)
    assert calls == expected
    assert result.overall_confidence == (0.84 if LUNA in expected else confidence)


@pytest.mark.parametrize("kind", ["label", "other"])
@pytest.mark.parametrize("count", [1, 2])
async def test_non_meal_never_reaches_food_model(monkeypatch, kind, count):
    calls = []

    async def decide(purpose, state, questions, model=None, **kw):
        calls.append((purpose, model))
        assert len(questions) == count
        return {key: _choice(kind) for key in questions}

    async def unexpected_chat(*args, **kwargs):
        pytest.fail("Уверенный ответ Jev не требует других моделей")

    monkeypatch.setattr(llm, "decisions", decide)
    monkeypatch.setattr(llm, "chat_json", unexpected_chat)
    result = await meals.parse_images([_jpeg_b64((400, 400))] * count, None, None, None)
    assert result.photo_kind == kind and not result.items
    assert calls == [("photo_kind", JEV)]


async def test_mixed_album_only_sends_food_frames_and_matching_dishes(monkeypatch):
    calls = []
    images = [_jpeg_b64((401 + i, 300)) for i in range(4)]

    async def decide(purpose, state, questions, model=None, **kw):
        calls.append((purpose, model, questions))
        assert len(questions) == 4
        return {"photo_3": _choice("meal"), "photo_1": _choice("meal"),
                "photo_2": _choice("other"), "photo_0": _choice("label")}

    async def chat(purpose, messages, model=None, **kw):
        content = messages[0]["content"]
        calls.append((purpose, model, content))
        if purpose == "photo_kind":
            return {"photos": [{"kind": "label", "note": "Продукт 200 г"}]}, model
        return PLATE, model

    monkeypatch.setattr(llm, "decisions", decide)
    monkeypatch.setattr(llm, "chat_json", chat)
    dish = {"id": 2, "kind": "plate", "name": "Белая", "diameter_cm": 24}
    await meals.parse_images(images, None, None, None,
                             [None, dish, None, None], groups=[1, 2, 3, 2])
    assert [(p, m) for p, m, _ in calls] == [("photo_kind", JEV), ("photo_kind", LUNA), ("food_vision", FLASH)]
    label_parts = [p for p in calls[1][2] if p["type"] == "image_url"]
    assert len(label_parts) == 1 and label_parts[0]["image_url"]["url"].split(",")[1] == images[0]
    content = calls[2][2]
    assert [p["image_url"]["url"].split(",")[1] for p in content if p["type"] == "image_url"] == [images[1], images[3]]
    prompt = content[0]["text"]
    assert "Продукт 200 г" in prompt and "Посуда на фото 1" in prompt
    assert "Приложено 2 фото" in prompt and "фото 1, 2" in prompt


@pytest.mark.parametrize("answer", [None, {}, _choice("meal", 0.69), _choice("unknown"), _choice("meal", True),
                                    {"type": "refusal"}, {"type": "choice", "choice": "meal"}])
async def test_luna_only_rechecks_uncertain_images(monkeypatch, answer):
    images = [_jpeg_b64((300, 400)), _jpeg_b64((400, 300))]
    seen = []

    async def decide(*args, **kw):
        return {"photo_0": {"type": "choice", "choice": "meal", "probabilities": {"meal": 0.99}},
                "photo_1": answer}

    async def chat(purpose, messages, model, **kw):
        urls = [p["image_url"]["url"].split(",")[1] for p in messages[0]["content"] if p["type"] == "image_url"]
        seen.append((model, urls))
        return ({"photos": [{"kind": "other"}]} if purpose == "photo_kind" else PLATE), model

    monkeypatch.setattr(llm, "decisions", decide)
    monkeypatch.setattr(llm, "chat_json", chat)
    assert (await meals.parse_images(images, None, None, None)).items
    assert seen == [(LUNA, [images[1]]), (FLASH, [images[0]])]


@pytest.mark.parametrize("response", [httpx.Response(503), httpx.Response(200, json={"answers": []})])
async def test_decisions_failure_uses_luna_and_logs_error(monkeypatch, db, response):
    uid = repo.create_user(db, 71)
    seen = []

    async def chat(purpose, messages, model, **kw):
        seen.append((purpose, model))
        return {"photos": [{"kind": "label"}]}, model

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: response)) as http:
        monkeypatch.setattr(llm, "_get_client", lambda: http)
        monkeypatch.setattr(llm, "decisions", real_decisions)
        monkeypatch.setattr(llm, "chat_json", chat)
        result = await food.parse_photo(_jpeg_b64((400, 400)), None, uid, db)
    assert result.photo_kind == "label" and seen == [("photo_kind", LUNA)]
    row = db.execute("SELECT * FROM llm_calls WHERE purpose='photo_kind'").fetchone()
    assert row["model"] == JEV and not row["ok"] and llm.used_today(db, uid) == 0


async def test_decisions_obeys_quota_and_timeout(monkeypatch, db):
    uid = repo.create_user(db, 75)
    seen = []

    def timeout(req):
        seen.append(req.url.path)
        raise httpx.ReadTimeout("timeout")

    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout)) as http:
        monkeypatch.setattr(llm, "_get_client", lambda: http)
        monkeypatch.setattr(llm, "decisions", real_decisions)
        images = [_jpeg_b64((400, 400))] * 2
        with pytest.raises(llm.LLMTimeoutError):
            await meals.parse_images(images, None, uid, db)
        monkeypatch.setattr(llm, "used_today", lambda *args: get_config().daily_llm_limit)
        with pytest.raises(llm.LLMLimitError):
            await meals.parse_images(images, None, uid, db)
    assert seen == ["/api/v1/decisions"]


def test_jev_pads_small_or_narrow_images():
    for size, expected in [((128, 120), (280, 280)), ((300, 1500), (280, 768))]:
        preview = jev._preview(food._image_part(_jpeg_b64(size)))
        assert _size(preview["image_url"]["url"].split(",")[1]) == expected


@pytest.mark.parametrize("fmt", ["JPEG", "WEBP"])
def test_jev_preview_is_upright_jpeg_without_metadata(fmt):
    photo = _image((600, 400), fmt=fmt, exif_orientation=6)
    part = food._image_part(base64.b64encode(photo).decode())
    preview = jev._preview(part)
    mime, data = preview["image_url"]["url"].split(",")
    assert mime == "data:image/jpeg;base64"
    with Image.open(io.BytesIO(base64.b64decode(data))) as image:
        assert image.format == "JPEG" and image.size == (400, 600) and not image.getexif()


@pytest.mark.parametrize("answer", [None, {}, {"photos": []}, {"photos": [{"kind": "unclear"}]}])
async def test_unreliable_classification_uses_general_vision(monkeypatch, answer):
    monkeypatch.setattr(get_config(), "model_photo_kind", LUNA)
    calls = []

    async def chat(purpose, messages, model=None, **kw):
        calls.append(model)
        if purpose == "photo_kind":
            if answer is None:
                raise llm.LLMError("unavailable")
            return answer, model
        return PLATE, model

    monkeypatch.setattr(llm, "chat_json", chat)
    assert (await food.parse_photo(_jpeg_b64((400, 400)), None, None, None)).items
    assert calls == [LUNA, LUNA]


async def test_unavailable_food_model_reuses_only_selected_images(monkeypatch):
    calls = []

    async def chat(purpose, messages, model=None, **kw):
        if purpose == "photo_kind":
            return {"photos": [{"kind": "label"}, {"kind": "meal"}]}, model
        content = messages[0]["content"]
        calls.append((model, [p["image_url"]["url"].split(",")[1] for p in content if p["type"] == "image_url"]))
        if model == FLASH:
            raise llm.LLMError("unavailable")
        return PLATE, model

    monkeypatch.setattr(llm, "chat_json", chat)
    assert (await meals.parse_images(["QQ==", "Qg=="], None, None, None)).items
    assert calls == [(FLASH, ["Qg=="]), (LUNA, ["Qg=="])]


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
    assert calls == ([LUNA] if failure == "photo_kind" else [LUNA, FLASH])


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
    assert all(model != FLASH for _, model in calls)
