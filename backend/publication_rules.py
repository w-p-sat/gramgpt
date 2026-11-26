from datetime import datetime

from sqlalchemy import and_, select

from models import PublicationDraft, PublicationPlan, RecruitingSourcePolicy, TelegramSourcePermission, Vacancy


def current_publication(now: datetime):
    return (
        select(PublicationDraft.id)
        .join(Vacancy, Vacancy.id == PublicationDraft.vacancy_id)
        .join(RecruitingSourcePolicy, RecruitingSourcePolicy.telegram_chat_id == PublicationPlan.chat_id)
        .join(TelegramSourcePermission, and_(
            TelegramSourcePermission.telegram_chat_id == PublicationPlan.chat_id,
            TelegramSourcePermission.operation == "recruiting_publication",
        ))
        .where(
            PublicationDraft.id == PublicationPlan.draft_id,
            Vacancy.id == PublicationPlan.vacancy_id,
            Vacancy.updated_at == PublicationDraft.vacancy_updated_at,
            Vacancy.status == "verified", Vacancy.verified_at.is_not(None), Vacancy.valid_until >= now.date(),
            RecruitingSourcePolicy.updated_at == PublicationPlan.policy_updated_at,
            TelegramSourcePermission.allowed.is_(True),
        )
        .correlate(PublicationPlan)
        .exists()
    )
