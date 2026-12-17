"""Акаунти → Масове оформлення профілів.

Процес: вибір акаунтів -> попередній перегляд (актуальний профіль читається з Telegram через чинну сесію)
-> «Застосувати до N акаунтів» (одне завдання) -> перевірка повторним читанням -> за потреби «Відновити».

- Кожне поле має власний прапорець зміни; спочатку всі вимкнені. Порожнє значення нічого не стирає,
  очищення вмикається окремо. Username, номер, приватність і наявні фото не змінюються.
- Посилання на канал записується як URL у BIO окремим рядком без повторів. Прикріплення особистого каналу
  в профілі Telegram — окрема функція, яку ця операція не виконує.
- Довжина перевіряється для кожного акаунта за обмеженнями Telegram; текст ніколи не обрізається.
- Знімок змінюваних полів зберігається до зміни. Відновлення не перезаписує пізніших правок.
"""
import asyncio
import hashlib
import re
import struct
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from account_operations import (
    AccountOperationItem, AccountOperationJob, add_job_routes, create_job, job_view, record_event, set_item, utc_now,
)
from account_operations_models import AccountProfileCache, ProfileTemplate
from sqlalchemy.dialects.sqlite import insert
from models import TelegramAccount

ABOUT_LIMIT, PREMIUM_ABOUT_LIMIT, NAME_LIMIT = 70, 140, 64
PHOTO_LIMIT, PHOTO_MIN_SIDE = 5 * 1024 * 1024, 160
PHOTO_DIR = Path(__file__).resolve().parent.parent / "data" / "profile_photos"
CHANNEL_URL = re.compile(r"https://t\.me/(?:[A-Za-z][A-Za-z0-9_]{3,31}|\+[A-Za-z0-9_-]{8,64})/?", re.ASCII)
CHANNEL_INPUT = re.compile(r"(?:(?:https?://)?(?:www\.)?t\.me/|@)?([A-Za-z][A-Za-z0-9_]{3,31}|\+[A-Za-z0-9_-]{8,64})/?",
                           re.ASCII | re.IGNORECASE)
FIELDS = ("first_name", "last_name", "about")
LABELS = {
    "about_too_long": "Опис довший за обмеження Telegram", "first_name_required": "Ім'я в Telegram не може бути порожнім",
    "name_too_long": "Ім'я або прізвище довше за 64 символи", "old_link_missing": "Стару адресу не знайдено в описі",
    "no_changes": "Змін немає", "invalid": "Є помилки перевірки", "profile_changed": "Профіль змінився після перегляду",
    "verify_mismatch": "Повторне читання не підтвердило зміну", "photo_rejected": "Telegram відхилив фото",
    "photo_missing": "Файл фото недоступний", "about_rejected": "Telegram відхилив опис",
    "first_name_invalid": "Telegram відхилив ім'я", "later_edit": "Поле змінено пізніше — не відновлюється",
    "nothing_to_restore": "Нічого відновлювати", "photo_gone": "Додане фото вже видалено",
}


def utf16_len(text):
    return len(text.encode("utf-16-le")) // 2


def fingerprint(profile):
    raw = "\x1f".join((profile["first_name"], profile["last_name"], profile["about"], str(profile["photo_id"])))
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def profile_dict(profile):
    return {"first_name": profile.first_name, "last_name": profile.last_name, "about": profile.about,
            "username": profile.username, "premium": profile.premium, "photo_id": profile.photo_id}


def check_url(value):
    """https://t.me/назва, t.me/назва або @назва -> https://t.me/назва; інше відхиляється."""
    value = (value or "").strip() or None
    if value is None:
        return None
    match = CHANNEL_INPUT.fullmatch(value)
    if not match or (value.startswith("@") and match.group(1).startswith("+")):
        raise ValueError("Посилання має мати вигляд https://t.me/назва_каналу, t.me/назва_каналу або @назва_каналу")
    return f"https://t.me/{match.group(1)}"


class Exception_(BaseModel):
    model_config = ConfigDict(extra="forbid")
    skip: StrictBool = False
    about: str | None = Field(None, max_length=400)
    first_name: str | None = Field(None, max_length=200)
    last_name: str | None = Field(None, max_length=200)


class ProfileSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["replace", "append", "link_only"] = "replace"
    change_about: StrictBool = False
    about: str = Field("", max_length=400)
    clear_about: StrictBool = False
    channel_url: str | None = Field(None, max_length=200)
    # Додати посилання окремим рядком у кінці BIO (режими «Замінити» й «Додати»).
    link_append: StrictBool = True
    old_url: str | None = Field(None, max_length=200)
    change_first_name: StrictBool = False
    first_name: str = Field("", max_length=200)
    change_last_name: StrictBool = False
    last_name: str = Field("", max_length=200)
    clear_last_name: StrictBool = False
    change_photo: StrictBool = False
    photo_id: str | None = Field(None, pattern=r"^[0-9a-f]{64}$")
    exceptions: dict[int, Exception_] = Field(default_factory=dict)

    @field_validator("channel_url", "old_url")
    @classmethod
    def url(cls, value):
        return check_url(value)


def join_lines(*parts):
    return "\n".join(part for part in parts if part)


def compose_about(spec, before, override=None):
    """Новий опис або (None, причина). Ніколи не обрізає текст і не дублює посилання."""
    text = (override if override is not None else spec.about).strip()
    url = spec.channel_url
    if spec.mode != "link_only" and not spec.link_append:
        url = None
    if spec.mode == "link_only":
        if not url or not spec.old_url:
            return None, "no_changes"
        if spec.old_url in before:
            return before.replace(spec.old_url, url), None
        return None, "no_changes" if url in before else "old_link_missing"
    if spec.mode == "append":
        additions = [part for part in (text, url) if part and part not in before]
        if text and url and url in text:
            additions = [part for part in additions if part != url]
        return (join_lines(before.rstrip(), *additions), None) if additions else (None, "no_changes")
    if not text and not url:
        return ("", None) if spec.clear_about and before else (None, "no_changes")
    after = text if (url is None or url in text) else join_lines(text, url)
    return after, None


def plan_changes(spec, profile, account_id):
    """{"changes": {поле: {"before", "after"}}, "problems": [...], "notes": [...]} для одного акаунта."""
    exception = spec.exceptions.get(account_id) or Exception_()
    changes, problems, notes = {}, [], []
    if exception.skip:
        return {"changes": {}, "problems": [], "notes": ["Акаунт виключено індивідуально"], "skip": True}
    if spec.change_about:
        after, reason = compose_about(spec, profile["about"], exception.about)
        limit = PREMIUM_ABOUT_LIMIT if profile["premium"] else ABOUT_LIMIT
        if reason == "old_link_missing":
            problems.append({"field": "about", "code": reason})
        elif reason:
            notes.append("Опис уже відповідає вибраному — змін немає")
        elif after != profile["about"]:
            if utf16_len(after) > limit:
                problems.append({"field": "about", "code": "about_too_long", "length": utf16_len(after),
                                 "limit": limit})
            changes["about"] = {"before": profile["about"], "after": after}
    for field, flag, clear in (("first_name", spec.change_first_name, False),
                               ("last_name", spec.change_last_name, spec.clear_last_name)):
        if not flag:
            continue
        value = (getattr(exception, field) if getattr(exception, field) is not None else getattr(spec, field)).strip()
        if not value and not clear:
            # Порожнє значення ніколи не стирає наявне (ім'я в Telegram і не може бути порожнім).
            notes.append("Порожнє ім'я не змінюється" if field == "first_name"
                         else "Порожнє прізвище нічого не стирає: очищення вимкнено")
            continue
        if utf16_len(value) > NAME_LIMIT:
            problems.append({"field": field, "code": "name_too_long", "length": utf16_len(value), "limit": NAME_LIMIT})
        if value != profile[field]:
            changes[field] = {"before": profile[field], "after": value}
    if spec.change_photo and spec.photo_id:
        changes["photo"] = {"before": profile["photo_id"], "after": spec.photo_id}
    return {"changes": changes, "problems": problems, "notes": notes, "skip": False}


def image_size(data):
    """(вид, ширина, висота) для JPEG/PNG або None."""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        width, height = struct.unpack(">II", data[16:24])
        return "png", width, height
    if data[:3] == b"\xff\xd8\xff":
        position = 2
        while position + 9 < len(data):
            if data[position] != 0xFF:
                return None
            marker = data[position + 1]
            length = struct.unpack(">H", data[position + 2:position + 4])[0]
            if marker in (0xC0, 0xC1, 0xC2):
                height, width = struct.unpack(">HH", data[position + 5:position + 9])
                return "jpeg", width, height
            position += 2 + length
    return None


def photo_path(photo_id):
    for suffix in ("jpg", "png"):
        path = PHOTO_DIR / f"{photo_id}.{suffix}"
        if path.is_file():
            return path
    return None


class PreviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_ids: list[Annotated[int, Field(gt=0)]] = Field(min_length=1, max_length=500)
    spec: ProfileSpec
    request_key: str | None = Field(None, min_length=8, max_length=64)

    @field_validator("account_ids")
    @classmethod
    def unique(cls, value):
        if len(set(value)) != len(value):
            raise ValueError("Акаунти повторюються")
        return value


class ApplyInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: StrictBool = False
    request_key: str | None = Field(None, min_length=8, max_length=64)


class TemplateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=100)
    about: str = Field("", max_length=400)
    channel_url: str | None = Field(None, max_length=200)
    first_name: str | None = Field(None, max_length=200)
    last_name: str | None = Field(None, max_length=200)
    photo_id: str | None = Field(None, pattern=r"^[0-9a-f]{64}$")
    mode: Literal["replace", "append", "link_only"] = "replace"
    link_append: StrictBool = True

    @field_validator("channel_url")
    @classmethod
    def url(cls, value):
        return check_url(value)


class AccountsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_ids: list[Annotated[int, Field(gt=0)]] = Field(min_length=1, max_length=500)
    request_key: str | None = Field(None, min_length=8, max_length=64)


class RestoreInput(ApplyInput):
    account_ids: list[Annotated[int, Field(gt=0)]] | None = Field(None, max_length=500)


class ExcludeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    excluded: StrictBool


def template_view(row):
    return {"id": row.id, "name": row.name, "about": row.about, "channel_url": row.channel_url,
            "first_name": row.first_name, "last_name": row.last_name, "photo_id": row.photo_id,
            "mode": row.mode or "replace", "link_append": True if row.link_append is None else row.link_append,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None}


async def remember(sessions, account_id, profile):
    """Кеш останнього прочитаного профілю для таблиці вибору й живого перегляду."""
    values = {"first_name": profile["first_name"] or "", "last_name": profile["last_name"] or "",
              "about": profile["about"] or "", "username": profile["username"], "premium": bool(profile["premium"]),
              "photo_id": profile["photo_id"], "read_at": utc_now()}
    async with sessions() as db:
        await db.execute(insert(AccountProfileCache).values(account_id=account_id, **values)
                         .on_conflict_do_update(index_elements=["account_id"], set_=values))
        await db.commit()


async def phone_of(db, account_id):
    account = await db.get(TelegramAccount, account_id)
    return account.phone if account else None


async def photo_already_added(db, account_id, sha256, current_photo_id):
    """Те саме фото вже додано цією операцією раніше й воно досі головне: повтор не дублює фото."""
    if current_photo_id is None:
        return False
    rows = await db.scalars(select(AccountOperationItem).join(AccountOperationJob).where(
        AccountOperationJob.module == "profile", AccountOperationItem.account_id == account_id,
        AccountOperationItem.status.in_(("done", "failed"))))
    return any((row.data.get("result") or {}).get("photo_sha256") == sha256
               and (row.data.get("result") or {}).get("photo_id") == current_photo_id for row in rows)


def profile_handlers(adapter):
    async def preview(sessions, job_id, item_id):
        async with sessions() as db:
            item = await db.get(AccountOperationItem, item_id)
            job = await db.get(AccountOperationJob, job_id)
            phone = await phone_of(db, item.account_id)
            spec = ProfileSpec.model_validate(job.payload["spec"])
        profile = profile_dict(await adapter.read_own_profile(phone))
        await remember(sessions, item.account_id, profile)
        plan = plan_changes(spec, profile, item.account_id)
        async with sessions() as db:
            item = await db.get(AccountOperationItem, item_id)
            if "photo" in plan["changes"] and await photo_already_added(db, item.account_id, spec.photo_id,
                                                                        profile["photo_id"]):
                plan["changes"].pop("photo")
                plan["notes"].append("Це фото вже додано попереднім оформленням — повторно не додається")
            status, reason = ("skipped", "no_changes") if not plan["changes"] or plan["skip"] else (
                ("failed", "invalid") if plan["problems"] else ("ready", None))
            if plan["problems"] and not plan["changes"]:
                status, reason = "failed", plan["problems"][0]["code"]
            await set_item(db, item, status, reason, profile=profile, fingerprint=fingerprint(profile), **plan)
            await db.commit()

    async def apply(sessions, job_id, item_id):
        async with sessions() as db:
            item = await db.get(AccountOperationItem, item_id)
            phone = await phone_of(db, item.account_id)
            data = dict(item.data)
        current = profile_dict(await adapter.read_own_profile(phone))
        if fingerprint(current) != data["fingerprint"]:
            async with sessions() as db:
                item = await db.get(AccountOperationItem, item_id)
                await set_item(db, item, "needs_preview", "profile_changed", current=current)
                await record_event(db, job_id, "profile_changed", item_id)
                await db.commit()
            return
        changes = data["changes"]
        snapshot = {field: changes[field]["before"] for field in changes}
        async with sessions() as db:  # знімок фіксується до першої зміни
            item = await db.get(AccountOperationItem, item_id)
            await set_item(db, item, "running", None, snapshot=snapshot)
            await db.commit()
        text = {field: changes[field]["after"] for field in FIELDS if field in changes}
        result, failure = {}, None
        if text:
            try:
                await adapter.update_own_profile(phone, **text)
                result["text_applied"] = sorted(text)
            except adapter.ProfileRejected as error:
                failure = error.reason
        if "photo" in changes and failure is None:
            path = photo_path(changes["photo"]["after"])
            if path is None:
                failure = "photo_missing"
            else:
                try:
                    result["photo_id"] = await adapter.add_profile_photo(phone, str(path))
                    result["photo_sha256"] = changes["photo"]["after"]
                except adapter.ProfileRejected as error:
                    failure = error.reason
        after = profile_dict(await adapter.read_own_profile(phone))
        await remember(sessions, item.account_id, after)
        mismatched = [field for field in text if field in result.get("text_applied", ()) and after[field] != text[field]]
        if "photo_id" in result and after["photo_id"] != result["photo_id"]:
            mismatched.append("photo")
        async with sessions() as db:
            item = await db.get(AccountOperationItem, item_id)
            status = "done" if failure is None and not mismatched else "failed"
            reason = failure or ("verify_mismatch" if mismatched else None)
            await set_item(db, item, status, reason, result=result, verified=after, mismatched=mismatched,
                           partial=bool(result) and status == "failed")
            await record_event(db, job_id, "item_done" if status == "done" else "item_failed", item_id,
                               reason=reason, fields=sorted(changes))
            await db.commit()

    async def handle(sessions, job_id, item_id, phase):
        await (preview if phase == "previewing" else apply)(sessions, job_id, item_id)

    async def restore_preview(sessions, job_id, item_id):
        async with sessions() as db:
            item = await db.get(AccountOperationItem, item_id)
            phone = await phone_of(db, item.account_id)
            source = await db.get(AccountOperationItem, item.data["source_item_id"])
            source_data = dict(source.data)
        current = profile_dict(await adapter.read_own_profile(phone))
        await remember(sessions, item.account_id, current)
        snapshot, applied = source_data.get("snapshot", {}), source_data.get("changes", {})
        changes, conflicts, notes = {}, [], []
        for field in FIELDS:
            if field not in snapshot:
                continue
            if current[field] == applied[field]["after"]:
                if current[field] != snapshot[field]:
                    changes[field] = {"before": current[field], "after": snapshot[field]}
            else:
                conflicts.append({"field": field, "code": "later_edit"})
        photo_id = (source_data.get("result") or {}).get("photo_id")
        if photo_id:
            if await adapter.has_profile_photo(phone, photo_id):
                changes["photo"] = {"before": photo_id, "after": None}
            else:
                notes.append("Додане фото вже видалено — відновлювати нічого")
        if "first_name" in changes and not changes["first_name"]["after"]:
            conflicts.append({"field": "first_name", "code": "first_name_required"})
            changes.pop("first_name")
        async with sessions() as db:
            item = await db.get(AccountOperationItem, item_id)
            status, reason = ("ready", None) if changes else ("conflict" if conflicts else "skipped",
                                                              "later_edit" if conflicts else "nothing_to_restore")
            await set_item(db, item, status, reason, profile=current, fingerprint=fingerprint(current),
                           changes=changes, problems=conflicts, notes=notes)
            await db.commit()

    async def restore_apply(sessions, job_id, item_id):
        async with sessions() as db:
            item = await db.get(AccountOperationItem, item_id)
            phone = await phone_of(db, item.account_id)
            data = dict(item.data)
        current = profile_dict(await adapter.read_own_profile(phone))
        if fingerprint(current) != data["fingerprint"]:
            async with sessions() as db:
                item = await db.get(AccountOperationItem, item_id)
                await set_item(db, item, "needs_preview", "profile_changed", current=current)
                await db.commit()
            return
        changes, failure, result = data["changes"], None, {}
        text = {field: changes[field]["after"] for field in FIELDS if field in changes}
        if text:
            try:
                await adapter.update_own_profile(phone, **text)
                result["text_applied"] = sorted(text)
            except adapter.ProfileRejected as error:
                failure = error.reason
        if "photo" in changes and failure is None:
            result["photo_removed"] = await adapter.remove_added_photo(phone, changes["photo"]["before"])
        after = profile_dict(await adapter.read_own_profile(phone))
        await remember(sessions, item.account_id, after)
        mismatched = [field for field in text if after[field] != text[field]]
        async with sessions() as db:
            item = await db.get(AccountOperationItem, item_id)
            status = "done" if failure is None and not mismatched else "failed"
            await set_item(db, item, status, failure or ("verify_mismatch" if mismatched else None),
                           result=result, verified=after, mismatched=mismatched)
            await db.commit()

    async def handle_restore(sessions, job_id, item_id, phase):
        await (restore_preview if phase == "previewing" else restore_apply)(sessions, job_id, item_id)

    async def handle_read(sessions, job_id, item_id, phase):
        """Лише читання профілю для таблиці вибору: нічого не змінює."""
        async with sessions() as db:
            item = await db.get(AccountOperationItem, item_id)
            phone = await phone_of(db, item.account_id)
        profile = profile_dict(await adapter.read_own_profile(phone))
        await remember(sessions, item.account_id, profile)
        async with sessions() as db:
            item = await db.get(AccountOperationItem, item_id)
            await set_item(db, item, "done", None, profile=profile)
            await db.commit()

    return handle, handle_restore, handle_read


def account_profiles_router(get_db, runner, adapter=None):
    if adapter is None:
        import telegram_account_ops as adapter
    router = APIRouter(prefix="/api/account-profiles")
    DB = Annotated[AsyncSession, Depends(get_db)]
    handle, handle_restore, handle_read = profile_handlers(adapter)
    runner.register("profile", handle)
    runner.register("profile_restore", handle_restore)
    runner.register("profile_read", handle_read)
    required_job, view = add_job_routes(router, ("profile", "profile_restore", "profile_read"), runner, DB)

    @router.get("/cache")
    async def cache(db: DB):
        rows = await db.scalars(select(AccountProfileCache))
        return {str(row.account_id): {"first_name": row.first_name, "last_name": row.last_name, "about": row.about,
                                      "username": row.username, "premium": row.premium, "photo_id": row.photo_id,
                                      "read_at": row.read_at.isoformat() + "Z"} for row in rows}

    @router.post("/read", status_code=201)
    async def read(data: AccountsInput, db: DB):
        """Прочитати поточні профілі вибраних акаунтів з Telegram (лише читання, по черзі)."""
        accounts = {row.id: row for row in await db.scalars(
            select(TelegramAccount).where(TelegramAccount.id.in_(data.account_ids)))}
        if missing := [account_id for account_id in data.account_ids if account_id not in accounts]:
            raise HTTPException(422, f"Акаунти не знайдено: {', '.join(map(str, missing))}")
        job, created = await create_job(
            db, "profile_read", title=f"Читання профілів: {len(data.account_ids)} акаунтів", status="running",
            payload={"account_ids": data.account_ids}, request_key=data.request_key,
            items=[(account_id, account_id, {"name": accounts[account_id].name}) for account_id in data.account_ids])
        if created:
            runner.spawn(job.id, "profile_read")
        return await view(db, job)

    @router.post("/jobs/{job_id}/items/{item_id}/exclude")
    async def exclude(job_id: int, item_id: int, data: ExcludeInput, db: DB):
        """Виключити рядок перегляду із застосування (або повернути) до натискання «Застосувати»."""
        job = await required_job(db, job_id)
        item = await db.get(AccountOperationItem, item_id)
        if item is None or item.job_id != job.id:
            raise HTTPException(404, "Рядок не знайдено")
        if job.status != "ready":
            raise HTTPException(409, "Виключати можна лише до застосування")
        if data.excluded and item.status == "ready":
            await set_item(db, item, "skipped", "excluded")
        elif not data.excluded and item.status == "skipped" and item.reason == "excluded":
            await set_item(db, item, "ready", None)
        else:
            raise HTTPException(409, "Цей рядок не можна змінити")
        await record_event(db, job.id, "excluded" if data.excluded else "included", item.id)
        await db.commit()
        return await view(db, job)

    @router.get("/history")
    async def history(db: DB, limit: Annotated[int, Query(ge=1, le=50)] = 20):
        """Застосовані оформлення й відновлення: що було, що стало, стан кожного акаунта."""
        jobs = list(await db.scalars(select(AccountOperationJob).where(
            AccountOperationJob.module.in_(("profile", "profile_restore"))).order_by(AccountOperationJob.id.desc())
            .limit(limit * 3)))
        jobs = [job for job in jobs if job.module == "profile_restore" or job.payload.get("applied")][:limit]
        result = []
        for job in jobs:
            items = list(await db.scalars(select(AccountOperationItem).where(
                AccountOperationItem.job_id == job.id).order_by(AccountOperationItem.position)))
            rows = [{"item_id": item.id, "account_id": item.account_id, "name": item.data.get("name"),
                     "status": item.status, "reason": item.reason,
                     "changes": item.data.get("changes") or {}, "applied": bool(item.data.get("result")),
                     "restorable": job.module == "profile" and bool(item.data.get("snapshot"))
                     and bool(item.data.get("result"))} for item in items]
            result.append({**job_view(job), "rows": rows})
        return result

    @router.get("/limits")
    async def limits():
        return {"about": ABOUT_LIMIT, "about_premium": PREMIUM_ABOUT_LIMIT, "name": NAME_LIMIT,
                "photo_bytes": PHOTO_LIMIT, "photo_min_side": PHOTO_MIN_SIDE, "labels": LABELS,
                "channel_url_example": "https://t.me/vocation_euu"}

    @router.post("/preview", status_code=201)
    async def preview(data: PreviewInput, db: DB):
        accounts = {row.id: row for row in await db.scalars(
            select(TelegramAccount).where(TelegramAccount.id.in_(data.account_ids)))}
        missing = [account_id for account_id in data.account_ids if account_id not in accounts]
        if missing:
            raise HTTPException(422, f"Акаунти не знайдено: {', '.join(map(str, missing))}")
        spec = data.spec
        if not (spec.change_about or spec.change_first_name or spec.change_last_name or spec.change_photo):
            raise HTTPException(422, "Увімкніть зміну хоча б одного поля")
        if spec.change_about and spec.mode == "link_only" and not (spec.old_url and spec.channel_url):
            raise HTTPException(422, "Для зміни лише посилання вкажіть стару й нову адресу")
        if spec.change_photo and (not spec.photo_id or photo_path(spec.photo_id) is None):
            raise HTTPException(422, "Завантажте фото для аватара")
        unknown = [key for key in spec.exceptions if key not in accounts]
        if unknown:
            raise HTTPException(422, "Виняток вказано для акаунта поза вибором")
        title = f"Оформлення профілів: {len(data.account_ids)} акаунтів"
        job, created = await create_job(
            db, "profile", title=title, payload={"spec": spec.model_dump(mode="json"), "account_ids": data.account_ids},
            items=[(account_id, account_id, {"name": accounts[account_id].name}) for account_id in data.account_ids],
            request_key=data.request_key)
        if created:
            runner.spawn(job.id, "profile")
        return await view(db, job)

    @router.post("/jobs/{job_id}/apply")
    async def apply(job_id: int, data: ApplyInput, db: DB):
        job = await required_job(db, job_id)
        if not data.confirm:
            raise HTTPException(422, "Підтвердьте застосування змін")
        if job.status in ("running", "completed", "stopped") and job.payload.get("applied"):
            return await view(db, job)  # повторний клік не запускає друге застосування
        if job.status != "ready":
            raise HTTPException(409, "Спершу дочекайтеся завершення попереднього перегляду")
        ready = list(await db.scalars(select(AccountOperationItem).where(
            AccountOperationItem.job_id == job.id, AccountOperationItem.status == "ready")))
        if not ready:
            raise HTTPException(409, "Немає акаунтів зі змінами без помилок")
        for item in ready:
            item.status, item.updated_at = "pending", utc_now()
        job.payload = {**job.payload, "applied": True, "apply_count": len(ready)}
        job.status, job.reason, job.updated_at = "running", None, utc_now()
        await record_event(db, job.id, "apply", items=len(ready))
        await db.commit()
        runner.spawn(job.id, job.module)
        return await view(db, job)

    @router.post("/jobs/{job_id}/restore", status_code=201)
    async def restore(job_id: int, data: RestoreInput, db: DB):
        """Створює перегляд відновлення: показує «Було → Стане» і конфлікти з пізнішими правками."""
        source = await required_job(db, job_id)
        if source.module != "profile":
            raise HTTPException(409, "Відновити можна лише застосоване оформлення")
        done = list(await db.scalars(select(AccountOperationItem).where(
            AccountOperationItem.job_id == source.id,
            AccountOperationItem.status.in_(("done", "failed")),
        ).order_by(AccountOperationItem.position)))
        done = [item for item in done if item.data.get("snapshot") and item.data.get("result")
                and (data.account_ids is None or item.account_id in data.account_ids)]
        if not done:
            raise HTTPException(409, "Немає застосованих змін для відновлення")
        job, created = await create_job(
            db, "profile_restore", title=f"Відновлення профілів після завдання №{source.id}",
            payload={"source_job_id": source.id}, source_job_id=source.id, request_key=data.request_key,
            items=[(item.account_id, item.account_id, {"name": item.data.get("name"), "source_item_id": item.id})
                   for item in done])
        if created:
            runner.spawn(job.id, "profile_restore")
        return await view(db, job)

    # ---------------------------------------------------------------- фото й шаблони

    @router.post("/photos", status_code=201)
    async def upload_photo(request: Request):
        body = await request.body()
        if not body:
            raise HTTPException(422, "Файл порожній")
        if len(body) > PHOTO_LIMIT:
            raise HTTPException(413, "Фото більше за 5 МБ")
        size = image_size(body)
        if size is None:
            raise HTTPException(415, "Підтримуються лише JPEG і PNG")
        kind, width, height = size
        if min(width, height) < PHOTO_MIN_SIDE:
            raise HTTPException(422, f"Фото замале: потрібно щонайменше {PHOTO_MIN_SIDE}×{PHOTO_MIN_SIDE} пікселів")
        digest = hashlib.sha256(body).hexdigest()
        PHOTO_DIR.mkdir(parents=True, exist_ok=True)
        path = PHOTO_DIR / f"{digest}.{'png' if kind == 'png' else 'jpg'}"
        if not path.exists():
            await asyncio.to_thread(path.write_bytes, body)
        return {"id": digest, "kind": kind, "bytes": len(body), "width": width, "height": height}

    @router.get("/photos/{photo_id}")
    async def photo(photo_id: str):
        if not re.fullmatch(r"[0-9a-f]{64}", photo_id) or (path := photo_path(photo_id)) is None:
            raise HTTPException(404, "Фото не знайдено")
        return FileResponse(path, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @router.get("/templates")
    async def templates(db: DB):
        rows = await db.scalars(select(ProfileTemplate).order_by(ProfileTemplate.name))
        return [template_view(row) for row in rows]

    def template_values(data):
        return {"name": data.name.strip(), "about": data.about, "channel_url": data.channel_url,
                "first_name": (data.first_name or "").strip() or None, "last_name": (data.last_name or "").strip() or None,
                "photo_id": data.photo_id, "mode": data.mode, "link_append": data.link_append, "updated_at": utc_now()}

    @router.post("/templates", status_code=201)
    async def create_template(data: TemplateInput, db: DB):
        row = ProfileTemplate(**template_values(data))
        db.add(row)
        try:
            await db.commit()
        except IntegrityError:
            raise HTTPException(409, "Шаблон з такою назвою вже є") from None
        return template_view(row)

    @router.put("/templates/{template_id}")
    async def update_template(template_id: int, data: TemplateInput, db: DB):
        row = await db.get(ProfileTemplate, template_id)
        if row is None:
            raise HTTPException(404, "Шаблон не знайдено")
        for key, value in template_values(data).items():
            setattr(row, key, value)
        try:
            await db.commit()
        except IntegrityError:
            raise HTTPException(409, "Шаблон з такою назвою вже є") from None
        return template_view(row)

    @router.delete("/templates/{template_id}", status_code=204)
    async def delete_template(template_id: int, db: DB):
        row = await db.get(ProfileTemplate, template_id)
        if row is None:
            raise HTTPException(404, "Шаблон не знайдено")
        await db.delete(row)
        await db.commit()
        return Response(status_code=204)

    return router
