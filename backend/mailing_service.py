import asyncio
import hashlib
import json
from datetime import timedelta, timezone
from typing import Annotated

from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, model_validator
from sqlalchemy import func, or_, select
from sqlalchemy.dialects.sqlite import insert

from mailing_media import available_media
from mailing_models import MailingMedia, MailingRun, MailingRunAccount, MailingSlot, MailingSourceApproval
from mailing_rules import fits_hours, respects_interval
from models import (
    CoordinatorRoleWorkHours, PublicationDraft, PublicationPlan, PublicationTemplate,
    RecruitingSourcePolicy, TelegramAccount, TelegramAccountAvailability, TelegramAccountChat,
    TelegramAccountWorkHours, TelegramChat, TelegramSourcePermission, Vacancy,
)
from publication_plans_api import RESERVED_PLAN_STATES, publication_day_bounds
from publication_templates_api import render_template
from vacancy_api import is_current_vacancy, utc_now
from work_hours import WorkHours

GROUPS = ("group", "supergroup")
PositiveID = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]
ChatID = Annotated[int, Field(strict=True, ge=-(2**63), lt=0)]

class MailingOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=120)
    account_ids: list[PositiveID] = Field(min_length=1, max_length=100)
    chat_ids: list[ChatID] = Field(min_length=1, max_length=100)
    vacancy_id: PositiveID
    template_id: PositiveID
    media_id: str | None = Field(None, pattern=r"^[0-9a-f]{32}$")
    scheduled_at: AwareDatetime
    hours: WorkHours | None = None
    grace_minutes: int = Field(30, ge=1, le=120, strict=True)
    enabled: StrictBool = False
    dry_run: StrictBool = True

    @model_validator(mode="after")
    def unique_scope(self):
        if len(set(self.account_ids)) != len(self.account_ids) or len(set(self.chat_ids)) != len(self.chat_ids):
            raise ValueError("Акаунти та групи мають бути унікальними")
        return self


class SourceApprovalInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool = False
    rules_reviewed_at: AwareDatetime | None = None
    allow_photo: StrictBool = False
    allow_video: StrictBool = False
    min_interval_minutes: int = Field(60, ge=1, le=10080, strict=True)
    hours: WorkHours | None = None


def utc_naive(value):
    return value.astimezone(timezone.utc).replace(tzinfo=None)


async def validate_references(db, options):
    accounts = set(await db.scalars(select(TelegramAccount.id).where(
        TelegramAccount.id.in_(options.account_ids), TelegramAccount.role == "recruiting",
    )))
    groups = set(await db.scalars(select(TelegramChat.telegram_chat_id).where(
        TelegramChat.telegram_chat_id.in_(options.chat_ids), TelegramChat.chat_type.in_(GROUPS),
    )))
    vacancy = await db.get(Vacancy, options.vacancy_id)
    if accounts != set(options.account_ids) or groups != set(options.chat_ids):
        raise HTTPException(422, "Потрібні відомі акаунти з роллю рекрутингу та групи зі спільного каталогу")
    if vacancy is None or not is_current_vacancy(vacancy) or await db.get(PublicationTemplate, options.template_id) is None:
        raise HTTPException(422, "Потрібна чинна перевірена вакансія і збережений шаблон")
    if options.media_id is not None and await db.get(MailingMedia, options.media_id) is None:
        raise HTTPException(422, "Вкладення не знайдено")


async def account_choices(db, chat_id, ids, instant, media_kind):
    rights = TelegramAccountChat.rights
    predicate = rights["can_send_text"].as_boolean().is_(True)
    if media_kind:
        predicate = predicate & rights["can_send_" + ("photos" if media_kind == "photo" else "videos")].as_boolean().is_(True)
    rows = await db.execute(
        select(TelegramAccount.id, TelegramAccountWorkHours)
        .join(TelegramAccountChat, TelegramAccountChat.account_id == TelegramAccount.id)
        .outerjoin(TelegramAccountAvailability)
        .outerjoin(TelegramAccountWorkHours, TelegramAccountWorkHours.account_id == TelegramAccount.id)
        .where(
            TelegramAccount.id.in_(ids), TelegramAccount.role == "recruiting",
            TelegramAccount.status == "connected", TelegramAccount.enabled.is_(True),
            TelegramAccountChat.telegram_chat_id == chat_id, TelegramAccountChat.active.is_(True),
            rights["can_read"].as_boolean().is_(True), predicate,
            or_(TelegramAccountAvailability.account_id.is_(None), TelegramAccountAvailability.state == "available"),
        ).order_by(TelegramAccount.id)
    )
    role = await db.get(CoordinatorRoleWorkHours, "recruiting")
    result = []
    for identity, individual in rows:
        hours = individual or role
        if hours is None or fits_hours({"timezone": hours.timezone, "windows": hours.windows}, instant):
            result.append(identity)
    return result


def get_options(profile):
    return MailingOptions.model_validate({"name": profile.name, **profile.options})


async def prepare_material(db, profile, coordinator, chat_ids):
    options = get_options(profile)
    vacancy = await db.get(Vacancy, options.vacancy_id)
    template = await db.get(PublicationTemplate, options.template_id)
    media = await db.get(MailingMedia, options.media_id) if options.media_id is not None else None
    at = utc_naive(options.scheduled_at)
    try:
        text = render_template(template.body, vacancy) if template and vacancy else ""
    except (KeyError, ValueError):
        text = ""
    settings = await asyncio.to_thread(coordinator.get_settings)
    material_errors = []
    if vacancy is None or not is_current_vacancy(vacancy) or vacancy.valid_until < at.date():
        material_errors.append("vacancy_stale")
    if not text.strip() or len(text.encode("utf-16-le")) // 2 > (1024 if options.media_id else 4096):
        material_errors.append("content_invalid")
    if options.media_id and (media is None or not await asyncio.to_thread(available_media, media)):
        material_errors.append("media_unavailable")
    if at <= utc_now():
        material_errors.append("schedule_past")
    if not fits_hours(options.hours.model_dump() if options.hours else None, at):
        material_errors.append("outside_campaign_hours")
    previews = []
    revisions = []
    for chat_id in chat_ids:
        policy = await db.get(RecruitingSourcePolicy, chat_id)
        approval = await db.get(MailingSourceApproval, chat_id)
        chat = await db.get(TelegramChat, chat_id)
        permission = await db.get(TelegramSourcePermission, (chat_id, "recruiting_publication"))
        errors = list(material_errors)
        allowed = (
            chat and chat.chat_type in GROUPS and policy and approval and approval.enabled
            and approval.policy_updated_at == policy.updated_at and permission and permission.allowed
        )
        choices = []
        if not allowed:
            errors.append("source_not_approved")
        else:
            if media and not (approval.allow_photo if media.kind == "photo" else approval.allow_video):
                errors.append("media_not_allowed")
            if not fits_hours(approval.hours, at):
                errors.append("outside_source_hours")
            choices = await account_choices(db, chat_id, options.account_ids, at, media.kind if media else None)
            if not choices:
                errors.append("no_account")
            start, end = publication_day_bounds(at, policy.timezone)
            count = await db.scalar(select(func.count()).select_from(PublicationPlan).where(
                PublicationPlan.chat_id == chat_id, PublicationPlan.status.in_(RESERVED_PLAN_STATES),
                PublicationPlan.scheduled_at >= start, PublicationPlan.scheduled_at < end,
            ))
            if count >= min(policy.max_posts_per_day, settings["maxPostsPerGroupPerDay"]):
                errors.append("daily_quota")
            if not await respects_interval(db, chat_id, at, approval.min_interval_minutes):
                errors.append("minimum_interval")
        if await db.scalar(select(PublicationPlan.id).where(
            PublicationPlan.chat_id == chat_id, PublicationPlan.vacancy_id == options.vacancy_id,
            PublicationPlan.status.in_(("planned", "processing", "published", "review")),
        ).limit(1)):
            errors.append("duplicate")
        previews.append({"chat_id": chat_id, "title": chat.title if chat else None,
                         "rules": policy.rules if policy else None, "eligible_account_ids": choices,
                         "errors": errors})
        revisions.append((chat_id, approval.revision if approval else None))
    proof = {"profile": profile.revision, "vacancy": str(vacancy.updated_at) if vacancy else None,
             "template": str(template.updated_at) if template else None, "text": text,
             "sources": revisions, "media": media.sha256 if media else None}
    token = hashlib.sha256(json.dumps(proof, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return {
        "text": text, "scheduled_at": at.replace(tzinfo=timezone.utc).isoformat(),
        "media": {"id": media.id, "kind": media.kind, "sha256": media.sha256} if media else None,
        "sources": previews, "approval_token": token, "eligible": all(not item["errors"] for item in previews),
    }


async def create_mailing_run(db, profile, preview, confirm_recruiters):
    options = get_options(profile)
    now = utc_now()
    at = utc_naive(options.scheduled_at)
    vacancy = await db.get(Vacancy, options.vacancy_id)
    template = await db.get(PublicationTemplate, options.template_id)
    snapshot = {**options.model_dump(mode="json"), "confirmed_recruiters": confirm_recruiters}
    run = MailingRun(profile_id=profile.id, revision=profile.revision, snapshot=snapshot,
                     status="running", dry_run=options.dry_run, created_at=now)
    draft = PublicationDraft(vacancy_id=vacancy.id, vacancy_updated_at=vacancy.updated_at,
                             template_id=template.id, text=preview["text"], created_at=now)
    db.add_all([run, draft])
    await db.flush()
    db.add_all(MailingRunAccount(run_id=run.id, account_id=account) for account in options.account_ids)
    for chat_id in options.chat_ids:
        policy = await db.get(RecruitingSourcePolicy, chat_id)
        approval = await db.get(MailingSourceApproval, chat_id)
        plan_id = await db.scalar(insert(PublicationPlan).values(
            draft_id=draft.id, vacancy_id=vacancy.id, chat_id=chat_id, scheduled_at=at,
            policy_updated_at=policy.updated_at, reviewed_at=now, status="planned", dry_run=options.dry_run,
        ).on_conflict_do_nothing().returning(PublicationPlan.id))
        if plan_id is None:
            raise HTTPException(409, "Вакансія вже запланована або опублікована в групі")
        db.add(MailingSlot(plan_id=plan_id, run_id=run.id, source_revision=approval.revision,
                           template_updated_at=template.updated_at, media_id=options.media_id,
                           media_sha256=preview["media"]["sha256"] if preview["media"] else None,
                           expires_at=at + timedelta(minutes=options.grace_minutes)))
    await db.commit()
    return run
