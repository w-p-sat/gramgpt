"""Праймінг: перевірка зафіксованої згоди (підтвердження) отримувачів.

Згода — запис PrimingRecipient, прив'язаний до Telegram ID: власний підключений акаунт GramGPT або разове
підтвердження самим отримувачем через бота перевірки. Введений довільний username згодою не є.
Перевірка виконується під час планування завдання та повторно перед кожною дією.
"""
from sqlalchemy import select

from account_operations_models import PrimingRecipient


def verify_recipient_consent(record, username):
    """True — чинне підтвердження отримувача існує; False — відсутнє, відкликане або недійсне
    (username отримувача змінився після підтвердження)."""
    return bool(record is not None and record.revoked_at is None and username
                and record.username == username)


async def recipient_records(db, usernames):
    """username -> чинний запис підтвердження для кожного отримувача з підтвердженою згодою."""
    if not usernames:
        return {}
    rows = await db.scalars(select(PrimingRecipient).where(
        PrimingRecipient.username.in_(usernames), PrimingRecipient.revoked_at.is_(None)))
    return {row.username: row for row in rows if verify_recipient_consent(row, row.username)}
