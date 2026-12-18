"""Таблиці операторських операцій з акаунтами: масове оформлення профілів, автори повідомлень, праймінг.

Завдання, елементи й журнал зберігаються в SQLite, тому прогрес, пауза, зупинка й результати переживають
оновлення сторінки та перезапуск. Тексти повідомлень, телефони й секрети сюди не записуються.
"""
from datetime import datetime

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from database import Base


class AccountOperationJob(Base):
    __tablename__ = "account_operation_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # profile | profile_restore | authors | priming
    module: Mapped[str] = mapped_column(String(24), index=True)
    # previewing | ready | running | paused | stopping | stopped | completed | failed | interrupted
    status: Mapped[str] = mapped_column(String(16), index=True)
    title: Mapped[str] = mapped_column(String(200), default="")
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    summary: Mapped[dict] = mapped_column(JSON, default=dict)
    # Ключ запиту від інтерфейсу: подвійний клік або повтор після збою не створює друге завдання.
    request_key: Mapped[str | None] = mapped_column(String(64), unique=True)
    source_job_id: Mapped[int | None] = mapped_column(ForeignKey("account_operation_jobs.id"))
    reason: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)


class AccountOperationItem(Base):
    __tablename__ = "account_operation_items"
    __table_args__ = (
        UniqueConstraint("job_id", "key", name="uq_account_operation_item_key"),
        Index("ix_account_operation_items_account_status", "account_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("account_operation_jobs.id", ondelete="CASCADE"), index=True)
    position: Mapped[int] = mapped_column(Integer)
    key: Mapped[str] = mapped_column(String(64))
    account_id: Mapped[int | None] = mapped_column(Integer)
    # pending | running | done | failed | skipped | needs_preview | conflict | restore_required | needs_reconcile
    status: Mapped[str] = mapped_column(String(20))
    reason: Mapped[str | None] = mapped_column(String(64))
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime)


class AccountOperationEvent(Base):
    __tablename__ = "account_operation_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("account_operation_jobs.id", ondelete="CASCADE"), index=True)
    item_id: Mapped[int | None] = mapped_column(Integer)
    at: Mapped[datetime] = mapped_column(DateTime)
    kind: Mapped[str] = mapped_column(String(40))
    detail: Mapped[dict] = mapped_column(JSON, default=dict)


class ProfileTemplate(Base):
    """Шаблон оформлення профілю: опис, посилання, ім'я, прізвище, фото й режими."""

    __tablename__ = "account_profile_templates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    about: Mapped[str] = mapped_column(String(400))
    channel_url: Mapped[str | None] = mapped_column(String(200))
    updated_at: Mapped[datetime] = mapped_column(DateTime)
    first_name: Mapped[str | None] = mapped_column(String(200))
    last_name: Mapped[str | None] = mapped_column(String(200))
    photo_id: Mapped[str | None] = mapped_column(String(64))
    mode: Mapped[str | None] = mapped_column(String(16))
    link_append: Mapped[bool | None] = mapped_column(Boolean)


class AccountProfileCache(Base):
    """Останній прочитаний з Telegram профіль акаунта (для таблиці вибору й живого перегляду)."""

    __tablename__ = "account_profile_cache"

    account_id: Mapped[int] = mapped_column(ForeignKey("telegram_accounts.id", ondelete="CASCADE"), primary_key=True)
    first_name: Mapped[str] = mapped_column(String(200), default="")
    last_name: Mapped[str] = mapped_column(String(200), default="")
    about: Mapped[str] = mapped_column(String(400), default="")
    username: Mapped[str | None] = mapped_column(String(64))
    premium: Mapped[bool] = mapped_column(Boolean, default=False)
    photo_id: Mapped[int | None] = mapped_column(BigInteger)
    read_at: Mapped[datetime] = mapped_column(DateTime)


class MessageAuthorSource(Base):
    """Перевірене акаунтом джерело «Авторів повідомлень» за публічним ім'ям (без учасників і текстів)."""

    __tablename__ = "message_author_sources"

    account_id: Mapped[int] = mapped_column(ForeignKey("telegram_accounts.id", ondelete="CASCADE"), primary_key=True)
    source: Mapped[str] = mapped_column(String(64), primary_key=True)  # нормалізоване ім'я в нижньому регістрі
    status: Mapped[str] = mapped_column(String(16))
    chat_id: Mapped[int | None] = mapped_column(BigInteger)
    title: Mapped[str | None] = mapped_column(String(256))
    chat_type: Mapped[str | None] = mapped_column(String(16))
    checked_at: Mapped[datetime] = mapped_column(DateTime)


class MessageAuthorRecord(Base):
    """Метадані одного повідомлення для режиму «Автори повідомлень». Тексту й телефонів немає.

    Ключ (job_id, chat_id, message_id): повторне читання тієї самої сторінки не подвоює лічильники.
    """

    __tablename__ = "message_author_records"
    __table_args__ = (Index("ix_message_author_records_author_time", "job_id", "author_id", "sent_at"),)

    job_id: Mapped[int] = mapped_column(ForeignKey("account_operation_jobs.id", ondelete="CASCADE"),
                                        primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    author_id: Mapped[int] = mapped_column(BigInteger)
    author_kind: Mapped[str] = mapped_column(String(8))  # user | bot
    username: Mapped[str | None] = mapped_column(String(64))
    # True/False — підтверджено списком адміністраторів, None — статус невідомий.
    is_admin: Mapped[bool | None] = mapped_column(Boolean)
    sent_at: Mapped[datetime] = mapped_column(DateTime)


class PrimingRecipient(Base):
    """Отримувач праймінгу з підтвердженою власністю. Прив'язка — до Telegram ID, а не до username.

    method: account — власний підключений акаунт GramGPT; bot — разове підтвердження через бота перевірки.
    Зміна власника username не переносить підтвердження: перед дією username має належати тому самому ID.
    """

    __tablename__ = "priming_recipients"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    username: Mapped[str | None] = mapped_column(String(64), index=True)  # нижній регістр, без @
    label: Mapped[str | None] = mapped_column(String(100))
    method: Mapped[str] = mapped_column(String(16))
    account_id: Mapped[int | None] = mapped_column(ForeignKey("telegram_accounts.id", ondelete="SET NULL"))
    verified_at: Mapped[datetime] = mapped_column(DateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime)


class PrimingVerificationToken(Base):
    """Разовий токен підтвердження через бота. Зберігається лише SHA-256, сам токен показується один раз."""

    __tablename__ = "priming_verification_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    username: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    used_at: Mapped[datetime | None] = mapped_column(DateTime)
    result: Mapped[str | None] = mapped_column(String(24))
    telegram_user_id: Mapped[int | None] = mapped_column(BigInteger)


class PrimingBotState(Base):
    """Позиція читання оновлень бота перевірки (getUpdates offset)."""

    __tablename__ = "priming_bot_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    update_offset: Mapped[int] = mapped_column(BigInteger, default=0)


class PrimingDraft(Base):
    """Чернетка налаштувань праймінгу. Відкриття чернетки нічого не запускає."""

    __tablename__ = "priming_drafts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    config: Mapped[dict] = mapped_column(JSON, default=dict)  # поточний стан (зокрема автозбереження)
    checkpoint: Mapped[dict | None] = mapped_column(JSON)  # стан після останнього ручного збереження
    previous: Mapped[dict | None] = mapped_column(JSON)  # попереднє ручне збереження — для відновлення
    created_at: Mapped[datetime] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime)


class PrimingTaskAccount(Base):
    """Стан акаунта-відправника в завданні: окрема пауза чи зупинка, час останнього старту, причина блокування.

    Окремі колонки, щоб керування з API й записи планувальника не перезаписували одне одного.
    """

    __tablename__ = "priming_task_accounts"

    job_id: Mapped[int] = mapped_column(ForeignKey("account_operation_jobs.id", ondelete="CASCADE"),
                                        primary_key=True)
    account_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    control: Mapped[str] = mapped_column(String(16), default="active")  # active | paused | stopped
    block: Mapped[str | None] = mapped_column(String(32))  # причина, з якої акаунт зараз не діє
    retry_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_start_at: Mapped[datetime | None] = mapped_column(DateTime)
    next_at: Mapped[datetime | None] = mapped_column(DateTime)
