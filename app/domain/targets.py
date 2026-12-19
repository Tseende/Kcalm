"""Цели, TDEE, тренд веса. Формулы — из research/formulas.md, переносить как есть."""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from itertools import combinations
from statistics import median

log = logging.getLogger(__name__)

KCAL_PER_KG = 7700
MIN_KCAL_MALE = 1500
MIN_KCAL_FEMALE = 1200
MAX_RATE = 0.7            # кг/нед — быстрее не предлагаем
FULL_DEFICIT_DISTANCE = 5.0   # кг до цели, ближе которых дефицит гасится
ZERO_DEFICIT_DISTANCE = 1.0
REVIEW_MIN_DAYS = 7
MAX_TARGET_STEP = 150
ADAPTIVE_WINDOW_DAYS = 28
ADAPTIVE_MIN_HISTORY_DAYS = 21
ADAPTIVE_MIN_SPAN_DAYS = 14
ADAPTIVE_MIN_WEIGH_DAYS = 8
ADAPTIVE_MIN_INTAKE_DAYS = math.ceil(0.70 * ADAPTIVE_WINDOW_DAYS)
INTAKE_COVERAGE = 0.8     # день учитывается в адаптивном TDEE, если записано ≥80 % цели
MIN_AGE = 18              # младше — только поддержание веса, дефицит не считаем
MIN_BMI = 18.5            # ниже — дефицит не предлагаем, цель не опускаем под этот ИМТ

_PAL_BY_PA = {1.0: 1.25, 1.12: 1.5, 1.27: 1.75, 1.54: 2.2}


def pal_from_pa(pa: float | None) -> float:
    """Обратное к pa_from_pal: сохранённый в профиле PA → PAL для compute_target."""
    if pa is None:
        return 1.5
    return _PAL_BY_PA[min(_PAL_BY_PA, key=lambda known: abs(known - pa))]


def bmi(weight_kg: float | None, height_cm: float | None) -> float | None:
    """Вернуть ИМТ при наличии положительных конечных значений роста и веса."""
    if height_cm is None or weight_kg is None:
        return None
    if not (math.isfinite(height_cm) and math.isfinite(weight_kg) and height_cm > 0 and weight_kg > 0):
        return None
    area = (height_cm / 100.0) * (height_cm / 100.0)
    if not area:
        return None
    index = weight_kg / area
    return index if math.isfinite(index) and index > 0 else None


def min_goal_weight(height_cm: float) -> float:
    """Вес, при котором ИМТ = MIN_BMI: ниже цель не ставим."""
    return math.ceil(MIN_BMI * height_cm ** 2 / 1000) / 10


def pa_from_pal(pal: float, sex: str = "male") -> float:
    """Категория активности → PA. Правило границ из формул §1."""
    if pal < 1.4:
        return 1.00
    if pal < 1.6:
        return 1.12 if sex == "male" else 1.14
    if pal < 1.9:
        return 1.27
    return 1.54 if sex == "male" else 1.45


def tee_iom(sex: str, age: int, weight_kg: float, height_m: float, pa: float) -> int:
    """IOM 2005, p. 204. Скобки критичны: PA умножает и вес, и рост."""
    if sex == "male":
        tee = 864 - 9.72 * age + pa * (14.2 * weight_kg + 503 * height_m)
    else:
        tee = 387 - 7.31 * age + pa * (10.9 * weight_kg + 660.7 * height_m)
    return round10_kcal(tee)


def bmr_mifflin(sex: str, age: int, weight_kg: float, height_cm: float) -> float:
    base = 10 * weight_kg + 6.25 * height_cm - 5 * age
    return base + (5 if sex == "male" else -161)


def crosscheck_tee(tee: int, sex: str, age: int, weight_kg: float,
                   height_cm: float, pal: float) -> None:
    """Мягкая проверка вменяемости профиля — только в лог, не пользователю.

    У IOM TEE есть собственная константа термогенеза, поэтому для сидячих
    (PAL ≤ 1.12) он законно выше BMR×PAL и сравнивать модели бессмысленно —
    раньше это давало ложные warning'и на каждом расчёте.
    """
    if pal <= 1.12:
        return
    bmr = bmr_mifflin(sex, age, weight_kg, height_cm)
    expected = bmr * pal
    if abs(tee - expected) / max(tee, 1) > 0.25:
        log.info("TEE IOM %s расходится с BMR×PAL %s >25%% — проверь профиль",
                 tee, round(expected))


def round10_kcal(x: float) -> int:
    return int(round(x / 10.0)) * 10


@dataclass
class Target:
    kcal_target: int
    protein_g: float
    fat_g: float
    carbs_g: float
    tdee_est: int
    floor_applied: bool = False
    taper_factor: float = 1.0


def _adjustment(rate_kg_week: float, weight_kg: float,
                goal_weight_kg: float | None) -> tuple[float, float]:
    """Поправка в ккал/день и её доля. После достижения цели поправка не возобновляется."""
    rate = max(-MAX_RATE, min(MAX_RATE, rate_kg_week))
    taper = 1.0
    if goal_weight_kg is not None:
        remaining = weight_kg - goal_weight_kg if rate <= 0 else goal_weight_kg - weight_kg
        span = FULL_DEFICIT_DISTANCE - ZERO_DEFICIT_DISTANCE
        taper = max(0.0, min(1.0, (remaining - ZERO_DEFICIT_DISTANCE) / span))
    return rate * KCAL_PER_KG / 7 * taper, taper


def compute_target(sex: str, age: int, weight_kg: float, height_cm: float,
                   pal: float, rate_kg_week: float = -0.5,
                   goal_weight_kg: float | None = None, *, tdee_est: int | None = None) -> Target:
    """target = TEE + adjustment, adjustment гасится taper'ом у цели."""
    current_bmi = bmi(weight_kg, height_cm)
    if current_bmi is None:
        raise ValueError("Для расчёта цели нужны корректные рост и вес.")
    tee = tdee_est
    if tee is None:
        tee = tee_iom(sex, age, weight_kg, height_cm / 100.0, pa_from_pal(pal, sex))
        crosscheck_tee(tee, sex, age, weight_kg, height_cm, pal)

    if age < MIN_AGE or current_bmi < MIN_BMI:
        rate_kg_week = max(rate_kg_week, 0.0)
    adjustment, taper = _adjustment(rate_kg_week, weight_kg, goal_weight_kg)

    kcal, raised = kcal_floor_check(tee + adjustment, sex, age, weight_kg, height_cm)
    protein, fat, carbs = target_macros(kcal, weight_kg, goal_weight_kg)
    return Target(kcal_target=kcal, protein_g=protein, fat_g=fat, carbs_g=carbs,
                  tdee_est=tee, floor_applied=raised, taper_factor=round(taper, 2))


def kcal_floor_check(kcal: float, sex: str, age: int, weight_kg: float,
                     height_cm: float) -> tuple[int, bool]:
    """Мягкий пол: поднятие до минимума, flag вместо блокировки. -> (kcal, raised)"""
    floor = MIN_KCAL_MALE if sex == "male" else MIN_KCAL_FEMALE
    bmr = bmr_mifflin(sex, age, weight_kg, height_cm)
    floor = max(floor, math.ceil(11 * bmr / 100) * 10)
    if kcal < floor:
        return floor, True
    return int(round(kcal)), False


def target_macros(kcal: int, weight_kg: float,
                  goal_weight_kg: float | None) -> tuple[float, float, float]:
    protein_per_kg, fat_per_kg = 1.6, 0.8
    min_carbs_g = min(50.0, max(0.0, kcal) / 4)
    # Оставляем место под углеводы и при явно заданном целевом весе.
    kcal_per_kg = 4 * protein_per_kg + 9 * fat_per_kg
    macro_weight = max(0.0, min(goal_weight_kg or weight_kg, (kcal - 4 * min_carbs_g) / kcal_per_kg))
    protein = round(protein_per_kg * macro_weight, 1)
    fat = round(fat_per_kg * macro_weight, 1)
    carbs = max(min_carbs_g, round((kcal - 4 * protein - 9 * fat) / 4, 1))
    return protein, fat, carbs


def protein_goal(protein_g: float | None, reason: str | None) -> int:
    """В старых автоматических целях нулевой белок означал пропуск расчёта."""
    if not protein_g and reason != "manual":
        return 120
    return round(protein_g or 0)


# ---------------------------------------------------------------- тренд веса

def ewma(values: list[float], alpha: float = 0.15) -> list[float]:
    """s_t = α·w_t + (1−α)·s_{t−1}, старт — первое измерение."""
    if not values:
        return []
    out = [values[0]]
    for v in values[1:]:
        out.append(alpha * v + (1 - alpha) * out[-1])
    return out


def ewma_dated(points: list[tuple[int, float]], alpha: float = 0.15) -> list[tuple[int, float]]:
    """EWMA по датам: за пропуск в gap дней прошлое значение затухает как (1−α)^gap,
    поэтому редкие взвешивания не «залипают» так, как при сглаживании по номеру замера."""
    out: list[tuple[int, float]] = []
    for i, (day, value) in enumerate(points):
        if i == 0:
            out.append((day, value))
            continue
        gap = max(1, day - points[i - 1][0])
        a = 1 - (1 - alpha) ** gap
        out.append((day, a * value + (1 - a) * out[-1][1]))
    return out


def weekly_slope(points: list[tuple[int, float]], window_days: int = 14) -> float | None:
    """Наклон веса, кг/нед: OLS по датам за последние window_days дней."""
    if not points:
        return None
    last = points[-1][0]
    window = [(d, v) for d, v in points if last - d < window_days]
    slope = ols_slope([d for d, _ in window], [v for _, v in window])
    return None if slope is None else slope * 7


def value_at_or_before(points: list[tuple[int, float]], day: int) -> float | None:
    """Последнее значение ряда не позже указанного дня."""
    prior = [v for d, v in points if d <= day]
    return prior[-1] if prior else None


def ols_slope(days: list[float], values: list[float]) -> float | None:
    """Наклон OLS; None при <2 точках или нулевой дисперсии."""
    n = len(days)
    if n < 2 or n != len(values):
        return None
    mean_d = sum(days) / n
    mean_v = sum(values) / n
    cov = sum((d - mean_d) * (v - mean_v) for d, v in zip(days, values))
    var = sum((d - mean_d) ** 2 for d in days)
    if var == 0:
        return None
    return cov / var


# ------------------------------------------------------------- адаптивный TDEE

@dataclass
class AdaptiveTdee:
    tdee_est: int | None
    new_target: int | None
    reason: str
    need_more_days: int | None = None   # сколько дней истории или записей еды не хватает
    need_more_weighs: int | None = None


def adaptive_tdee(weight_points: list[tuple[float, float]],  # (день, кг)
                  intake_by_day: dict[float, int],           # день -> ккал (дни с покрытием ≥80 %)
                  current_target: int,
                  rate_kg_week: float = -0.5,
                  goal_weight_kg: float | None = None,
                  last_review_day: float | None = None,
                  today: float | None = None,
                  *, first_weight_day: float | None = None,
                  reference_tdee: int | None = None, previous_tdee: int | None = None) -> AdaptiveTdee:
    """Пересчёт по 28 календарным дням при достаточной истории. Шаг цели ±150 ккал."""
    valid_weights = [(d, kg) for d, kg in weight_points
                     if math.isfinite(d) and math.isfinite(kg) and kg > 0]
    ref_day = today if today is not None else max((d for d, _ in valid_weights), default=None)
    if last_review_day is not None and ref_day is not None and \
            ref_day - last_review_day < REVIEW_MIN_DAYS:
        return AdaptiveTdee(None, None, "пересмотр не чаще раза в неделю")

    if ref_day is None:
        return AdaptiveTdee(None, None, "недостаточно взвешиваний",
                            need_more_weighs=ADAPTIVE_MIN_WEIGH_DAYS)

    window_start = ref_day - ADAPTIVE_WINDOW_DAYS + 1
    weights_by_day: dict[float, list[float]] = {}
    for day, weight in valid_weights:
        if window_start <= day <= ref_day:
            weights_by_day.setdefault(day, []).append(weight)
    if len(weights_by_day) < ADAPTIVE_MIN_WEIGH_DAYS:
        return AdaptiveTdee(None, None, "недостаточно взвешиваний",
                            need_more_weighs=ADAPTIVE_MIN_WEIGH_DAYS - len(weights_by_day))

    if first_weight_day is None:
        first_weight_day = min(d for d, _ in valid_weights)
    history_days = ref_day - first_weight_day
    if history_days < ADAPTIVE_MIN_HISTORY_DAYS:
        return AdaptiveTdee(None, None, "история веса короче трёх недель",
                            need_more_days=math.ceil(ADAPTIVE_MIN_HISTORY_DAYS - history_days))

    days = sorted(weights_by_day)
    if days[-1] <= ref_day - REVIEW_MIN_DAYS or days[-1] - days[0] < ADAPTIVE_MIN_SPAN_DAYS:
        return AdaptiveTdee(None, None, "нужны свежие взвешивания за две недели", need_more_weighs=1)

    intake = [kcal for day, kcal in intake_by_day.items()
              if window_start <= day <= ref_day and math.isfinite(kcal) and kcal > 0]
    if len(intake) < ADAPTIVE_MIN_INTAKE_DAYS:
        return AdaptiveTdee(None, None, "недостаточно дней еды",
                            need_more_days=ADAPTIVE_MIN_INTAKE_DAYS - len(intake))

    weights = [(d, median(weights_by_day[d])) for d in days]
    # Оценка Тейла — Сена по календарным дням. Разовый скачок веса не должен
    # определять весь расход. В окне 28 дней не более 378 пар.
    slope_day = median((b - a) / (j - i) for (i, a), (j, b) in combinations(weights, 2))
    estimate = median(intake) - slope_day * KCAL_PER_KG
    if not math.isfinite(estimate) or estimate < 1:
        return AdaptiveTdee(None, None, "проверьте записи веса и питания")
    if previous_tdee and previous_tdee > 0:
        estimate = (estimate + previous_tdee) / 2
    if reference_tdee and reference_tdee > 0:
        estimate = max(math.ceil(0.75 * reference_tdee), min(math.floor(1.25 * reference_tdee), estimate))
    tdee_est = round(estimate)
    adjustment, _ = _adjustment(rate_kg_week, weights[-1][1], goal_weight_kg)
    desired = round(tdee_est + adjustment)
    capped = max(current_target - MAX_TARGET_STEP, min(current_target + MAX_TARGET_STEP, desired))
    reason = "adaptive_tdee"
    if capped != desired:
        reason += f"_capped_{MAX_TARGET_STEP}"
    return AdaptiveTdee(tdee_est=tdee_est, new_target=capped, reason=reason)
