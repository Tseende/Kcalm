"""Фаза 0 v2: база на 100 г у позиции, все фото приёма, COALESCE при повторном скриншоте,
миграции 014/015 поверх v13 с данными."""
from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile

import pytest

from app.db import MIGRATIONS_DIR, connect, migrate, user_version
from app.domain.nutrition import FoodRef, IngredientEstimate, calculate_meal
from app.storage import repo


@pytest.fixture()
def db():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    conn = connect(path)
    migrate(conn)
    yield conn
    conn.close()
    os.unlink(path)


def _calc(grams=200.0):
    ref = FoodRef(name_ru="гречка", name_en="buckwheat", kcal_100g=110, protein_100g=4.2,
                  fat_100g=1.1, carbs_100g=21.3, source="seed")
    return calculate_meal([(IngredientEstimate(name="buckwheat", grams_min=grams,
                                               grams_max=grams), ref)])


def _meal(db, uid, calc=None, **kw):
    return repo.save_meal(db, uid, "2026-10-28 18:00:00", "2026-10-28", "18:00", "dinner",
                          "text", calc or _calc(), **kw)


def test_per100_written_and_grams_edit_recalculates(db):
    uid = repo.create_user(db, 1)
    mid = _meal(db, uid)
    it = repo.get_meal_items(db, mid)[0]
    assert (it["kcal_100g"], it["protein_100g"], it["fat_100g"], it["carbs_100g"]) == \
        (110, 4.2, 1.1, 21.3)
    repo.edit_item_grams(db, it["id"], 100.0)
    it = repo.get_meal_items(db, mid)[0]
    assert it["kcal"] == 110 and it["protein_g"] == 4.2 and it["carbs_g"] == 21.3
    assert repo.get_meal(db, uid, mid)["kcal_total"] == 110
    assert it["kcal_100g"] == 110            # база не меняется от правки граммов


def test_replace_items_writes_per100(db):
    uid = repo.create_user(db, 1)
    mid = _meal(db, uid)
    repo.replace_meal_items(db, uid, mid, _calc(50))
    it = repo.get_meal_items(db, mid)[0]
    assert it["kcal_100g"] == 110 and it["grams"] == 50


def test_edit_grams_without_per100_falls_back_to_ratio(db):
    uid = repo.create_user(db, 1)
    mid = _meal(db, uid)
    it = repo.get_meal_items(db, mid)[0]
    db.execute("UPDATE meal_items SET kcal_100g=NULL WHERE id=?", (it["id"],))
    repo.edit_item_grams(db, it["id"], 100.0)
    assert repo.get_meal_items(db, mid)[0]["kcal"] == 110


def test_repeat_uses_per100_instead_of_multiplying_rounded_portion(db):
    from app.domain import manual

    uid = repo.create_user(db, 1)
    mid = _meal(db, uid, manual.portion_calculation("Йогурт", 25, 82, 5, 3, 10))
    repeated = repo.repeat_meal(db, uid, mid, "2026-10-29 10:00:00", "2026-10-29", "10:00", "lunch", factor=4)
    item = repo.get_meal_items(db, repeated)[0]
    assert (item["grams"], item["kcal"], item["protein_g"]) == (100, 82, 5)
    meal = repo.get_meal(db, uid, repeated)
    assert meal["kcal_low"] == meal["kcal_high"] == meal["kcal_total"] == 82
    assert repo.day_totals(db, uid, "2026-10-29")["kcal"] == 82


def test_edit_barcode_and_delete_refresh_range_and_confidence(db):
    from app.domain import manual

    uid = repo.create_user(db, 1)
    ref = FoodRef(name_ru="каша", name_en="cereal", kcal_100g=100, protein_100g=3,
                  fat_100g=2, carbs_100g=18, source="seed", confidence=0.6)
    mid = _meal(db, uid, calculate_meal([(IngredientEstimate(name="cereal", grams_min=80, grams_max=120), ref)]))
    first = repo.get_meal_items(db, mid)[0]["id"]
    second = repo.add_meal_item(db, mid, manual.make_item("Яблоко", 100, 52, 0, 0, 13))
    meal = repo.get_meal(db, uid, mid)
    assert (meal["kcal_low"], meal["kcal_total"], meal["kcal_high"]) == (132, 152, 172)
    repo.apply_product_to_item(db, first, "Каша", 123, 4, 3, 20)
    meal = repo.get_meal(db, uid, mid)
    assert meal["kcal_low"] == meal["kcal_high"] == meal["kcal_total"] == 175
    assert meal["confidence"] == 0.95
    repo.edit_item_grams(db, first, 100)
    assert repo.get_meal(db, uid, mid)["kcal_total"] == 175
    repo.delete_item(db, first)
    meal = repo.get_meal(db, uid, mid)
    assert meal["kcal_low"] == meal["kcal_high"] == meal["kcal_total"] == 52
    assert meal["confidence"] == 1
    repo.delete_item(db, second)
    assert repo.get_meal(db, uid, mid)["kcal_high"] == 0


def test_meal_photos_album_in_order_without_duplicates(db):
    uid = repo.create_user(db, 1)
    mid = _meal(db, uid, photo_path="a.jpg", photo_paths=["a.jpg", "b.jpg"])
    rows = repo.meal_photos(db, mid)
    assert [r["path"] for r in rows] == ["a.jpg", "b.jpg"]
    assert [r["position"] for r in rows] == [0, 1]
    assert repo.get_meal(db, uid, mid)["photo_path"] == "a.jpg"
    assert repo.add_meal_photos(db, mid, ["a.jpg", "b.jpg", "c.jpg"], dish_ids=[None, None, 7]) == 1
    rows = repo.meal_photos(db, mid)
    assert [r["path"] for r in rows] == ["a.jpg", "b.jpg", "c.jpg"] and rows[2]["dish_id"] == 7


def test_single_photo_path_gives_one_row(db):
    uid = repo.create_user(db, 1)
    mid = _meal(db, uid, photo_path="x.jpg")
    assert [r["path"] for r in repo.meal_photos(db, mid)] == ["x.jpg"]
    assert repo.meal_photos(db, _meal(db, uid)) == []


def test_second_sleep_screenshot_keeps_earlier_values(db):
    uid = repo.create_user(db, 1)
    repo.save_sleep(db, uid, "2026-10-28", {"duration_min": 420, "deep_min": 90, "score": 80},
                    "screenshot", 0.9)
    repo.save_sleep(db, uid, "2026-10-28", {"duration_min": 430, "rem_min": 100},
                    "screenshot", 0.8)
    r = db.execute("SELECT * FROM sleep_sessions WHERE user_id=?", (uid,)).fetchone()
    assert (r["duration_min"], r["deep_min"], r["rem_min"], r["score"]) == (430, 90, 100, 80)


def test_second_activity_screenshot_keeps_earlier_values(db):
    uid = repo.create_user(db, 1)
    repo.save_activity(db, uid, "2026-10-28", {"steps": 8000, "active_kcal": 300}, "screenshot", 0.9)
    repo.save_activity(db, uid, "2026-10-28", {"steps": 9000, "distance_km": 6.5}, "screenshot", 0.9)
    r = db.execute("SELECT * FROM activity_daily WHERE user_id=?", (uid,)).fetchone()
    assert (r["steps"], r["active_kcal"], r["distance_km"]) == (9000, 300, 6.5)


def test_migrations_014_015_backfill_on_v13_db(tmp_path):
    conn = connect(tmp_path / "v13.db")
    old_migrations = tmp_path / "v13"
    old_migrations.mkdir()
    for script in MIGRATIONS_DIR.glob("*.sql"):
        if int(script.name.split("_", 1)[0]) <= 13:
            shutil.copyfile(script, old_migrations / script.name)
    assert migrate(conn, old_migrations) == 13
    uid = repo.create_user(conn, 5)
    fid = repo.upsert_food(conn, "рис", "rice", 130, 2.7, 0.3, 28, "user", "r1")
    conn.execute("INSERT INTO meals (id, user_id, eaten_at_utc, local_date, local_time, "
                 "meal_type, source, photo_path, kcal_total) VALUES "
                 "(1,?,?,?,?,?,?,?,0),(2,?,?,?,?,?,?,NULL,0)",
                 (uid, "2026-10-01 10:00:00", "2026-10-01", "10:00", "lunch", "photo", "p1.jpg",
                  uid, "2026-10-02 10:00:00", "2026-10-02", "10:00", "lunch", "text"))
    conn.execute("INSERT INTO meal_items (meal_id,name_ru,name_en,grams,kcal,protein_g,fat_g,"
                 "carbs_g,food_ref_id) VALUES (1,'рис','rice',200,260,5.4,0.6,56,?)", (fid,))
    conn.execute("INSERT INTO meal_items (meal_id,name_ru,name_en,grams,kcal,protein_g,fat_g,"
                 "carbs_g) VALUES (2,'суп','soup',250,125,5,5,12.5)")
    conn.execute("INSERT INTO meal_items (meal_id,name_ru,name_en,grams,kcal) "
                 "VALUES (2,'ноль','zero',0,0)")
    conn.commit()
    assert migrate(conn) >= 15
    a, b, z = conn.execute("SELECT * FROM meal_items ORDER BY id").fetchall()
    assert (a["kcal_100g"], a["protein_100g"], a["carbs_100g"]) == (130, 2.7, 28)   # из foods
    assert (b["kcal_100g"], b["protein_100g"], b["fat_100g"], b["carbs_100g"]) == (50, 2, 2, 5)
    assert z["kcal_100g"] is None                                                   # grams = 0
    assert [(r["meal_id"], r["path"]) for r in conn.execute("SELECT * FROM meal_photos")] == \
        [(1, "p1.jpg")]
    conn.close()


def test_failed_migration_rolls_back_and_can_run_again(tmp_path):
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    first = migrations / "001_data.sql"
    first.write_text("CREATE TABLE data(value TEXT); INSERT INTO data VALUES ('a;b');", encoding="utf8")
    second = migrations / "002_events.sql"
    second.write_text("CREATE TABLE events(value TEXT); INSERT INTO absent VALUES (1);", encoding="utf8")
    conn = connect(tmp_path / "test.db")
    try:
        # The SQLite and libSQL drivers use different exception types for failed statements.
        with pytest.raises((sqlite3.OperationalError, ValueError), match="absent"):
            migrate(conn, migrations)
        assert user_version(conn) == 1
        assert conn.execute("SELECT value FROM data").fetchone()[0] == "a;b"
        assert conn.execute("SELECT name FROM sqlite_master WHERE name='events'").fetchone() is None
        second.write_text("CREATE TABLE events(value TEXT);", encoding="utf8")
        assert migrate(conn, migrations) == 2
        assert migrate(conn, migrations) == 2
    finally:
        conn.close()


@pytest.mark.parametrize("replace", [False, True])
def test_meal_write_rolls_back_before_unrelated_commit(db, monkeypatch, replace):
    uid = repo.create_user(db, 1)
    mid = _meal(db, uid) if replace else None

    def fail(*_args):
        raise RuntimeError("item writing failed")

    monkeypatch.setattr(repo, "_insert_items", fail)
    with pytest.raises(RuntimeError, match="item writing failed"):
        if replace:
            repo.replace_meal_items(db, uid, mid, _calc(100))
        else:
            _meal(db, uid)
    repo.create_user(db, 2)
    if replace:
        assert repo.get_meal_items(db, mid)[0]["grams"] == 200
        assert repo.get_meal(db, uid, mid)["kcal_total"] == 220
    else:
        assert db.execute("SELECT COUNT(*) FROM meals").fetchone()[0] == 0
