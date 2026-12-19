"""Профиль, ручная норма, напоминания и удаление данных из Mini App."""
from __future__ import annotations

from app.storage import repo
from tests.test_web_api import H, make_client as make_client
from tests.test_web_api import _fixed_now as _fixed_now, cfg as cfg, client as client, db as db, user_id as user_id


async def test_profile_get_shape(client):
    body = await (await client.get("/api/profile", headers=H)).json()
    p = body["profile"]
    assert p["sex"] == "male" and p["height_cm"] == 178.0 and p["goal_weight_kg"] == 80.0
    assert p["activity"] in (1, 2, 3, 4) and p["birth_year"] is None
    assert body["targets"]["kcal"] == 1650


async def test_profile_patch_recomputes_target(client, db, user_id):
    r = await client.patch("/api/profile", json={"birth_year": 1990, "activity": 3, "rate_kg_week": 0.5}, headers=H)
    assert r.status == 200
    body = await r.json()
    assert body["profile"]["birth_year"] == 1990 and body["profile"]["activity"] == 3
    assert body["result"]["target"]["new"] == body["targets"]["kcal"]
    assert body["targets"]["kcal"] != 1650
    assert repo.current_target(db, user_id)["reason"] == "profile"


async def test_profile_patch_validation(client):
    for bad in ({"height_cm": 20}, {"sex": "x"}, {"eating_cutoff": "25:99"}, {"tz": "Mars/Base"}, {"birth_year": 1800}):
        r = await client.patch("/api/profile", json=bad, headers=H)
        assert r.status == 400, bad
    # цель ниже ИМТ 18,5 не ставим
    r = await client.patch("/api/profile", json={"goal_weight_kg": 40}, headers=H)
    assert r.status == 400


async def test_cutoff_moves_kitchen_reminder_only_without_recalc(client, db, user_id):
    before = repo.current_target(db, user_id)["id"]
    r = await client.patch("/api/profile", json={"eating_cutoff": "22:00"}, headers=H)
    assert r.status == 200
    assert repo.current_target(db, user_id)["id"] == before
    assert repo.due_reminders(db, user_id, "kitchen_close")["local_time"] == "21:45"


async def test_manual_target(client, db, user_id):
    r = await client.put("/api/targets", json={"kcal": 2300, "protein": 120, "fat": 60, "carbs": 190}, headers=H)
    assert r.status == 200
    assert (await r.json())["targets"]["kcal"] == 2300
    assert repo.current_target(db, user_id)["reason"] == "manual"
    assert (await client.put("/api/targets", json={"kcal": 500, "protein": 1, "fat": 1, "carbs": 1}, headers=H)).status == 400
    # ниже безопасного минимума (≈1,1 × базовый обмен) калории поднимаются
    low = await (await client.put("/api/targets", json={"kcal": 1000, "protein": 80, "fat": 40, "carbs": 100}, headers=H)).json()
    assert low["result"]["raised"] is True and low["targets"]["kcal"] > 1000


async def test_profile_keeps_recent_adaptation_and_limits_decrease(client, db, user_id):
    repo.update_user(db, user_id, target_rate_kg_week=-0.25)
    repo.insert_target(db, user_id, "2026-05-01", 2450, 130, 65, 295, 2700, "adaptive_tdee_capped_150")
    response = await client.patch("/api/profile", json={"rate_kg_week": 0.5}, headers=H)
    assert response.status == 200
    target = repo.current_target(db, user_id)
    assert (target["tdee_est"], target["kcal_target"]) == (2700, 2300)
    assert abs(4 * target["protein_g"] + 9 * target["fat_g"] + 4 * target["carbs_g"] - 2300) < 1
    # Повтор того же PATCH не должен ещё раз уменьшить цель.
    await client.patch("/api/profile", json={"rate_kg_week": 0.5}, headers=H)
    assert repo.current_target(db, user_id)["id"] == target["id"]
    response = await client.patch("/api/profile", json={"rate_kg_week": 0}, headers=H)
    assert (await response.json())["targets"]["kcal"] == 2700


async def test_profile_drops_stale_adaptation_and_respects_care(client, db, user_id):
    repo.insert_target(db, user_id, "2026-01-02", 3700, 130, 65, 645, 4250, "adaptive_tdee")
    repo.update_user(db, user_id, care_mode=1)
    response = await client.patch("/api/profile", json={"activity": 1}, headers=H)
    assert response.status == 200
    target = repo.current_target(db, user_id)
    assert target["tdee_est"] != 4250
    assert target["kcal_target"] == 3700


async def test_failed_recalculation_rolls_back_profile_and_reminder(client, db, user_id):
    repo.update_user(db, user_id, start_weight_kg=None)
    repo.set_reminder(db, user_id, "kitchen_close", "20:45", False)
    response = await client.patch("/api/profile", json={"height_cm": 175, "eating_cutoff": "22:15"}, headers=H)
    assert response.status == 400
    assert repo.get_user_by_tg(db, 1001)["height_cm"] == 178
    assert repo.due_reminders(db, user_id, "kitchen_close")["local_time"] == "20:45"
    await client.patch("/api/profile", json={"eating_cutoff": "22:15"}, headers=H)
    assert not repo.due_reminders(db, user_id, "kitchen_close")["enabled"]


async def test_height_edit_cannot_leave_goal_below_minimum(client):
    r = await client.patch("/api/profile", json={"height_cm": 220}, headers=H)
    assert r.status == 400 and (await r.json())["error"] == "bad_profile"


async def test_history_is_consistent_across_day_stats_and_analysis(client, db, user_id):
    from datetime import date
    from app.domain import manual
    from app.services import insights
    from app.web import period

    repo.insert_target(db, user_id, "2026-05-20", 2700, 159.8, 80, 335, 2850, "profile")
    for day, kcal, protein, weight in (("2026-05-19", 1650, 110, 75), ("2026-05-20", 2700, 160, 80)):
        repo.save_body_measurement(db, user_id, day, {"weight_kg": weight}, "manual", 1.0)
        repo.add_water(db, user_id, day, "12:00", 2000 if weight == 75 else 2200, "command")
        meal = manual.totals_calculation("Обед", kcal, protein, 50, 250)
        repo.save_meal(db, user_id, f"{day} 12:00:00", day, "12:00", "lunch", "manual", meal)

    user = repo.get_user_by_tg(db, 1001)
    past = await (await client.get("/api/day?date=2026-05-19", headers=H)).json()
    assert past["targets"]["kcal"] == 1650 and past["remaining_kcal"] == 0
    facts = insights.day_facts(db, user, "2026-05-19")
    assert facts["water_goal"] == past["targets"]["water_ml"] == 2200  # округление до 100 мл
    stats = await (await client.get("/api/stats?range=week", headers=H)).json()
    assert stats["summary"]["days_on_target"] == 2
    assert stats["goals"]["kcal"] == 2175
    assert stats["goals"]["protein_g"] == 135
    assert stats["goals"]["water_ml"] == 2300
    assert stats["goals"]["water_by_day"]["2026-05-19"] == 2200
    analysis = period.build(db, user, date(2026, 5, 20), "week")
    metrics = {m["key"]: m for m in analysis["metrics"]}
    assert metrics["kcal"]["note"] == "в норме 2 из 2 дн."
    assert metrics["protein"]["note"] == "цель достигнута 2 из 2 дн."
    assert metrics["water"]["note"] == "цель достигнута 2 из 7 дн."


async def test_reminders_list_and_update(client, db, user_id):
    items = (await (await client.get("/api/reminders", headers=H)).json())["reminders"]
    assert {i["kind"] for i in items} == {"morning", "midday", "evening", "weekly", "water", "weigh", "kitchen_close"}
    r = await client.put("/api/reminders/water", json={"time": "17:15", "enabled": True}, headers=H)
    assert r.status == 200
    water = next(i for i in (await r.json())["reminders"] if i["kind"] == "water")
    assert water["time"] == "17:15" and water["enabled"] is True
    off = await client.put("/api/reminders/water", json={"enabled": False}, headers=H)
    w2 = next(i for i in (await off.json())["reminders"] if i["kind"] == "water")
    assert w2["enabled"] is False and w2["time"] == "17:15"
    assert (await client.put("/api/reminders/nope", json={"enabled": True}, headers=H)).status == 404
    assert (await client.put("/api/reminders/water", json={"time": "99:99"}, headers=H)).status == 400


async def test_delete_account_needs_confirmation(client, db, user_id):
    assert (await client.delete("/api/me", json={}, headers=H)).status == 400
    assert repo.get_user_by_tg(db, 1001) is not None
    r = await client.delete("/api/me", json={"confirm": "удалить"}, headers=H)
    assert r.status == 200
    assert repo.get_user_by_tg(db, 1001) is None
    assert (await (await client.get("/api/me", headers=H)).json())["onboarded"] is False
    assert (await client.get("/api/profile", headers=H)).status == 409
