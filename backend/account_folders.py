"""Папки акаунтів Telegram: лише впорядкування списку.

Папка не змінює права, сесії, членство в групах, кампанії чи завдання акаунта. Видалення папки
повертає її акаунти до розділу «Без папки», самі акаунти не видаляються.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from models import TelegramAccount, TelegramAccountFolder, TelegramAccountFolderMember
from parser_service import write_transaction
from vacancy_api import utc_now


class FolderInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=60)

    @field_validator("name")
    @classmethod
    def clean(cls, value):
        value = " ".join(value.split())
        if not value:
            raise ValueError("Вкажіть назву папки")
        return value


class MoveInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_ids: list[int] = Field(min_length=1, max_length=500)
    folder_id: int | None = None


async def folder_list(db):
    counts = dict((await db.execute(select(TelegramAccountFolderMember.folder_id, func.count()).group_by(
        TelegramAccountFolderMember.folder_id))).all())
    total = await db.scalar(select(func.count()).select_from(TelegramAccount))
    placed = sum(counts.values())
    folders = [{"id": row.id, "name": row.name, "count": counts.get(row.id, 0)} for row in await db.scalars(
        select(TelegramAccountFolder).order_by(func.gramgpt_casefold(TelegramAccountFolder.name), TelegramAccountFolder.id))]
    return {"folders": folders, "total": total, "unfiled": total - placed}


def account_folders_router(get_db):
    router = APIRouter(prefix="/api/account-folders")
    DB = Annotated[AsyncSession, Depends(get_db)]

    async def unique(db, name, current=None):
        same = await db.scalar(select(TelegramAccountFolder.id).where(
            func.gramgpt_casefold(TelegramAccountFolder.name) == name.casefold()))
        if same is not None and same != current:
            raise HTTPException(409, "Папка з такою назвою вже існує")

    @router.get("")
    async def folders(db: DB):
        return await folder_list(db)

    @router.post("", status_code=201)
    async def create(data: FolderInput, db: DB):
        await write_transaction(db)
        await unique(db, data.name)
        row = TelegramAccountFolder(name=data.name, created_at=utc_now())
        db.add(row)
        await db.commit()
        return {"id": row.id, "name": row.name, "count": 0}

    @router.patch("/{folder_id}")
    async def rename(folder_id: int, data: FolderInput, db: DB):
        await write_transaction(db)
        row = await db.get(TelegramAccountFolder, folder_id)
        if row is None:
            raise HTTPException(404, "Папку не знайдено")
        await unique(db, data.name, folder_id)
        row.name = data.name
        await db.commit()
        count = await db.scalar(select(func.count()).where(TelegramAccountFolderMember.folder_id == folder_id))
        return {"id": row.id, "name": row.name, "count": count}

    @router.delete("/{folder_id}")
    async def remove(folder_id: int, db: DB):
        await write_transaction(db)
        row = await db.get(TelegramAccountFolder, folder_id)
        if row is None:
            raise HTTPException(404, "Папку не знайдено")
        released = await db.scalar(select(func.count()).where(TelegramAccountFolderMember.folder_id == folder_id))
        await db.execute(delete(TelegramAccountFolderMember).where(TelegramAccountFolderMember.folder_id == folder_id))
        await db.delete(row)
        await db.commit()
        return {"id": folder_id, "released": released}

    @router.post("/move")
    async def move(data: MoveInput, db: DB):
        """Переміщує акаунти до папки (folder_id) або прибирає з папки (folder_id = null)."""
        await write_transaction(db)
        ids = sorted(set(data.account_ids))
        found = set(await db.scalars(select(TelegramAccount.id).where(TelegramAccount.id.in_(ids))))
        if missing := [item for item in ids if item not in found]:
            raise HTTPException(422, {"missing_account_ids": missing})
        if data.folder_id is None:
            await db.execute(delete(TelegramAccountFolderMember).where(TelegramAccountFolderMember.account_id.in_(ids)))
        else:
            if await db.get(TelegramAccountFolder, data.folder_id) is None:
                raise HTTPException(404, "Папку не знайдено")
            statement = insert(TelegramAccountFolderMember).values(
                [{"account_id": item, "folder_id": data.folder_id} for item in ids])
            await db.execute(statement.on_conflict_do_update(
                index_elements=[TelegramAccountFolderMember.account_id],
                set_={"folder_id": statement.excluded.folder_id}))
        await db.commit()
        return {"moved": len(ids), "folder_id": data.folder_id, **await folder_list(db)}

    return router
