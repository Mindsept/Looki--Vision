from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from test_api import client_factory as client_factory  # noqa: F401
from test_api import create_session, events, upload, wait_for_event
from test_independent_depth import SplitProvider, Tracker
from test_mobile_contract import call, emit, eventually, getq, question, scene
from test_mobile_contract import setup as setup  # noqa: F401

from app.core.errors import DomainError
from app.repositories.frames import FrameRepository
from app.repositories.question_journal import record_admission
from app.services.perception import PerceptionService
from app.services.proximity import ProximityService
from scripts.purge_sessions import purge


def watermark(client, sid):
    response = client.get(f"/api/v1/sessions/{sid}/events/watermark")
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    return response.json()


def test_operator_pages_replay_an_admission_generation_and_reported_playback(setup):
    client, provider, sid = setup
    base = f"/api/v1/sessions/{sid}"
    c = call(client, sid)
    scene(client, sid)
    cursor = watermark(client, sid)["latest_event_id"]
    q, accepted = question(client, sid, c)
    assert accepted.status_code == 202
    assert client.post(base + "/questions", json=q).status_code == 200
    assert client.post(base + "/questions", json={**q, "text": "Autre question"}).status_code == 409
    assert question(client, sid, c)[1].status_code == 409
    eventually(lambda: provider.generated, bool)
    emit(client, provider, "output_audio_buffer.started")
    emit(client, provider, "response.output_audio_transcript.done")
    emit(client, provider, "response.done")
    eventually(lambda: getq(client, sid, q), lambda r: r["status"] == "completed")
    emit(client, provider, "response.done")
    playback = base + f"/questions/{q['request_id']}/playback"
    playing = {
        "call_id": c["call_id"],
        "media_epoch": c["media_epoch"],
        "sequence": 2,
        "state": "playing",
        "position_ms": 400,
        "measurement": "estimated",
    }
    assert client.put(playback, json=playing).status_code == 200
    assert client.put(playback, json=playing).status_code == 200
    assert client.put(playback, json={**playing, "sequence": 1}).json()["sequence"] == 2
    assert client.put(playback, json={**playing, "position_ms": 500}).status_code == 409
    finished = {**playing, "sequence": 3, "state": "finished", "position_ms": 800}
    assert client.put(playback, json=finished).status_code == 200
    assert client.put(playback, json={**playing, "sequence": 4}).json()["state"] == "finished"

    rows = events(client, sid, after=cursor)
    assert [r["type"] for r in rows] == [
        "question.accepted",
        "question.generation",
        "question.generation",
        "question.playback",
        "question.playback",
    ]
    ids = [r["id"] for r in rows]
    assert ids == sorted(set(ids))
    assert [r["payload"]["status"] for r in rows[1:3]] == ["generating", "completed"]
    assert [r["payload"]["state"] for r in rows[3:]] == ["playing", "finished"]
    assert [r["payload"]["sequence"] for r in rows[3:]] == [2, 3]
    common = {"schema_version", "request_id", "requested_at", "simulated"}
    for row, previous in zip(rows, [cursor, *ids[:-1]], strict=True):
        p = row["payload"]
        extra = {
            "question.accepted": set(),
            "question.generation": {"status"},
            "question.playback": {"sequence", "state", "position_ms", "measurement"},
        }
        assert p.keys() == common | extra[row["type"]]
        assert p["request_id"] == q["request_id"] and p["schema_version"] == 1
        assert p["simulated"] is True and row["session_id"] == sid
        assert datetime.fromisoformat(p["requested_at"]) == datetime.fromisoformat(
            rows[0]["timestamp"]
        )
        assert client.get(base + "/events", params={"after": previous, "limit": 1}).json() == [row]
    assert events(client, sid, after=cursor) == rows
    assert events(client, sid, after=ids[-1]) == []
    assert watermark(client, sid)["final_event_id"] is None

    # The same checkpoints and the same business UUID are valid for the old WSS journal.
    mobile_token = client.post(base + "/access-tokens").json()["mobile_token"]
    mobile = {"Authorization": f"Bearer {mobile_token}"}
    assert client.get(base + "/events", params={"after": cursor}, headers=mobile).json() == []
    assert client.get(base + "/live").json()["cursor"] == cursor
    with client.websocket_connect(base + f"/ws?after={cursor}") as ws:
        assert ws.receive_json()["id"] is None
        ws.send_json({"type": "question", "text": "diagnostic", "request_id": q["request_id"]})
        assert ws.receive_json()["type"] == "answer"
    assert client.post(base + "/close").is_success
    final = eventually(lambda: watermark(client, sid), lambda w: w["final_event_id"] is not None)
    assert final["latest_event_id"] == final["final_event_id"] == events(client, sid)[-1]["id"]
    assert client.post(base + "/questions", json=q).status_code == 200
    assert watermark(client, sid) == final


@pytest.mark.parametrize("outcome", ["unavailable", "failed", "cancelled", "restart"])
def test_failed_or_unavailable_assistance_is_still_counted_once(setup, outcome):
    client, provider, sid = setup
    c = call(client, sid)
    if outcome != "unavailable":
        scene(client, sid)
    q, accepted = question(client, sid, c)
    assert accepted.status_code == 202
    if outcome != "unavailable":
        eventually(lambda: provider.generated, bool)
        if outcome == "restart":
            client.portal.call(client.app.state.runtime.realtime.recover)
        else:
            emit(client, provider, "response.done", status=outcome)
    else:
        assert not provider.generated
    terminal = "failed" if outcome == "restart" else outcome
    eventually(lambda: getq(client, sid, q), lambda r: r["status"] == terminal)
    assert client.post(f"/api/v1/sessions/{sid}/questions", json=q).status_code == 200
    audio = [r for r in events(client, sid) if r["type"].startswith("question.")]
    expected = [] if outcome == "unavailable" else ["generating"]
    assert [r["type"] for r in audio] == ["question.accepted"] + ["question.generation"] * (
        len(expected) + 1
    )
    assert [r["payload"]["status"] for r in audio[1:]] == [*expected, terminal]
    simulated = None if outcome == "unavailable" else True
    assert all(r["payload"]["simulated"] is simulated for r in audio)


def test_question_and_journal_rollback_together(setup, monkeypatch):
    client, _, sid = setup
    c = call(client, sid)
    base = f"/api/v1/sessions/{sid}"

    async def fail_after_journaling(db, row):
        await record_admission(db, row)
        raise DomainError(503, "unavailable", "Écriture interrompue.")

    with monkeypatch.context() as patch:
        patch.setattr("app.services.realtime.record_admission", fail_after_journaling)
        q, result = question(client, sid, c)
        assert result.status_code == 503
    assert client.get(base + f"/questions/{q['request_id']}").status_code == 404
    assert not any(e["type"].startswith("question.") for e in events(client, sid))
    assert client.post(base + "/questions", json=q).status_code == 202
    assert sum(e["type"] == "question.accepted" for e in events(client, sid)) == 1


def test_source_identity_access_and_purge_do_not_reuse_cursors(client_factory):
    client = client_factory()
    sid = create_session(client)
    base = f"/api/v1/sessions/{sid}"
    first = watermark(client, sid)
    assert UUID(first["source_instance_id"])
    assert first["audio_transition_history_complete"] and first["final_event_id"] is None
    tokens = client.post(base + "/access-tokens").json()
    for role in ("pi", "mobile"):
        auth = {"Authorization": f"Bearer {tokens[role + '_token']}"}
        assert client.get(base + "/events/watermark", headers=auth).status_code == 403
    assert (
        client.get(
            base + "/events", headers={"Authorization": f"Bearer {tokens['pi_token']}"}
        ).status_code
        == 403
    )
    assert client.get(base + "/events/watermark", headers={"Authorization": ""}).status_code == 401
    assert client.post(base + "/close").is_success
    final = watermark(client, sid)
    assert final["final_event_id"] > first["latest_event_id"]
    db, before = client.app.state.runtime.db, datetime.now(UTC) + timedelta(hours=1)
    client.portal.call(purge, db, before, False)
    assert watermark(client, sid) == final
    client.portal.call(purge, db, before, True)
    for suffix in ("", "/events", "/events/watermark"):
        response = client.get(base + suffix)
        assert (
            response.status_code == 410
            and response.json()["error"]["code"] == "event_history_purged"
        )
        assert client.get(f"/api/v1/sessions/{uuid4()}" + suffix).status_code == 404
    new = watermark(client, create_session(client))
    assert new["source_instance_id"] == first["source_instance_id"]
    assert new["latest_event_id"] > final["final_event_id"]
    independent = client_factory()
    assert (
        watermark(independent, create_session(independent))["source_instance_id"]
        != new["source_instance_id"]
    )


def test_closed_session_finalizes_only_after_late_depth_alert(client_factory, monkeypatch):
    provider = SplitProvider()
    monkeypatch.setattr("app.main.create_provider", lambda *args, **kwargs: provider)
    client = client_factory(vision_provider="yolo_seg_track", depth_max_age_seconds=10)
    runtime = client.app.state.runtime
    runtime.worker.perception = PerceptionService(runtime.settings, Tracker)
    sid = create_session(client)
    try:
        fid = upload(client, sid).json()["frame_id"]
        wait_for_event(client, sid, "frame.analyzed", frame_id=fid)
        assert provider.started.wait(1)
        assert client.post(f"/api/v1/sessions/{sid}/close").is_success
        before = watermark(client, sid)
        assert before["final_event_id"] is None
        assert events(client, sid, after=before["latest_event_id"]) == []
    finally:
        provider.release.set()
    alert = wait_for_event(client, sid, "alert.proximity", frame_id=fid)
    assert watermark(client, sid)["final_event_id"] == alert["id"] > before["latest_event_id"]


def test_pending_capture_keeps_journal_open_on_close(client_factory):
    client = client_factory(worker_enabled=False)
    runtime = client.app.state.runtime
    sid = create_session(client)
    fid = upload(client, sid).json()["frame_id"]
    assert client.post(f"/api/v1/sessions/{sid}/close").is_success
    assert watermark(client, sid)["final_event_id"] is None

    async def process_pending():
        async with runtime.write_lock, runtime.db.sessions() as db, db.begin():
            frame = await FrameRepository(db).claim_next()
        await runtime.worker.process(frame)

    client.portal.call(process_pending)
    alert = wait_for_event(client, sid, "alert.proximity", frame_id=fid)
    assert watermark(client, sid)["final_event_id"] == alert["id"]


def test_interrupted_playback_and_unclosed_call_keep_their_distinct_states(setup):
    client, provider, sid = setup
    c = call(client, sid)
    scene(client, sid)
    q, _ = question(client, sid, c)
    eventually(lambda: provider.generated, bool)
    base = f"/api/v1/sessions/{sid}"
    call_url = base + f"/realtime/calls/{c['call_id']}"
    playback = {
        "call_id": c["call_id"],
        "media_epoch": c["media_epoch"],
        "sequence": 1,
        "state": "interrupted",
        "measurement": "unavailable",
        "position_ms": None,
    }
    provider.fail_hangup = True
    assert client.put(base + f"/questions/{q['request_id']}/playback", json=playback).is_success
    assert client.post(base + "/close").is_success
    eventually(lambda: client.get(call_url).json(), lambda r: r["control_status"] == "failed")
    assert watermark(client, sid)["final_event_id"] is None
    provider.fail_hangup = False
    assert client.delete(call_url).is_success
    final = eventually(lambda: watermark(client, sid), lambda w: w["final_event_id"] is not None)
    rows = events(client, sid)
    assert final["final_event_id"] == rows[-1]["id"]
    audio = [r["payload"] for r in rows if r["type"] == "question.playback"]
    assert (
        len(audio) == 1 and audio[0]["state"] == "interrupted" and audio[0]["position_ms"] is None
    )
    assert [r["payload"]["status"] for r in rows if r["type"] == "question.generation"] == [
        "generating",
        "cancelled",
    ]


def test_metric_alert_first_detection_owns_nearest_distance_and_source():
    objects = [
        {"proximity": "near", "distance_m": 1.3, "distance_source": "depth_a"},
        {"proximity": "unknown", "distance_m": None, "distance_source": None},
        {"proximity": "near", "distance_m": 0.6, "distance_source": "depth_b"},
    ]
    assert ProximityService.nearby_by_distance(objects) == [objects[2], objects[0]]
