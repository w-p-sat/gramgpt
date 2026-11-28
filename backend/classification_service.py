import asyncio
from datetime import datetime, timezone
from hashlib import sha256

from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ai_service import MODEL, GeminiError, JobRequestClassification, classify_job_request
from gemini_metrics import record_gemini_usage
from models import MessageClassification


# Serialize requests for a message within this backend process. A bounded set
# keeps the lock count fixed even when many different messages are analyzed.
_message_locks = tuple(asyncio.Lock() for _ in range(64))


def message_text_hash(post_text: str) -> str:
    return sha256(post_text.encode("utf-8")).hexdigest()


async def run_gemini_with_timeout(operation, post_text: str, timeout: float, **options):
    call = asyncio.create_task(asyncio.to_thread(
        operation, post_text, timeout_ms=max(1, int(timeout * 1000)), **options,
    ))
    try:
        return await asyncio.wait_for(asyncio.shield(call), timeout)
    except (TimeoutError, asyncio.CancelledError) as error:
        # A running SDK thread cannot be cancelled. Keep the worker slot occupied
        # until the transport returns, and discard any result after the deadline.
        await asyncio.gather(call, return_exceptions=True)
        if isinstance(error, asyncio.CancelledError):
            raise
        raise GeminiError("timeout", 504, "Вичерпано час очікування відповіді Gemini") from None


async def classify_and_store(
    db: AsyncSession,
    chat_id: int,
    message_id: int,
    post_text: str,
    *,
    timeout: float | None = None,
    analysis_instruction: str = "",
    operation=None,
) -> JobRequestClassification:
    identity = (chat_id, message_id)
    text_hash = message_text_hash(post_text)
    lock = _message_locks[hash(identity) % len(_message_locks)]

    async with lock:
        saved = await db.get(MessageClassification, identity, populate_existing=True)
        if saved is not None and saved.text_hash == text_hash:
            record_gemini_usage(MODEL, cache_hits=1)
            return JobRequestClassification.model_validate(saved, from_attributes=True)

        # Release the read transaction before waiting for Gemini.
        await db.rollback()
        classify = operation or classify_job_request
        if timeout is None:
            classification = await asyncio.to_thread(classify, post_text)
        else:
            options = {"analysis_instruction": analysis_instruction} if analysis_instruction else {}
            classification = await run_gemini_with_timeout(classify, post_text, timeout, **options)
        values = {
            **classification.model_dump(),
            "text_hash": text_hash,
            "analyzed_at": datetime.now(timezone.utc).replace(tzinfo=None),
        }
        statement = insert(MessageClassification).values(
            chat_id=chat_id, message_id=message_id, **values
        )
        await db.execute(
            statement.on_conflict_do_update(
                index_elements=[MessageClassification.chat_id, MessageClassification.message_id],
                set_=values,
            )
        )
        await db.commit()
        return classification
