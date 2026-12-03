import json
from datetime import timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

from test_api import client_factory as client_factory  # noqa: F401
from test_api import create_session, upload, wait_for_event
from test_mobile_contract import call, emit, eventually, getq, question, scene
from test_mobile_contract import setup as setup  # noqa: F401

from app.core.time import utcnow
from app.services.lio_memory import MAX_REFERENCES, MAX_SESSIONS, MAX_TURNS, WINDOW, LioMemory


def context(at):
    return {
        "frames": [{"frame_id": str(uuid4()), "captured_at": at.isoformat(), "simulated": False}]
    }


def test_silent_presentations_are_ordered_and_bound_to_the_prepared_session():
    memory = LioMemory()
    sid, other = uuid4(), uuid4()
    now = utcnow()
    unseen, first, second = uuid4(), uuid4(), uuid4()
    memory.observe(sid, unseen, now - timedelta(seconds=12), False)
    memory.open(sid)
    memory.observe(sid, first, now - timedelta(seconds=8), False)
    memory.observe(sid, second, now - timedelta(seconds=4), False)
    memory.observe(sid, uuid4(), now - timedelta(seconds=3.9), False)
    current = context(now)
    recall = memory.recall(sid, current, now)
    assert [ref.frame_id for ref in recall.references] == [str(first), str(second)]
    assert not memory.recall(other, current, now).references
    # A missing optional historical JPEG must not prevent use of the current scene.
    blocks = recall.model_input({str(second): {"type": "input_image", "image_url": "test"}})
    assert len(blocks) == 3 and json.loads(blocks[1]["text"])["historical_reference"] == str(second)
    row = SimpleNamespace(
        session_id=sid,
        request_id=uuid4(),
        created_at=now,
        context=current,
        text="Le deuxième.",
        transcript="Le pull rayé.",
    )
    memory.sent(row, recall.references)
    memory.remember(row)
    later = now + timedelta(minutes=2)
    recalled = memory.recall(sid, context(later), later)
    assert [ref.frame_id for ref in recalled.references] == [
        str(first),
        str(second),
        current["frames"][0]["frame_id"],
    ]


def test_session_turn_image_and_age_bounds_and_restart():
    memory = LioMemory()
    sid = uuid4()
    now = utcnow()
    memory.open(sid)
    for i in range(MAX_TURNS + 3):
        at = now - timedelta(seconds=MAX_TURNS + 3 - i)
        memory.remember(
            SimpleNamespace(
                session_id=sid,
                request_id=uuid4(),
                created_at=at,
                context=context(at),
                text=str(i),
                transcript="Réponse.",
            )
        )
    history = memory.recall(sid, context(now), now)
    assert [t.question for t in history.turns] == [str(i) for i in range(3, 3 + MAX_TURNS)]
    assert len(history.references) == MAX_REFERENCES
    assert not LioMemory().recall(sid, context(now), now).turns
    expired = memory.recall(sid, context(now + WINDOW), now + WINDOW)
    assert not expired.turns and not expired.references
    for _ in range(MAX_SESSIONS):
        memory.open(uuid4())
    assert sid not in memory.sessions and len(memory.sessions) == MAX_SESSIONS


def test_followup_after_reconnect_gets_heard_choice_and_real_historical_jpeg(setup):
    client, provider, sid = setup
    runtime = client.app.state.runtime
    runtime.settings.realtime_question_interval_seconds = 0
    c = call(client, sid)
    first = upload(client, sid, timestamp=(utcnow() - timedelta(seconds=1.5)).isoformat()).json()[
        "frame_id"
    ]
    wait_for_event(client, sid, "frame.analyzed", frame_id=first)
    chosen = "Je choisis le deuxième pull."
    q, admitted = question(client, sid, c, text=chosen)
    assert admitted.status_code == 202
    eventually(lambda: provider.generated, bool)
    emit(client, provider, "response.output_audio_transcript.done")
    emit(client, provider, "response.done")
    eventually(lambda: getq(client, sid, q), lambda r: r["status"] == "completed")
    assert not runtime.realtime.memory.sessions[UUID(sid)].turns
    playback = {
        "call_id": c["call_id"],
        "media_epoch": c["media_epoch"],
        "sequence": 1,
        "state": "finished",
        "measurement": "unavailable",
        "position_ms": None,
    }
    path = f"/api/v1/sessions/{sid}"
    for _ in range(2):
        assert client.put(path + f"/questions/{q['request_id']}/playback", json=playback).is_success
    assert len(runtime.realtime.memory.sessions[UUID(sid)].turns) == 1
    client.delete(path + f"/realtime/calls/{c['call_id']}")
    eventually(
        lambda: client.get(path + f"/realtime/calls/{c['call_id']}").json(),
        lambda r: r["control_status"] == "closed",
    )
    c = call(client, sid)
    runtime.settings.scene_max_age_seconds = 0.75
    _, no_scene = question(client, sid, c)
    assert no_scene.json()["status"] == "unavailable"
    latest = scene(client, sid)[0]
    followup, admitted = question(client, sid, c, text="Tu confirmes ?")
    assert admitted.json()["scene"]["frame_ids"] == [latest]
    sent = eventually(lambda: provider.generated, lambda g: len(g) == 2)[-1]
    past, label, image = sent["history"]
    (turn,) = json.loads(past["text"])["past_dialogue"]
    assert (turn["user_question"], turn["spoken_answer"]) == (chosen, "Une scène de test.")
    assert json.loads(label["text"])["historical_reference"] == first
    assert image == provider.generated[0]["images"][0]
    assert chosen not in json.dumps(sent["context"])  # durable current-scene/BI snapshot
    assert client.post(path + "/questions", json=followup).status_code == 200
    other = create_session(client)
    other_call = call(client, other)
    scene(client, other)
    question(client, other, other_call)
    assert eventually(lambda: provider.generated, lambda g: len(g) == 3)[-1]["history"] == []
    assert client.post(path + "/close").is_success
    assert UUID(sid) not in runtime.realtime.memory.sessions
