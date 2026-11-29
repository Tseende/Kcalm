"""Приветствие в чате и переход к настройке профиля в Mini App."""
from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, FSInputFile, Message

from app import topics
from app.routers import menu
from app.services import referral
from app.storage import repo

router = Router(name="onboarding")
log = logging.getLogger(__name__)

WELCOME_IMAGE = Path(__file__).resolve().parent.parent / "assets" / "welcome.jpg"
WELCOME_TEXT = (
    "<b>Привет! Это Kcalm, твой дневник питания.</b>\n\n"
    "Добавляй еду по фото или текстом, отмечай воду и следи за весом. "
    "Kcalm посчитает калории и БЖУ."
)
OPEN_APP_TEXT = "Открой дневник по кнопке ниже. Профиль можно заполнить сразу или позже."


@router.message(CommandStart())
async def start(msg: Message, state: FSMContext, db: sqlite3.Connection) -> None:
    await state.clear()
    user = repo.get_user_by_tg(db, msg.from_user.id)
    if user and user["onboarded"]:
        if topics.current.get():
            await msg.answer(topics.INTRO["diary"] + "\n\n" + topics.INTRO["support"],
                             reply_markup=menu.main_kb())
            return
        await msg.answer(
            "Профиль уже заполнен. Кидай еду текстом/фото/голосом, скриншоты "
            "Mi Fitness и PICOOC — сделаю остальное.\nОтчёты и настройки в приложении",
            reply_markup=menu.bottom_kb(),
        )
        return

    kb = menu.main_kb(text="Открыть дневник")
    invited = referral.welcome_line(db, msg.from_user.id)
    if user and user["onboarding_skipped"]:
        greeting = ("Дневник открыт. Заполнить профиль можно в приложении."
                    if kb else menu.NO_APP_TEXT)
        await msg.answer("\n\n".join(filter(None, (greeting, invited))), reply_markup=kb)
        return

    parts = [WELCOME_TEXT, OPEN_APP_TEXT if kb else menu.NO_APP_TEXT]
    if invited:
        parts.append(invited)
    caption = "\n\n".join(parts)

    if WELCOME_IMAGE.is_file():
        try:
            await msg.answer_photo(FSInputFile(WELCOME_IMAGE), caption=caption, reply_markup=kb)
            return
        except (TelegramBadRequest, OSError):
            log.info("Не удалось отправить обложку приветствия", exc_info=True)
    await msg.answer(caption, reply_markup=kb)


@router.callback_query(F.data == "onb:chat")
async def redirect_old_chat_button(cb: CallbackQuery) -> None:
    """Перенаправить пользователя по кнопке из старого приветствия."""
    await cb.answer()
    if isinstance(cb.message, Message):
        await menu.send_app(cb.message, "Открой приложение, чтобы настроить профиль или начать вести дневник.")
