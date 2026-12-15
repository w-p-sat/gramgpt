from datetime import datetime

from sqlalchemy import ForeignKey, Index, JSON, String, false, text
from sqlalchemy.orm import Mapped, mapped_column

from database import Base


class MailingProfile(Base):
    __tablename__ = "mailing_profiles"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    revision: Mapped[str]
    options: Mapped[dict] = mapped_column(JSON)
    archived_at: Mapped[datetime | None]
    created_at: Mapped[datetime | None]
    updated_at: Mapped[datetime | None]


class MailingDialoguePreset(Base):
    __tablename__ = "mailing_dialogue_presets"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    base_preset: Mapped[str]
    instruction: Mapped[str]
    updated_at: Mapped[datetime]
    archived_at: Mapped[datetime | None]


class MailingSourceApproval(Base):
    __tablename__ = "mailing_source_approvals"

    chat_id: Mapped[int] = mapped_column(ForeignKey("telegram_chats.telegram_chat_id", ondelete="CASCADE"), primary_key=True)
    revision: Mapped[str]
    policy_updated_at: Mapped[datetime]
    enabled: Mapped[bool]
    allow_photo: Mapped[bool]
    allow_video: Mapped[bool]
    allow_document: Mapped[bool] = mapped_column(server_default=false())
    allow_sticker: Mapped[bool] = mapped_column(server_default=false())
    min_interval_minutes: Mapped[int]
    hours: Mapped[dict | None] = mapped_column(JSON)


class MailingExcludedGroup(Base):
    __tablename__ = "mailing_excluded_groups"

    chat_id: Mapped[int] = mapped_column(ForeignKey("telegram_chats.telegram_chat_id", ondelete="CASCADE"), primary_key=True)
    reason: Mapped[str]
    created_at: Mapped[datetime]


class MailingMedia(Base):
    __tablename__ = "mailing_media"

    id: Mapped[str] = mapped_column(primary_key=True)
    kind: Mapped[str]
    suffix: Mapped[str]
    sha256: Mapped[str]
    size: Mapped[int]
    uploaded_at: Mapped[datetime]


class MailingStorage(Base):
    __tablename__ = "mailing_storage"

    id: Mapped[int] = mapped_column(primary_key=True)
    max_bytes: Mapped[int]


class MailingRun(Base):
    __tablename__ = "mailing_runs"
    __table_args__ = (
        Index("ix_mailing_run_active", "profile_id", unique=True,
              sqlite_where=text("status IN ('running', 'paused')")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    profile_id: Mapped[int] = mapped_column(ForeignKey("mailing_profiles.id"), index=True)
    revision: Mapped[str]
    snapshot: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str]
    dry_run: Mapped[bool]
    created_at: Mapped[datetime]
    finished_at: Mapped[datetime | None]
    # Початок поточної паузи: під час відновлення невиконані публікації зсуваються на тривалість паузи.
    paused_at: Mapped[datetime | None]


class MailingRunAccount(Base):
    __tablename__ = "mailing_run_accounts"

    run_id: Mapped[int] = mapped_column(ForeignKey("mailing_runs.id"), primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("telegram_accounts.id", ondelete="CASCADE"), primary_key=True)


class MailingSlot(Base):
    __tablename__ = "mailing_slots"

    plan_id: Mapped[int] = mapped_column(ForeignKey("publication_plans.id"), primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("mailing_runs.id"), index=True)
    source_revision: Mapped[str]
    template_updated_at: Mapped[datetime]
    media_id: Mapped[str | None] = mapped_column(ForeignKey("mailing_media.id"), index=True)
    media_sha256: Mapped[str | None]
    text_format: Mapped[str] = mapped_column(server_default="plain")
    deleted_confirmed_at: Mapped[datetime | None]
    expires_at: Mapped[datetime]
    failure_reason: Mapped[str | None]
    # Код відповіді Telegram для невдалої або невизначеної публікації (наприклад, FROZEN_METHOD_INVALID).
    telegram_error: Mapped[str | None]
    # Гілка форумної групи, у яку адресовано публікацію.
    topic_id: Mapped[int | None]
    # Автоматична звірка невідомого результату з історією групи: found, not_found, ambiguous, unavailable.
    reconcile_result: Mapped[str | None]
    reconciled_at: Mapped[datetime | None]
    check_state: Mapped[str | None]
    check_after: Mapped[datetime | None] = mapped_column(index=True)
    checked_at: Mapped[datetime | None]
    check_attempts: Mapped[int] = mapped_column(server_default=text("0"), default=0)


class MailingPublicationMaterial(Base):
    __tablename__ = "mailing_publication_materials"

    plan_id: Mapped[int] = mapped_column(ForeignKey("mailing_slots.plan_id", ondelete="CASCADE"), primary_key=True)
    material_id: Mapped[str] = mapped_column(String(32), index=True)
    name: Mapped[str]
    body: Mapped[str]
    format: Mapped[str]
    media_id: Mapped[str | None] = mapped_column(ForeignKey("mailing_media.id"), index=True)
    views: Mapped[int | None]
    reactions: Mapped[int | None]
    replies: Mapped[int | None]


class MailingGroupLanguage(Base):
    __tablename__ = "mailing_group_languages"

    chat_id: Mapped[int] = mapped_column(ForeignKey("telegram_chats.telegram_chat_id", ondelete="CASCADE"), primary_key=True)
    detected: Mapped[str | None]
    manual: Mapped[str | None]
    samples: Mapped[int] = mapped_column(default=0)
    analyzed_at: Mapped[datetime | None]
    # Джерело визначення: parser (результати парсера) або telegram_history (доступна історія групи).
    method: Mapped[str | None]
    # Причина, з якої мову не визначено (language_few_messages, language_no_reader, ...).
    reason: Mapped[str | None]


class MailingGroupTopic(Base):
    """Гілка форумної групи, яку оператор підтвердив для публікації вакансій."""
    __tablename__ = "mailing_group_topics"

    chat_id: Mapped[int] = mapped_column(ForeignKey("telegram_chats.telegram_chat_id", ondelete="CASCADE"), primary_key=True)
    topic_id: Mapped[int]
    confirmed_at: Mapped[datetime]


class MailingPublicationLanguage(Base):
    __tablename__ = "mailing_publication_languages"

    plan_id: Mapped[int] = mapped_column(ForeignKey("mailing_slots.plan_id", ondelete="CASCADE"), primary_key=True)
    group_language: Mapped[str] = mapped_column(index=True)
    material_language: Mapped[str] = mapped_column(index=True)


class MailingAssignment(Base):
    """Закріплення групи за одним акаунтом у межах запуску; account_id NULL — резерв."""

    __tablename__ = "mailing_assignments"
    __table_args__ = (Index("ix_mailing_assignment_account", "run_id", "account_id"),)

    run_id: Mapped[int] = mapped_column(ForeignKey("mailing_runs.id"), primary_key=True)
    chat_id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int | None] = mapped_column(ForeignKey("telegram_accounts.id", ondelete="SET NULL"))
    reserve_reason: Mapped[str | None]
    created_at: Mapped[datetime]


class MailingGroupCategory(Base):
    """Категорія групи для розсилок. Чорний список зберігається в mailing_excluded_groups."""

    __tablename__ = "mailing_group_categories"

    chat_id: Mapped[int] = mapped_column(ForeignKey("telegram_chats.telegram_chat_id", ondelete="CASCADE"), primary_key=True)
    category: Mapped[str]
    manual: Mapped[bool] = mapped_column(server_default=false(), default=False)
    reason: Mapped[str | None]
    updated_at: Mapped[datetime]


class MailingMembership(Base):
    """Підготовка групи для акаунта: вступ за підтвердженням оператора та перевірка нового учасника.

    Наявне членство береться з telegram_account_chats; тут зберігаються лише стани, що потребують уваги.
    """

    __tablename__ = "mailing_memberships"
    __table_args__ = (Index("ix_mailing_membership_status", "status", "retry_at"),)

    account_id: Mapped[int] = mapped_column(ForeignKey("telegram_accounts.id", ondelete="CASCADE"), primary_key=True)
    chat_id: Mapped[int] = mapped_column(ForeignKey("telegram_chats.telegram_chat_id", ondelete="CASCADE"), primary_key=True)
    status: Mapped[str]
    reason: Mapped[str | None]
    profile_id: Mapped[int | None]
    requested_at: Mapped[datetime | None]
    attempted_at: Mapped[datetime | None]
    attempts: Mapped[int] = mapped_column(server_default=text("0"), default=0)
    joined_at: Mapped[datetime | None]
    verify_after: Mapped[datetime | None]
    verified_at: Mapped[datetime | None]
    retry_at: Mapped[datetime | None]
    checked_at: Mapped[datetime | None]
    updated_at: Mapped[datetime]


class MailingImportReference(Base):
    """Імпортоване в кампанію посилання на групу, якої ще немає в каталозі GramGPT."""

    __tablename__ = "mailing_import_references"

    profile_id: Mapped[int] = mapped_column(ForeignKey("mailing_profiles.id", ondelete="CASCADE"), primary_key=True)
    reference: Mapped[str] = mapped_column(String(64), primary_key=True)
    status: Mapped[str]
    reason: Mapped[str | None]
    chat_id: Mapped[int | None]
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]
