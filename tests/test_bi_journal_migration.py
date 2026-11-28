import runpy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.models import (
    AudioQuestion,
    AudioQuestionTransition,
    Event,
    JournalSource,
    RealtimeCall,
    Session,
)

VERSIONS = Path(__file__).resolve().parents[1] / "alembic" / "versions"


def seed_previous_schema(db):
    sid, call_id = uuid4(), uuid4()
    at = datetime(2026, 10, 15, 12, 0, tzinfo=UTC)
    db.execute(
        Session.__table__.insert().values(
            id=sid,
            center_id="demo-centre",
            context={},
            status="closed",
            created_at=at,
            closed_at=at + timedelta(hours=1),
        )
    )
    db.execute(
        RealtimeCall.__table__.insert().values(
            id=call_id,
            session_id=sid,
            request_id=uuid4(),
            media_epoch=1,
            control_status="closed",
            offer_sha256="a" * 64,
            closed_at=at + timedelta(hours=1),
        )
    )
    questions = []
    for n in range(102):  # Cross the migration's keyset page boundary.
        rid = uuid4()
        questions.append(rid)
        fields = {"sequence": 3, "state": "finished", "measurement": "measured", "position_ms": 700}
        db.execute(
            AudioQuestion.__table__.insert().values(
                session_id=sid,
                request_id=rid,
                call_id=call_id,
                media_epoch=1,
                text="private question",
                transcript="private reply",
                status="completed" if n else "unavailable",
                media_status="closed",
                context={"frames": [{"simulated": False, "secret": 10}]} if n else None,
                playback=fields if n else {"sequence": 0, "state": "ready"},
                deadline_at=at,
                created_at=at,
                updated_at=at + timedelta(seconds=5),
            )
        )
    original_id = db.execute(
        Event.__table__.insert()
        .values(
            session_id=sid,
            request_id=questions[0],
            type="answer",
            timestamp=at,
            payload={"request_id": str(questions[0])},
        )
        .returning(Event.id)
    ).scalar_one()
    return sid, questions, original_id, at


def check_backfill(db, sid, questions, original_id, at):
    assert db.scalar(sa.select(Session.audio_history_from_start).where(Session.id == sid)) is False
    assert db.scalar(sa.select(JournalSource.instance_id)) is not None
    rows = db.execute(
        sa.select(Event.id, Event.type, Event.payload, Event.request_id)
        .where(Event.session_id == sid)
        .order_by(Event.id)
    ).all()
    assert (
        rows[0].id == original_id
        and rows[0].type == "answer"
        and rows[0].request_id == questions[0]
    )
    assert len(rows) == 1 + 2 * len(questions)
    assert (
        db.scalar(sa.select(sa.func.count()).select_from(AudioQuestionTransition)) == len(rows) - 1
    )
    by_request = {}
    for row in rows[1:]:
        assert row.request_id is None and row.id > original_id
        p = row.payload
        assert p["requested_at"] == at.isoformat()
        by_request.setdefault(p["request_id"], []).append(row)
    for n, rid in enumerate(questions):
        admitted, snapshot = by_request[str(rid)]
        assert (admitted.type, snapshot.type) == ("question.accepted", "question.snapshot")
        common = {
            "schema_version": 1,
            "request_id": str(rid),
            "requested_at": at.isoformat(),
            "simulated": False if n else None,
        }
        assert admitted.payload == common
        assert snapshot.payload == {
            **common,
            "status": "completed" if n else "unavailable",
            "playback": {
                "sequence": 3,
                "state": "finished",
                "measurement": "measured",
                "position_ms": 700,
            }
            if n
            else None,
        }


def test_backfill_uses_only_observed_history_and_keeps_old_cursor(tmp_path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with engine.begin() as db, Operations.context(MigrationContext.configure(db)):
        # These archived revisions define all tables used by the export. The
        # intervening PostgreSQL-only constraints apply to detection data.
        for rev in ("6b8319947aa6", "d73c9a210bf4", "e64b92a01c38"):
            runpy.run_path(str(next(VERSIONS.glob(rev + "_*.py"))))["upgrade"]()
        fixture = seed_previous_schema(db)
        runpy.run_path(str(next(VERSIONS.glob("f140b1e3a029_*.py"))))["upgrade"]()
        check_backfill(db, *fixture)
    engine.dispose()
