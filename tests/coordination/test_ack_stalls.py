"""Acknowledgement follow-up clocks preserve work lifecycle and retention boundaries."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, cast

import pytest

from llm_bus.coordination import stalls, work_state
from llm_bus.coordination.store import project
from llm_bus.mailbox.retention import purge
from llm_bus.mailbox.retention_schema import normalize_age
from llm_bus.mailbox.schema import SCHEMA_VERSION
from llm_bus.mailbox.store import Store
from llm_bus.remote.outgoing import enqueue_remote
from llm_bus.routing import routing_scope
from tests.coordination.test_stalls import items
from tests.coordination.test_work_state import OWNER, WORKER, relay_config, send

if TYPE_CHECKING:
    from pathlib import Path

    from llm_bus.coordination.models import Direction
    from llm_bus.mailbox.models import SenderContext


@pytest.mark.parametrize("seconds", [1800, 120])
@pytest.mark.parametrize("blocked", [False, True])
def test_ack_deadlines_use_send_and_actual_attempt_times(
    enrolled: tuple[Store, Direction, SenderContext], *, seconds: int, blocked: bool
) -> None:
    # pylint: disable=too-many-locals,protected-access,clean-code-commented-out-code
    store, _direction, owner = enrolled
    message_id = send(store, owner, "assign", ack=False)
    now = datetime.now(UTC)
    sent_at = now - timedelta(seconds=seconds * 3)
    with store.transaction() as db:
        record = project(db, routing_scope(owner.project), "demo")
        if seconds != stalls.DEFAULT_THRESHOLD_SECONDS:
            stalls.configure(db, record, OWNER, seconds)
        db.execute("UPDATE messages SET sent_at=? WHERE id=?", (sent_at.isoformat(), message_id))
        before = db.total_changes
        first_due = sent_at + timedelta(seconds=seconds)
        assert items(db, record, first_due - timedelta(microseconds=1)) == []
        initial = items(db, record, first_due)
        assert len(initial) == 1
        assert initial[0]["phase"] == "ack_ping"
        assert db.total_changes == before
        assert list(stalls.eligible(db, record, now=now)) == []
        assert work_state.listing(db, record, OWNER, coordinator=True, only="open") == []
        ping_id = None
        if not blocked:
            ping_id = store.send_in_transaction(db, OWNER, WORKER, "status", reply_to=message_id)[
                "id"
            ]
        stalls.record_ack_attempt(
            db,
            record,
            message_id,
            attempted_at=now.isoformat(),
            ping_message_id=ping_id,
            blocked_reason="authorization_denied" if blocked else None,
        )
        second_due = now + timedelta(seconds=seconds)
        assert items(db, record, second_due - timedelta(microseconds=1)) == []
        second = items(db, record, second_due)
        assert second[0]["phase"] == "ack_escalation"
        assert second[0]["due_at"] == second_due.isoformat()
        assert second[0]["ping_message_id"] == ping_id
    reopened = Store(store.path)
    with reopened.transaction() as db:
        stalls.create_tables(db)
        assert items(db, record, second_due) == second
        with pytest.raises(sqlite3.IntegrityError):
            stalls.record_ack_attempt(
                db,
                record,
                message_id,
                attempted_at=second_due.isoformat(),
                blocked_reason="authorization_denied",
            )
        assert items(db, record, second_due) == second
    store.acknowledge(WORKER, [message_id])
    with store.transaction() as db:
        assert list(stalls.ack_eligible(db, record, now=now)) == []
        assert stalls.ack_state(db, record, message_id) is not None
        assert len(list(stalls.eligible(db, record, now=now))) == 1


def test_ack_reply_suppression_is_durable_without_original_acknowledgement(
    enrolled: tuple[Store, Direction, SenderContext],
) -> None:
    store, _direction, owner = enrolled
    message_id = send(store, owner, "review", ack=False)
    now = datetime.now(UTC)
    with store.transaction() as db:
        record = project(db, routing_scope(owner.project), "demo")
        ping = store.send_in_transaction(db, OWNER, WORKER, "status", reply_to=message_id)
        reply = store.send_in_transaction(db, WORKER, OWNER, "working", reply_to=ping["id"])
        stalls.record_ack_attempt(
            db, record, message_id, attempted_at=now.isoformat(), ping_message_id=ping["id"]
        )
        # T2's verified-reply owner records the admitted exact-ping evidence here.
        db.execute(
            "UPDATE coordination_ack_followups SET reply_message_id=?,reply_received_at=? "
            "WHERE message_id=?",
            (reply["id"], now.isoformat(), message_id),
        )
    reopened = Store(store.path)
    with reopened.transaction() as db:
        assert items(db, record, now + timedelta(hours=2)) == []
        assert list(stalls.eligible(db, record, now=now)) == []
        assert db.execute(
            "SELECT acknowledged_at FROM messages WHERE id=?", (message_id,)
        ).fetchone() == (None,)
        assert work_state.listing(db, record, OWNER, coordinator=True, only="open") == []


@pytest.mark.parametrize(
    "mutation",
    [
        "UPDATE coordination_grants SET revoked_at='revoked'",
        "UPDATE coordination_grants SET expires_at='2000-01-01T00:00:00Z'",
        "UPDATE coordination_projects SET generation='other'",
        "UPDATE coordination_projects SET coordinator='claude:worker'",
    ],
)
def test_ack_selection_rechecks_current_authority(
    enrolled: tuple[Store, Direction, SenderContext], mutation: str
) -> None:
    store, _direction, owner = enrolled
    send(store, owner, "assign", ack=False)
    now = datetime.now(UTC)
    with store.transaction() as db:
        record = project(db, routing_scope(owner.project), "demo")
        assert len(list(stalls.ack_eligible(db, record, now=now))) == 1
        db.execute(mutation)
        assert list(stalls.ack_eligible(db, record, now=now)) == []


def test_ack_schema_upgrade_and_retention_preserve_once_only_markers(
    enrolled: tuple[Store, Direction, SenderContext],
) -> None:
    store, _direction, owner = enrolled
    with store.transaction() as db:
        db.execute("DROP TABLE coordination_ack_followups")
        db.execute("PRAGMA user_version=21")
    reopened = Store(store.path)
    message_id = send(reopened, owner, "assign", ack=False)
    now = datetime.now(UTC)
    old = normalize_age((now - timedelta(days=15)).isoformat())
    with reopened.transaction() as db:
        assert db.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
        record = project(db, routing_scope(owner.project), "demo")
        ping = reopened.send_in_transaction(db, OWNER, WORKER, "status", reply_to=message_id)
        reply = reopened.send_in_transaction(db, WORKER, OWNER, "working", reply_to=ping["id"])
        notice = reopened.send_in_transaction(db, OWNER, OWNER, "notice")
        stalls.record_ack_attempt(
            db, record, message_id, attempted_at=now.isoformat(), ping_message_id=ping["id"]
        )
        db.execute(
            "UPDATE coordination_ack_followups SET reply_message_id=?,reply_received_at=?,"
            "notice_message_id=?,notice_created_at=? WHERE message_id=?",
            (reply["id"], now.isoformat(), notice["id"], now.isoformat(), message_id),
        )
        db.executemany(
            "UPDATE messages SET retention_at=? WHERE id=?",
            [(old, child["id"]) for child in (ping, reply, notice)],
        )
        assert purge(db, now=now)["messages"] == 3
        state = stalls.ack_state(db, record, message_id)
        assert state is not None
        assert state.ping_message_id is None
        assert state.reply_message_id is None
        assert state.notice_message_id is None
        assert state.reply_received_at == now.isoformat()
        assert state.notice_created_at == now.isoformat()
        assert items(db, record, now + timedelta(hours=2)) == []
        db.execute("UPDATE messages SET retention_at=? WHERE id=?", (old, message_id))
        assert purge(db, now=now)["messages"] == 1
        assert stalls.ack_state(db, record, message_id) is None
        assert list(db.execute("PRAGMA foreign_key_check")) == []


def test_original_direction_send_schedules_after_commit(
    enrolled: tuple[Store, Direction, SenderContext],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store, direction, owner = enrolled
    scheduled: list[int] = []

    def observe_schedule(mailbox: Store, message_ids: list[int]) -> None:
        with mailbox.transaction() as db:
            for message_id in message_ids:
                assert db.execute("SELECT 1 FROM messages WHERE id=?", (message_id,)).fetchone()
        scheduled.extend(message_ids)

    monkeypatch.setattr(stalls, "schedule_messages", observe_schedule)
    sent = store.send(owner, WORKER, "assignment", direction=direction)
    assert scheduled == [sent["id"]]
    store.acknowledge(WORKER, [sent["id"]])
    assert scheduled == [sent["id"], sent["id"]]
    remote = enqueue_remote(
        store, relay_config(tmp_path), owner, "b/xyz/claude:worker", "assign", direction=direction
    )
    assert scheduled[-1] == cast("int", remote["id"])


def test_ack_lifecycle_cancellation_and_retention(
    enrolled: tuple[Store, Direction, SenderContext],
) -> None:
    store, _direction, owner = enrolled
    send(store, owner, "assign", ack=False)
    send(store, owner, "review", ack=False)
    send(store, owner, "cancel")
    active = send(store, owner, "assign", ack=False)
    now = datetime.now(UTC)
    with store.transaction() as db:
        record = project(db, routing_scope(owner.project), "demo")
        assert [row.message_id for row in stalls.ack_eligible(db, record, now=now)] == [active]
        old = normalize_age((now - timedelta(days=15)).isoformat())
        db.execute("UPDATE messages SET sent_at=?,retention_at=? WHERE id=?", (old, old, active))
        assert list(stalls.ack_eligible(db, record, now=now)) == []
