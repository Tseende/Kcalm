"""Безопасность цели, экранирование HTML, сбои LLM и доступ к Picooc."""
from __future__ import annotations

import os
import tempfile
from datetime import date, timedelta

import pytest

from app.config import Config, get_config, set_config
from app.db import connect, migrate
from app.domain.nutrition import (IngredientEstimate, MealCalculation, MealUnderstanding,
                                  calculate_meal, FoodRef)
from app.llm.client import LLMError
from app.services import food as foodsvc
from app.storage import repo


@pytest.fixture
def db():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    conn = connect(path)
    migrate(conn)
    yield conn
    conn.close()
    os.unlink(path)


@pytest.fixture
def restore_config():
    old = get_config()
    yield
    set_config(old)


def _understanding(name: str, name_ru: str | None = None) -> MealUnderstanding:
    return MealUnderstanding(items=[IngredientEstimate(
        name=name, name_ru=name_ru or name, grams_min=100, grams_max=200)])


# ------------------------------------------------------------------ HTML

def test_card_escapes_llm_text():
    ref = FoodRef(name_ru="x", name_en="x", kcal_100g=100, protein_100g=1,
                  fat_100g=1, carbs_100g=10, source="seed")
    item = IngredientEstimate(name="soup", name_ru="Суп <b>&", grams_min=100, grams_max=100)
    calc = calculate_meal([(item, ref)])
    card = foodsvc.format_card("12:00", "Обед", calc, 100, 2000, 1, 100,
                               late=False, late_kcal=0)
    for rendered in (card.rich(), card.plain()):
        assert "Суп &lt;b&gt;&amp;" in rendered
        assert "<b>&" not in rendered


# ------------------------------------------------------------ сбои LLM

@pytest.mark.asyncio
async def test_llm_error_is_flagged_not_silent(db, monkeypatch):
    async def boom(*a, **k):
        raise LLMError("нет сети")
    monkeypatch.setattr(foodsvc.llm, "chat_json", boom)
    uid = repo.create_user(db, 1)
    calc = await foodsvc.build_calc(_understanding("zzqq", "Зюзя"), db, uid)
    assert calc.kcal_total == 0
    assert any("Зюзя" in f for f in calc.quality_flags)


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    {"kcal_100g": None, "protein_100g": 1, "fat_100g": 1, "carbs_100g": 1},
    {"kcal_100g": "много", "protein_100g": 1, "fat_100g": 1, "carbs_100g": 1},
    {"kcal_100g": 5000, "protein_100g": 1, "fat_100g": 1, "carbs_100g": 1},
    {"kcal_100g": 100, "protein_100g": 90, "fat_100g": 90, "carbs_100g": 90},
])
async def test_garbage_nutrition_from_llm_does_not_crash(db, monkeypatch, payload):
    async def fake(*a, **k):
        return payload, "model"
    monkeypatch.setattr(foodsvc.llm, "chat_json", fake)
    uid = repo.create_user(db, 1)
    calc = await foodsvc.build_calc(_understanding("zzqq", "Зюзя"), db, uid)
    assert calc.kcal_total == 0 and calc.quality_flags


@pytest.mark.asyncio
async def test_zero_kcal_drinks_are_not_flagged(db, monkeypatch):
    async def boom(*a, **k):
        raise LLMError("нет сети")
    monkeypatch.setattr(foodsvc.llm, "chat_json", boom)
    # «вода» может найтись в базе; проверяем заглушку напрямую
    ref = foodsvc._empty_ref(IngredientEstimate(
        name="water", name_ru="вода", grams_min=200, grams_max=300))
    assert ref.unresolved is False


# ------------------------------------------------------------- Picooc

def test_picooc_owner_resolution(restore_config):
    set_config(Config(_env_file=None, allowed_tg_ids="7"))
    assert get_config().picooc_owner_id == 7
    set_config(Config(_env_file=None, allowed_tg_ids="7,8"))
    assert get_config().picooc_owner_id is None
    set_config(Config(_env_file=None, allowed_tg_ids="7,8", picooc_owner_tg_id=8))
    assert get_config().picooc_owner_id == 8
    set_config(Config(_env_file=None, allow_public_bot=True))
    assert get_config().picooc_owner_id is None


@pytest.mark.asyncio
async def test_stranger_cannot_sync_owners_scale(db, restore_config):
    from app.adapters.picooc import PicoocError
    from app.services.scale import sync_picooc
    set_config(Config(_env_file=None, allowed_tg_ids="1,2", picooc_owner_tg_id=1,
                      picooc_user="u", picooc_password="p"))
    repo.create_user(db, 2, tz="Europe/Minsk")
    stranger = repo.get_user_by_tg(db, 2)
    with pytest.raises(PicoocError, match="владельца"):
        await sync_picooc(db, stranger)


# --------------------------------------------------- цель и онбординг

def _adaptive_user(db, weight=85.0, height=180, birth="1990-01-01", sex="male"):
    uid = repo.create_user(db, 1, tz="Europe/Minsk")
    repo.update_user(db, uid, sex=sex, birth_date=birth, height_cm=height,
                     start_weight_kg=weight, goal_weight_kg=weight - 10,
                     target_rate_kg_week=-0.5, activity_pa=1.12, onboarded=1)
    repo.insert_target(db, uid, "2026-10-01", 1500, 136.0, 68.0, 100.0, 2000, "onboarding")
    return uid


def _fill_flat_weight_and_light_meals(db, uid, today: date, kcal_per_day=1400):
    half = kcal_per_day // 2
    calc = MealCalculation(items=[], kcal_total=half, kcal_low=half, kcal_high=half,
                           protein_g=10, fat_g=10, carbs_g=10, method="db", confidence=0.9)
    first_day = (today - timedelta(days=35)).isoformat()
    repo.save_body_measurement(db, uid, first_day, {"weight_kg": 85.0}, "manual", 0.9)
    for i in range(28):
        day = (today - timedelta(days=i)).isoformat()
        if i <= 18 and i % 2 == 0:
            repo.save_body_measurement(db, uid, day, {"weight_kg": 85.0}, "manual", 0.9)
        for t in ("09:00", "19:00"):
            repo.save_meal(db, uid, f"{day} {t}:00", day, t, "lunch", "text", calc)


def test_adaptive_target_never_drops_below_floor(db):
    from app.routers.commands import weekly_report
    uid = _adaptive_user(db)
    today = date(2026, 10, 25)
    _fill_flat_weight_and_light_meals(db, uid, today)
    text = weekly_report(db, uid, today=today)
    row = repo.current_target(db, uid)
    # BMR мужчины 36 лет, 85 кг, 180 см ≈ 1800 → пол 1.1×BMR ≈ 1980
    assert row["kcal_target"] >= 1500 * 1.3, (row["kcal_target"], text)
    assert row["reason"].endswith("_floor")
    assert "безопасного минимума" in text


def test_weekly_report_preserves_manual_target(db):
    from app.routers.commands import weekly_report

    uid = _adaptive_user(db)
    today = date(2026, 10, 25)
    _fill_flat_weight_and_light_meals(db, uid, today, 2200)
    repo.insert_target(db, uid, "2026-10-24", 2500, 120, 80, 325, 2800, "manual")
    before = repo.current_target(db, uid)
    text = weekly_report(db, uid, today=today)
    assert "цель 1786" in text  # (5 × 1500 + 2 × 2500) / 7
    assert repo.current_target(db, uid)["id"] == before["id"]


def test_adaptation_checks_coverage_against_historical_targets(db):
    from app.routers.commands import weekly_report

    uid = _adaptive_user(db)
    today = date(2026, 10, 25)
    _fill_flat_weight_and_light_meals(db, uid, today, 2000)
    # Новый ориентир сделал бы все предыдущие дни «неполными».
    repo.insert_target(db, uid, "2026-10-24", 2600, 120, 80, 350, 2800, "profile")
    weekly_report(db, uid, today=today)
    result = repo.current_target(db, uid)
    assert result["kcal_target"] == 2450 and result["reason"].startswith("adaptive_tdee")
    weekly_report(db, uid, today=today)
    assert repo.current_target(db, uid)["id"] == result["id"]


def test_adaptive_records_review_even_when_calories_unchanged(db):
    from app.routers.commands import weekly_report

    uid = _adaptive_user(db)
    today = date(2026, 10, 25)
    _fill_flat_weight_and_light_meals(db, uid, today, 2800)
    repo.insert_target(db, uid, "2026-10-10", 2250, 120, 80, 262.5, 2700, "profile")
    weekly_report(db, uid, today=today)
    result = repo.current_target(db, uid)
    assert (result["kcal_target"], result["tdee_est"]) == (2250, 2800)
    weekly_report(db, uid, today=today)
    assert repo.current_target(db, uid)["id"] == result["id"]


def test_onboarding_underweight_gets_no_deficit(db):
    from app.services.onboarding import complete
    result = complete(db, 5, {"sex": "female", "birth_year": 1996, "height_cm": 170,
                              "weight_kg": 48, "rate_kg_week": 0.5})
    user = repo.get_user_by_tg(db, 5)
    assert user["target_rate_kg_week"] == 0
    assert user["goal_weight_kg"] == 48
    assert any("ИМТ" in note for note in result["notes"])


def test_onboarding_goal_weight_not_below_bmi_185(db):
    from app.services.onboarding import complete
    complete(db, 6, {"sex": "female", "birth_year": 1996, "height_cm": 170,
                     "weight_kg": 56, "rate_kg_week": 0.7})
    user = repo.get_user_by_tg(db, 6)
    assert user["goal_weight_kg"] == 53.5
