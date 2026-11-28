import re
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import LargeBinary, cast, delete, func, or_, select, text
from sqlalchemy.dialects.sqlite import insert

from automation_control import automation_allowed
from classification_service import message_text_hash
from models import (
    CoordinatorTask, TelegramAccount, TelegramAccountAvailability, TelegramAccountChat,
    TelegramAccountWorkHours, TelegramChat, TelegramSourcePermission, CoordinatorRoleWorkHours,
)
from parser_models import (
    ParserMessage, ParserProfile, ParserRun, ParserRunAccount, ParserRunMessage,
    ParserRunSource, ParserStorageSettings, ParserStorageUsage, ParserTaskLink,
)
from post_filter import matches_keywords
from telegram_service import read_parser_page
from work_hours import work_hours_allow

CHAT_TYPES = ("group", "supergroup", "channel")
ACTIVE = ("running", "paused")
MessageKind = Literal["text", "photo", "document", "poll", "service", "other"]
SQLiteID = Annotated[int, Field(strict=True, ge=-(2**63), le=2**63 - 1)]
CONTACT = re.compile(
    r"@|https?\s*[:/]|www\.|\b(?:t\.me|telegram\.me|wa\.me)\b|"
    r"\+?(?:\d[\s().,\-]*){7,}|\[\s*at\s*\]|\(\s*at\s*\)|"
    r"\b(?:e[ -]?mail|whatsapp|viber|signal|телефон|вайбер)\b|\bтел\.",
    re.IGNORECASE,
)
DEFAULT_MAX_MESSAGES = 50_000
DEFAULT_MAX_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_LINKS = 200_000


class ParserOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=100)
    account_ids: list[SQLiteID] = Field(min_length=1, max_length=100)
    chat_ids: list[SQLiteID] = Field(min_length=1, max_length=100)
    keywords: list[str] = Field(default_factory=list, max_length=30)
    kinds: list[MessageKind] = Field(default_factory=list, max_length=6)
    date_from: AwareDatetime | None = None
    date_to: AwareDatetime | None = None
    lookback_days: int = Field(default=7, ge=1, le=7, strict=True)
    max_messages_per_source: int = Field(default=1000, ge=1, le=1000, strict=True)
    retention_days: int = Field(default=30, ge=1, le=365, strict=True)
    interval_minutes: int | None = Field(default=None, ge=1, le=10080, strict=True)

    @model_validator(mode="after")
    def validate_scope(self):
        for ids in (self.account_ids, self.chat_ids):
            if len(ids) != len(set(ids)) or 0 in ids:
                raise ValueError("Ідентифікатори мають бути унікальними й допустимими")
        if self.date_from and self.date_to and not timedelta(0) < self.date_to - self.date_from <= timedelta(days=7):
            raise ValueError("Інтервал дат має бути додатним і до семи днів")
        if self.interval_minutes and (self.date_from or self.date_to):
            raise ValueError("Регулярні запуски використовують рухомий часовий інтервал")
        if any(not value.strip() or len(value) > 100 for value in self.keywords):
            raise ValueError("Ключова фраза має містити від 1 до 100 символів")
        return self


class StorageLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_messages: int = Field(default=DEFAULT_MAX_MESSAGES, ge=1, le=200_000, strict=True)
    max_text_bytes: int = Field(default=DEFAULT_MAX_BYTES, ge=1, le=256 * 1024 * 1024, strict=True)
    max_result_links: int = Field(default=DEFAULT_MAX_LINKS, ge=1, le=1_000_000, strict=True)


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def utc_naive(dt):
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo is not None else dt


async def write_transaction(db):
    # SQLite serializes progress, permission changes and result writes.
    await db.execute(text("BEGIN IMMEDIATE"))


def allowed_source(chat_id):
    return select(TelegramSourcePermission.telegram_chat_id).where(
        TelegramSourcePermission.telegram_chat_id == chat_id,
        TelegramSourcePermission.operation == "parser_read",
        TelegramSourcePermission.allowed.is_(True),
    ).correlate_except(TelegramSourcePermission).exists()


def eligible_accounts(chat_id):
    return (
        select(TelegramAccount.id)
        .join(TelegramAccountChat, TelegramAccountChat.account_id == TelegramAccount.id)
        .outerjoin(TelegramAccountAvailability)
        .where(
            TelegramAccount.enabled.is_(True), TelegramAccount.status == "connected",
            TelegramAccount.role == "monitoring", TelegramAccountChat.telegram_chat_id == chat_id,
            TelegramAccountChat.active.is_(True), TelegramAccountChat.rights["can_read"].as_boolean().is_(True),
            or_(TelegramAccountAvailability.account_id.is_(None), TelegramAccountAvailability.state == "available"),
        )
    )


def eligible_for_parser_task(task, account):
    return select(ParserTaskLink.task_id).join(
        ParserRunSource, (ParserRunSource.run_id == ParserTaskLink.run_id) &
        (ParserRunSource.chat_id == ParserTaskLink.chat_id),
    ).join(ParserRun, ParserRun.id == ParserTaskLink.run_id).join(
        ParserRunAccount, ParserRunAccount.run_id == ParserRun.id,
    ).where(
        ParserTaskLink.task_id == task.id, ParserRunSource.task_id == task.id,
        ParserRun.status == "running", ParserRunSource.status == "pending",
        ParserRunAccount.account_id == account.id,
    ).correlate(task, account).exists()


async def create_run(db, profile, trigger, now):
    options = ParserOptions.model_validate({"name": profile.name, **profile.options})
    end = utc_naive(options.date_to) if options.date_to else now
    start = utc_naive(options.date_from) if options.date_from else end - timedelta(days=options.lookback_days)
    if not timedelta(0) < end - start <= timedelta(days=7) or end > now:
        raise ValueError("Недопустимий інтервал читання")
    payload = options.model_dump(mode="json")
    payload.update(date_from=start.replace(tzinfo=timezone.utc).isoformat(),
                   date_to=end.replace(tzinfo=timezone.utc).isoformat())
    run = ParserRun(profile_id=profile.id, options=payload, status="running", trigger=trigger, created_at=now)
    db.add(run)
    await db.flush()
    accounts = list(await db.scalars(select(TelegramAccount.id).where(TelegramAccount.id.in_(options.account_ids))))
    db.add_all([ParserRunAccount(run_id=run.id, account_id=value) for value in accounts])
    sources = (await db.execute(select(TelegramChat.telegram_chat_id).where(
        TelegramChat.telegram_chat_id.in_(options.chat_ids), TelegramChat.chat_type.in_(CHAT_TYPES),
    ))).scalars().all()
    db.add_all([ParserRunSource(run_id=run.id, chat_id=value) for value in sources])
    if not sources:
        run.status, run.finished_at = "failed", now
    return run


async def prune_results(db, now, run_id=None, record_ids=None):
    deletion = delete(ParserRunMessage)
    if run_id is None:
        deletion = deletion.where(ParserRunMessage.expires_at <= now)
    else:
        deletion = deletion.where(ParserRunMessage.run_id == run_id)
        if record_ids is not None:
            deletion = deletion.where(ParserRunMessage.record_id.in_(record_ids))
    count = (await db.execute(deletion)).rowcount
    orphaned = (await db.execute(delete(ParserMessage).where(
        ~select(ParserRunMessage.record_id).where(ParserRunMessage.record_id == ParserMessage.id).exists()
    ))).rowcount
    if count or orphaned:
        await db.execute(delete(ParserStorageUsage))
    return count


async def storage_usage(db):
    cached = await db.get(ParserStorageUsage, 1, populate_existing=True)
    if cached is not None:
        return cached.messages, cached.text_bytes, cached.result_links
    return (await db.execute(select(
        func.count(ParserMessage.id), func.coalesce(func.sum(
            func.length(cast(ParserMessage.content, LargeBinary)) +
            func.length(cast(ParserMessage.search_text, LargeBinary))
        ), 0),
        select(func.count()).select_from(ParserRunMessage).scalar_subquery(),
    ))).one()


class ParserService:
    def __init__(self, coordinator):
        self.coordinator = coordinator
        self.cleanup_after = datetime.min

    async def prepare(self, db, settings, slots):
        from coordinator_service import CoordinatorQueueFull

        now = utcnow()
        maintenance = now >= self.cleanup_after
        if not maintenance and not await db.scalar(select(ParserRun.id).where(
            ParserRun.status == "running"
        ).limit(1)) and not await db.scalar(select(ParserProfile.id).where(
            ParserProfile.next_run_at <= now
        ).limit(1)):
            return
        await db.rollback()
        await write_transaction(db)
        if maintenance:
            await prune_results(db, now)
        if not await db.scalar(select(automation_allowed())):
            await db.commit()
            if maintenance:
                self.cleanup_after = now + timedelta(minutes=1)
            return

        active = select(ParserRun.id).where(
            ParserRun.profile_id == ParserProfile.id, ParserRun.status.in_(ACTIVE),
        ).exists()
        due = await db.scalars(select(ParserProfile).where(
            ParserProfile.next_run_at <= now, ~active,
        ).order_by(ParserProfile.next_run_at, ParserProfile.id).limit(slots))
        for profile in due.all():
            interval = timedelta(minutes=profile.options["interval_minutes"])
            profile.next_run_at += ((now - profile.next_run_at) // interval + 1) * interval
            await create_run(db, profile, "schedule", now)
        await db.flush()

        waiting = await db.scalar(select(func.count()).select_from(CoordinatorTask).where(
            CoordinatorTask.task_type == "parser_read", CoordinatorTask.status == "pending",
        ))
        slots = max(0, slots - waiting)
        linked = (await db.execute(
            select(ParserRunSource, ParserRun, CoordinatorTask)
            .join(ParserRun, ParserRun.id == ParserRunSource.run_id)
            .outerjoin(CoordinatorTask, CoordinatorTask.id == ParserRunSource.task_id)
            .where(ParserRun.status == "running", ParserRunSource.status == "pending")
            .order_by(ParserRunSource.pages, ParserRunSource.run_id, ParserRunSource.chat_id).limit(200)
        )).all()
        for source, run, task in linked:
            if task is not None and task.status == "failed" and task.last_error != "parser_paused":
                source.status, source.last_error = "failed", task.last_error
            elif task is None or task.status != "running":
                candidates = eligible_accounts(source.chat_id).where(
                    TelegramAccount.id.in_(select(ParserRunAccount.account_id).where(ParserRunAccount.run_id == run.id))
                )
                if not await db.scalar(select(allowed_source(source.chat_id))) or not await db.scalar(candidates.limit(1)):
                    source.status, source.last_error = "failed", "source_unavailable"
                    if task is not None and task.status == "pending":
                        task.status, task.finished_at, task.last_error = "failed", now, "source_unavailable"
                elif slots > 0 and (task is None or task.status != "pending"):
                    try:
                        queued = await self.coordinator._insert_task(
                            db, "parser_read", None, chat_id=source.chat_id, settings=settings,
                            dedupe_key=f"parser:{run.id}:{source.chat_id}:{source.pages}:{source.task_id or 0}",
                        )
                    except CoordinatorQueueFull:
                        slots = 0
                    else:
                        source.task_id = queued.id
                        db.add(ParserTaskLink(task_id=queued.id, run_id=run.id, chat_id=source.chat_id))
                        slots -= 1
        await db.flush()
        open_sources = select(ParserRunSource.run_id).where(
            ParserRunSource.run_id == ParserRun.id, ParserRunSource.status == "pending",
        ).exists()
        finished = await db.scalars(select(ParserRun).where(ParserRun.status == "running", ~open_sources))
        for run in finished:
            successful = await db.scalar(select(ParserRunSource.run_id).where(
                ParserRunSource.run_id == run.id, ParserRunSource.status == "completed",
            ).limit(1))
            run.status, run.finished_at = ("completed" if successful else "failed"), now
        await db.commit()
        if maintenance:
            self.cleanup_after = now + timedelta(minutes=1)

    async def _context(self, db, task):
        return (await db.execute(
            select(ParserRunSource, ParserRun, TelegramAccount.phone)
            .join(ParserRun, ParserRun.id == ParserRunSource.run_id)
            .join(TelegramAccount, TelegramAccount.id == task.account_id)
            .where(
                ParserRunSource.task_id == task.id, ParserRunSource.status == "pending",
                ParserRun.status == "running", automation_allowed(), allowed_source(task.chat_id),
                TelegramAccount.id.in_(eligible_accounts(task.chat_id)),
                TelegramAccount.id.in_(select(ParserRunAccount.account_id).where(ParserRunAccount.run_id == ParserRun.id)),
            )
        )).one_or_none()

    async def read_task(self, db, task):
        context = await self._context(db, task)
        if context is None:
            return
        source, run, phone = context
        individual = await db.get(TelegramAccountWorkHours, task.account_id)
        hours = individual or await db.get(CoordinatorRoleWorkHours, "monitoring")
        if hours is not None and not work_hours_allow(hours.timezone, hours.windows, datetime.now(timezone.utc)):
            return
        options = run.options
        revision = run.control_revision
        cursor = source.cursor
        limit = min(50, options["max_messages_per_source"] - source.scanned)
        before = datetime.fromisoformat(options["date_to"])
        if limit <= 0:
            return
        await db.rollback()
        messages = await read_parser_page(phone, task.chat_id, cursor, limit, before=before)
        ids = [m.id for m in messages]
        if len(ids) > limit or ids != sorted(set(ids), reverse=True) or any(
            not 0 < item < 2**63 or (cursor and item >= cursor) for item in ids
        ):
            raise ValueError("Invalid parser message sequence")
        await write_transaction(db)
        current = await self._context(db, task)
        if current is None:
            await db.rollback()
            return
        source, run, _ = current
        if source.cursor != cursor or run.control_revision != revision:
            await db.rollback()
            return
        await self._save_page(db, source, run, messages, limit)
        await db.commit()

    async def _save_page(self, db, source, run, messages, limit):
        now = utcnow()
        options = run.options
        first = utc_naive(datetime.fromisoformat(options["date_from"]))
        last = utc_naive(datetime.fromisoformat(options["date_to"]))
        limits = await db.get(ParserStorageSettings, 1)
        max_messages = limits.max_messages if limits else DEFAULT_MAX_MESSAGES
        max_bytes = limits.max_text_bytes if limits else DEFAULT_MAX_BYTES
        max_links = limits.max_result_links if limits else DEFAULT_MAX_LINKS
        total, size, links = await storage_usage(db)
        prior = {
            row.message_id: row for row in await db.scalars(select(ParserMessage).where(
                ParserMessage.chat_id == source.chat_id,
                ParserMessage.message_id.in_([message.id for message in messages]),
            ))
        }
        already_linked = set()
        if prior:
            already_linked = set(await db.scalars(select(ParserRunMessage.record_id).where(
                ParserRunMessage.run_id == run.id,
                ParserRunMessage.record_id.in_([message.id for message in prior.values()]),
            )))
        pending_links = []
        new_messages = []
        stop_reason = "history_end" if len(messages) < limit else None
        for message in messages:
            published = utc_naive(message.date)
            if published < first:
                stop_reason = "date_boundary"
                break
            source.scanned += 1
            source.cursor = message.id
            if published >= last:
                source.filtered += 1
                continue
            content = "".join(
                char for char in unicodedata.normalize("NFKC", message.content)
                if unicodedata.category(char) != "Cf"
            ).strip()
            encoded = content.encode("utf-8")
            edited = utc_naive(message.edit_date) if message.edit_date else None
            existing = prior.get(message.id)
            # Drop uncertain payloads rather than retaining raw contact details.
            if message.has_contact_entity or CONTACT.search(content) or len(encoded) > 4096:
                source.skipped += 1
                if edited is not None and existing is not None and edited > (existing.edited_at or existing.published_at):
                    total -= 1
                    size -= len(existing.content.encode("utf-8")) + len(existing.search_text.encode("utf-8"))
                    links -= await db.scalar(select(func.count()).select_from(ParserRunMessage).where(
                        ParserRunMessage.record_id == existing.id,
                    ))
                    await db.delete(existing)
                continue
            matches = not ((options["kinds"] and message.kind not in options["kinds"]) or (
                options["keywords"] and not matches_keywords(content, options["keywords"])
            ))
            if not matches:
                source.filtered += 1
            reused = existing is not None
            if existing is None and not matches:
                continue
            add_link = matches and (existing is None or existing.id not in already_linked)
            if add_link and links >= max_links:
                source.status, source.last_error = "failed", "storage_limit"
                break
            if existing is None or (edited or published) >= (existing.edited_at or existing.published_at):
                folded = content.casefold()
                extra = len(encoded) + len(folded.encode("utf-8"))
                if existing is not None:
                    extra -= len(existing.content.encode("utf-8")) + len(existing.search_text.encode("utf-8"))
                if total + int(existing is None) > max_messages or size + extra > max_bytes:
                    source.status, source.last_error = "failed", "storage_limit"
                    break
                if existing is None:
                    existing = ParserMessage(chat_id=source.chat_id, message_id=message.id,
                                             published_at=published, imported_at=now)
                    new_messages.append(existing)
                    total += 1
                existing.content, existing.kind = content, message.kind
                existing.search_text = folded
                existing.text_hash, existing.edited_at = message_text_hash(content), edited
                size += extra
            if add_link:
                pending_links.append(existing)
                source.saved += 1
                links += 1
            if matches and reused and source.duplicates is not None:
                source.duplicates += 1
        await db.flush()
        new_ids = {}
        if new_messages:
            fields = ("chat_id", "message_id", "published_at", "imported_at", "content",
                      "kind", "search_text", "text_hash", "edited_at")
            created = await db.execute(insert(ParserMessage).values([
                {field: getattr(message, field) for field in fields} for message in new_messages
            ]).returning(ParserMessage.message_id, ParserMessage.id))
            new_ids = dict(created.all())
        if pending_links:
            expires = now + timedelta(days=options["retention_days"])
            await db.execute(insert(ParserRunMessage), [
                {"run_id": run.id, "record_id": message.id or new_ids[message.message_id], "expires_at": expires}
                for message in pending_links
            ])
        usage = dict(messages=total, text_bytes=size, result_links=links)
        await db.execute(insert(ParserStorageUsage).values(id=1, **usage).on_conflict_do_update(
            index_elements=[ParserStorageUsage.id], set_=usage,
        ))
        source.pages += 1
        if source.status == "pending" and source.scanned >= options["max_messages_per_source"]:
            stop_reason = "message_limit"
        if source.status == "pending" and stop_reason is not None:
            source.status = "completed"
            source.stop_reason = stop_reason
