"""DynamoDB-backed stores. Clients are injected so the code is tested without an AWS account."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

from aiops_noc.agent.approval import ApprovalRequest
from aiops_noc.agent.decision_log import LogRecord


def _plain(obj: Any) -> Any:
    return json.loads(json.dumps(obj, default=str), parse_float=Decimal)


class DynamoLogStore:
    """Append-only decision log. A conditional put refuses to overwrite an existing sequence number,
    and the table's IAM policy grants PutItem and Query only: no UpdateItem, no DeleteItem."""

    def __init__(self, table: Any) -> None:
        self.table = table

    def write(self, record: LogRecord) -> None:
        self.table.put_item(
            Item={
                "pk": "LOG",
                "seq": record.seq,
                "incident_id": record.incident_id,
                "kind": record.kind,
                "payload": json.dumps(record.payload, sort_keys=True),
                "at": record.at,
                "prev_hash": record.prev_hash,
                "hash": record.hash,
            },
            ConditionExpression="attribute_not_exists(seq)",
        )

    def read(self, incident_id: str | None = None) -> list[LogRecord]:
        items: list[dict[str, Any]] = []
        kwargs: dict[str, Any] = {
            "KeyConditionExpression": "pk = :pk",
            "ExpressionAttributeValues": {":pk": "LOG"},
        }
        while True:
            resp = self.table.query(**kwargs)
            items.extend(resp.get("Items", []))
            if "LastEvaluatedKey" not in resp:
                break
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        out = [
            LogRecord(
                seq=int(i["seq"]),
                incident_id=i["incident_id"],
                kind=i["kind"],
                payload=json.loads(i["payload"]),
                at=i["at"],
                prev_hash=i["prev_hash"],
                hash=i["hash"],
            )
            for i in items
        ]
        out.sort(key=lambda r: r.seq)
        return [r for r in out if incident_id is None or r.incident_id == incident_id]


class DynamoApprovalStore:
    def __init__(self, table: Any) -> None:
        self.table = table

    def put(self, req: ApprovalRequest, task_token: str) -> None:
        self.table.put_item(Item=_plain({**req.to_dict(), "task_token": task_token}))

    def get(self, request_id: str) -> tuple[ApprovalRequest, str]:
        item = self.table.get_item(Key={"request_id": request_id}).get("Item")
        if not item:
            raise KeyError(request_id)
        item = json.loads(json.dumps(item, default=str))
        token = item.pop("task_token")
        item.pop("status", None)
        for k in ("approvers_required", "requested_minute", "expires_minute"):
            item[k] = int(float(item[k]))
        return ApprovalRequest(**item), token

    def save(self, req: ApprovalRequest, task_token: str) -> None:
        self.put(req, task_token)
