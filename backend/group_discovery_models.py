from sqlalchemy import Boolean, ForeignKey, Integer, JSON, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from database import Base

WEB_VERIFICATION = "_web_candidate_verification"
AUTOMATIC_PRESET = "_automatic_preset_id"
SEARCH_BOT = "_en_searchbot"
BOT_CHECK = "_bot_check"
BOT_HISTORY = "_en_searchbot_history"
NATIVE_BATCH = "_native_batch"
NATIVE_CONTINUOUS = "_native_continuous"


class CatalogLedger(Base):
    """When each group entered a preset's target catalog: the basis of growth statistics."""
    __tablename__ = "parser_catalog_ledger"

    preset_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key: Mapped[str] = mapped_column(String(200), primary_key=True)
    telegram_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    entered_at: Mapped[str] = mapped_column(String(32), index=True)
    backfilled: Mapped[bool] = mapped_column(Boolean, default=False)


class NativeSearchHistory(Base):
    __tablename__ = "parser_native_history"

    preset_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    mode: Mapped[str] = mapped_column(String(16), primary_key=True)
    phrase_key: Mapped[str] = mapped_column(String(320), primary_key=True)
    phrase: Mapped[str] = mapped_column(String(160))
    completed_at: Mapped[str] = mapped_column(String(32))
    new_groups: Mapped[int] = mapped_column(Integer, default=0)
    confirmed_new: Mapped[int] = mapped_column(Integer, default=0)
    metrics: Mapped[dict] = mapped_column(JSON, default=dict)


class GroupSearchRun(Base):
    __tablename__ = "group_search_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int | None] = mapped_column(ForeignKey("telegram_accounts.id", ondelete="SET NULL"))
    queries: Mapped[list] = mapped_column(JSON)
    filters: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(16), index=True)
    position: Mapped[int] = mapped_column(default=0)
    task_id: Mapped[int | None] = mapped_column(ForeignKey("coordinator_tasks.id", ondelete="SET NULL"), index=True)
    started_at: Mapped[str] = mapped_column(String(32))
    finished_at: Mapped[str | None] = mapped_column(String(32))
    counters: Mapped[dict] = mapped_column(JSON, default=dict)
    recheck: Mapped[bool] = mapped_column(Boolean, default=False)
    recheck_ids: Mapped[list | None] = mapped_column(JSON)


class GroupSearchEvent(Base):
    __tablename__ = "group_search_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("group_search_runs.id", ondelete="CASCADE"), index=True)
    position: Mapped[int]
    category: Mapped[str] = mapped_column(String(32))
    at: Mapped[str] = mapped_column(String(32))


class DiscoveredGroup(Base):
    __tablename__ = "discovered_groups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    title: Mapped[str] = mapped_column(String(255), index=True)
    search_title: Mapped[str] = mapped_column(String(255))
    username: Mapped[str | None] = mapped_column(String(32), index=True)
    description: Mapped[str | None] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(20), index=True)
    status: Mapped[str] = mapped_column(String(16), index=True)
    members: Mapped[int | None] = mapped_column(Integer, index=True)
    language: Mapped[str | None] = mapped_column(String(16))
    geography: Mapped[str | None] = mapped_column(String(80))
    metadata_json: Mapped[dict] = mapped_column(JSON)
    first_seen_at: Mapped[str] = mapped_column(String(32))
    checked_at: Mapped[str] = mapped_column(String(32), index=True)


class GroupSearchMatch(Base):
    __tablename__ = "group_search_matches"

    group_id: Mapped[int] = mapped_column(ForeignKey("discovered_groups.id", ondelete="CASCADE"), primary_key=True)
    query: Mapped[str] = mapped_column(String(160), primary_key=True)


class GroupSearchPreset(Base):
    __tablename__ = "group_search_presets"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True)
    options: Mapped[dict] = mapped_column(JSON)
    interval_minutes: Mapped[int | None]
    next_at: Mapped[str | None] = mapped_column(String(32), index=True)
