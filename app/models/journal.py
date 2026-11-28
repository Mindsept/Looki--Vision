from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.core.time import utcnow


class AudioQuestionTransition(Base):
    """Transactional outbox for BI. Each entry uses an ID in the existing event journal."""

    __tablename__ = "audio_question_transitions"
    __table_args__ = (UniqueConstraint("question_id", "transition", name="uq_audio_transition"),)
    event_id: Mapped[int] = mapped_column(
        ForeignKey("events.id", ondelete="CASCADE"), primary_key=True
    )
    question_id: Mapped[UUID] = mapped_column(ForeignKey("audio_questions.id", ondelete="CASCADE"))
    transition: Mapped[str] = mapped_column(String(100))


class JournalSource(Base):
    __tablename__ = "journal_source"
    __table_args__ = (CheckConstraint("id = 1", name="ck_journal_singleton"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    instance_id: Mapped[UUID] = mapped_column(Uuid, default=uuid4)


class PurgedJournal(Base):
    """Only the opaque session ID and the purge time survive an administrative purge."""

    __tablename__ = "purged_journals"
    session_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    purged_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
