import dataclasses

import pytest

from aiops_noc.agent.approval import ApprovalError, ApprovalGate, proposal_hash
from aiops_noc.agent.executor import Executor, MockDeviceDriver
from aiops_noc.agent.guardrails import KillSwitch, KillSwitchEngaged
from aiops_noc.agent.runbooks import RUNBOOKS, build_proposal

APPROVERS = {"noc-approvers"}


@pytest.fixture()
def optic_proposal():
    return build_proposal(
        "P-1",
        "INC-1",
        "optic_degradation",
        {"device": "agg1", "interface": "Eth1/2", "peer_device": "leaf2", "peer_interface": "Eth1/49"},
        ("E1", "E2"),
    )


@pytest.fixture()
def ddos_proposal():
    return build_proposal("P-2", "INC-2", "ddos_surge", {"device": "edge2", "prefix": "203.0.113.10/32"}, ("E1",))


def test_proposal_covers_both_ends_with_rollback(optic_proposal):
    p = optic_proposal
    assert p.devices == ("agg1", "leaf2")
    assert "interface Eth1/49" in p.commands["leaf2"]
    assert "no cost" in p.rollback["agg1"]
    assert "agg1 Eth1/2" in p.follow_up


def test_runbook_parameters_are_required():
    with pytest.raises(ValueError):
        build_proposal("P", "I", "ddos_surge", {"device": "edge1"}, ())
    assert build_proposal("P", "I", "transient_congestion", {}, ()) is None
    assert build_proposal("P", "I", "made_up", {}, ()) is None
    assert all(rb.risk in ("low", "medium", "high") for rb in RUNBOOKS.values())


def test_agent_cannot_approve(optic_proposal):
    gate = ApprovalGate()
    req = gate.request(optic_proposal, now=100)
    with pytest.raises(ApprovalError):
        gate.approve(req.request_id, "agent:noc-agent", APPROVERS, 101, req.proposal_hash)


def test_approver_group_and_hash_binding(optic_proposal):
    gate = ApprovalGate()
    req = gate.request(optic_proposal, now=100)
    with pytest.raises(ApprovalError):
        gate.approve(req.request_id, "viewer@example.com", {"noc-viewers"}, 101, req.proposal_hash)
    with pytest.raises(ApprovalError, match="hash"):
        gate.approve(req.request_id, "ops.lead@example.com", APPROVERS, 101, "0" * 64)
    gate.approve(req.request_id, "ops.lead@example.com", APPROVERS, 101, req.proposal_hash)
    assert req.status == "approved"


def test_high_risk_needs_two_different_people(ddos_proposal):
    gate = ApprovalGate()
    req = gate.request(ddos_proposal, now=10)
    gate.approve(req.request_id, "a@example.com", APPROVERS, 11, req.proposal_hash)
    assert req.status == "pending"
    with pytest.raises(ApprovalError, match="second"):
        gate.approve(req.request_id, "a@example.com", APPROVERS, 12, req.proposal_hash)
    gate.approve(req.request_id, "b@example.com", APPROVERS, 12, req.proposal_hash)
    assert req.status == "approved"


def test_expiry_freeze_and_rejection(optic_proposal):
    gate = ApprovalGate(freeze_windows=[(200, 260)])
    req = gate.request(optic_proposal, now=100)
    with pytest.raises(ApprovalError, match="expired"):
        gate.approve(req.request_id, "a@example.com", APPROVERS, 140, req.proposal_hash)
    req2 = gate.request(dataclasses.replace(optic_proposal, proposal_id="P-9"), now=205)
    with pytest.raises(ApprovalError, match="freeze"):
        gate.approve(req2.request_id, "a@example.com", APPROVERS, 206, req2.proposal_hash)
    gate.reject(req2.request_id, "a@example.com", APPROVERS, 207, req2.proposal_hash, "not now")
    assert req2.status == "rejected"
    with pytest.raises(ApprovalError):
        gate.get("APR-missing")


def _approved(gate, proposal, now):
    req = gate.request(proposal, now)
    for user in ("a@example.com", "b@example.com")[: proposal.approvers_required]:
        gate.approve(req.request_id, user, APPROVERS, now + 1, req.proposal_hash)
    return req


def test_executor_dry_run_by_default(optic_proposal, state):
    req = _approved(ApprovalGate(), optic_proposal, 135)
    driver = MockDeviceDriver()
    result = Executor(driver).execute(optic_proposal, req, state.at(138))
    assert result.status == "dry_run" and driver.sent == []
    assert any("redundant_path_headroom: pass" in d for d in result.detail)


def test_executor_live_apply_and_rollback(optic_proposal, state):
    req = _approved(ApprovalGate(), optic_proposal, 135)
    driver = MockDeviceDriver()
    assert Executor(driver, live=True).execute(optic_proposal, req, state.at(138)).status == "applied"
    assert [d for d, _ in driver.sent] == ["agg1", "leaf2"]
    bad = MockDeviceDriver(fail_postchecks={"drained_link_quiet"})
    res = Executor(bad, live=True).execute(optic_proposal, req, state.at(138))
    assert res.status == "rolled_back"
    assert [d for d, _ in bad.sent] == ["agg1", "leaf2", "leaf2", "agg1"]


def test_executor_refuses_unapproved_changed_or_expired(optic_proposal, state):
    gate = ApprovalGate()
    req = gate.request(optic_proposal, 135)
    ex = Executor(MockDeviceDriver(), live=True)
    with pytest.raises(ApprovalError):
        ex.execute(optic_proposal, req, state.at(136))
    gate.approve(req.request_id, "a@example.com", APPROVERS, 136, req.proposal_hash)
    tampered = dataclasses.replace(optic_proposal, commands={"agg1": ("reload",), "leaf2": ()})
    assert proposal_hash(tampered) != req.proposal_hash
    with pytest.raises(ApprovalError, match="changed"):
        ex.execute(tampered, req, state.at(137))
    with pytest.raises(ApprovalError, match="expired"):
        ex.execute(optic_proposal, req, state.at(200))


def test_precheck_blocks_when_backup_path_is_hot(state, reference_day):
    cut = next(f for f in reference_day.faults if f.kind == "fiber_cut")
    # Draining agg3's other uplink while core1-agg3 is cut would leave no path: pre-check must block.
    p = build_proposal(
        "P-3",
        "INC-3",
        "optic_degradation",
        {"device": "agg3", "interface": "Hu1/0/2", "peer_device": "core2", "peer_interface": "Hu0/0/2/3"},
        (),
    )
    req = _approved(ApprovalGate(), p, cut.start + 5)
    res = Executor(MockDeviceDriver(), live=True).execute(p, req, state.at(cut.start + 6))
    assert res.status == "blocked"


def test_executor_checks_kill_switch(optic_proposal, state):
    req = _approved(ApprovalGate(), optic_proposal, 135)
    with pytest.raises(KillSwitchEngaged):
        Executor(MockDeviceDriver(), KillSwitch(reader=lambda: True)).execute(optic_proposal, req, state.at(136))
