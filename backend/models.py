
from datetime import date, datetime

from sqlalchemy import Boolean, CheckConstraint, Date, DateTime, Float, ForeignKey, Index, Integer, JSON, String, UniqueConstraint, text, true
from sqlalchemy.orm import Mapped, mapped_column

from database import Base


class MessageClassification(Base):
    __tablename__ = "message_classifications"

    chat_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    message_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    text_hash: Mapped[str] = mapped_column(String(64))
    analyzed_at: Mapped[datetime] = mapped_column(DateTime)
    is_job_seeker: Mapped[bool] = mapped_column(Boolean)
    occupation: Mapped[str | None] = mapped_column(String)
    country: Mapped[str | None] = mapped_column(String)
    confidence: Mapped[float] = mapped_column(Float)
    reason: Mapped[str] = mapped_column(String)


class ClassificationJob(Base):
    __tablename__ = "classification_jobs"
    __table_args__ = (
        UniqueConstraint("chat_id", "message_id", "text_hash"),
        CheckConstraint("status IN ('pending', 'processing', 'completed', 'failed')"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    chat_id: Mapped[int] = mapped_column(Integer)
    message_id: Mapped[int] = mapped_column(Integer)
    text_hash: Mapped[str] = mapped_column(String(64))
    post_text: Mapped[str] = mapped_column(String)
    status: Mapped[str] = mapped_column(String(10), index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    available_at: Mapped[float] = mapped_column(Float, default=0)
    last_error: Mapped[str | None] = mapped_column(String)
    catalog_permission_required: Mapped[bool] = mapped_column(Boolean, server_default="0")


class ClassificationQueueSettings(Base):
    __tablename__ = "classification_queue_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    concurrency: Mapped[int] = mapped_column(Integer)
    timeout: Mapped[float] = mapped_column(Float)
    max_retries: Mapped[int] = mapped_column(Integer)


class MonitorAISettings(Base):
    __tablename__ = "monitor_ai_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean)
    allowed_chat_ids: Mapped[list[int]] = mapped_column(JSON)


class NeuroAutomationSettings(Base):
    __tablename__ = "neuro_automation_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    analysis_instruction: Mapped[str] = mapped_column(String(1000))
    draft_enabled: Mapped[bool] = mapped_column(Boolean)
    draft_text: Mapped[str] = mapped_column(String(1000))
    draft_use_gemini: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")


class ClassificationJobError(Base):
    __tablename__ = "classification_job_errors"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(Integer, index=True)
    category: Mapped[str] = mapped_column(String)
    status: Mapped[str] = mapped_column(String(10))
    attempt: Mapped[int] = mapped_column(Integer)
    occurred_at: Mapped[datetime] = mapped_column(DateTime)


class GeminiUsageDaily(Base):
    __tablename__ = "gemini_usage_daily"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    model: Mapped[str] = mapped_column(String(80), primary_key=True)
    requests: Mapped[int] = mapped_column(Integer)
    cache_hits: Mapped[int] = mapped_column(Integer)
    errors: Mapped[int] = mapped_column(Integer)
    retries: Mapped[int] = mapped_column(Integer)
    metered_requests: Mapped[int] = mapped_column(Integer)
    input_tokens: Mapped[int] = mapped_column(Integer)
    cached_input_tokens: Mapped[int] = mapped_column(Integer)
    output_tokens: Mapped[int] = mapped_column(Integer)


class CoordinatorTask(Base):
    __tablename__ = "coordinator_tasks"
    __table_args__ = (
        CheckConstraint("status IN ('pending', 'running', 'completed', 'failed')"),
        Index("ix_coordinator_tasks_claim", "status", "priority", "id"),
        Index("ix_coordinator_tasks_account_load", "account_id", "status"),
        Index("ix_coordinator_tasks_dedup", "task_type", "dedupe_key", unique=True),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_type: Mapped[str] = mapped_column(String(32))
    module: Mapped[str | None] = mapped_column(String(24))
    status: Mapped[str] = mapped_column(String(12))
    priority: Mapped[int] = mapped_column(Integer)
    chat_id: Mapped[int | None] = mapped_column(ForeignKey("telegram_chats.telegram_chat_id", ondelete="SET NULL"))
    account_id: Mapped[int | None] = mapped_column(ForeignKey("telegram_accounts.id", ondelete="SET NULL"))
    schedule_id: Mapped[int | None] = mapped_column(ForeignKey("coordinator_schedules.id", ondelete="SET NULL"))
    publication_id: Mapped[int | None] = mapped_column(ForeignKey("publication_plans.id"))
    targeted: Mapped[bool] = mapped_column(Boolean, server_default="0")
    dedupe_key: Mapped[str | None] = mapped_column(String(128))
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    available_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(String(24))
    created_at: Mapped[datetime] = mapped_column(DateTime)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)


class CoordinatorControl(Base):
    __tablename__ = "coordinator_control"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    pause_reason: Mapped[str] = mapped_column(String(24))
    paused_until: Mapped[datetime | None] = mapped_column(DateTime)


class CoordinatorDispatchLease(Base):
    __tablename__ = "coordinator_dispatch_lease"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner: Mapped[str] = mapped_column(String(32))
    heartbeat_at: Mapped[datetime] = mapped_column(DateTime)


class CoordinatorDispatchPreference(Base):
    __tablename__ = "coordinator_dispatch_preference"

    id: Mapped[int] = mapped_column(primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, server_default="0")


class CoordinatorRestriction(Base):
    __tablename__ = "coordinator_restrictions"

    scope: Mapped[str] = mapped_column(String(24), primary_key=True)
    subject_id: Mapped[int] = mapped_column(primary_key=True)
    operation: Mapped[str] = mapped_column(String(32), primary_key=True)
    retry_at: Mapped[datetime] = mapped_column(DateTime)
    reason: Mapped[str] = mapped_column(String(32))
    task_id: Mapped[int | None]
    recovered_at: Mapped[datetime | None] = mapped_column(DateTime)


class AutomationControl(Base):
    __tablename__ = "automation_control"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, server_default="0")
    emergency_stopped: Mapped[bool] = mapped_column(Boolean, server_default="0")


class CoordinatorTaskActivity(Base):
    __tablename__ = "coordinator_task_activity"

    task_id: Mapped[int] = mapped_column(ForeignKey("coordinator_tasks.id", ondelete="CASCADE"), primary_key=True)
    attempt: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_type: Mapped[str] = mapped_column(String(32))
    account_id: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(12))
    error_category: Mapped[str | None] = mapped_column(String(24))
    occurred_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    duration_ms: Mapped[int] = mapped_column(Integer)


class CoordinatorSchedule(Base):
    __tablename__ = "coordinator_schedules"
    __table_args__ = (
        Index("ix_coordinator_schedules_account_type", "task_type", "account_id", unique=True),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_type: Mapped[str] = mapped_column(String(32))
    chat_id: Mapped[int | None] = mapped_column(ForeignKey("telegram_chats.telegram_chat_id", ondelete="SET NULL"))
    account_id: Mapped[int | None] = mapped_column(ForeignKey("telegram_accounts.id", ondelete="CASCADE"))
    enabled: Mapped[bool] = mapped_column(Boolean, server_default="0")
    interval_seconds: Mapped[int | None] = mapped_column(Integer)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime)


class TelegramAccount(Base):
    __tablename__ = "telegram_accounts"
    __table_args__ = (
        CheckConstraint("role IN ('monitoring', 'recruiting')", name="ck_telegram_account_role"),
    )

    role: Mapped[str | None] = mapped_column(String(10))
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=true())
    mailing_country: Mapped[str | None] = mapped_column(String(100))

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
        index=True
    )

    name: Mapped[str] = mapped_column(
        String(100),
        nullable=False
    )

    username: Mapped[str | None] = mapped_column(String(100))

    phone: Mapped[str] = mapped_column(
        String(30),
        unique=True,
        nullable=False
    )

    status: Mapped[str] = mapped_column(
        String(30),
        default="not_connected"
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=datetime.utcnow
    )

class TelegramAccountAvailability(Base):
    __tablename__ = "telegram_account_availability"

    account_id: Mapped[int] = mapped_column(ForeignKey("telegram_accounts.id", ondelete="CASCADE"), primary_key=True)
    state: Mapped[str] = mapped_column(String(24))
    checked_at: Mapped[datetime] = mapped_column(DateTime)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime)


class TelegramAccountStatusEvent(Base):
    __tablename__ = "telegram_account_status_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(index=True)
    state: Mapped[str] = mapped_column(String(32))
    source: Mapped[str] = mapped_column(String(32))
    checked_at: Mapped[datetime] = mapped_column(DateTime)


class TelegramAccountAntispam(Base):
    """Антиспам-статус Telegram акаунта. Не залежить від стану підключення та прав у групах."""

    __tablename__ = "telegram_account_antispam"

    account_id: Mapped[int] = mapped_column(ForeignKey("telegram_accounts.id", ondelete="CASCADE"), primary_key=True)
    state: Mapped[str] = mapped_column(String(24))
    source: Mapped[str] = mapped_column(String(24))
    checked_at: Mapped[datetime] = mapped_column(DateTime)
    until: Mapped[datetime | None] = mapped_column(DateTime)
    reason: Mapped[str | None] = mapped_column(String(48))
    changed_at: Mapped[datetime] = mapped_column(DateTime)
    # Остання спроба перевірки та її помилка; невдала спроба не замінює вже підтверджений стан.
    attempt_at: Mapped[datetime | None] = mapped_column(DateTime)
    attempt_error: Mapped[str | None] = mapped_column(String(48))
    # FloodWait, отриманий під час перевірки; операція, під час якої виявлено поточний стан.
    flood_until: Mapped[datetime | None] = mapped_column(DateTime)
    operation: Mapped[str | None] = mapped_column(String(32))
    # Текст останньої відповіді @SpamBot (для перевірки оператором; не містить секретів сесії).
    reply_text: Mapped[str | None] = mapped_column(String(1000))


class TelegramAccountAntispamEvent(Base):
    """Історія змін антиспам-статусу: новий запис лише тоді, коли змінився стан, дата або причина."""

    __tablename__ = "telegram_account_antispam_events"
    __table_args__ = (Index("ix_antispam_events_account", "account_id", "id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("telegram_accounts.id", ondelete="CASCADE"))
    state: Mapped[str] = mapped_column(String(24))
    source: Mapped[str] = mapped_column(String(24))
    until: Mapped[datetime | None] = mapped_column(DateTime)
    reason: Mapped[str | None] = mapped_column(String(48))
    occurred_at: Mapped[datetime] = mapped_column(DateTime)
    previous_state: Mapped[str | None] = mapped_column(String(24))
    operation: Mapped[str | None] = mapped_column(String(32))


class AccountStatusSettings(Base):
    """Автоматична перевірка антиспам-статусів через @SpamBot. Починає роботу у вимкненому стані."""

    __tablename__ = "account_status_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    auto_check: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime)


class TelegramAccountFolder(Base):
    """Папка оператора для впорядкування акаунтів. Не впливає на права, кампанії чи завдання."""

    __tablename__ = "telegram_account_folders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(60), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime)


class TelegramAccountFolderMember(Base):
    __tablename__ = "telegram_account_folder_members"

    account_id: Mapped[int] = mapped_column(ForeignKey("telegram_accounts.id", ondelete="CASCADE"), primary_key=True)
    folder_id: Mapped[int] = mapped_column(ForeignKey("telegram_account_folders.id", ondelete="CASCADE"), index=True)


class TelegramAccountWorkHours(Base):
    __tablename__ = "telegram_account_work_hours"

    account_id: Mapped[int] = mapped_column(ForeignKey("telegram_accounts.id", ondelete="CASCADE"), primary_key=True)
    timezone: Mapped[str] = mapped_column(String(64))
    windows: Mapped[list[dict]] = mapped_column(JSON)
    revision: Mapped[str] = mapped_column(String(32))


class CoordinatorRoleWorkHours(Base):
    __tablename__ = "coordinator_role_work_hours"
    __table_args__ = (CheckConstraint("role IN ('monitoring', 'recruiting')"),)

    role: Mapped[str] = mapped_column(String(10), primary_key=True)
    timezone: Mapped[str] = mapped_column(String(64))
    windows: Mapped[list[dict]] = mapped_column(JSON)
    revision: Mapped[str] = mapped_column(String(32))


class TelegramChat(Base):
    __tablename__ = "telegram_chats"

    telegram_chat_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String)
    username: Mapped[str | None] = mapped_column(String)
    chat_type: Mapped[str] = mapped_column(String)
    observed_at: Mapped[datetime] = mapped_column(DateTime)
    # Форумна супергрупа з тематичними гілками (Topics). None — ще не перевірено.
    forum: Mapped[bool | None] = mapped_column(Boolean)


class TelegramChatTopic(Base):
    """Тематична гілка форумної групи, прочитана з Telegram (GetForumTopics)."""

    __tablename__ = "telegram_chat_topics"

    chat_id: Mapped[int] = mapped_column(ForeignKey("telegram_chats.telegram_chat_id", ondelete="CASCADE"),
                                         primary_key=True)
    topic_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(128))
    closed: Mapped[bool] = mapped_column(Boolean, default=False)
    hidden: Mapped[bool] = mapped_column(Boolean, default=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime)


class TelegramSourceReference(Base):
    __tablename__ = "telegram_source_references"

    reference: Mapped[str] = mapped_column(String(33), primary_key=True)


class TelegramSourcePermission(Base):
    __tablename__ = "telegram_source_permissions"

    telegram_chat_id: Mapped[int] = mapped_column(
        ForeignKey("telegram_chats.telegram_chat_id", ondelete="CASCADE"), primary_key=True,
    )
    operation: Mapped[str] = mapped_column(String(24), primary_key=True)
    allowed: Mapped[bool] = mapped_column(Boolean)


class RecruitingSourcePolicy(Base):
    __tablename__ = "recruiting_source_policies"
    __table_args__ = (CheckConstraint("max_posts_per_day BETWEEN 1 AND 2"),)

    telegram_chat_id: Mapped[int] = mapped_column(
        ForeignKey("telegram_chats.telegram_chat_id", ondelete="CASCADE"), primary_key=True,
    )
    rules: Mapped[str] = mapped_column(String(4000))
    timezone: Mapped[str] = mapped_column(String(64))
    max_posts_per_day: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[datetime] = mapped_column(DateTime)


class TelegramChatMonitorState(Base):
    __tablename__ = "telegram_chat_monitor_state"

    telegram_chat_id: Mapped[int] = mapped_column(
        ForeignKey("telegram_chats.telegram_chat_id", ondelete="CASCADE"), primary_key=True,
    )
    last_scanned_at: Mapped[datetime] = mapped_column(DateTime)


class TelegramAccountChat(Base):
    __tablename__ = "telegram_account_chats"

    account_id: Mapped[int] = mapped_column(ForeignKey("telegram_accounts.id", ondelete="CASCADE"), primary_key=True)
    telegram_chat_id: Mapped[int] = mapped_column(ForeignKey("telegram_chats.telegram_chat_id"), primary_key=True)
    active: Mapped[bool] = mapped_column(Boolean)
    rights: Mapped[dict[str, bool | None]] = mapped_column(JSON)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime)


class TelegramChatSyncState(Base):
    __tablename__ = "telegram_chat_sync_states"

    account_id: Mapped[int] = mapped_column(ForeignKey("telegram_accounts.id", ondelete="CASCADE"), primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime)
    last_synced_at: Mapped[datetime] = mapped_column(DateTime)


class NeuroPreset(Base):
    __tablename__ = "neuro_presets"

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
        index=True
    )

    name: Mapped[str] = mapped_column(
        String(100),
        nullable=False
    )

    settings: Mapped[dict] = mapped_column(
        JSON,
        nullable=False
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=datetime.utcnow
    )

    
class TelegramChannel(Base):
    __tablename__ = "telegram_channels"
    telegram_chat_id: Mapped[int | None] = mapped_column(Integer)

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
        index=True
    )

    username: Mapped[str] = mapped_column(
        String(100),
        unique=True,
        nullable=False
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=datetime.utcnow
    )

class MonitoredPost(Base):
    __tablename__ = "monitored_posts"
    telegram_chat_id: Mapped[int | None] = mapped_column(Integer)

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
        index=True
    )

    channel_id: Mapped[int] = mapped_column(
        Integer,
        nullable=False
    )

    post_id: Mapped[int] = mapped_column(
        Integer,
        nullable=False
    )
    text: Mapped[str] = mapped_column(String, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=datetime.utcnow
    )

    __table_args__ = (
        UniqueConstraint(
            "channel_id",
            "post_id",
            name="uq_monitored_channel_post"
        ),
    )
class Vacancy(Base):
    __tablename__ = "vacancies"
    __table_args__ = (CheckConstraint("status IN ('draft', 'verified', 'archived')"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64), unique=True)
    title: Mapped[str] = mapped_column(String(160))
    country: Mapped[str] = mapped_column(String(90))
    city: Mapped[str | None] = mapped_column(String(120))
    salary: Mapped[str | None] = mapped_column(String(200))
    terms: Mapped[str | None] = mapped_column(String(4000))
    description: Mapped[str] = mapped_column(String(8000))
    source: Mapped[str] = mapped_column(String(2000))
    valid_until: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(12), index=True)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime)


class PublicationTemplate(Base):
    __tablename__ = "publication_templates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    name_key: Mapped[str] = mapped_column(String(120), unique=True)
    body: Mapped[str] = mapped_column(String(6000))
    updated_at: Mapped[datetime] = mapped_column(DateTime)


class PublicationDraft(Base):
    __tablename__ = "publication_drafts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    vacancy_id: Mapped[int] = mapped_column(ForeignKey("vacancies.id"), index=True)
    vacancy_updated_at: Mapped[datetime] = mapped_column(DateTime)
    template_id: Mapped[int | None] = mapped_column(ForeignKey("publication_templates.id"))
    text: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime)


class PublicationPlan(Base):
    __tablename__ = "publication_plans"
    __table_args__ = (
        CheckConstraint("status IN ('planned', 'processing', 'published', 'simulated', 'cancelled', 'failed', 'review')"),
        Index(
            "ix_publication_plans_unique_active", "vacancy_id", "chat_id", unique=True,
            sqlite_where=text("status IN ('planned', 'processing', 'published', 'review')"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    draft_id: Mapped[int] = mapped_column(ForeignKey("publication_drafts.id"))
    vacancy_id: Mapped[int] = mapped_column(ForeignKey("vacancies.id"))
    chat_id: Mapped[int] = mapped_column(ForeignKey("telegram_chats.telegram_chat_id"))
    policy_updated_at: Mapped[datetime] = mapped_column(DateTime)
    scheduled_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    reviewed_at: Mapped[datetime] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(14))
    dry_run: Mapped[bool] = mapped_column(Boolean, server_default="1")
    account_id: Mapped[int | None] = mapped_column(ForeignKey("telegram_accounts.id", ondelete="SET NULL"))
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    telegram_message_id: Mapped[int | None] = mapped_column(Integer)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)


class Candidate(Base):
    __tablename__ = "candidates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    telegram_user_id: Mapped[int] = mapped_column(Integer, unique=True)
    status: Mapped[str] = mapped_column(String(18))
    created_at: Mapped[datetime] = mapped_column(DateTime)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)


class CandidateInquiry(Base):
    __tablename__ = "candidate_inquiries"
    __table_args__ = (
        UniqueConstraint("account_id", "telegram_user_id", "telegram_message_id"),
        Index("ix_candidate_inquiries_key", "inquiry_key", unique=True),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int | None] = mapped_column(ForeignKey("telegram_accounts.id", ondelete="SET NULL"))
    telegram_user_id: Mapped[int] = mapped_column(Integer, index=True)
    telegram_message_id: Mapped[int] = mapped_column(Integer)
    inquiry_key: Mapped[str | None] = mapped_column(String(64))
    text: Mapped[str] = mapped_column(String(4000))
    received_at: Mapped[datetime] = mapped_column(DateTime)
    consent_confirmed_at: Mapped[datetime] = mapped_column(DateTime)


class CandidateInquiryReceipt(Base):
    __tablename__ = "candidate_inquiry_receipts"

    account_id: Mapped[int] = mapped_column(ForeignKey("telegram_accounts.id", ondelete="CASCADE"), primary_key=True)
    telegram_user_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    telegram_message_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    inquiry_id: Mapped[int] = mapped_column(ForeignKey("candidate_inquiries.id", ondelete="CASCADE"), index=True)


class CandidateInquiryAnalysis(Base):
    __tablename__ = "candidate_inquiry_analyses"
    __table_args__ = (CheckConstraint("confidence BETWEEN 0 AND 1"),)

    inquiry_id: Mapped[int] = mapped_column(ForeignKey("candidate_inquiries.id", ondelete="CASCADE"), primary_key=True)
    occupation: Mapped[str | None] = mapped_column(String)
    country: Mapped[str | None] = mapped_column(String)
    intends_employment: Mapped[bool] = mapped_column(Boolean)
    relevant: Mapped[bool] = mapped_column(Boolean)
    confidence: Mapped[float] = mapped_column(Float)
    analyzed_at: Mapped[datetime] = mapped_column(DateTime)


class CandidateReplyDraft(Base):
    __tablename__ = "candidate_reply_drafts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    candidate_id: Mapped[int] = mapped_column(ForeignKey("candidates.id", ondelete="CASCADE"), index=True)
    inquiry_id: Mapped[int] = mapped_column(ForeignKey("candidate_inquiries.id", ondelete="CASCADE"))
    vacancy_id: Mapped[int | None] = mapped_column(ForeignKey("vacancies.id"))
    vacancy_updated_at: Mapped[datetime | None] = mapped_column(DateTime)
    kind: Mapped[str] = mapped_column(String(20))
    text: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime)


class CandidateDialogEvent(Base):
    __tablename__ = "candidate_dialog_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    candidate_id: Mapped[int] = mapped_column(ForeignKey("candidates.id", ondelete="CASCADE"), index=True)
    previous_status: Mapped[str] = mapped_column(String(18))
    status: Mapped[str] = mapped_column(String(18))
    origin: Mapped[str] = mapped_column(String(12))
    occurred_at: Mapped[datetime] = mapped_column(DateTime)


class CommentDraft(Base):
    __tablename__ = "comment_drafts"

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
        index=True
    )

    channel_id: Mapped[int] = mapped_column(
        Integer,
        nullable=False
    )

    post_id: Mapped[int] = mapped_column(
        Integer,
        nullable=False
    )

    text: Mapped[str] = mapped_column(
        String,
        nullable=False,
        default=""
    )

    status: Mapped[str] = mapped_column(
        String(30),
        default="draft",
        nullable=False
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=datetime.utcnow
    )

    __table_args__ = (
        UniqueConstraint(
            "channel_id",
            "post_id",
            name="uq_comment_draft_channel_post"
        ),
    )
