"""Short-lived, process-local dialogue and visual references for one LOOKi session."""

import json
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID

from app.core.time import as_utc

WINDOW = timedelta(minutes=5)
LOOKBACK = timedelta(seconds=15)
SAMPLE_INTERVAL = timedelta(seconds=2)
MAX_SESSIONS = 32
MAX_TURNS = 6
MAX_REFERENCES = 6


@dataclass(frozen=True)
class Reference:
    frame_id: str
    captured_at: datetime
    simulated: bool


def current_references(context):
    return tuple(
        Reference(f["frame_id"], datetime.fromisoformat(f["captured_at"]), f["simulated"])
        for f in context["frames"]
    )


@dataclass(frozen=True)
class Turn:
    at: datetime
    question: str
    answer: str
    live: tuple[Reference, ...]
    earlier: tuple[Reference, ...]


@dataclass
class SessionHistory:
    turns: deque[Turn] = field(default_factory=lambda: deque(maxlen=MAX_TURNS))
    samples: deque[Reference] = field(
        default_factory=lambda: deque(maxlen=1 + LOOKBACK // SAMPLE_INTERVAL)
    )
    # One admitted playback at a time per session. Hold only the references actually sent.
    pending: dict[UUID, tuple[Reference, ...]] = field(default_factory=dict)

    def earlier_samples(self, live, at):
        samples = [
            ref
            for ref in self.samples
            if at - LOOKBACK <= ref.captured_at <= live[0].captured_at - SAMPLE_INTERVAL
        ]
        if len(samples) <= 3:
            return samples
        return [samples[0], samples[(len(samples) - 1) // 2], samples[-1]]


@dataclass(frozen=True)
class Recall:
    turns: tuple[Turn, ...]
    references: tuple[Reference, ...]

    def model_input(self, encoded):
        if not (self.turns or self.references):
            return []
        turns = [
            {
                "asked_at": turn.at.isoformat(),
                "user_question": turn.question,
                "spoken_answer": turn.answer,
                "current_frame_ids_at_that_time": [ref.frame_id for ref in turn.live],
                "historical_frame_ids_at_that_time": [ref.frame_id for ref in turn.earlier],
            }
            for turn in self.turns
        ]
        blocks = [
            {"type": "input_text", "text": json.dumps({"past_dialogue": turns}, ensure_ascii=False)}
        ]
        for ref in self.references:
            if ref.frame_id in encoded:
                description = {
                    "historical_reference": ref.frame_id,
                    "captured_at": ref.captured_at.isoformat(),
                    "simulated": ref.simulated,
                }
                blocks.extend(
                    [{"type": "input_text", "text": json.dumps(description)}, encoded[ref.frame_id]]
                )
        return blocks


class LioMemory:
    def __init__(self):
        self.sessions: OrderedDict[UUID, SessionHistory] = OrderedDict()

    def open(self, session_id):
        if session_id not in self.sessions:
            if len(self.sessions) >= MAX_SESSIONS:
                self.sessions.popitem(last=False)
            self.sessions[session_id] = SessionHistory()
        self.sessions.move_to_end(session_id)
        return self.sessions[session_id]

    def forget(self, session_id):
        self.sessions.pop(session_id, None)

    def expire(self, now):
        for state in self.sessions.values():
            while state.turns and state.turns[0].at <= now - WINDOW:
                state.turns.popleft()
            while state.samples and state.samples[0].captured_at <= now - LOOKBACK:
                state.samples.popleft()
            if state.pending and all(
                ref.captured_at <= now - WINDOW for refs in state.pending.values() for ref in refs
            ):
                state.pending.clear()

    def observe(self, session_id, frame_id, captured_at, simulated):
        state = self.sessions.get(session_id)
        if state is None:
            return
        at = as_utc(captured_at)
        if not state.samples or at - state.samples[-1].captured_at >= SAMPLE_INTERVAL:
            state.samples.append(Reference(str(frame_id), at, simulated))

    def sent(self, row, references):
        state = self.sessions.get(row.session_id)
        if state is not None:
            state.pending.clear()
            if references:
                state.pending[row.request_id] = references

    def remember(self, row):
        # Called after a committed playback.finished; interrupted replies aren't shared context.
        state = self.sessions.get(row.session_id)
        if state is None:
            return
        at = as_utc(row.created_at)
        live = current_references(row.context)
        earlier = state.pending.pop(row.request_id, ())
        state.turns.append(Turn(at, row.text, (row.transcript or "")[:2000], live, earlier))

    def recall(self, session_id, context, at):
        self.expire(at)
        state = self.open(session_id)
        live = current_references(context)
        turns = tuple(state.turns)
        # Give each previous exchange a representative before filling the remaining slots.
        candidates = [turn.live[-1] for turn in reversed(turns)]
        candidates.extend(state.earlier_samples(live, at))
        for turn in reversed(turns):
            candidates.extend(turn.earlier)
            candidates.extend(turn.live)
        picked = {}
        for ref in candidates:
            if at - WINDOW < ref.captured_at < live[0].captured_at:
                picked[ref.frame_id] = ref
                if len(picked) == MAX_REFERENCES:
                    break
        return Recall(turns, tuple(sorted(picked.values(), key=lambda ref: ref.captured_at)))
