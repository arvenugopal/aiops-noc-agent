"""Approval API Lambda behind API Gateway (HTTP API, Cognito JWT authorizer).

``POST /approvals/{request_id}/approve`` and ``/reject`` with body
``{"proposal_hash": "...", "comment": "..."}``. The approver's identity and groups come only from
the verified JWT claims, never from the request body. When the request reaches its required number
of approvers the Step Functions task token is released with ``SendTaskSuccess``; a rejection sends
``SendTaskFailure`` and the workflow ends without touching a device.
"""

from __future__ import annotations

import json
from typing import Any

from aiops_noc.agent.approval import ApprovalError, ApprovalGate
from aiops_noc.agent.decision_log import DecisionLog


def _claims(event: dict[str, Any]) -> tuple[str, set[str]]:
    claims = event.get("requestContext", {}).get("authorizer", {}).get("jwt", {}).get("claims", {})
    user = claims.get("email") or claims.get("username") or ""
    raw = claims.get("cognito:groups", "")
    if isinstance(raw, list):
        groups = set(raw)
    else:
        groups = {g.strip(" []") for g in str(raw).replace(",", " ").split() if g.strip(" []")}
    return user, groups


def _resp(status: int, body: dict[str, Any]) -> dict[str, Any]:
    return {"statusCode": status, "headers": {"content-type": "application/json"}, "body": json.dumps(body)}


def handler(
    event: dict[str, Any],
    context: Any = None,
    *,
    store: Any,
    sfn: Any,
    log: DecisionLog,
    now_minute: int,
) -> dict[str, Any]:
    params = event.get("pathParameters") or {}
    request_id, action = params.get("request_id", ""), params.get("action", "")
    if action not in ("approve", "reject"):
        return _resp(404, {"error": "unknown action"})
    try:
        body = json.loads(event.get("body") or "{}")
    except json.JSONDecodeError:
        return _resp(400, {"error": "body must be JSON"})
    user, groups = _claims(event)
    try:
        req, token = store.get(request_id)
    except KeyError:
        return _resp(404, {"error": "unknown approval request"})
    gate = ApprovalGate()
    gate._requests[req.request_id] = req
    try:
        if action == "approve":
            req = gate.approve(
                request_id, user, groups, now_minute, body.get("proposal_hash", ""), body.get("comment", "")
            )
        else:
            req = gate.reject(
                request_id,
                user,
                groups,
                now_minute,
                body.get("proposal_hash", ""),
                body.get("reason", "rejected"),
            )
    except ApprovalError as exc:
        log.append(req.incident_id, "approval_refused", {"request_id": request_id, "user": user, "error": str(exc)})
        return _resp(403, {"error": str(exc)})
    store.save(req, token)
    log.append(req.incident_id, f"approval_{action}", {"request_id": request_id, "user": user, "status": req.status})
    if req.status == "approved":
        sfn.send_task_success(taskToken=token, output=json.dumps({"request_id": request_id, "status": "approved"}))
    elif req.status == "rejected":
        sfn.send_task_failure(taskToken=token, error="Rejected", cause=f"rejected by {user}")
    return _resp(200, {"request_id": request_id, "status": req.status, "approvals": len(req.approvals)})
