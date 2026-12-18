"""Чи виконує процес сервера актуальний код.

Сервер Python не перезавантажує змінений код сам, а Vite оновлює інтерфейс одразу. Без перезапуску новий
інтерфейс працює зі старим сервером (так сталося з «Праймінгом»: старий процес підставляв інші типові значення).
/api/health повідомляє code_stale, і інтерфейс показує попередження, доки GramGPT не перезапущено.

Порівнюються:
- коміт Git на момент старту процесу й зараз;
- час зміни файлів backend/*.py після старту.
"""
import time
from datetime import datetime, timezone
from pathlib import Path

BACKEND = Path(__file__).resolve().parent
ROOT = BACKEND.parent
STARTED = time.time()
CACHE_SECONDS = 10.0
_cache = {"at": 0.0, "value": None}


def git_head(root: Path = ROOT):
    """Поточний коміт без запуску git: читання .git/HEAD і посилання гілки."""
    try:
        head = (root / ".git" / "HEAD").read_text(encoding="utf-8").strip()
        if not head.startswith("ref:"):
            return head
        ref = head[4:].strip()
        path = root / ".git" / ref
        if path.is_file():
            return path.read_text(encoding="utf-8").strip()
        packed = root / ".git" / "packed-refs"
        if packed.is_file():
            for line in packed.read_text(encoding="utf-8").splitlines():
                if line.endswith(" " + ref):
                    return line.split(" ", 1)[0]
    except OSError:
        return None
    return None


STARTED_HEAD = git_head()


def changed_sources(backend: Path = BACKEND, since: float = STARTED):
    names = []
    for path in backend.glob("*.py"):
        if path.name.startswith(("test_", "browser_")) or path.name.endswith("_smoke.py"):
            continue
        try:
            if path.stat().st_mtime > since + 1:
                names.append(path.name)
        except OSError:
            continue
    return sorted(names)


def runtime_status():
    now = time.monotonic()
    if _cache["value"] is not None and now - _cache["at"] < CACHE_SECONDS:
        return _cache["value"]
    head = git_head()
    changed = changed_sources()
    value = {
        "started_at": datetime.fromtimestamp(STARTED, timezone.utc).isoformat(),
        "revision": (STARTED_HEAD or "")[:12] or None,
        "code_stale": bool(changed) or (STARTED_HEAD is not None and head is not None and head != STARTED_HEAD),
        "changed_files": changed[:20],
    }
    _cache.update(at=now, value=value)
    return value
