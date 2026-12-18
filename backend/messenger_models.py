"""Таблиці модуля «Повідомлення»: локальна копія особистих діалогів підключених акаунтів і робочі дані оператора.

Повідомлення Telegram зберігаються локально лише для показу й пошуку. Нотатки, теги, «Важливі», шаблони й
налаштування — внутрішні дані GramGPT, у Telegram вони не надсилаються.
"""
from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from database import Base


class MessengerDialog(Base):
    """Особистий діалог одного акаунта з одним користувачем Telegram."""

    __tablename__ = "messenger_dialogs"
    __table_args__ = (
        UniqueConstraint("account_id", "peer_id", name="uq_messenger_dialog_peer"),
        Index("ix_messenger_dialogs_account_last", "account_id", "last_message_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("telegram_accounts.id", ondelete="CASCADE"), index=True)
    peer_id: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(200), default="")
    first_name: Mapped[str | None] = mapped_column(String(100))
    last_name: Mapped[str | None] = mapped_column(String(100))
    username: Mapped[str | None] = mapped_column(String(100))
    phone: Mapped[str | None] = mapped_column(String(32))
    is_bot: Mapped[bool] = mapped_column(Boolean, default=False)
    peer_status: Mapped[str | None] = mapped_column(String(40))  # online / recently / last_week / offline:<iso> ...
    photo_id: Mapped[str | None] = mapped_column(String(40))
    avatar_file: Mapped[str | None] = mapped_column(String(80))
    last_message_id: Mapped[int] = mapped_column(Integer, default=0)
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_preview: Mapped[str] = mapped_column(String(300), default="")
    last_out: Mapped[bool] = mapped_column(Boolean, default=False)
    last_media: Mapped[str | None] = mapped_column(String(20))
    first_message_at: Mapped[datetime | None] = mapped_column(DateTime)
    oldest_loaded_id: Mapped[int] = mapped_column(Integer, default=0)
    history_complete: Mapped[bool] = mapped_column(Boolean, default=False)
    unread_count: Mapped[int] = mapped_column(Integer, default=0)
    unread_mark: Mapped[bool] = mapped_column(Boolean, default=False)
    read_inbox_max_id: Mapped[int] = mapped_column(Integer, default=0)
    read_outbox_max_id: Mapped[int] = mapped_column(Integer, default=0)
    pinned: Mapped[bool] = mapped_column(Boolean, default=False)
    archived: Mapped[bool] = mapped_column(Boolean, default=False)
    muted: Mapped[bool] = mapped_column(Boolean, default=False)
    important: Mapped[bool] = mapped_column(Boolean, default=False)
    draft_text: Mapped[str] = mapped_column(Text, default="")
    draft_updated_at: Mapped[datetime | None] = mapped_column(DateTime)
    synced_at: Mapped[datetime | None] = mapped_column(DateTime)


class MessengerMessage(Base):
    """Повідомлення діалогу. telegram_id = None — локальне вихідне, що ще не прийняте Telegram (pending/failed)."""

    __tablename__ = "messenger_messages"
    __table_args__ = (
        UniqueConstraint("dialog_id", "telegram_id", name="uq_messenger_message_telegram"),
        UniqueConstraint("dialog_id", "client_key", name="uq_messenger_message_client_key"),
        Index("ix_messenger_messages_dialog_order", "dialog_id", "sort_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    dialog_id: Mapped[int] = mapped_column(ForeignKey("messenger_dialogs.id", ondelete="CASCADE"))
    telegram_id: Mapped[int | None] = mapped_column(Integer)
    client_key: Mapped[str | None] = mapped_column(String(64))
    # Порядок показу: Telegram ID, а для ще не прийнятих — після всіх наявних.
    sort_key: Mapped[int] = mapped_column(Integer, default=0)
    date: Mapped[datetime] = mapped_column(DateTime)
    edit_date: Mapped[datetime | None] = mapped_column(DateTime)
    out: Mapped[bool] = mapped_column(Boolean, default=False)
    text: Mapped[str] = mapped_column(Text, default="")
    reply_to_id: Mapped[int | None] = mapped_column(Integer)
    forward_from: Mapped[str | None] = mapped_column(String(200))
    media_kind: Mapped[str | None] = mapped_column(String(20))  # photo/video/document/voice/audio/sticker/link/round
    media: Mapped[dict | None] = mapped_column(JSON)
    links: Mapped[list | None] = mapped_column(JSON)
    reactions: Mapped[list | None] = mapped_column(JSON)
    state: Mapped[str] = mapped_column(String(12), default="sent")  # sent / pending / failed
    error: Mapped[str | None] = mapped_column(String(40))
    retry_after: Mapped[int | None] = mapped_column(Integer)


class MessengerNote(Base):
    __tablename__ = "messenger_notes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    dialog_id: Mapped[int] = mapped_column(ForeignKey("messenger_dialogs.id", ondelete="CASCADE"), index=True)
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime)


class MessengerTag(Base):
    __tablename__ = "messenger_tags"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(60), unique=True)
    color: Mapped[str] = mapped_column(String(9), default="#a3ff12")
    position: Mapped[int] = mapped_column(Integer, default=0)


class MessengerDialogTag(Base):
    __tablename__ = "messenger_dialog_tags"

    dialog_id: Mapped[int] = mapped_column(ForeignKey("messenger_dialogs.id", ondelete="CASCADE"), primary_key=True)
    tag_id: Mapped[int] = mapped_column(ForeignKey("messenger_tags.id", ondelete="CASCADE"), primary_key=True)


class MessengerTemplateCategory(Base):
    __tablename__ = "messenger_template_categories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(80), unique=True)
    position: Mapped[int] = mapped_column(Integer, default=0)


class MessengerTemplate(Base):
    __tablename__ = "messenger_templates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    category_id: Mapped[int | None] = mapped_column(ForeignKey("messenger_template_categories.id", ondelete="SET NULL"))
    title: Mapped[str] = mapped_column(String(120))
    text: Mapped[str] = mapped_column(Text)
    favorite: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime)


class MessengerAccountState(Base):
    """Стан синхронізації акаунта: час, помилка, пауза Telegram."""

    __tablename__ = "messenger_account_state"

    account_id: Mapped[int] = mapped_column(ForeignKey("telegram_accounts.id", ondelete="CASCADE"), primary_key=True)
    synced_at: Mapped[datetime | None] = mapped_column(DateTime)
    attempted_at: Mapped[datetime | None] = mapped_column(DateTime)
    error: Mapped[str | None] = mapped_column(String(40))
    retry_at: Mapped[datetime | None] = mapped_column(DateTime)
    photo_id: Mapped[str | None] = mapped_column(String(40))
    avatar_file: Mapped[str | None] = mapped_column(String(80))
    notify: Mapped[bool] = mapped_column(Boolean, default=True)


class MessengerSetting(Base):
    """Налаштування модуля (JSON за розділами). Ключ доступу AI зберігається окремим рядком і назовні не віддається."""

    __tablename__ = "messenger_settings"

    key: Mapped[str] = mapped_column(String(40), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON)
