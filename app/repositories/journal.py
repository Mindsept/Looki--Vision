from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import DomainError
from app.models import (
    AudioQuestion,
    Event,
    Frame,
    JournalSource,
    PurgedJournal,
    RealtimeCall,
    Session,
)
from app.models.entities import DepthJob
from app.schemas.api import JournalWatermark


def has_pending_work(session_id):
    """Shared by the final cursor and administrative purge."""
    pending = ("pending", "processing")
    return or_(
        select(Frame.id).where(Frame.session_id == session_id, Frame.status.in_(pending)).exists(),
        select(DepthJob.id)
        .join(Frame, Frame.id == DepthJob.frame_id)
        .where(Frame.session_id == session_id, DepthJob.status.in_(pending))
        .exists(),
        select(RealtimeCall.id)
        .where(RealtimeCall.session_id == session_id, RealtimeCall.closed_at.is_(None))
        .exists(),
        select(AudioQuestion.id)
        .where(AudioQuestion.session_id == session_id, AudioQuestion.media_status != "closed")
        .exists(),
    )


class JournalRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def require_session(self, session_id: UUID) -> Session:
        session = await self.db.get(Session, session_id)
        if session is None:
            if await self.db.get(PurgedJournal, session_id):
                raise DomainError(
                    410, "event_history_purged", "Le journal de cette session a été purgé."
                )
            raise DomainError(404, "session_not_found", "Session inconnue.")
        return session

    async def watermark(self, session: Session) -> JournalWatermark:
        sid = session.id
        last = select(func.max(Event.id)).where(Event.session_id == sid).scalar_subquery()
        source, latest, busy = (
            await self.db.execute(
                select(
                    JournalSource.instance_id, func.coalesce(last, 0), has_pending_work(sid)
                ).where(JournalSource.id == 1)
            )
        ).one()
        return JournalWatermark(
            source_instance_id=source,
            session_id=sid,
            latest_event_id=latest,
            final_event_id=latest if session.status == "closed" and not busy else None,
            audio_transition_history_complete=session.audio_history_from_start,
        )
