import asyncio
import hashlib
import json
import math
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field, StrictBool, model_validator
from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.sqlite import insert

from mailing_formats import MEDIA_APPROVALS, MEDIA_RIGHTS, format_mailing_text
from account_antispam import antispam_blocked
from automation_control import account_restricted
from mailing_groups import assign_groups, membership_hold, previous_assignment, rules_forbid_ads
from mailing_media import available_media
from mailing_topics import FORUM_REASONS, forum_reasons
from mailing_languages import MaterialLanguage, MixedLanguage, detect_language, group_language_expression, material_language
from mailing_library import (
    library_template, library_template_condition, library_vacancy_ids, material_current, sync_library_vacancies,
)
from mailing_models import (
    MailingAssignment, MailingDialoguePreset, MailingExcludedGroup, MailingGroupCategory, MailingGroupLanguage,
    MailingImportReference, MailingMedia, MailingPublicationLanguage, MailingPublicationMaterial, MailingRun,
    MailingRunAccount, MailingSlot, MailingSourceApproval,
)
from mailing_rules import fits_hours, respects_account_interval, respects_interval
from mailing_schedule import spread_schedule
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
# Причини, через які окрема група йде в резерв, а не блокує всю кампанію:
# немає членства, погодження чи потрібних дозволів.
GROUP_RESERVE = ("source_not_approved", "no_account", "media_not_allowed", "source_excluded", "source_rejected",
                 "ads_forbidden", "group_language_unknown", "material_language_unavailable", "account_hours",
                 *FORUM_REASONS)
PositiveID = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]
ChatID = Annotated[int, Field(strict=True, ge=-(2**63), lt=0)]
GroupSourceMode = Literal["existing", "imported", "combined"]
MaterialID = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


class LibraryMaterial(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: MaterialID
    name: str = Field(min_length=1, max_length=160, pattern=r"\S")
    text: str = Field("", max_length=4096)
    media_id: MaterialID | None = None
    enabled: StrictBool = True
    language: MaterialLanguage = "auto"
    # Актуальність вакансії, яку описує матеріал, підтверджується прямо в бібліотеці.
    valid_until: date | None = None
    verified_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def content_required(self):
        if not self.text.strip() and not self.media_id:
            raise ValueError("Додайте текст або зображення")
        if self.verified_at is not None and self.valid_until is None:
            raise ValueError("Для підтвердження актуальності вкажіть дату «Актуально до»")
        if self.language == "universal" and (not self.media_id or self.text.strip()):
            raise ValueError("Універсальну мову можна вибрати лише для фото без тексту")
        return self

    @property
    def format(self):
        if self.media_id:
            return "captioned_photo" if self.text.strip() else "photo"
        return "text"


class ChatTemplate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chat_id: ChatID
    template_id: PositiveID
    vacancy_id: PositiveID | None = None
    text_format: Literal["plain", "markdown"] | None = None
    use_shared_media: StrictBool = True
    media_id: str | None = Field(None, pattern=r"^[0-9a-f]{32}$")

    @model_validator(mode="after")
    def separate_attachment(self):
        if self.use_shared_media and self.media_id:
            raise ValueError("Виберіть загальне або індивідуальне вкладення")
        return self


class ExtraMaterial(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chat_id: ChatID
    vacancy_id: PositiveID
    template_id: PositiveID
    media_id: str | None = Field(None, pattern=r"^[0-9a-f]{32}$")
    scheduled_at: AwareDatetime
    text_format: Literal["plain", "markdown"] | None = None


DIALOGUE_PRESETS = {
    "recruiter": "Помічник рекрутера",
    "brief": "Короткі відповіді",
    "friendly": "Дружній помічник",
    "advisor": "Консультант із працевлаштування",
    "consented_intake": "Уточнення даних за згодою",
}


# Межа інтервалів у секундах — 7 діб, як і в попередньому полі у хвилинах (10080).
MAX_INTERVAL_SECONDS = 10080 * 60


def duration_seconds(value):
    """Приймає секунди або {"hours", "minutes", "seconds"} і перераховує тривалість у секунди."""
    if not isinstance(value, dict):
        return value
    units = {"hours": 3600, "minutes": 60, "seconds": 1}
    if not value or not set(value).issubset(units):
        raise ValueError("Тривалість задається полями hours, minutes і seconds")
    if any(type(part) is not int or part < 0 for part in value.values()):
        raise ValueError("Години, хвилини й секунди мають бути невід’ємними цілими числами")
    return sum(units[key] * part for key, part in value.items())


IntervalSeconds = Annotated[int, BeforeValidator(duration_seconds), Field(strict=True, ge=0, le=MAX_INTERVAL_SECONDS)]
GroupIntervalSeconds = Annotated[int, BeforeValidator(duration_seconds),
                                 Field(strict=True, ge=60, le=MAX_INTERVAL_SECONDS)]


class AccountPace(BaseModel):
    """Власні налаштування темпу акаунта. None — використовується значення кампанії."""
    model_config = ConfigDict(extra="forbid")

    interval_seconds: IntervalSeconds | None = None
    hours: WorkHours | None = None
    max_groups: int | None = Field(None, ge=1, le=100, strict=True)
    daily_posts: int | None = Field(None, ge=1, le=100, strict=True)

    def empty(self):
        return all(getattr(self, field) is None for field in type(self).model_fields)


class MailingDialogueOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    mode: Literal["off", "text", "ai"] = "off"
    text: str = Field(default="", max_length=1200)
    preset: Literal["recruiter", "brief", "friendly", "advisor", "consented_intake"] = "recruiter"
    custom_preset_id: PositiveID | None = None
    instruction: str = Field(default="", max_length=1000)

    @model_validator(mode="after")
    def require_text(self):
        if self.mode == "text" and not self.text:
            raise ValueError("Додайте текст стандартної відповіді")
        return self


class MailingOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=120)
    draft_key: str | None = Field(None, pattern=r"^[0-9a-f]{32}$")
    account_ids: list[PositiveID] = Field(default_factory=list, max_length=5000)
    account_group_sources: dict[int, GroupSourceMode] = Field(default_factory=dict, max_length=5000)
    library_materials: list[LibraryMaterial] = Field(default_factory=list)
    material_selection: Literal["legacy", "single", "ordered", "ab"] = "legacy"
    auto_publication_language: StrictBool = False
    mixed_group_language: MixedLanguage = "uk"
    # Група, мову якої не визначено: за замовчуванням лишається в резерві; оператор може явно вибрати мову.
    unknown_group_language: Literal["reserve", "uk", "ru", "pl", "other"] = "reserve"
    selected_material_id: MaterialID | None = None
    chat_ids: list[ChatID] = Field(default_factory=list, max_length=100)
    vacancy_id: PositiveID | None = None
    template_id: PositiveID | None = None
    chat_templates: list[ChatTemplate] = Field(default_factory=list, max_length=100)
    text_format: Literal["plain", "markdown"] = "plain"
    extra_materials: list[ExtraMaterial] = Field(default_factory=list, max_length=99)
    media_id: str | None = Field(None, pattern=r"^[0-9a-f]{32}$")
    scheduled_at: AwareDatetime | None = None
    hours: WorkHours | None = None
    group_schedule: dict[int, AwareDatetime] = Field(default_factory=dict, max_length=100)
    grace_minutes: int = Field(30, ge=1, le=120, strict=True)
    # Інтервали зберігаються в секундах; поля у хвилинах лишаються для сумісності з попередніми версіями.
    min_interval_minutes: int = Field(1, ge=1, le=10080, strict=True)
    account_min_interval_minutes: int = Field(0, ge=0, le=10080, strict=True)
    min_interval_seconds: GroupIntervalSeconds | None = None
    account_min_interval_seconds: IntervalSeconds | None = None
    account_pace: dict[int, AccountPace] = Field(default_factory=dict, max_length=5000)
    max_publications: int = Field(100, ge=1, le=100, strict=True)
    task_concurrency: int = Field(8, ge=1, le=8, strict=True)
    max_groups_per_account: int | None = Field(None, ge=1, le=100, strict=True)
    daily_posts_per_account: int | None = Field(None, ge=1, le=100, strict=True)
    skip_noncritical_errors: StrictBool = False
    dialogue: MailingDialogueOptions = Field(default_factory=MailingDialogueOptions)
    enabled: StrictBool = False
    dry_run: StrictBool = True

    @model_validator(mode="after")
    def unique_scope(self):
        if len(set(self.account_ids)) != len(self.account_ids) or len(set(self.chat_ids)) != len(self.chat_ids):
            raise ValueError("Акаунти та групи мають бути унікальними")
        if not set(self.account_group_sources).issubset(self.account_ids):
            raise ValueError("Джерела груп мають відповідати акаунтам профілю")
        if not set(self.account_pace).issubset(self.account_ids):
            raise ValueError("Індивідуальний темп має відповідати акаунтам профілю")
        self.account_pace = {account: pace for account, pace in self.account_pace.items() if not pace.empty()}
        # Секунди мають пріоритет; без них діють збережені раніше хвилини.
        if self.min_interval_seconds is None:
            self.min_interval_seconds = self.min_interval_minutes * 60
        else:
            self.min_interval_minutes = math.ceil(self.min_interval_seconds / 60)
        if self.account_min_interval_seconds is None:
            self.account_min_interval_seconds = self.account_min_interval_minutes * 60
        else:
            self.account_min_interval_minutes = math.ceil(self.account_min_interval_seconds / 60)
        if not set(self.group_schedule).issubset(self.chat_ids):
            raise ValueError("Індивідуальний час має відповідати групі профілю")
        if len({item.id for item in self.library_materials}) != len(self.library_materials):
            raise ValueError("Ідентифікатори матеріалів мають бути унікальними")
        overrides = {item.chat_id for item in self.chat_templates}
        if len(overrides) != len(self.chat_templates) or not overrides.issubset(self.chat_ids):
            raise ValueError("Індивідуальний шаблон має відповідати унікальній групі профілю")
        if len(self.chat_ids) + len(self.extra_materials) > 100:
            raise ValueError("Профіль підтримує до 100 матеріалів включно з основними")
        if any(item.chat_id not in self.chat_ids for item in self.extra_materials):
            raise ValueError("Матеріал має належати до вибраної групи")
        custom_vacancies = {item.chat_id: item.vacancy_id for item in self.chat_templates}
        keys = {(chat_id, custom_vacancies.get(chat_id) or self.vacancy_id) for chat_id in self.chat_ids}
        for item in self.extra_materials:
            key = (item.chat_id, item.vacancy_id)
            if key in keys:
                raise ValueError("Одна вакансія може мати лише один матеріал для конкретної групи")
            keys.add(key)
        return self


class SourceApprovalInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool = False
    rules_reviewed_at: AwareDatetime | None = None
    allow_photo: StrictBool = False
    allow_video: StrictBool = False
    allow_document: StrictBool = False
    allow_sticker: StrictBool = False
    min_interval_minutes: int = Field(60, ge=1, le=10080, strict=True)
    hours: WorkHours | None = None


def utc_naive(value):
    return value.astimezone(timezone.utc).replace(tzinfo=None)


async def validate_references(db, options):
    accounts = set(await db.scalars(select(TelegramAccount.id).where(
        TelegramAccount.id.in_(options.account_ids),
    )))
    groups = set(await db.scalars(select(TelegramChat.telegram_chat_id).where(
        TelegramChat.telegram_chat_id.in_(options.chat_ids), TelegramChat.chat_type.in_(GROUPS),
    )))
    if accounts != set(options.account_ids) or groups != set(options.chat_ids):
        raise HTTPException(422, "Потрібні відомі акаунти та групи зі спільного каталогу")
    if options.vacancy_id is not None:
        vacancy = await db.get(Vacancy, options.vacancy_id)
        if vacancy is None or not is_current_vacancy(vacancy):
            raise HTTPException(422, "Потрібна чинна перевірена вакансія")
    if options.template_id is not None and await db.get(PublicationTemplate, options.template_id) is None:
        raise HTTPException(422, "Потрібен збережений шаблон")
    if options.dialogue.mode == "ai" and options.dialogue.custom_preset_id is not None:
        preset = await db.get(MailingDialoguePreset, options.dialogue.custom_preset_id)
        if preset is None or preset.archived_at is not None:
            raise HTTPException(422, "Користувацький AI-пресет недоступний")
    variants = [*options.chat_templates, *options.extra_materials]
    vacancy_ids = {item.vacancy_id for item in variants if item.vacancy_id is not None}
    if vacancy_ids:
        vacancies = await db.scalars(select(Vacancy).where(Vacancy.id.in_(vacancy_ids)))
        if {item.id for item in vacancies if is_current_vacancy(item)} != vacancy_ids:
            raise HTTPException(422, "Індивідуальна вакансія має бути чинною та перевіреною")
    overrides = {item.template_id for item in variants}
    if overrides and set(await db.scalars(
        select(PublicationTemplate.id).where(PublicationTemplate.id.in_(overrides)),
    )) != overrides:
        raise HTTPException(422, "Індивідуальний шаблон не знайдено")
    media_ids = {identity for identity in [options.media_id, *(item.media_id for item in variants)] if identity}
    if media_ids and set(await db.scalars(select(MailingMedia.id).where(MailingMedia.id.in_(media_ids)))) != media_ids:
        raise HTTPException(422, "Вкладення не знайдено")
    library_media_ids = sorted({item.media_id for item in options.library_materials if item.media_id})
    for batch_start in range(0, len(library_media_ids), 500):
        batch = library_media_ids[batch_start:batch_start + 500]
        found = set(await db.scalars(select(MailingMedia.id).where(
            MailingMedia.id.in_(batch), MailingMedia.kind == "photo",
        )))
        if found != set(batch):
            raise HTTPException(422, "Зображення матеріалу не знайдено")


async def account_choices(db, chat_id, ids, instant, media_kind):
    rights = TelegramAccountChat.rights
    predicate = rights["can_send_text"].as_boolean().is_(True)
    if media_kind:
        predicate = predicate & rights[MEDIA_RIGHTS[media_kind]].as_boolean().is_(True)
    rows = await db.execute(
        select(TelegramAccount.id, TelegramAccountWorkHours)
        .join(TelegramAccountChat, TelegramAccountChat.account_id == TelegramAccount.id)
        .outerjoin(TelegramAccountAvailability)
        .outerjoin(TelegramAccountWorkHours, TelegramAccountWorkHours.account_id == TelegramAccount.id)
        .where(
            TelegramAccount.id.in_(ids),
            TelegramAccount.status == "connected", TelegramAccount.enabled.is_(True),
            TelegramAccountChat.telegram_chat_id == chat_id, TelegramAccountChat.active.is_(True),
            rights["can_read"].as_boolean().is_(True), predicate, ~membership_hold(TelegramAccount.id, chat_id),
            ~antispam_blocked(TelegramAccount.id),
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


def account_pace(options, account_id):
    """Чинний темп акаунта: власні значення або значення кампанії."""
    pace = options.account_pace.get(account_id)

    def pick(field, default):
        value = getattr(pace, field) if pace else None
        return default if value is None else value
    hours = pick("hours", options.hours)
    return {
        "interval_seconds": pick("interval_seconds", options.account_min_interval_seconds),
        "hours": hours.model_dump() if hours is not None else None,
        "max_groups": pick("max_groups", options.max_groups_per_account),
        "daily_posts": pick("daily_posts", options.daily_posts_per_account),
        "custom": pace is not None,
    }


def get_options(profile):
    return MailingOptions.model_validate({"name": profile.name, **profile.options})


async def imported_group_ids(db, profile_id):
    return set(await db.scalars(select(MailingImportReference.chat_id).where(
        MailingImportReference.profile_id == profile_id, MailingImportReference.status == "resolved",
        MailingImportReference.chat_id.is_not(None),
    ))) if profile_id is not None else set()


async def prepare_material(db, profile, coordinator, chat_ids):
    options = get_options(profile)
    # Готові матеріали бібліотеки не потребують вакансії й шаблону з каталогу: актуальність
    # підтверджується в самому матеріалі.
    library_mode = options.material_selection != "legacy"
    required = ("account_ids", "chat_ids", "scheduled_at") if library_mode else (
        "account_ids", "chat_ids", "vacancy_id", "template_id", "scheduled_at")
    missing = [field for field in required if not getattr(options, field)]
    if library_mode and not any(item.enabled for item in options.library_materials):
        missing.append("library_materials")
    if missing:
        return {
            "text": "", "scheduled_at": options.scheduled_at.isoformat() if options.scheduled_at else None,
            "media": None, "sources": [], "approval_token": None, "eligible": False, "reserve": [],
            "missing_fields": missing,
        }
    vacancy = await db.get(Vacancy, options.vacancy_id) if options.vacancy_id else None
    template = await db.get(PublicationTemplate, options.template_id) if options.template_id else None
    media_cache = {None: (None, True)}

    async def resolve_media(identity):
        if identity not in media_cache:
            item = await db.get(MailingMedia, identity)
            verified = bool(item and await asyncio.to_thread(available_media, item))
            media_cache[identity] = (item, verified)
        return media_cache[identity]

    def media_details(item):
        return {"id": item.id, "kind": item.kind, "sha256": item.sha256} if item else None
    at = utc_naive(options.scheduled_at)
    def render(record, selected_vacancy):
        try:
            return render_template(record.body, selected_vacancy) if record and selected_vacancy else ""
        except (HTTPException, KeyError, ValueError):
            return ""

    text = render(template, vacancy)
    overrides = {item.chat_id: item for item in options.chat_templates}
    imported_groups = await imported_group_ids(db, profile.id) if options.account_group_sources else set()
    targets = [
        (chat_id, utc_naive(options.group_schedule[chat_id]) if chat_id in options.group_schedule else at,
         overrides.get(chat_id))
        for chat_id in chat_ids
    ]
    targets.extend((item.chat_id, utc_naive(item.scheduled_at), item)
                   for item in options.extra_materials if item.chat_id in chat_ids)
    library = [item for item in options.library_materials if item.enabled]
    if options.material_selection == "single":
        library = [item for item in library if item.id == options.selected_material_id]
    library_vacancies = await library_vacancy_ids(db, [item.id for item in library]) if library_mode else {}
    shared_library_template = await db.scalar(select(PublicationTemplate).where(
        library_template_condition())) if library_mode else None
    campaign_chats = options.chat_ids
    if options.material_selection == "ab":
        campaign_chats = sorted(campaign_chats, key=lambda chat_id: hashlib.sha256(
            f"{profile.revision}:{chat_id}".encode(),
        ).digest())
    campaign_positions = {chat_id: index for index, chat_id in enumerate(campaign_chats)}
    language_rows = (await db.execute(select(
        MailingGroupLanguage.chat_id, group_language_expression(), MailingGroupLanguage.reason,
    ).where(MailingGroupLanguage.chat_id.in_(options.chat_ids)))).all()
    group_languages = {chat_id: language for chat_id, language, _ in language_rows}
    # Конкретна причина невизначеної мови: її показує симуляція замість загального «мову не визначено».
    language_reasons = {chat_id: reason for chat_id, _, reason in language_rows}
    language_positions = {}
    language_counts = {}
    by_language = {}
    if options.auto_publication_language:
        for chat_id in campaign_chats:
            language = group_languages.get(chat_id, "unknown")
            target_language = options.mixed_group_language if language == "mixed" else language
            if language == "unknown" and options.unknown_group_language != "reserve":
                target_language = options.unknown_group_language
            language_positions[chat_id] = (target_language, language_counts.get(target_language, 0))
            language_counts[target_language] = language_positions[chat_id][1] + 1
        for item in library:
            by_language.setdefault(material_language(item.language, item.text, item.media_id), []).append(item)
    shared_media, _ = await resolve_media(options.media_id)
    settings = await asyncio.to_thread(coordinator.get_settings)
    material_errors = []
    if len(options.chat_ids) + len(options.extra_materials) > options.max_publications:
        material_errors.append("campaign_publication_limit")
    if options.max_groups_per_account is None or options.daily_posts_per_account is None:
        # Запуск без явних лімітів на акаунт заборонено; збереження заготовки дозволене.
        material_errors.append("account_limits_missing")
    previews = []
    revisions = []
    choice_map = {}
    source_rows = await db.execute(select(
        TelegramChat, RecruitingSourcePolicy, MailingSourceApproval, TelegramSourcePermission,
        MailingExcludedGroup, MailingGroupCategory,
    ).select_from(TelegramChat)
        .outerjoin(RecruitingSourcePolicy, RecruitingSourcePolicy.telegram_chat_id == TelegramChat.telegram_chat_id)
        .outerjoin(MailingSourceApproval, MailingSourceApproval.chat_id == TelegramChat.telegram_chat_id)
        .outerjoin(TelegramSourcePermission, and_(
            TelegramSourcePermission.telegram_chat_id == TelegramChat.telegram_chat_id,
            TelegramSourcePermission.operation == "recruiting_publication",
        ))
        .outerjoin(MailingExcludedGroup, MailingExcludedGroup.chat_id == TelegramChat.telegram_chat_id)
        .outerjoin(MailingGroupCategory, MailingGroupCategory.chat_id == TelegramChat.telegram_chat_id)
        .where(TelegramChat.telegram_chat_id.in_(chat_ids)))
    sources = {row[0].telegram_chat_id: row for row in source_rows}
    forum_blocks = await forum_reasons(db, chat_ids)
    paces = {account: account_pace(options, account) for account in options.account_ids}
    async def evaluate(index, chat_id, scheduled, override):
        chat, policy, approval, permission, excluded, category = sources.get(chat_id, (None,) * 6)
        errors = list(material_errors)
        if scheduled <= utc_now():
            errors.append("schedule_past")
        # Робочий графік кампанії або власний графік акаунта; без власних графіків — як раніше для всієї кампанії.
        in_hours = {account for account, pace in paces.items() if fits_hours(pace["hours"], scheduled)}
        if not in_hours:
            errors.append("outside_campaign_hours")
        library_target = override is None and library_mode
        selected_template = await db.get(PublicationTemplate, override.template_id) if override else template
        if selected_template is None and not library_target:
            errors.append("template_unavailable")
        vacancy_id = override.vacancy_id if override and override.vacancy_id else options.vacancy_id
        selected_vacancy = await db.get(Vacancy, vacancy_id) if vacancy_id and vacancy_id != options.vacancy_id else vacancy
        # Матеріал без власного підтвердження, як і раніше, спирається на вакансію й шаблон кампанії.
        campaign_current = bool(selected_vacancy and selected_template and is_current_vacancy(selected_vacancy)
                                and selected_vacancy.valid_until >= scheduled.date())
        if library_target:
            # Актуальність перевіряється за матеріалом, вибраним нижче.
            vacancy_id, selected_vacancy = None, None
        elif selected_vacancy is None or not is_current_vacancy(selected_vacancy) or selected_vacancy.valid_until < scheduled.date():
            errors.append("vacancy_stale")
        selected_text = render(selected_template, selected_vacancy) if override else text
        text_format = (override.text_format if override else None) or options.text_format
        displayed, entities = format_mailing_text(selected_text, text_format)
        use_shared_media = override is None or isinstance(override, ChatTemplate) and override.use_shared_media
        media_id = options.media_id if use_shared_media else override.media_id
        chosen = None
        group_language = group_languages.get(chat_id, "unknown")
        target_language, position = language_positions.get(chat_id, (None, campaign_positions[chat_id]))
        if target_language == "unknown":
            errors.append("group_language_unknown")
        if override is None and options.material_selection != "legacy":
            candidates = library
            if target_language is not None:
                candidates = [] if target_language == "unknown" else (
                    by_language.get(target_language) or by_language.get("universal", [])
                )
            current = [item for item in candidates if material_current(item, scheduled.date())
                       or (item.verified_at is None and campaign_current)]
            if candidates and not current:
                errors.append("material_stale")
            elif not current or (options.material_selection == "ab" and len(current) < 2):
                errors.append("material_language_unavailable" if target_language else "library_material_unavailable")
            else:
                chosen = current[position % len(current)]
                if chosen.verified_at is not None:
                    vacancy_id = library_vacancies.get(chosen.id)
                    selected_template = shared_library_template
                else:
                    vacancy_id, selected_vacancy = options.vacancy_id, vacancy
                selected_text = chosen.text if chosen.text.strip() else ""
                media_id, text_format = chosen.media_id, "plain"
                displayed, entities = format_mailing_text(selected_text, text_format)
        publication_language = (material_language(chosen.language, chosen.text, chosen.media_id) if chosen
                                else detect_language(displayed) if override or options.material_selection == "legacy"
                                else "unknown")
        if target_language not in (None, "unknown") and (override or options.material_selection == "legacy"):
            if publication_language != target_language:
                errors.append("material_language_unavailable")
        media, media_verified = await resolve_media(media_id)
        if not media_verified:
            errors.append("media_unavailable")
        if ((not displayed.strip() and not (media and media.kind == "photo" and chosen))
                or len(displayed.encode("utf-16-le")) // 2 > (1024 if media_id else 4096)):
            errors.append("content_invalid")
        if excluded:
            errors.append("source_excluded")
        if category and category.category == "rejected":
            errors.append("source_rejected")
        elif policy and rules_forbid_ads(policy.rules) and not (category and category.manual and category.category == "verified"):
            errors.append("ads_forbidden")
        allowed = (
            chat and chat.chat_type in GROUPS and policy and approval and approval.enabled
            and approval.policy_updated_at == policy.updated_at and permission and permission.allowed
        )
        choices = []
        if not allowed:
            errors.append("source_not_approved")
        else:
            if chat_id in forum_blocks:
                # Форумна група без однозначної, відкритої й підтвердженої гілки вакансій — резерв.
                errors.append(forum_blocks[chat_id])
            if media and not getattr(approval, MEDIA_APPROVALS[media.kind]):
                errors.append("media_not_allowed")
            if not fits_hours(approval.hours, scheduled):
                errors.append("outside_source_hours")
            source_accounts = [account for account in options.account_ids if account in in_hours and (
                options.account_group_sources.get(account) != "imported" or chat_id in imported_groups)]
            choices = await account_choices(db, chat_id, source_accounts, scheduled, media.kind if media else None)
            if not choices:
                outside = [account for account in options.account_ids if account not in in_hours and (
                    options.account_group_sources.get(account) != "imported" or chat_id in imported_groups)]
                # Група має акаунт, але лише поза його власним робочим графіком — резерв із точною причиною.
                errors.append("account_hours" if in_hours and outside and await account_choices(
                    db, chat_id, outside, scheduled, media.kind if media else None) else "no_account")
            start, end = publication_day_bounds(scheduled, policy.timezone)
            count = await db.scalar(select(func.count()).select_from(PublicationPlan).where(
                PublicationPlan.chat_id == chat_id, PublicationPlan.status.in_(RESERVED_PLAN_STATES),
                PublicationPlan.scheduled_at >= start, PublicationPlan.scheduled_at < end,
            ))
            peers = [time for offset, (target_id, time, _) in enumerate(targets) if target_id == chat_id and offset != index]
            if count + sum(start <= time < end for time in peers) >= min(policy.max_posts_per_day, settings["maxPostsPerGroupPerDay"]):
                errors.append("daily_quota")
            interval = max(approval.min_interval_minutes * 60, options.min_interval_seconds)
            if (any(abs(time - scheduled) < timedelta(seconds=interval) for time in peers)
                    or not await respects_interval(db, chat_id, scheduled, interval)):
                errors.append("minimum_interval")
        if vacancy_id is not None and await db.scalar(select(PublicationPlan.id).where(
            PublicationPlan.chat_id == chat_id, PublicationPlan.vacancy_id == vacancy_id,
            PublicationPlan.status.in_(("planned", "processing", "published", "review")),
        ).limit(1)):
            errors.append("duplicate")
        preview = {"chat_id": chat_id, "title": chat.title if chat else None,
                         "text": selected_text, "template_id": selected_template.id if selected_template else None,
                         "display_text": displayed, "entities": entities, "text_format": text_format,
                         "vacancy_id": vacancy_id,
                         "scheduled_at": scheduled.replace(tzinfo=timezone.utc).isoformat(),
                         "media": media_details(media),
                         "library_material": {"id": chosen.id, "name": chosen.name, "format": chosen.format,
                                              "verified": chosen.verified_at is not None} if chosen else None,
                         "group_language": group_language, "material_language": publication_language,
                         "language_reason": (language_reasons.get(chat_id) or "language_not_analyzed")
                         if group_language == "unknown" else None,
                         "rules": policy.rules if policy else None, "eligible_account_ids": choices,
                         "errors": errors}
        revision = (chat_id, scheduled.isoformat(), approval.revision if approval else None, selected_text, text_format,
                          (vacancy_id, str(selected_vacancy.updated_at) if selected_vacancy
                           else (str(chosen.valid_until), str(chosen.verified_at)) if chosen else None),
                          None if selected_template is None else (selected_template.id, str(selected_template.updated_at)),
                          media_details(media), chosen.id if chosen else None, group_language, publication_language)
        return preview, revision, choices

    for index, (chat_id, scheduled, override) in enumerate(targets):
        preview, revision, choices = await evaluate(index, chat_id, scheduled, override)
        previews.append(preview)
        revisions.append(revision)
        choice_map.setdefault(chat_id, choices)
    previous = await previous_assignment(db, profile.id) if profile.id else {}
    restricted = set(await db.scalars(select(TelegramAccount.id).where(
        TelegramAccount.id.in_(options.account_ids),
        or_(account_restricted(TelegramAccount.id, utc_now()), antispam_blocked(TelegramAccount.id)),
    ))) if options.account_ids else set()
    blocked = {}
    for item in previews:
        reasons = [error for error in item["errors"] if error in GROUP_RESERVE]
        if reasons:
            blocked.setdefault(item["chat_id"], reasons[0])
    usable = {}
    for chat_id, choices in choice_map.items():
        if chat_id in blocked or not choices:
            continue
        if previous.get(chat_id) in restricted:
            # Групу обмеженого акаунта не передаємо іншому акаунту: вона чекає в резерві.
            blocked[chat_id] = "account_blocked"
            continue
        allowed = [account for account in choices if account not in restricted]
        if allowed:
            usable[chat_id] = allowed
        else:
            blocked[chat_id] = "account_blocked"
    assignment, reserve = assign_groups(
        [(item["chat_id"], item["scheduled_at"][:10]) for item in previews if item["chat_id"] not in blocked],
        usable, max_groups=options.max_groups_per_account, daily_posts=options.daily_posts_per_account,
        previous=previous, limits={account: (pace["max_groups"], pace["daily_posts"]) for account, pace in paces.items()},
    )
    reserve.update(blocked)
    for item in previews:
        item["assigned_account_id"] = assignment.get(item["chat_id"])
        item["reserve"] = reserve.get(item["chat_id"])
    # Спільний час старту — найраніший момент публікації, а не вимога публікувати все одночасно.
    # Групи кожного акаунта розподіляються з урахуванням інтервалів, робочих графіків і правил груп.
    automatic = [index for index, (chat_id, _, override) in enumerate(targets)
                 if chat_id not in options.group_schedule and not isinstance(override, ExtraMaterial)]
    moved = await spread_schedule(db, options, targets, previews, automatic, paces, sources,
                                  max_daily=settings["maxPostsPerGroupPerDay"])
    if moved:
        changed = {targets[index][0] for index in moved}
        for index, (chat_id, scheduled, override) in enumerate(targets):
            if chat_id not in changed:
                continue
            preview, revision, choices = await evaluate(index, chat_id, scheduled, override)
            preview["assigned_account_id"] = previews[index]["assigned_account_id"]
            preview["reserve"] = previews[index]["reserve"]
            if preview["assigned_account_id"] is not None and preview["assigned_account_id"] not in choices:
                preview["errors"].append("account_hours")
            previews[index], revisions[index] = preview, revision
    active = [item for item in previews if not item["reserve"]]
    by_account = {}
    for item in sorted(active, key=lambda source: source["scheduled_at"]):
        account_id = item["assigned_account_id"]
        seconds = paces[account_id]["interval_seconds"] if account_id in paces else 0
        if not seconds:
            continue
        gap = timedelta(seconds=seconds)
        scheduled = utc_naive(datetime.fromisoformat(item["scheduled_at"]))
        recent = by_account.setdefault(account_id, {})
        if (any(scheduled - at < gap for chat, at in recent.items() if chat != item["chat_id"])
                or not await respects_account_interval(db, account_id, item["chat_id"], scheduled, seconds)):
            item["errors"].append("account_minimum_interval")
        recent[item["chat_id"]] = scheduled
    proof = {"profile": profile.revision, "vacancy": str(vacancy.updated_at) if vacancy else None,
             "template": str(template.updated_at) if template else None, "text": text,
             "sources": revisions, "media": media_details(shared_media),
             "assignment": sorted(assignment.items()), "reserve": sorted(reserve.items())}
    token = hashlib.sha256(json.dumps(proof, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    for source, revision in zip(previews, revisions, strict=True):
        source["material_token"] = hashlib.sha256(json.dumps([profile.revision, revision]).encode()).hexdigest()
    return {
        "text": previews[0]["text"] if len(previews) == 1 else text,
        "scheduled_at": previews[0]["scheduled_at"] if len(previews) == 1 else at.replace(tzinfo=timezone.utc).isoformat(),
        "media": previews[0]["media"] if len(previews) == 1 else media_details(shared_media),
        "sources": previews, "approval_token": token,
        "eligible": bool(active) and all(not item["errors"] for item in active),
        # Межі розподілу публікацій у часі: від першої до останньої запланованої.
        "schedule_start": min((item["scheduled_at"] for item in active), default=None),
        "schedule_end": max((item["scheduled_at"] for item in active), default=None),
        "reserve": [{"chat_id": chat_id, "reason": reason} for chat_id, reason in reserve.items()],
    }


async def create_mailing_run(db, profile, preview, confirm_recruiters):
    options = get_options(profile)
    now = utc_now()
    snapshot = {**options.model_dump(mode="json", exclude={"library_materials"}),
                "confirmed_recruiters": confirm_recruiters}
    run = MailingRun(profile_id=profile.id, revision=profile.revision, snapshot=snapshot,
                     status="running", dry_run=options.dry_run, created_at=now)
    db.add(run)
    await db.flush()
    db.add_all(MailingRunAccount(run_id=run.id, account_id=account) for account in options.account_ids)
    used = {source["library_material"]["id"] for source in preview["sources"]
            if source.get("library_material") and source["library_material"]["verified"] and not source.get("reserve")}
    backing, shared_template = {}, None
    if used:
        # Службові вакансії й шаблон гарантують ті самі перевірки диспетчера, що й для каталогу.
        backing = await sync_library_vacancies(db, [item for item in options.library_materials if item.id in used], now)
        shared_template = await library_template(db, now)
    drafts = {}
    pinned = {}
    for material in preview["sources"]:
        chat_id = material["chat_id"]
        if chat_id not in pinned:
            pinned[chat_id] = (material.get("assigned_account_id"), material.get("reserve"))
            db.add(MailingAssignment(run_id=run.id, chat_id=chat_id, account_id=material.get("assigned_account_id"),
                                     reserve_reason=material.get("reserve"), created_at=now))
        if material.get("reserve"):
            continue
        at = utc_naive(datetime.fromisoformat(material["scheduled_at"]))
        if material.get("library_material") and material["library_material"]["verified"]:
            vacancy, template = backing[material["library_material"]["id"]], shared_template
            if vacancy.status != "verified" or vacancy.valid_until < at.date():
                raise HTTPException(409, "Актуальність матеріалу змінилася. Повторіть симуляцію")
        else:
            vacancy = await db.get(Vacancy, material["vacancy_id"])
            template = await db.get(PublicationTemplate, material["template_id"])
        draft_key = (vacancy.id, template.id, material["text"])
        if draft_key not in drafts:
            draft = PublicationDraft(vacancy_id=vacancy.id, vacancy_updated_at=vacancy.updated_at,
                                     template_id=template.id, text=material["text"], created_at=now)
            db.add(draft)
            await db.flush()
            drafts[draft_key] = draft.id
        policy = await db.get(RecruitingSourcePolicy, chat_id)
        approval = await db.get(MailingSourceApproval, chat_id)
        plan_id = await db.scalar(insert(PublicationPlan).values(
            draft_id=drafts[draft_key], vacancy_id=vacancy.id, chat_id=chat_id, scheduled_at=at,
            policy_updated_at=policy.updated_at, reviewed_at=now, status="planned", dry_run=options.dry_run,
        ).on_conflict_do_nothing().returning(PublicationPlan.id))
        if plan_id is None:
            raise HTTPException(409, "Вакансія вже запланована або опублікована в групі")
        attachment = material["media"]
        db.add(MailingSlot(plan_id=plan_id, run_id=run.id, source_revision=approval.revision,
                           template_updated_at=template.updated_at, media_id=attachment["id"] if attachment else None,
                           media_sha256=attachment["sha256"] if attachment else None,
                           text_format=material["text_format"],
                           expires_at=at + timedelta(minutes=options.grace_minutes)))
        library_material = material["library_material"]
        language_recorded = material["group_language"] != "unknown" or material["material_language"] != "unknown"
        if library_material or language_recorded:
            await db.flush()
        if language_recorded:
            db.add(MailingPublicationLanguage(plan_id=plan_id, group_language=material["group_language"],
                                              material_language=material["material_language"]))
        if library_material:
            db.add(MailingPublicationMaterial(
                plan_id=plan_id, material_id=library_material["id"], name=library_material["name"],
                body=material["text"], format=library_material["format"], media_id=attachment["id"] if attachment else None,
            ))
    await db.commit()
    return run
