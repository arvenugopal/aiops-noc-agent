import base64
import json
from contextlib import contextmanager

import pytest

from aiops_noc.agent.approval import ApprovalGate
from aiops_noc.agent.decision_log import DecisionLog, verify
from aiops_noc.agent.llm import BedrockReasoner, OfflineReasoner
from aiops_noc.agent.runbooks import build_proposal
from aiops_noc.aws import approval_api, ingest_handler, runtime_app
from aiops_noc.aws.stores import DynamoApprovalStore, DynamoLogStore
from tests.conftest import incident_for


class FakeTable:
    def __init__(self):
        self.items = []

    def put_item(self, Item, ConditionExpression=None):
        if ConditionExpression and any(i.get("seq") == Item.get("seq") and "seq" in Item for i in self.items):
            raise RuntimeError("ConditionalCheckFailed")
        self.items = [
            i for i in self.items if i.get("request_id") is None or i.get("request_id") != Item.get("request_id")
        ]
        self.items.append(Item)

    def get_item(self, Key):
        k, v = next(iter(Key.items()))
        return {"Item": next((i for i in self.items if i.get(k) == v), None)}

    def query(self, **kw):
        return {"Items": list(self.items)}

    @contextmanager
    def batch_writer(self):
        yield self


def test_parse_syslog_lines():
    a = ingest_handler.parse_syslog(
        "2026-12-01T05:00:00+08:00 core1 %LINK-3-UPDOWN: Interface Hu0/0/2/3, changed state to down"
    )
    assert a["kind"] == "alarm" and a["alarm_type"] == "LinkDown" and a["interface"] == "Hu0/0/2/3"
    up = ingest_handler.parse_syslog(
        "2026-12-01T05:00:00+08:00 core1 %LINK-3-UPDOWN: Interface Hu0/0/2/3, changed state to up"
    )
    assert up["kind"] == "event"
    assert ingest_handler.parse_syslog("garbage") is None
    sec = ingest_handler.parse_syslog("2026-12-01T05:00:00+08:00 edge1 %SYS-5-CONFIG: snmp-server community s3cr3t RO")
    assert "s3cr3t" not in sec["message"]


def test_firehose_transformation_roundtrip():
    lines = ["2026-12-01T05:00:00+08:00 agg4 %SYS-3-CPUHOG: Task is running for (2004)msecs", "not syslog"]
    event = {
        "records": [
            {"recordId": str(i), "data": base64.b64encode(line.encode()).decode()} for i, line in enumerate(lines)
        ]
    }
    table = FakeTable()
    out = ingest_handler.handler(event, table=table)
    assert [r["result"] for r in out["records"]] == ["Ok", "Ok"]
    assert table.items[0]["alarm_type"] == "CpuHog"


def test_cloudwatch_alarm_event():
    event = {
        "source": "aws.cloudwatch",
        "time": "2026-12-01T05:00:00Z",
        "detail": {
            "alarmName": "HighUtilization",
            "state": {"value": "ALARM", "reason": "util > 90%"},
            "configuration": {
                "metrics": [{"metricStat": {"metric": {"dimensions": {"Device": "edge2", "Interface": "Hu0/0/0/0"}}}}]
            },
        },
    }
    table = FakeTable()
    assert ingest_handler.handler(event, table=table) == {"stored": 1}
    assert table.items[0]["device"] == "edge2"
    ok = {**event, "detail": {**event["detail"], "state": {"value": "OK"}}}
    assert ingest_handler.handler(ok, table=FakeTable()) == {"stored": 0}


def test_dynamo_log_store_is_append_only():
    table = FakeTable()
    log = DecisionLog(DynamoLogStore(table))
    log.append("INC-1", "a", {"x": 1.5})
    log.append("INC-1", "b", {"x": 2})
    recs = DynamoLogStore(table).read("INC-1")
    assert verify(recs)[0] and len(recs) == 2
    with pytest.raises(RuntimeError):
        DynamoLogStore(table).write(recs[0])


class FakeSfn:
    def __init__(self):
        self.calls = []

    def send_task_success(self, **kw):
        self.calls.append(("success", kw))

    def send_task_failure(self, **kw):
        self.calls.append(("failure", kw))


def _event(request_id, action, user, groups, body):
    return {
        "pathParameters": {"request_id": request_id, "action": action},
        "body": json.dumps(body),
        "requestContext": {"authorizer": {"jwt": {"claims": {"email": user, "cognito:groups": groups}}}},
    }


def test_approval_api_releases_task_token_after_two_approvals():
    p = build_proposal("P-9", "INC-9", "ddos_surge", {"device": "edge2", "prefix": "203.0.113.10/32"}, ())
    req = ApprovalGate().request(p, now=10)
    store, sfn, log = DynamoApprovalStore(FakeTable()), FakeSfn(), DecisionLog()
    store.put(req, "token-123")
    kw = dict(store=store, sfn=sfn, log=log, now_minute=12)
    body = {"proposal_hash": req.proposal_hash}
    r = approval_api.handler(_event(req.request_id, "approve", "a@example.com", "[noc-approvers]", body), **kw)
    assert r["statusCode"] == 200 and json.loads(r["body"])["status"] == "pending" and not sfn.calls
    r = approval_api.handler(_event(req.request_id, "approve", "a@example.com", "[noc-approvers]", body), **kw)
    assert r["statusCode"] == 403
    r = approval_api.handler(_event(req.request_id, "approve", "b@example.com", ["noc-approvers"], body), **kw)
    assert json.loads(r["body"])["status"] == "approved"
    assert sfn.calls == [
        (
            "success",
            {
                "taskToken": "token-123",
                "output": json.dumps({"request_id": req.request_id, "status": "approved"}),
            },
        )
    ]


def test_approval_api_rejects_wrong_group_and_unknown_requests():
    p = build_proposal("P-8", "INC-8", "bgp_policy_change", {"device": "edge1"}, ())
    req = ApprovalGate().request(p, now=10)
    store, sfn = DynamoApprovalStore(FakeTable()), FakeSfn()
    store.put(req, "tok")
    kw = dict(store=store, sfn=sfn, log=DecisionLog(), now_minute=11)
    body = {"proposal_hash": req.proposal_hash}
    assert (
        approval_api.handler(_event(req.request_id, "approve", "x@example.com", "[noc-viewers]", body), **kw)[
            "statusCode"
        ]
        == 403
    )
    assert (
        approval_api.handler(_event("APR-nope", "approve", "x@example.com", "[noc-approvers]", body), **kw)[
            "statusCode"
        ]
        == 404
    )
    assert (
        approval_api.handler(_event(req.request_id, "delete", "x@example.com", "[noc-approvers]", body), **kw)[
            "statusCode"
        ]
        == 404
    )
    r = approval_api.handler(
        _event(req.request_id, "reject", "x@example.com", "[noc-approvers]", {**body, "reason": "wrong window"}),
        **kw,
    )
    assert json.loads(r["body"])["status"] == "rejected" and sfn.calls[0][0] == "failure"


def test_runtime_invoke_with_offline_reasoner(day_signals, reference_day, state):
    _, _, incidents = day_signals
    cut = next(f for f in reference_day.faults if f.kind == "fiber_cut")
    inc = incident_for(incidents, cut)
    out = runtime_app.invoke(
        {"incident_id": inc.incident_id, "tenant": "sg-dc1", "minute": inc.opened_minute + 10},
        load_incident=lambda _id: inc,
        load_state=lambda m: state.at(m),
        log=DecisionLog(),
        reasoner=OfflineReasoner(),
    )
    assert out["root_cause"] == "fiber_cut" and out["tenant"] == "sg-dc1"
    with pytest.raises(ValueError):
        runtime_app.validate_payload({"incident_id": "x", "tenant": "t", "minute": 1})


def test_build_reasoner_defaults_offline_without_model(monkeypatch):
    monkeypatch.delenv("BEDROCK_MODEL_ID", raising=False)
    assert runtime_app.build_reasoner().name == "offline-rules"
    monkeypatch.setenv("BEDROCK_MODEL_ID", "arn:aws:bedrock:ap-southeast-1:111122223333:inference-profile/example")
    monkeypatch.setenv("BEDROCK_GUARDRAIL_ID", "gr-123")
    r = runtime_app.build_reasoner(bedrock_client=object())
    assert r.name == "bedrock" and r.guardrail_id == "gr-123"


class FakeBedrock:
    def __init__(self, text, stop="end_turn"):
        self.text, self.stop, self.kwargs = text, stop, None

    def converse(self, **kw):
        self.kwargs = kw
        return {
            "output": {"message": {"content": [{"text": self.text}]}},
            "stopReason": self.stop,
            "usage": {"inputTokens": 1200, "outputTokens": 90},
        }


def test_bedrock_reasoner_sends_guardrail_and_counts_tokens():
    client = FakeBedrock('{"action": "tool", "tool": "incident_signals", "args": {}}')
    r = BedrockReasoner(client, "arn:aws:bedrock:ap-southeast-1:111122223333:inference-profile/example", "gr-1", "3")
    reply = r.next_step({"incident": {}})
    assert reply.step["tool"] == "incident_signals"
    assert (reply.input_tokens, reply.output_tokens) == (1200, 90)
    assert client.kwargs["guardrailConfig"]["guardrailIdentifier"] == "gr-1"
    assert client.kwargs["inferenceConfig"]["temperature"] == 0.0
    with pytest.raises(ValueError):
        BedrockReasoner(FakeBedrock("{}", stop="guardrail_intervened"), "m").next_step({})


def test_signals_from_table_items():
    from aiops_noc.aws.signals import to_signals

    items = [
        {
            "kind": "alarm",
            "device": "core1",
            "interface": "Hu0/0/2/3",
            "alarm_type": "LinkDown",
            "severity": "critical",
            "source": "syslog",
            "message": "down",
            "at": "2026-12-01T05:00:00+08:00",
        },
        {
            "kind": "anomaly",
            "entity": "agg1:Eth1/2",
            "device": "agg1",
            "score": "0.71",
            "model_version": "v3",
            "top_features": [["rx_drop_db", "6.2"]],
            "at": "2026-12-01T05:01:00+08:00",
        },
        {"kind": "event", "device": "edge1", "at": "2026-12-01T05:01:00+08:00"},
        {
            "kind": "alarm",
            "device": "old",
            "alarm_type": "X",
            "severity": "minor",
            "source": "s",
            "at": "2026-11-30T05:00:00+08:00",
        },
    ]
    since = int(__import__("datetime").datetime.fromisoformat("2026-12-01T04:00:00+08:00").timestamp() // 60)
    alarms, anomalies = to_signals(items, since)
    assert [a.alarm_type for a in alarms] == ["LinkDown"]
    assert anomalies[0].top_features == (("rx_drop_db", 6.2),)


def test_proposal_payload_roundtrip():
    from aiops_noc.agent.approval import proposal_hash
    from aiops_noc.aws.lambdas import proposal_from_payload

    p = build_proposal("P-1", "INC-1", "cpu_runaway", {"device": "agg4", "process": "snmpd"}, ())
    back = proposal_from_payload({**p.canonical(), "title": p.title})
    assert proposal_hash(back) == proposal_hash(p) and back.approvers_required == 2
