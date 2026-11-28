from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time import as_utc
from app.models import AudioQuestion, AudioQuestionTransition
from app.repositories.events import EventRepository


def scene_simulated(context: dict | None) -> bool | None:
    flags = [frame.get("simulated") for frame in (context or {}).get("frames", [])]
    if any(flag is True for flag in flags):
        return True
    if flags and all(flag is False for flag in flags):
        return False
    return None


async def _append(
    db: AsyncSession, question: AudioQuestion, kind: str, key: str, at: datetime, fields: dict
) -> None:
    event = await EventRepository(db).add(
        question.session_id,
        kind,
        {
            "schema_version": 1,
            "request_id": str(question.request_id),
            "requested_at": as_utc(question.created_at).isoformat(),
            "simulated": scene_simulated(question.context),
            **fields,
        },
        timestamp=at,
    )
    # The legacy events.request_id uniqueness is reserved for diagnostic answers.
    db.add(AudioQuestionTransition(event_id=event.id, question_id=question.id, transition=key))


async def record_admission(db: AsyncSession, question: AudioQuestion) -> None:
    await _append(db, question, "question.accepted", "accepted", question.created_at, {})
    if question.status == "unavailable":
        await _append(
            db,
            question,
            "question.generation",
            "unavailable",
            question.created_at,
            {"status": "unavailable"},
        )


async def set_generation(
    db: AsyncSession, question: AudioQuestion, status: str, at: datetime
) -> None:
    if question.status != status:
        question.status, question.updated_at = status, at
        await _append(db, question, "question.generation", status, at, {"status": status})


async def record_playback(db: AsyncSession, question: AudioQuestion) -> None:
    playback = question.playback
    await _append(
        db,
        question,
        "question.playback",
        f"playback:{playback['sequence']}",
        question.updated_at,
        {key: playback[key] for key in ("sequence", "state", "position_ms", "measurement")},
    )
