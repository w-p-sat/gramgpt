import asyncio
import logging
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import SQLAlchemyError

from models import GeminiUsageDaily


logger = logging.getLogger(__name__)
COUNTERS = ("requests", "cache_hits", "errors", "retries", "metered_requests", "input_tokens", "cached_input_tokens", "output_tokens")
PRICING_SOURCE = "https://ai.google.dev/gemini-api/docs/pricing#gemini-3.5-flash-lite"
PRICING_VERIFIED_ON = "2026-11-26"
STANDARD_RATES = {"gemini-3.5-flash-lite": (Decimal("0.30"), Decimal("0.03"), Decimal("2.50"))}


class GeminiUsageTracker:
    def __init__(self, sessions):
        self.sessions = sessions
        self.loop = asyncio.get_running_loop()
        self.pending = defaultdict(Counter)
        self.lock = asyncio.Lock()
        self.timer = None
        self.writer = None
        self.closing = False

    def record(self, model: str, counts: dict[str, int]) -> None:
        day = datetime.now(timezone.utc).date()
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self.loop:
            self._remember(day, model, counts)
            return
        try:
            self.loop.call_soon_threadsafe(self._remember, day, model, counts)
        except RuntimeError:
            pass

    def _remember(self, day, model, counts) -> None:
        self.pending[day, model].update(counts)
        if self.timer is None and not self.closing:
            self.timer = self.loop.call_later(1, self._flush_later)

    def _flush_later(self) -> None:
        self.timer = None
        if self.writer is None or self.writer.done():
            self.writer = self.loop.create_task(self.flush())
        elif not self.closing:
            self.timer = self.loop.call_later(1, self._flush_later)

    async def flush(self) -> None:
        async with self.lock:
            if not self.pending:
                return
            pending, self.pending = self.pending, defaultdict(Counter)
            try:
                async with self.sessions() as db:
                    statement = insert(GeminiUsageDaily).values([
                        {"day": day, "model": model, **{key: counts[key] for key in COUNTERS}}
                        for (day, model), counts in pending.items()
                    ])
                    await db.execute(statement.on_conflict_do_update(
                        index_elements=[GeminiUsageDaily.day, GeminiUsageDaily.model],
                        set_={key: getattr(GeminiUsageDaily, key) + getattr(statement.excluded, key) for key in COUNTERS},
                    ))
                    await db.commit()
            except SQLAlchemyError:
                for key, counts in pending.items():
                    self.pending[key].update(counts)
                logger.warning("Could not persist Gemini usage metrics")

    async def close(self) -> None:
        self.closing = True
        if self.timer is not None:
            self.timer.cancel()
        if self.writer is not None:
            await self.writer
        await asyncio.sleep(0)
        await self.flush()


_tracker: GeminiUsageTracker | None = None


def set_gemini_usage_tracker(tracker: GeminiUsageTracker | None) -> None:
    global _tracker
    _tracker = tracker


def record_gemini_usage(model: str, **counts: int) -> None:
    tracker = _tracker
    if tracker is not None:
        tracker.record(model, counts)


def record_response_tokens(model: str, response) -> None:
    metadata = getattr(response, "usage_metadata", None)
    prompt = getattr(metadata, "prompt_token_count", None)
    candidates = getattr(metadata, "candidates_token_count", None)
    if type(prompt) is not int or type(candidates) is not int or prompt < 0 or candidates < 0:
        return
    thoughts = getattr(metadata, "thoughts_token_count", None)
    cached = getattr(metadata, "cached_content_token_count", None)
    cached = min(max(cached, 0), prompt) if type(cached) is int else 0
    record_gemini_usage(
        model, metered_requests=1, input_tokens=prompt - cached, cached_input_tokens=cached,
        output_tokens=candidates + (max(thoughts, 0) if type(thoughts) is int else 0),
    )


async def gemini_usage_metrics(db) -> list[dict]:
    counters = [func.sum(getattr(GeminiUsageDaily, key)).label(key) for key in COUNTERS]
    rows = await db.execute(select(GeminiUsageDaily.model, *counters).group_by(GeminiUsageDaily.model).order_by(GeminiUsageDaily.model))
    result = []
    for row in rows:
        data = dict(row._mapping)
        rates = STANDARD_RATES.get(row.model)
        estimate = None
        if rates and row.metered_requests:
            estimate = sum(tokens * rate for tokens, rate in zip(
                (row.input_tokens, row.cached_input_tokens, row.output_tokens), rates,
            )) / Decimal(1_000_000)
        result.append({
            **data, "estimated_standard_usd": float(estimate) if estimate is not None else None,
            "pricing_source": PRICING_SOURCE if rates else None, "pricing_verified_on": PRICING_VERIFIED_ON if rates else None,
        })
    return result
