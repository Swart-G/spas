from datetime import timedelta

from apps.incident_tui.fixture import FIXED_NOW, Demo, fixture_id
from apps.incident_tui.model import incident_detail, incident_list


def test_audit_has_real_roles_and_marks_inferred_transfers():
    detail = Demo().cases[fixture_id(1)]
    active = detail.active_event
    assert active.kind == "dispatch"
    assert active.stage == "verification"
    assert active.edge == ("Orchestrator", "Diagnostic")
    assert active.inferred
    assert FIXED_NOW - active.at == timedelta(seconds=12)

    results = [event for event in detail.activity if event.kind == "finished"]
    assert results[-1].edge == ("Worker", "Orchestrator")
    assert not results[-1].inferred
    assert results[-1].elapsed == timedelta(seconds=3)
    retry = next(event for event in detail.activity if event.kind == "replan")
    assert retry.attempt == 1
    assert retry.reason == "Исполнение не началось"

    start = next(event for event in detail.activity if event.kind == "execution_start")
    end = next(event for event in detail.activity if event.kind == "execution_end")
    assert start.edge == ("Worker", "Safety/Executor") and start.inferred
    assert end.edge is None and end.elapsed == timedelta(seconds=1)


def test_refusal_and_reconciliation_are_distinct():
    cases = Demo().cases
    denied = cases[fixture_id(2)]
    review = cases[fixture_id(3)]
    assert denied.incident.badge == ("×", "Сбой")
    assert review.incident.badge == ("!", "Ждёт сверки")
    assert review.incident.error == "execution_unconfirmed"
    assert not denied.active_event and not review.active_event
    assert any(event.label == "Отказ Safety" for event in denied.activity)
    assert any(event.label == "Итог неизвестен" for event in review.activity)


def test_only_validated_knowledge_fields_are_projected():
    incident_id, previous, conflict = (fixture_id(i) for i in (1, 2, 3))
    message = fixture_id(4)
    raw = {"incident_id": incident_id, "knowledge_refs": [previous, "arbitrary"]}
    evidence = {
        "incidents": {
            "operation": "search_verified_incidents",
            "source_ids": [previous, "SECRET"],
            "conflicting_source_ids": [conflict],
        },
        "instructions": {
            "operation": "search_allowed_instructions",
            "source_ids": ["demo-maintenance-hold-v1", "arbitrary"],
        },
    }
    audit = {
        "events": [],
        "executor": [],
        "diagnostic_knowledge": [{"message_id": message, "evidence": evidence}],
    }
    detail = incident_detail(raw, audit, incident_id)
    assert [(row.kind, row.id, row.message) for row in detail.sources] == [
        ("case", previous, message),
        ("conflict", conflict, message),
        ("instruction", "demo-maintenance-hold-v1", message),
    ]


def test_safe_history_fallback_ignores_free_text_and_does_not_invent_transfers():
    poison = "\x1b]52;sensitive\x07"
    incident_id, message = fixture_id(1), fixture_id(2)
    raw = {
        "incident_id": incident_id,
        "title": poison,
        "status": poison,
        "next_stage": ["unknown"],
        "last_error": poison,
        "history": [
            {
                "incident_id": incident_id,
                "message_id": message,
                "stage": "diagnosis",
                "sender": "diagnostic_agent",
                "receiver": "orchestrator",
                "is_success": True,
                "error_message": poison,
                "output_data": {"logs": poison, "argv": [poison]},
            }
        ],
    }
    (summary,) = incident_list([raw, {"incident_id": poison}])
    detail = incident_detail(raw, None, incident_id)
    assert summary.caption == "Инцидент"
    assert not detail.has_audit and detail.active_event is None
    (result,) = detail.activity
    assert result.edge == ("Diagnostic", "Orchestrator") and not result.inferred
    assert poison not in repr(detail)


def test_interrupted_stage_clears_active_dispatch_without_a_message_id():
    incident_id, message = fixture_id(1), fixture_id(2)
    raw = {"incident_id": incident_id, "status": "investigating"}
    event = {"incident_id": incident_id, "stage": "diagnosis", "attempt": 1}
    audit = {
        "events": [
            dict(event, seq=1, kind="dispatch", message_id=message, at=FIXED_NOW.isoformat()),
            dict(event, seq=2, kind="interrupted"),
        ],
        "executor": [],
    }
    assert incident_detail(raw, audit, incident_id).active_event is None
