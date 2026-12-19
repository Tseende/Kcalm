"""Профиль, цели и напоминания для Mini App: те же расчёты, что и в онбординге бота."""
from __future__ import annotations

import json
import sqlite3
from datetime import date
from pathlib import Path

from app.config import get_config
from app.domain.safety import freeze_target_decrease
from app.domain.targets import (
    MAX_RATE, MAX_TARGET_STEP, MIN_AGE, MIN_BMI, bmi, compute_target,
    kcal_floor_check, min_goal_weight, pal_from_pa, target_macros,
)
from app.db import write_transaction
from app.services import safety
from app.storage import repo

# уровень активности → (PA для профиля, PAL для расчёта); как в онбординге
ACTIVITY = {1: (1.0, 1.25), 2: (1.12, 1.5), 3: (1.27, 1.75), 4: (1.54, 2.2)}
DEFAULT_AGE = 35

# kind → (название, подпись, время по умолчанию). kitchen_close считается от «не есть после».
REMINDERS = {
    "morning": ("Утро", "План на день", "08:30"),
    "midday": ("День", "Как идёт питание", "13:30"),
    "evening": ("Вечер", "Итоги дня", "21:30"),
    "weekly": ("Итоги недели", "По воскресеньям", "19:00"),
    "water": ("Вода", "Напомнить выпить воды", "16:00"),
    "weigh": ("Взвешивание", "Записать вес", "07:30"),
}


class ProfileError(ValueError):
    pass


def activity_level(pa: float | None) -> int:
    if pa is None:
        return 2
    return min(ACTIVITY, key=lambda k: abs(ACTIVITY[k][0] - pa))


def age_of(user, today: date) -> int:
    bd = user["birth_date"]
    if not bd:
        return DEFAULT_AGE
    born = date.fromisoformat(str(bd)[:10] if len(str(bd)) >= 10 else f"{bd}-01-01")
    return today.year - born.year - ((today.month, today.day) < (born.month, born.day))


def profile_json(db: sqlite3.Connection, user, today: date) -> dict:
    rate = -float(user["target_rate_kg_week"] or 0)
    return {
        "sex": user["sex"], "birth_year": int(str(user["birth_date"])[:4]) if user["birth_date"] else None,
        "age": age_of(user, today) if user["birth_date"] else None,
        "height_cm": user["height_cm"], "goal_weight_kg": user["goal_weight_kg"],
        "weight_kg": repo.latest_weight_kg(db, user["id"]),
        "activity": activity_level(user["activity_pa"]), "rate_kg_week": max(0.0, round(rate, 2)),
        "tz": user["tz"], "eating_cutoff": user["eating_cutoff"],
    }


def recompute_target(db: sqlite3.Connection, user, today: date, reason: str, *, commit: bool = True) -> dict:
    """Новая норма по текущему профилю и последнему весу. Возвращает {old, new, notes}."""
    weight = repo.latest_weight_kg(db, user["id"])
    height = user["height_cm"]
    current_bmi = bmi(weight, height)
    if current_bmi is None:
        raise ProfileError("Нужны рост и вес: сначала запишите вес.")
    age = age_of(user, today)
    rate = float(user["target_rate_kg_week"] or 0)
    notes: list[str] = []
    if rate < 0 and (age < MIN_AGE or current_bmi < MIN_BMI):
        notes.append("Дефицит не включён: возраст или ИМТ ниже безопасного порога, считаю поддержание.")
    previous = repo.recent_adaptive_target(db, user["id"], today)
    t = compute_target(sex=user["sex"], age=age, weight_kg=weight, height_cm=height,
                       pal=pal_from_pa(user["activity_pa"]), rate_kg_week=rate,
                       goal_weight_kg=user["goal_weight_kg"],
                       tdee_est=previous["tdee_est"] if previous else None)
    if t.floor_applied:
        notes.append("Расчёт был ниже безопасного минимума, поднял до порога.")
    old = repo.current_target(db, user["id"])
    old_kcal = old["kcal_target"] if old else None
    kcal = t.kcal_target
    if old_kcal and kcal < old_kcal:
        care = bool(user["care_mode"])
        if care or freeze_target_decrease(safety.assess(db, user, today), care):
            kcal = old_kcal
            notes.append("Сейчас не снижаю норму по калориям.")
        elif previous and old_kcal - kcal > MAX_TARGET_STEP:
            kcal = old_kcal - MAX_TARGET_STEP
            notes.append(f"Снижаю норму постепенно, на {MAX_TARGET_STEP} ккал за пересмотр.")
    protein, fat, carbs = target_macros(kcal, weight, user["goal_weight_kg"])
    repo.insert_target(db, user["id"], today.isoformat(), kcal, protein, fat, carbs,
                       t.tdee_est, reason, commit=commit)
    return {"old": old_kcal, "new": kcal, "notes": notes}


def update_profile(db: sqlite3.Connection, user, data: dict, today: date) -> dict:
    """data уже проверен по границам; здесь бизнес-правила. Пересчитывает норму, если изменилось влияющее поле."""
    fields: dict = {}
    if data.get("sex") is not None:
        fields["sex"] = data["sex"]
    if data.get("birth_year") is not None and str(data["birth_year"]) != str(user["birth_date"])[:4]:
        fields["birth_date"] = f"{int(data['birth_year'])}-01-01"
    if data.get("height_cm") is not None:
        fields["height_cm"] = float(data["height_cm"])
    if data.get("activity") is not None:
        fields["activity_pa"] = ACTIVITY[int(data["activity"])][0]
    if data.get("rate_kg_week") is not None:
        fields["target_rate_kg_week"] = -min(MAX_RATE, max(0.0, float(data["rate_kg_week"])))
    if data.get("goal_weight_kg") is not None:
        fields["goal_weight_kg"] = round(float(data["goal_weight_kg"]), 1)
    fields = {k: v for k, v in fields.items() if user[k] != v}
    recalc = bool(fields or data.get("recalc"))
    height = fields.get("height_cm", user["height_cm"])
    goal = fields.get("goal_weight_kg", user["goal_weight_kg"])
    if height and goal and ("goal_weight_kg" in fields or "height_cm" in fields):
        if goal < min_goal_weight(height):
            raise ProfileError(f"Ниже {min_goal_weight(height):g} кг цель не ставим (ИМТ 18,5).")
    for key in ("tz", "eating_cutoff"):
        if data.get(key) is not None and data[key] != user[key]:
            fields[key] = data[key]
    if not fields and not recalc:
        return {"changed": False, "target": None}
    with write_transaction(db):
        if fields:
            repo.update_user(db, user["id"], commit=False, **fields)
        if "eating_cutoff" in fields:
            from app.timeutils import minutes_before
            reminder = repo.due_reminders(db, user["id"], "kitchen_close")
            repo.set_reminder(db, user["id"], "kitchen_close", minutes_before(fields["eating_cutoff"], 15),
                              enabled=not reminder or bool(reminder["enabled"]), commit=False)
        result = None
        if recalc:
            fresh = repo.get_user_by_tg(db, user["tg_id"])
            result = recompute_target(db, fresh, today, "profile", commit=False)
    return {"changed": True, "target": result}


def set_manual_target(db: sqlite3.Connection, user, today: date, kcal: int,
                      protein: float, fat: float, carbs: float) -> dict:
    age = age_of(user, today)
    weight = repo.latest_weight_kg(db, user["id"]) or 70.0
    height = user["height_cm"] or 170.0
    floor = kcal_floor_check(kcal, user["sex"], age, weight, height)
    final, raised = floor
    old = repo.current_target(db, user["id"])
    repo.insert_target(db, user["id"], today.isoformat(), int(final), protein, fat, carbs,
                       int(old["tdee_est"]) if old and old["tdee_est"] else None, "manual")
    return {"kcal": int(final), "raised": bool(raised)}


KITCHEN = ("Кухня закрывается", "За 15 минут до «Не есть после»")


def reminders_json(db: sqlite3.Connection, user) -> list[dict]:
    rows = {r["kind"]: r for r in db.execute("SELECT * FROM reminders WHERE user_id=?", (user["id"],))}
    out = []
    for kind, (title, sub, default) in REMINDERS.items():
        r = rows.get(kind)
        out.append({"kind": kind, "title": title, "sub": sub,
                    "time": r["local_time"] if r else default, "enabled": bool(r["enabled"]) if r else False})
    # время кухни считается от «Не есть после», поэтому у строки нет своего времени
    from app.timeutils import minutes_before
    r = rows.get("kitchen_close")
    out.append({"kind": "kitchen_close", "title": KITCHEN[0], "sub": KITCHEN[1], "fixed_time": True,
                "time": minutes_before(user["eating_cutoff"] or "21:00", 15),
                "enabled": bool(r["enabled"]) if r else False})
    return out


def set_reminder(db: sqlite3.Connection, user, kind: str, time: str | None, enabled: bool | None) -> None:
    if kind == "kitchen_close":
        from app.timeutils import minutes_before
        cur = repo.due_reminders(db, user["id"], kind)
        on = bool(cur["enabled"]) if cur and enabled is None else (True if enabled is None else enabled)
        repo.set_reminder(db, user["id"], kind, minutes_before(user["eating_cutoff"] or "21:00", 15), on)
        return
    if kind not in REMINDERS:
        raise ProfileError("Неизвестное напоминание.")
    cur = repo.due_reminders(db, user["id"], kind)
    repo.set_reminder(db, user["id"], kind,
                      time or (cur["local_time"] if cur else REMINDERS[kind][2]),
                      bool(cur["enabled"]) if cur and enabled is None else (True if enabled is None else enabled))


def _photo_paths(db: sqlite3.Connection, uid: int) -> set[str]:
    """Пути файлов, которые принадлежат человеку: фото приёмов, посуды, скриншоты, отложенные фото."""
    out: set[str] = set()
    for sql in ("SELECT photo_path FROM meals WHERE user_id=?",
                "SELECT mp.path FROM meal_photos mp JOIN meals m ON m.id=mp.meal_id WHERE m.user_id=?",
                "SELECT photo_path FROM dishes WHERE user_id=?",
                "SELECT file_path FROM raw_observations WHERE user_id=?"):
        out.update(r[0] for r in db.execute(sql, (uid,)).fetchall() if r[0])
    for r in db.execute("SELECT payload_json FROM pending_inputs WHERE user_id=?", (uid,)).fetchall():
        try:
            path = json.loads(r[0]).get("path")
        except (ValueError, AttributeError):
            continue
        if isinstance(path, str) and path:
            out.add(path)
    return out


def _still_referenced(db: sqlite3.Connection, path: str) -> bool:
    """Ссылается ли на файл кто-то ещё: имена файлов по хешу содержимого, один снимок мог прийти двоим."""
    for sql in ("SELECT 1 FROM meals WHERE photo_path=? LIMIT 1", "SELECT 1 FROM meal_photos WHERE path=? LIMIT 1",
                "SELECT 1 FROM dishes WHERE photo_path=? LIMIT 1",
                "SELECT 1 FROM raw_observations WHERE file_path=? LIMIT 1",
                "SELECT 1 FROM pending_inputs WHERE CAST(payload_json AS TEXT) LIKE ? LIMIT 1"):
        arg = f'%"{path}"%' if "LIKE" in sql else path
        if db.execute(sql, (arg,)).fetchone():
            return True
    return False


def delete_all_data(db: sqlite3.Connection, user) -> None:
    """Полное удаление: пользователь и всё, что связано, одной транзакцией (сбой откатывает всё).

    Сначала таблицы с внешними ключами без ON DELETE (избранное, посуда), потом остальное, в конце
    сам пользователь: его приёмы, вода, сон и прочее уходят каскадом. Файлы фото и их копии в
    photo_blobs удаляются только если на них больше никто не ссылается."""
    uid = user["id"]
    root = Path(get_config().photos_dir).resolve()
    with write_transaction(db):
        paths = _photo_paths(db, uid)
        repo.anonymize_referrals(db, uid, user["tg_id"])
        for sql in ("DELETE FROM favorite_meals WHERE user_id=?", "DELETE FROM dishes WHERE user_id=?",
                    "DELETE FROM recent_files WHERE user_id=?", "DELETE FROM chat_messages WHERE user_id=?",
                    "DELETE FROM llm_calls WHERE user_id=?", "DELETE FROM model_usage_daily WHERE user_id=?",
                    "DELETE FROM audit_events WHERE user_id=?", "DELETE FROM foods WHERE owner_user_id=?",
                    "DELETE FROM users WHERE id=?"):
            db.execute(sql, (uid,))
        orphans = [p for p in paths if not _still_referenced(db, p)]
        if not getattr(db, "postgres", False):
            for p in orphans:
                db.execute("DELETE FROM photo_blobs WHERE path=?", (p,))
    for p in orphans:                                       # файлы после коммита: откат не потеряет фото
        try:
            path = Path(p).resolve()
            if root in path.parents and path.is_file():
                path.unlink()
        except OSError:
            pass
