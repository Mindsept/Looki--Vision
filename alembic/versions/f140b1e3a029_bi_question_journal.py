"""Export durable audio questions in the existing ordered HTTP journal."""

from datetime import UTC
from uuid import uuid4

import sqlalchemy as sa

from alembic import op

revision = "f140b1e3a029"
down_revision = "e64b92a01c38"
branch_labels = None
depends_on = None


def _backfill(transitions):
    # Keep the v1 wire format in this revision. Old rows retain admission and the
    # latest snapshot, but not the times or contents of intervening transitions.
    db = op.get_bind()
    questions = sa.table(
        "audio_questions",
        sa.column("id", sa.Uuid),
        sa.column("session_id", sa.Uuid),
        sa.column("request_id", sa.Uuid),
        sa.column("created_at", sa.DateTime(timezone=True)),
        sa.column("updated_at", sa.DateTime(timezone=True)),
        sa.column("status", sa.String),
        sa.column("playback", sa.JSON),
        sa.column("context", sa.JSON),
    )
    events = sa.table(
        "events",
        sa.column("id", sa.Integer),
        sa.column("session_id", sa.Uuid),
        sa.column("type", sa.String),
        sa.column("timestamp", sa.DateTime(timezone=True)),
        sa.column("payload", sa.JSON),
    )
    last = None
    while True:
        query = sa.select(questions).order_by(questions.c.id).limit(100)
        if last is not None:
            query = query.where(questions.c.id > last)
        rows = db.execute(query).mappings().all()
        if not rows:
            return
        for q in rows:
            flags = [f.get("simulated") for f in (q["context"] or {}).get("frames", [])]
            simulated = None
            if any(f is True for f in flags):
                simulated = True
            elif flags and all(f is False for f in flags):
                simulated = False
            created = q["created_at"]
            created = created.astimezone(UTC) if created.tzinfo else created.replace(tzinfo=UTC)
            common = {
                "schema_version": 1,
                "request_id": str(q["request_id"]),
                "requested_at": created.isoformat(),
                "simulated": simulated,
            }
            playback = q["playback"] or {}
            snapshot = {
                "status": q["status"],
                "playback": {
                    k: playback.get(k) for k in ("sequence", "state", "measurement", "position_ms")
                }
                if playback.get("sequence", 0) > 0
                else None,
            }
            for key, at, fields in (
                ("accepted", created, {}),
                ("snapshot", q["updated_at"], snapshot),
            ):
                eid = db.execute(
                    sa.insert(events)
                    .values(
                        session_id=q["session_id"],
                        type=f"question.{key}",
                        timestamp=at,
                        payload={**common, **fields},
                    )
                    .returning(events.c.id)
                ).scalar_one()
                db.execute(
                    transitions.insert().values(event_id=eid, question_id=q["id"], transition=key)
                )
        last = rows[-1]["id"]


def upgrade():
    if op.get_bind().dialect.name == "sqlite":
        # SQLite otherwise reuses the highest deleted ID after an administrative purge.
        with op.batch_alter_table(
            "events", recreate="always", table_kwargs={"sqlite_autoincrement": True}
        ):
            pass
    op.add_column(
        "sessions",
        sa.Column("audio_history_from_start", sa.Boolean, server_default=sa.true(), nullable=False),
    )
    op.execute("UPDATE sessions SET audio_history_from_start = false")
    source = op.create_table(
        "journal_source",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("instance_id", sa.Uuid, nullable=False),
        sa.CheckConstraint("id = 1", name="ck_journal_singleton"),
    )
    op.bulk_insert(source, [{"id": 1, "instance_id": uuid4()}])
    op.create_table(
        "purged_journals",
        sa.Column("session_id", sa.Uuid, primary_key=True),
        sa.Column("purged_at", sa.DateTime(timezone=True), nullable=False),
    )
    outbox = op.create_table(
        "audio_question_transitions",
        sa.Column(
            "event_id",
            sa.Integer,
            sa.ForeignKey("events.id", ondelete="CASCADE"),
            primary_key=True,
            autoincrement=False,
        ),
        sa.Column(
            "question_id",
            sa.Uuid,
            sa.ForeignKey("audio_questions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("transition", sa.String(100), nullable=False),
        sa.UniqueConstraint("question_id", "transition", name="uq_audio_transition"),
    )
    _backfill(outbox)


def downgrade():
    op.execute("DELETE FROM events WHERE id IN (SELECT event_id FROM audio_question_transitions)")
    op.drop_table("audio_question_transitions")
    op.drop_table("purged_journals")
    op.drop_table("journal_source")
    op.drop_column("sessions", "audio_history_from_start")
