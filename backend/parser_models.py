from datetime import datetime

from sqlalchemy import ForeignKey, ForeignKeyConstraint, Index, JSON, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from database import Base


class ParserProfile(Base):
    __tablename__ = "parser_profiles"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    options: Mapped[dict] = mapped_column(JSON)
    next_run_at: Mapped[datetime | None] = mapped_column(index=True)


class ParserRun(Base):
    __tablename__ = "parser_runs"
    __table_args__ = (
        Index("ix_parser_active_profile", "profile_id", unique=True,
              sqlite_where=text("status IN ('running', 'paused')")),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    profile_id: Mapped[int] = mapped_column(ForeignKey("parser_profiles.id", ondelete="CASCADE"), index=True)
    options: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str]
    trigger: Mapped[str]
    control_revision: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime]
    finished_at: Mapped[datetime | None]


class ParserRunAccount(Base):
    __tablename__ = "parser_run_accounts"

    run_id: Mapped[int] = mapped_column(ForeignKey("parser_runs.id", ondelete="CASCADE"), primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("telegram_accounts.id", ondelete="CASCADE"), primary_key=True)


class ParserRunSource(Base):
    __tablename__ = "parser_run_sources"

    run_id: Mapped[int] = mapped_column(ForeignKey("parser_runs.id", ondelete="CASCADE"), primary_key=True)
    chat_id: Mapped[int] = mapped_column(ForeignKey("telegram_chats.telegram_chat_id", ondelete="CASCADE"), primary_key=True)
    task_id: Mapped[int | None] = mapped_column(ForeignKey("coordinator_tasks.id", ondelete="SET NULL"), unique=True)
    cursor: Mapped[int] = mapped_column(default=0)
    pages: Mapped[int] = mapped_column(default=0)
    scanned: Mapped[int] = mapped_column(default=0)
    saved: Mapped[int] = mapped_column(default=0)
    filtered: Mapped[int] = mapped_column(default=0)
    skipped: Mapped[int] = mapped_column(default=0)
    duplicates: Mapped[int | None] = mapped_column(default=0)
    status: Mapped[str] = mapped_column(default="pending")
    last_error: Mapped[str | None]
    stop_reason: Mapped[str | None]


class ParserMessage(Base):
    __tablename__ = "parser_messages"
    __table_args__ = (
        UniqueConstraint("chat_id", "message_id"),
        Index("ix_parser_message_date", "published_at", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    chat_id: Mapped[int] = mapped_column(ForeignKey("telegram_chats.telegram_chat_id", ondelete="CASCADE"))
    message_id: Mapped[int]
    published_at: Mapped[datetime]
    edited_at: Mapped[datetime | None]
    imported_at: Mapped[datetime]
    kind: Mapped[str]
    content: Mapped[str]
    search_text: Mapped[str]
    text_hash: Mapped[str]


class ParserRunMessage(Base):
    __tablename__ = "parser_run_messages"

    run_id: Mapped[int] = mapped_column(ForeignKey("parser_runs.id", ondelete="CASCADE"), primary_key=True)
    record_id: Mapped[int] = mapped_column(
        ForeignKey("parser_messages.id", ondelete="CASCADE"), primary_key=True, index=True,
    )
    expires_at: Mapped[datetime] = mapped_column(index=True)


class ParserStorageSettings(Base):
    __tablename__ = "parser_storage_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    max_messages: Mapped[int]
    max_text_bytes: Mapped[int]
    max_result_links: Mapped[int]


class ParserStorageUsage(Base):
    __tablename__ = "parser_storage_usage"

    id: Mapped[int] = mapped_column(primary_key=True)
    messages: Mapped[int]
    text_bytes: Mapped[int]
    result_links: Mapped[int]


class ParserTaskLink(Base):
    __tablename__ = "parser_task_links"
    __table_args__ = (
        ForeignKeyConstraint(["run_id", "chat_id"], ["parser_run_sources.run_id", "parser_run_sources.chat_id"],
                             ondelete="CASCADE"),
    )

    task_id: Mapped[int] = mapped_column(ForeignKey("coordinator_tasks.id", ondelete="CASCADE"), primary_key=True)
    run_id: Mapped[int] = mapped_column(index=True)
    chat_id: Mapped[int]
