"""Acknowledgement follow-up actions use normal admission and atomic durable identities."""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, cast
from uuid import uuid4

import pytest

from llm_bus.coordination import stalls, work_state
from llm_bus.coordination.models import timestamp
from llm_bus.coordination.store import project
from llm_bus.errors import BusError
from llm_bus.mailbox.models import SenderContext
from llm_bus.mailbox.store import Store
from llm_bus.remote.outgoing import enqueue_remote
from llm_bus.remote.store import RemoteStore
from llm_bus.reports.store import Reports
from llm_bus.routing import routing_scope
from tests.coordination.test_work_state import OWNER, WORKER, relay_config, send
from tests.remote.support import delivery

if TYPE_CHECKING:
    from pathlib import Path
    from sqlite3 import Connection

    from llm_bus.coordination.models import Direction
    from llm_bus.mailbox.models import Message
    from llm_bus.remote.models import Delivery


def prepare(
    store: Store, owner: SenderContext, message_id: int
) -> tuple[dict[str, object], datetime]:
    now = datetime.now(UTC)
    with store.transaction() as db:
        record = project(db, routing_scope(owner.project), "demo")
        stalls.configure(db, record, OWNER, 60)
        db.execute(
            "UPDATE messages SET sent_at=? WHERE id=?",
            ((now - timedelta(minutes=5)).isoformat(), message_id),
        )
    return record, now


def due(store: Store, record: dict[str, object], now: datetime) -> list[Message]:
    with store.transaction() as db:
        db.execute("BEGIN IMMEDIATE")
        return stalls.apply_due(store, db, record, now=now)


def state(store: Store, record: dict[str, object], message_id: int) -> stalls.AckFollowup:
    with store.transaction() as db:
        found = stalls.ack_state(db, record, message_id)
    assert found is not None
    return found


def assert_original_unacknowledged(
    store: Store, record: dict[str, object], message_id: int
) -> None:
    with store.transaction() as db:
        acknowledgement = cast(
            "tuple[str | None]",
            db.execute("SELECT acknowledged_at FROM messages WHERE id=?", (message_id,)).fetchone(),
        )
        assert acknowledgement == (None,)
        assert work_state.listing(db, record, OWNER, coordinator=True, only="open") == []


@pytest.mark.parametrize("blocked", [False, True])
def test_one_attempt_full_second_wait_and_atomic_manual_notice(
    enrolled: tuple[Store, Direction, SenderContext], *, blocked: bool
) -> None:
    # pylint: disable=too-many-locals
    store, _direction, owner = enrolled
    message_id = send(store, owner, "assign", ack=False)
    record, now = prepare(store, owner, message_id)
    with store.transaction() as db:
        # A negative outcome on the original direction never skips the ping.
        db.execute("UPDATE messages SET wake_status='failed' WHERE id=?", (message_id,))
        if blocked:
            db.execute("UPDATE coordination_grants SET operations_json='[\"assign\"]'")
        original_sent = cast(
            "tuple[str]",
            db.execute("SELECT sent_at FROM messages WHERE id=?", (message_id,)).fetchone(),
        )[0]
    assert (
        due(store, record, timestamp(original_sent) + timedelta(seconds=60, microseconds=-1)) == []
    )
    first = due(store, record, now)
    assert len(first) == (0 if blocked else 1)
    attempt = state(store, record, message_id)
    if blocked:
        assert attempt.ping_message_id is None
        assert attempt.blocked_reason == "admission_denied"
        assert timestamp(attempt.attempted_at) == now
    else:
        ping = first[0]
        assert ping["reply_to"] == message_id
        assert ping["recipient"] == WORKER
        assert "assignment remains in place" in ping["body"]
        with store.transaction() as db:
            payload = cast(
                "tuple[str]",
                db.execute(
                    "SELECT metadata_json FROM coordination_messages WHERE message_id=?",
                    (ping["id"],),
                ).fetchone(),
            )[0]
            metadata = cast("dict[str, object]", json.loads(payload))
        assert metadata["operation"] == "clarify"
        assert metadata["generation"] == record["generation"]
        assert attempt.attempted_at == ping["sent_at"]
        store.acknowledge(WORKER, [ping["id"]])
    second_due = timestamp(attempt.attempted_at) + timedelta(seconds=60)
    assert due(store, record, second_due - timedelta(microseconds=1)) == []
    notices = due(Store(store.path), record, second_due)
    assert len(notices) == 1
    assert notices[0]["recipient"] == OWNER
    assert "manual recovery" in notices[0]["body"]
    assert ("ping absent" in notices[0]["body"]) == blocked
    assert "wake proof unknown" in notices[0]["body"]
    assert due(store, record, second_due + timedelta(seconds=1)) == []
    assert state(store, record, message_id).notice_message_id == notices[0]["id"]
    assert_original_unacknowledged(store, record, message_id)


@pytest.mark.parametrize("wake", ["failed", "unsupported", "requested", "coalesced", "unknown"])
def test_exact_ping_wake_outcome_never_shortens_second_wait(
    enrolled: tuple[Store, Direction, SenderContext], wake: str
) -> None:
    store, _direction, owner = enrolled
    message_id = send(store, owner, "review", ack=False)
    record, now = prepare(store, owner, message_id)
    ping = due(store, record, now)[0]
    checked = datetime.now(UTC).isoformat()
    with store.transaction() as db:
        db.execute(
            "UPDATE messages SET wake_status=?,wake_checked_at=?,wake_reason='untrusted' WHERE id=?",
            (wake, checked, ping["id"]),
        )
        db.execute(
            "INSERT INTO wake_coverage VALUES (?,?,?,?)", (ping["id"], "attempt", wake, checked)
        )
    deadline = timestamp(state(store, record, message_id).attempted_at) + timedelta(seconds=60)
    assert due(store, record, deadline - timedelta(microseconds=1)) == []
    notice = due(store, record, deadline)[0]
    assert f"Observed reason wake_{wake}" in notice["body"]
    proof = "negative" if wake in {"failed", "unsupported"} else "unknown"
    assert f"wake proof {proof}" in notice["body"]
    assert "untrusted" not in notice["body"]


def test_admitted_exact_ping_reply_suppresses_after_restart_without_original_ack(
    enrolled: tuple[Store, Direction, SenderContext],
) -> None:
    store, _direction, owner = enrolled
    message_id = send(store, owner, "assign", ack=False)
    record, now = prepare(store, owner, message_id)
    ping = due(store, record, now)[0]
    worker = SenderContext("claude", "worker", owner.project)
    store.send(worker, OWNER, "unlinked status")
    store.send(worker, OWNER, "original direction response", reply_to=message_id)
    assert state(store, record, message_id).reply_received_at is None
    reply = store.send(worker, OWNER, "working on it", reply_to=ping["id"])
    observed = state(store, record, message_id)
    assert observed.reply_message_id == reply["id"]
    assert observed.reply_received_at is not None
    assert due(Store(store.path), record, now + timedelta(hours=1)) == []
    assert_original_unacknowledged(store, record, message_id)


def test_precommit_admission_failure_rolls_back_ping_and_records_one_blocked_attempt(
    enrolled: tuple[Store, Direction, SenderContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _direction, owner = enrolled
    message_id = send(store, owner, "assign", ack=False)
    record, now = prepare(store, owner, message_id)
    original_send = store.send_in_transaction

    def failed_send(  # noqa: PLR0913 - matches the transaction writer's keywords
        db: Connection,
        sender: str,
        recipient: str,
        body: str,
        *,
        reply_to: int | None = None,
        direction: Direction | None = None,
    ) -> Message:
        # pylint: disable=too-many-arguments
        # Fail after partial insertion to exercise the savepoint, not only preflight denial.
        original_send(db, sender, recipient, body, reply_to=reply_to, direction=direction)
        raise BusError("admission obstruction")

    with monkeypatch.context() as patch:
        patch.setattr(store, "send_in_transaction", failed_send)
        assert due(store, record, now) == []
    attempt = state(store, record, message_id)
    assert attempt.ping_message_id is None
    with store.transaction() as db:
        assert db.execute(
            "SELECT count(*) FROM messages WHERE reply_to=?", (message_id,)
        ).fetchone() == (0,)
    assert due(store, record, now) == []
    assert len(due(store, record, now + timedelta(seconds=60))) == 1


@pytest.mark.parametrize("ack_before_ping", [False, True])
def test_original_acknowledgement_suppresses_next_ack_action(
    enrolled: tuple[Store, Direction, SenderContext], *, ack_before_ping: bool
) -> None:
    store, _direction, owner = enrolled
    message_id = send(store, owner, "assign", ack=False)
    record, now = prepare(store, owner, message_id)
    if not ack_before_ping:
        due(store, record, now)
    store.acknowledge(WORKER, [message_id])
    assert due(store, record, now) == []
    with store.transaction() as db:
        assert list(stalls.ack_eligible(db, record, now=now)) == []
        assert len(work_state.listing(db, record, OWNER, coordinator=True, only="open")) == 1


@pytest.mark.parametrize(
    "mutation",
    [
        "UPDATE coordination_grants SET revoked_at='revoked'",
        "UPDATE coordination_grants SET expires_at='2000-01-01T00:00:00Z'",
        "UPDATE coordination_projects SET generation='other'",
        "UPDATE coordination_projects SET coordinator='claude:worker'",
    ],
)
def test_current_authority_blocks_actions_before_marker_insertion(
    enrolled: tuple[Store, Direction, SenderContext], mutation: str
) -> None:
    store, _direction, owner = enrolled
    message_id = send(store, owner, "assign", ack=False)
    record, now = prepare(store, owner, message_id)
    with store.transaction() as db:
        db.execute(mutation)
    assert due(store, record, now) == []
    with store.transaction() as db:
        assert stalls.ack_state(db, record, message_id) is None


def test_wake_runs_only_after_commit_and_failed_coordinator_wake_preserves_notice(
    enrolled: tuple[Store, Direction, SenderContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _direction, owner = enrolled
    message_id = send(store, owner, "assign", ack=False)
    record, now = prepare(store, owner, message_id)
    seen: list[tuple[str, int | None]] = []

    def dispatch(
        committed: Store, recipient: str, *, trigger_id: int | None = None
    ) -> dict[str, str]:
        observed = state(Store(committed.path), record, message_id)
        seen.append((recipient, trigger_id))
        if recipient == WORKER:
            assert observed.ping_message_id == trigger_id
            return {"status": "requested", "via": "test"}
        assert observed.notice_message_id == trigger_id
        assert observed.notice_created_at is not None
        raise RuntimeError("coordinator wake failed")

    monkeypatch.setattr("llm_bus.locks.notices.dispatch_pending", dispatch)
    stalls.apply_for_coordinator(store, OWNER, now=now)
    attempt = state(store, record, message_id)
    second_due = timestamp(attempt.attempted_at) + timedelta(seconds=60)
    stalls.apply_for_coordinator(store, OWNER, now=second_due)
    notice = state(store, record, message_id)
    assert seen == [(WORKER, attempt.ping_message_id), (OWNER, notice.notice_message_id)]
    assert notice.notice_created_at is not None
    stalls.apply_for_coordinator(Store(store.path), OWNER, now=second_due)
    assert len(seen) == 2


@pytest.mark.parametrize("phase", ["ping", "notice"])
def test_action_and_marker_rollback_together(
    enrolled: tuple[Store, Direction, SenderContext], phase: str
) -> None:
    store, _direction, owner = enrolled
    message_id = send(store, owner, "assign", ack=False)
    record, now = prepare(store, owner, message_id)
    if phase == "notice":
        due(store, record, now)
        now = timestamp(state(store, record, message_id).attempted_at) + timedelta(seconds=60)
    with store.transaction() as db:
        before = cast("tuple[int]", db.execute("SELECT count(*) FROM messages").fetchone())[0]
        if phase == "ping":
            db.execute(
                "CREATE TRIGGER reject_marker BEFORE INSERT ON coordination_ack_followups "
                "BEGIN SELECT RAISE(ABORT,'marker failed'); END"
            )
        else:
            db.execute(
                "CREATE TRIGGER reject_marker BEFORE UPDATE OF notice_created_at ON coordination_ack_followups "
                "BEGIN SELECT RAISE(ABORT,'marker failed'); END"
            )
    with pytest.raises(sqlite3.IntegrityError, match="marker failed"):
        due(store, record, now)
    with store.transaction() as db:
        assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == before
        found = stalls.ack_state(db, record, message_id)
        assert (
            found is None
            if phase == "ping"
            else found is not None and found.notice_created_at is None
        )
        db.execute("DROP TRIGGER reject_marker")
    assert len(due(store, record, now)) == 1


def test_concurrent_due_processing_has_one_ping_and_one_notice(
    enrolled: tuple[Store, Direction, SenderContext],
) -> None:
    store, _direction, owner = enrolled
    message_id = send(store, owner, "assign", ack=False)
    record, now = prepare(store, owner, message_id)

    def apply(_index: int) -> list[Message]:
        return due(Store(store.path), record, now)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(apply, range(2)))
    assert sum(map(len, results)) == 1
    second_due = timestamp(state(store, record, message_id).attempted_at) + timedelta(seconds=60)
    now = second_due
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(apply, range(2)))
    assert sum(map(len, results)) == 1


@pytest.mark.parametrize("respond", [False, True])
def test_remote_ping_uses_one_normal_envelope_and_authenticated_exact_reply(  # noqa: PLR0915
    enrolled: tuple[Store, Direction, SenderContext],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    respond: bool,
) -> None:
    # pylint: disable=too-many-locals,too-many-statements
    store, direction, owner = enrolled
    config = relay_config(tmp_path)
    repository = config.repositories[0]
    monkeypatch.setattr(stalls, "optional_config", lambda: config)
    monkeypatch.setattr("llm_bus.policy.inbound.optional_config", lambda: config)
    recipient = "b/xyz/claude:worker"
    original = enqueue_remote(store, config, owner, recipient, "assign", direction=direction)
    message_id = cast("int", original["id"])
    with store.transaction() as db:
        db.execute(
            "INSERT INTO coordination_targets VALUES "
            "(:scope,:project_id,:recipient,:grant_id,:generation)",
            {**asdict(direction), "scope": repository.scope, "recipient": recipient},
        )
    record, now = prepare(store, owner, message_id)
    sender_denied = replace(
        config,
        repositories=(
            replace(repository, peers=(replace(repository.peers[0], send_messages=False),)),
        ),
    )
    monkeypatch.setattr(stalls, "optional_config", lambda: sender_denied)
    assert due(store, record, now) == []
    with store.transaction() as db:
        assert stalls.ack_state(db, record, message_id) is None
    monkeypatch.setattr(stalls, "optional_config", lambda: config)
    with store.transaction() as db:
        db.execute(
            "CREATE TRIGGER reject_remote_marker BEFORE INSERT ON coordination_ack_followups "
            "BEGIN SELECT RAISE(ABORT,'marker failed'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="marker failed"):
        due(store, record, now)
    with store.transaction() as db:
        assert db.execute("SELECT count(*) FROM remote_outbox").fetchone() == (1,)
        assert stalls.ack_state(db, record, message_id) is None
        db.execute("DROP TRIGGER reject_remote_marker")
    assert due(store, record, now) == []  # Remote sends never enter native wake dispatch.
    attempt = state(store, record, message_id)
    assert attempt.ping_message_id is not None
    remote = RemoteStore(store, config.connection)
    envelopes = remote.outgoing()
    assert len(envelopes) == 2
    ping = next(
        envelope for envelope, _status in envelopes if envelope["id"] != original["remote_id"]
    )
    assert ping.get("reply_to") == original["remote_id"]
    assert ping.get("coordination", {})["operation"] == "clarify"
    assert due(Store(store.path), record, now) == []
    assert remote.outgoing() == envelopes
    remote.record_sync_result("upload", ping["id"], now, error_code="unsupported_reply_link")
    deadline = timestamp(attempt.attempted_at) + timedelta(seconds=60)
    assert due(store, record, deadline - timedelta(microseconds=1)) == []
    if not respond:
        notice = due(Store(store.path), record, deadline)[0]
        assert (
            "Observed reason remote_upload_unsupported_reply_link; wake proof unknown"
            in notice["body"]
        )
        assert due(store, record, deadline) == []
        return
    reply: Delivery = {
        **delivery(),
        "sender": recipient,
        "recipient": "a/xyz/codex:owner",
        "body": "working",
        "reply_to": ping["id"],
    }
    remote.set_state(ping["id"], "acknowledged")
    report_config = replace(
        config,
        repositories=(
            replace(
                repository, peers=(replace(repository.peers[0], receive_reports=("received",)),)
            ),
        ),
    )
    pending = store.pending_count(OWNER)
    Reports(store, config.connection).receive(
        ping,
        {"message_id": ping["id"], "revision": 1, "status": "received", "reason": None},
        report_config,
    )
    assert store.pending_count(OWNER) == pending
    assert state(store, record, message_id).reply_received_at is None
    assert_original_unacknowledged(store, record, message_id)
    monitor_config = replace(
        config,
        repositories=(
            replace(repository, peers=(replace(repository.peers[0], receive_messages="monitor"),)),
        ),
    )
    monkeypatch.setattr("llm_bus.policy.inbound.optional_config", lambda: monitor_config)
    assert remote.admit_message({**reply, "id": str(uuid4())}, repository.scope) == (
        "monitor",
        None,
        True,
    )
    assert store.pending_count(OWNER) == pending
    assert state(store, record, message_id).reply_received_at is None
    monkeypatch.setattr("llm_bus.policy.inbound.optional_config", lambda: config)
    with pytest.raises(BusError, match="participants"):
        remote.admit_message({**reply, "sender": "b/xyz/claude:other"}, repository.scope)
    assert state(store, record, message_id).reply_received_at is None
    denied = replace(
        config,
        repositories=(
            replace(repository, peers=(replace(repository.peers[0], receive_messages="deny"),)),
        ),
    )
    monkeypatch.setattr("llm_bus.policy.inbound.optional_config", lambda: denied)
    assert remote.admit_message(reply, repository.scope) is None
    assert state(store, record, message_id).reply_received_at is None
    monkeypatch.setattr("llm_bus.policy.inbound.optional_config", lambda: config)
    admitted = remote.admit_message(reply, repository.scope)
    assert admitted is not None
    assert admitted[1] is not None
    assert state(store, record, message_id).reply_message_id == admitted[1]
    assert due(Store(store.path), record, now + timedelta(hours=1)) == []
