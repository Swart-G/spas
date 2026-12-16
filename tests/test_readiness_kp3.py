import time
from uuid import uuid4

import pytest

from apps.mvp.agents import DiagnosticAgent
from core.incidents.demo import HOLD_LOG, STOPPED_LOG, UNREADY, UNREADY_LOG
from shared.contracts.messages import AgentMessage, RoleEnum, StageEnum


class Readings:
    def __init__(self, *snapshots):
        self.items = iter(snapshots)
    async def call(self, tool, args):
        if tool == "get_service_state":
            self.state, self.log, self.ready = next(self.items)
        kind, value = {
            "get_service_state": ("state", self.state),
            "get_service_logs": ("logs", self.log),
            "check_service_availability": ("availability", self.ready),
        }[tool]
        return dict(kind=kind, service="demo-service", output=value,
                    status="succeeded", observed_at=time.time())


def event(stage, **facts):
    return AgentMessage(incident_id=uuid4(), receiver=RoleEnum.DIAGNOSTIC, stage=stage,
                        task_description="Check service", payload=facts)


@pytest.mark.asyncio
async def test_ready_evidence_is_separate_from_stop():
    agent = DiagnosticAgent(Readings(("running", UNREADY_LOG, "unavailable")))
    result = await agent.process(event(StageEnum.DIAGNOSIS, knowledge_candidates=[]))
    assert result.is_success and result.output_data["root_cause"] == UNREADY
    evidence = result.model_dump()["output_data"]["knowledge_evidence"]
    assert evidence["instructions"]["source_ids"] == ["demo-readiness-v1"]
    assert not evidence["incidents"]["source_ids"]


@pytest.mark.asyncio
@pytest.mark.parametrize("snapshot", [
    ("running", HOLD_LOG, "unavailable"), ("running", STOPPED_LOG, "unavailable"),
    ("running", "other", "unavailable"), ("running", UNREADY_LOG, "available"),
    ("stopped", UNREADY_LOG, "unavailable"),
])
async def test_unconfirmed_503_does_not_authorize_replacement(snapshot):
    result = await DiagnosticAgent(Readings(snapshot)).process(event(StageEnum.DIAGNOSIS))
    assert not result.is_success


@pytest.mark.asyncio
async def test_false_close_prevented_after_positive_first_check():
    agent = DiagnosticAgent(Readings(("running", "ready", "available"),
                                      ("stopped", STOPPED_LOG, "unavailable")), stability_seconds=.01)
    result = await agent.process(event(StageEnum.VERIFICATION, execution_results=[{"status":"succeeded"}]))
    assert result.is_success and result.output_data["resolved"] is False
