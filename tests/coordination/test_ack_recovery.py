"""Integrated acknowledgement recovery preserves deadlines, history and reply races."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from typing import TYPE_CHECKING, cast

import pytest

from llm_bus.coordination import stalls
from llm_bus.coordination.models import timestamp
from llm_bus.mailbox.models import SenderContext
from llm_bus.mailbox.store import Store
from tests.coordination.test_ack_actions import (
    assert_original_unacknowledged,
    due,
    prepare,
    state,
)
from tests.coordination.test_stalls import items, timer_claim
from tests.coordination.test_work_state import OWNER, WORKER, send

if TYPE_CHECKING:
    from llm_bus.coordination.models import Direction


@pytest.mark.parametrize("seconds", [1800, 120])
@pytest.mark.parametrize("blocked", [False, True])
def test_recovered_timer_completes_both_intervals_without_repeating_attempt(
    enrolled: tuple[Store, Direction, SenderContext],
    monkeypatch: pytest.MonkeyPatch,
    *,
    seconds: int,
    blocked: bool,
) -> None:
    # pylint: disable=too-many-locals
    store, _direction, owner = enrolled
    message_id = send(store, owner, "assign", ack=False)
    record, moment = prepare(store, owner, message_id)
    with store.transaction() as db:
        stalls.configure(db, record, OWNER, seconds)
        db.execute(
            "UPDATE messages SET sent_at=? WHERE id=?",
            ((moment - timedelta(seconds=seconds)).isoformat(), message_id),
        )
        if blocked:
            db.execute("UPDATE coordination_grants SET operations_json='[\"assign\"]'")
    stalls.schedule(store, record, now=moment)
    abandoned = timer_claim(store)
    assert abandoned is not None
    # Simulate interruption after the committed action, before its next timer tick.
    first = due(store, record, moment)
    attempt = state(store, record, message_id)
    assert len(first) == (0 if blocked else 1)
    deadline = timestamp(attempt.attempted_at) + timedelta(seconds=seconds)
    with store.transaction() as db:
        db.execute("UPDATE coordination_stall_timers SET lease_until=?", (moment.isoformat(),))
    reopened = Store(store.path)
    stalls.schedule(reopened, record, now=moment)
    recovered = timer_claim(reopened)
    assert recovered is not None
    assert recovered[0] != abandoned[0]
    assert timestamp(recovered[2]) == deadline
    wakes: list[int | None] = []

    def dispatch(
        _mailbox: Store, recipient: str, *, trigger_id: int | None = None
    ) -> dict[str, str]:
        assert moment >= deadline
        assert recipient == OWNER
        wakes.append(trigger_id)
        return {"status": "unsupported"}

    def sleep(seconds: float) -> None:
        nonlocal moment
        moment += timedelta(seconds=seconds)

    monkeypatch.setattr("llm_bus.locks.notices.dispatch_pending", dispatch)
    stalls.run_timer(
        reopened,
        str(record["scope"]),
        str(record["project_id"]),
        str(record["generation"]),
        recovered[0],
        sleep=sleep,
        clock=lambda: moment,
    )
    final = state(reopened, record, message_id)
    assert final.attempted_at == attempt.attempted_at
    assert final.ping_message_id == attempt.ping_message_id
    assert final.notice_created_at is not None
    assert moment == deadline
    assert wakes == [final.notice_message_id]
    assert timer_claim(reopened) is None
    assert due(Store(store.path), record, deadline) == []
    assert_original_unacknowledged(reopened, record, message_id)


def test_late_original_ack_keeps_manual_history_and_enters_work_silence(
    enrolled: tuple[Store, Direction, SenderContext],
) -> None:
    store, _direction, owner = enrolled
    message_id = send(store, owner, "review", ack=False)
    record, now = prepare(store, owner, message_id)
    due(store, record, now)
    deadline = timestamp(state(store, record, message_id).attempted_at) + timedelta(seconds=60)
    notice = due(store, record, deadline)[0]
    store.acknowledge(WORKER, [message_id])
    with store.transaction() as db:
        rows = list(stalls.eligible(db, record, now=datetime.now(UTC)))
        assert [row.message_id for row, _report in rows] == [message_id]
        assert list(stalls.ack_eligible(db, record, now=datetime.now(UTC))) == []
        projection = items(db, record, deadline)
    assert state(Store(store.path), record, message_id).notice_message_id == notice["id"]
    assert all(item.get("phase") not in {"ack_ping", "ack_escalation"} for item in projection)


def test_upgrade_recovers_retained_unacknowledged_direction_with_existing_threshold(
    enrolled: tuple[Store, Direction, SenderContext],
) -> None:
    store, _direction, owner = enrolled
    message_id = send(store, owner, "assign", ack=False)
    record, now = prepare(store, owner, message_id)
    with store.transaction() as db:
        sent_at = cast(
            "tuple[str]",
            db.execute("SELECT sent_at FROM messages WHERE id=?", (message_id,)).fetchone(),
        )
        db.execute("DROP TABLE coordination_ack_followups")
        db.execute("PRAGMA user_version=21")
    reopened = Store(store.path)
    with reopened.transaction() as db:
        assert (
            db.execute("SELECT sent_at FROM messages WHERE id=?", (message_id,)).fetchone()
            == sent_at
        )
        assert stalls.threshold(db, record) == 60
        assert stalls.ack_state(db, record, message_id) is None
    assert len(due(reopened, record, now)) == 1
    attempt = state(reopened, record, message_id)
    assert (
        due(Store(store.path), record, timestamp(attempt.attempted_at) + timedelta(seconds=59))
        == []
    )
    assert_original_unacknowledged(reopened, record, message_id)


def test_exact_reply_racing_escalation_preserves_serialized_outcome(
    enrolled: tuple[Store, Direction, SenderContext],
) -> None:
    # pylint: disable=too-many-locals
    store, _direction, owner = enrolled
    message_id = send(store, owner, "assign", ack=False)
    record, now = prepare(store, owner, message_id)
    ping = due(store, record, now)[0]
    deadline = timestamp(state(store, record, message_id).attempted_at) + timedelta(seconds=60)
    barrier = Barrier(2)

    def respond() -> int:
        barrier.wait()
        return Store(store.path).send(
            SenderContext("claude", "worker", owner.project),
            OWNER,
            "Received; checking the assignment",
            reply_to=ping["id"],
        )["id"]

    def escalate() -> list[int]:
        barrier.wait()
        return [message["id"] for message in due(Store(store.path), record, deadline)]

    with ThreadPoolExecutor(max_workers=2) as pool:
        reply_future = pool.submit(respond)
        notice_future = pool.submit(escalate)
        reply_id, notice_ids = reply_future.result(), notice_future.result()
    observed = state(Store(store.path), record, message_id)
    assert observed.reply_message_id == reply_id
    assert notice_ids == (
        [] if observed.notice_message_id is None else [observed.notice_message_id]
    )
    assert due(Store(store.path), record, deadline + timedelta(hours=1)) == []
    assert_original_unacknowledged(store, record, message_id)
