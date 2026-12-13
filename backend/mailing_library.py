"""Матеріали бібліотеки чат-розсилок як джерело вакансії публікації.

Оператор підтверджує актуальність матеріалу в самій бібліотеці (дата «актуально до» та позначка перевірки).
Для кожного матеріалу GramGPT підтримує службовий запис вакансії й спільний службовий шаблон. Так чинні
перевірки планів і диспетчера (актуальність вакансії на дату публікації, незмінність чернетки, дублікати
«вакансія — група») діють і для бібліотеки, але оператор не заповнює ті самі дані вдруге в каталозі вакансій.

Службові записи не показуються в каталозі вакансій, шаблонів, генерації чернеток і підборі для кандидатів.
"""

from datetime import date, datetime, timezone
from hashlib import sha256

from sqlalchemy import select

from models import PublicationTemplate, Vacancy

LIBRARY_SOURCE = "gramgpt-library:"
LIBRARY_TEMPLATE_KEY = "gramgpt-library-material"
CONTENT_FIELDS = ("name", "text", "media_id", "valid_until")


def library_source(material_id):
    return LIBRARY_SOURCE + material_id


def library_vacancy(column=Vacancy.source):
    """Умова SQL: службова вакансія матеріалу бібліотеки."""
    return column.startswith(LIBRARY_SOURCE, autoescape=True)


def library_template_condition():
    return PublicationTemplate.name_key == LIBRARY_TEMPLATE_KEY


def material_current(item, day):
    """Матеріал можна публікувати в день `day`: актуальність підтверджено й строк дії не минув."""
    valid_until = _date(item.get("valid_until") if isinstance(item, dict) else item.valid_until)
    verified_at = item.get("verified_at") if isinstance(item, dict) else item.verified_at
    return bool(verified_at) and valid_until is not None and valid_until >= day


def _date(value):
    if value is None or isinstance(value, date):
        return value
    return date.fromisoformat(value)


def _naive(value):
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


def review_verifications(previous, materials, now):
    """Перевірка актуальності діє лише для того змісту, який оператор підтвердив.

    Зміна назви, тексту, зображення чи строку скасовує підтвердження (як редагування вакансії в каталозі).
    Нове підтвердження фіксується часом сервера, а не браузера, і потребує строку дії не раніше сьогодні.
    """
    before = {item.get("id"): item for item in previous or []}
    stamp = now.replace(tzinfo=timezone.utc)
    for item in materials:
        if item.verified_at is None:
            continue
        old = before.get(item.id)
        confirmed = _naive(old.get("verified_at")) if old else None
        changed = old is not None and any(
            _compare(field, old.get(field)) != _compare(field, getattr(item, field)) for field in CONTENT_FIELDS)
        if confirmed and not changed:
            # Той самий зміст уже підтверджено: зберігаємо час першого підтвердження.
            item.verified_at = confirmed.replace(tzinfo=timezone.utc)
            continue
        if confirmed and _naive(item.verified_at) == confirmed:
            # Зміст змінився після підтвердження — потрібне нове підтвердження.
            item.verified_at = None
            continue
        # Нове підтвердження можливе лише для матеріалу, чинного сьогодні.
        item.verified_at = stamp if item.valid_until is not None and item.valid_until >= now.date() else None
    return materials


def _compare(field, value):
    return _date(value) if field == "valid_until" else value


async def library_template(db, now):
    template = await db.scalar(select(PublicationTemplate).where(library_template_condition()))
    if template is None:
        template = PublicationTemplate(name="Матеріал бібліотеки (службовий)", name_key=LIBRARY_TEMPLATE_KEY,
                                       body="{description}", updated_at=now)
        db.add(template)
        await db.flush()
    return template


def _vacancy_values(item):
    current = item.verified_at is not None and item.valid_until is not None
    return {
        "title": item.name[:160], "country": "—", "city": None, "salary": None, "terms": None,
        "description": (item.text.strip() or item.name)[:8000], "valid_until": item.valid_until,
        "status": "verified" if current else "draft",
        "verified_at": _naive(item.verified_at) if current else None,
    }


async def sync_library_vacancies(db, materials, now):
    """Створює або оновлює службові вакансії матеріалів; повертає {id матеріалу: Vacancy}.

    `updated_at` змінюється лише за зміни змісту, тож уже заплановані публікації лишаються чинними,
    доки матеріал не змінено, а після зміни — диспетчер вважає їх застарілими, як і для каталогу.
    """
    if not materials:
        return {}
    sources = {library_source(item.id): item for item in materials}
    existing = {row.source: row for row in await db.scalars(select(Vacancy).where(Vacancy.source.in_(sources)))}
    result = {}
    for source, item in sources.items():
        values = _vacancy_values(item)
        row = existing.get(source)
        if row is None:
            row = Vacancy(fingerprint=sha256(source.encode()).hexdigest(), source=source,
                          created_at=now, updated_at=now, **values)
            db.add(row)
        elif any(getattr(row, field) != value for field, value in values.items()):
            for field, value in values.items():
                setattr(row, field, value)
            row.updated_at = now
        result[item.id] = row
    await db.flush()
    return result


async def library_vacancy_ids(db, material_ids):
    if not material_ids:
        return {}
    rows = await db.execute(select(Vacancy.source, Vacancy.id).where(
        Vacancy.source.in_([library_source(identity) for identity in material_ids]),
    ))
    return {source.removeprefix(LIBRARY_SOURCE): identity for source, identity in rows}
