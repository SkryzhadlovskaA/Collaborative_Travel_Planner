"""Model-first tests: collaboration contracts, without Docker or RabbitMQ.

These tests specify the interfaces (majority, event envelope, idempotency)
that the services must obey. They can be run before a full stack is up.
"""

from datetime import datetime, timezone
from uuid import UUID, uuid4

from kompass_shared.event_model import build_event, json_default
from kompass_shared.rules import first_delivery, majority_reached


class TestMajority:
    def test_one_member_one_yes(self) -> None:
        assert majority_reached(1, 1) is True

    def test_two_members_need_both_yes(self) -> None:
        assert majority_reached(1, 2) is False
        assert majority_reached(2, 2) is True

    def test_three_members_need_two_yes(self) -> None:
        assert majority_reached(1, 3) is False
        assert majority_reached(2, 3) is True

    def test_empty_group_never_has_majority(self) -> None:
        assert majority_reached(0, 0) is False
        assert majority_reached(1, 0) is False


class TestEventEnvelope:
    def test_required_fields(self) -> None:
        event_id, body = build_event(
            "vote.completed",
            {"proposal_id": "p1"},
            "vote-service",
        )
        assert body["event_id"] == str(event_id)
        assert body["event_type"] == "vote.completed"
        assert body["producer"] == "vote-service"
        assert "occurred_at" in body
        assert body["payload"] == {"proposal_id": "p1"}

    def test_stable_event_id_is_kept(self) -> None:
        given = uuid4()
        event_id, body = build_event("vote.cast", {}, "vote-service", event_id=given)
        assert event_id == given
        assert body["event_id"] == str(given)

    def test_json_default_serialises_uuid_and_datetime(self) -> None:
        uid = uuid4()
        when = datetime(2026, 1, 2, tzinfo=timezone.utc)
        assert json_default(uid) == str(uid)
        assert json_default(when) == when.isoformat()


class TestIdempotency:
    def test_same_event_id_is_applied_once(self) -> None:
        processed: set[UUID] = set()
        event_id = uuid4()
        assert first_delivery(processed, event_id) is True
        assert first_delivery(processed, event_id) is False
        assert first_delivery(processed, uuid4()) is True
