"""Конфигурация приложения. Секреты — только из .env (pydantic-settings)."""
from __future__ import annotations

import os

from pathlib import Path

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.timeutils import validate_hhmm, validate_timezone

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _default_keepalive_window() -> str:
    """Расписание действующего Kcalm до первой синхронизации Blueprint."""
    url = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
    if os.getenv("RENDER_SERVICE_NAME") == "kcalm" or url == "https://kcalm.onrender.com":
        return "08:00-23:00"
    return ""


class Config(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env", env_file_encoding="utf-8", extra="ignore",
        env_ignore_empty=True,         # пустые строки из .env.example не ломают разбор чисел
        populate_by_name=True,
    )

    telegram_bot_token: str = ""
    allowed_tg_ids: str = ""          # "123456,789" — пусто = whitelist выключен (dev)
    allow_public_bot: bool = False
    public_signup_limit: int = Field(default_factory=lambda: 10 if os.getenv("RENDER_SERVICE_NAME") == "kcalm" else 0, ge=0)
    referral_friend_days: int = Field(0, ge=0)
    referral_inviter_days: int = Field(0, ge=0)
    openrouter_api_key: str = ""
    model_photo_kind: str = "typesafe/jev-1.16"  # выбор категории снимка через Decisions API
    model_vision: str = "openai/gpt-6-luna"
    model_food_vision: str = "deepseek/deepseek-v4.1-flash-1214"  # только распознавание блюд, обычный API
    model_vision_escalation: str = "openai/gpt-6-luna"
    vision_prompt: str = "vision"     # имя файла app/prompts/<имя>.md для распознавания фото; боевой «vision», кандидат «vision_v3»
    model_text: str = "deepseek/deepseek-v4.1-flash-1017"   # по умолчанию DeepSeek, а не Google: в облаке .env нет
    model_text_provider: str = "DeepSeek"   # закрепить провайдера (без тихого перехода к другому); пусто — не закреплять
    model_text_reasoning: bool = False   # «думающий» режим текстовой модели: медленнее и дороже
    rich_messages: bool = True        # таблицы и абзацы через sendRichMessage (Bot API 10.1+); false = обычный текст
    widgets_enabled: bool = True      # HTML-виджеты Bot API 10.4: карточка дня и пауза при тяге; false = только обычные сообщения
    chat_topics_enabled: bool = True  # Bot API 10.5: Дневник и Поддержка в личном чате
    chat_streaming: bool = True       # SSE ответа ИИ → временный sendMessageDraft, затем обычное сообщение
    model_dialog: str = "openai/gpt-6-luna"   # чат: разговор о тяге и срывах и ответы помощника; пусто — model_text
    model_asr: str = "openai/gpt-4o-mini-transcribe"   # расшифровка голоса: нужна модель с аудио
    model_asr_fallback: str = "openai/whisper-1"   # запасная, если основная упала; равна основной или пусто — без запасной
    usda_api_key: str = "DEMO_KEY"
    picooc_user: str = ""
    picooc_password: str = ""
    picooc_owner_tg_id: int = 0       # чей это Picooc; 0 = единственный из ALLOWED_TG_IDS

    db_path: str = "./data/health.db"
    supabase_db_url: SecretStr | None = None
    supabase_admin_db_url: SecretStr | None = None  # обслуживающие команды, не используется ботом
    turso_database_url: str = ""            # libsql://<db>-<org>.turso.io: облачная БД вместо локального файла
    turso_auth_token: str = ""
    backup_dir: str = "./data/backups"      # лучше внешний диск или синхронизируемая папка
    photos_dir: str = "./data/photos"
    backup_in_process: bool = True          # false, если бэкап запускает systemd-таймер из deploy/
    tz: str = "Europe/Minsk"
    eating_cutoff_default: str = Field("21:00", validation_alias=AliasChoices(
        "EATING_CUTOFF_DEFAULT", "EATING_CUTOFF"))
    daily_kcal_target_default: int = 0  # 0 = посчитать по формулам
    log_level: str = "INFO"

    # поведение
    dedup_window_min: int = 10
    combo_window_sec: int = 90
    # false (по умолчанию): чат только для разговора. Текст и голос ничего не пишут в дневник, а картинка
    # попадает в базу только как скриншот сна, активности или веса. true: прежний режим, еда словами,
    # голосом и по фото, вода, сон и шаги текстом (только в чате без включённых тем).
    chat_logs_food: bool = False
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    llm_timeout_s: float = Field(60.0, gt=0)
    max_media_bytes: int = 10 * 1024 * 1024
    daily_llm_limit: int = 200        # обращений к модели на человека в сутки (UTC); 0 = без лимита

    # веб-сервер Mini App (рядом с polling в том же процессе)
    web_enabled: bool = False
    web_host: str = "0.0.0.0"
    web_port: int = Field(8080, validation_alias=AliasChoices("WEB_PORT", "PORT"))   # Render задаёт PORT
    webapp_url: str = ""              # публичный HTTPS-адрес приложения (…/app/) для кнопки меню
    webhook_base_url: str = ""        # https://<сервис>.onrender.com: если задан, бот работает по webhook, а не polling
    keepalive_window: str = Field(default_factory=_default_keepalive_window)
    keepalive_tz: str = "Europe/Minsk"
    keepalive_hours: float | None = None   # дополнительное время после последней активности
    webhook_secret: str = ""          # секрет заголовка Telegram (A-Za-z0-9_-, до 256 символов)
    web_dev_tg_id: int = 0            # только локальная разработка: запросы с 127.0.0.1 без initData

    @field_validator("tz", "keepalive_tz")
    @classmethod
    def _valid_tz(cls, value: str) -> str:
        return validate_timezone(value)

    @field_validator("keepalive_window")
    @classmethod
    def _valid_keepalive_window(cls, value: str) -> str:
        if not value:
            return ""
        start, _, end = value.partition("-")
        return f"{validate_hhmm(start.strip())}-{validate_hhmm(end.strip())}"

    @field_validator("eating_cutoff_default")
    @classmethod
    def _valid_cutoff(cls, value: str) -> str:
        return validate_hhmm(value)

    @model_validator(mode="after")
    def _set_default_webapp_url(self) -> Config:
        if not self.webapp_url and (self.web_enabled or self.webhook_base_url):
            base_url = self.webhook_base_url or os.environ.get("RENDER_EXTERNAL_URL", "")
            if base_url.startswith("https://"):
                self.webapp_url = base_url.rstrip("/") + "/app/"
        return self

    @property
    def keepalive_hours_effective(self) -> float:
        """Без явного KEEPALIVE_HOURS продлеваем работу на час только на Render без расписания."""
        if self.keepalive_hours is not None:
            return max(self.keepalive_hours, 0.0)
        on_render = os.environ.get("RENDER", "").lower() == "true" or bool(os.environ.get("RENDER_EXTERNAL_URL"))
        return 1.0 if on_render and not self.keepalive_window else 0.0

    @property
    def webhook_secret_value(self) -> str:
        """Секрет вебхука: из WEBHOOK_SECRET или производный от токена бота (стабилен между рестартами)."""
        if self.webhook_secret:
            return self.webhook_secret
        import hashlib
        return hashlib.sha256(("wh:" + self.telegram_bot_token).encode()).hexdigest()[:48]

    @property
    def allowed_ids(self) -> set[int]:
        out = set()
        for part in self.allowed_tg_ids.replace(";", ",").split(","):
            part = part.strip()
            if part.isdigit():
                out.add(int(part))
        return out

    def is_allowed(self, tg_id: int) -> bool:
        """Безусловный доступ. Места ограниченного набора и приглашения проверяются в БД."""
        return (self.allow_public_bot and not self.public_signup_limit) or tg_id in self.allowed_ids

    @property
    def picooc_owner_id(self) -> int | None:
        """Логин Picooc в .env один, поэтому его данные получает только владелец.
        Без явного PICOOC_OWNER_TG_ID владельцем считается единственный пользователь
        из whitelist; при нескольких людях или публичном боте синк закрыт."""
        if self.picooc_owner_tg_id:
            return self.picooc_owner_tg_id
        allowed = self.allowed_ids
        return next(iter(allowed)) if len(allowed) == 1 else None

    def require_runtime_secrets(self) -> None:
        """Падение на старте бота (не check.py) без внятного сообщения недопустимо."""
        missing = [n for n in ("telegram_bot_token", "openrouter_api_key") if not getattr(self, n)]
        if missing:
            raise SystemExit(
                f"Не заполнены обязательные ключи в .env: {', '.join(missing)}. "
                "Смотри .env.example."
            )
        if not self.allowed_ids and not self.allow_public_bot and not self.public_signup_limit:
            raise SystemExit(
                "ALLOWED_TG_IDS обязателен для приватного дневника. "
                "Для осознанно публичного теста задай ALLOW_PUBLIC_BOT=true."
            )


_config: Config | None = None


def get_config() -> Config:
    global _config
    if _config is None:
        _config = Config()
    return _config


def set_config(cfg: Config) -> None:
    global _config
    _config = cfg


def mask_secret(value: str) -> str:
    if not value:
        return ""
    return value[:3] + "…" + value[-2:] if len(value) > 8 else "…"
