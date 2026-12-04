"""缺配额续办流程路由：把告警规则的「配额空态续办」场景暴露为稳定接口。

所有业务判断都在 ``app.services.gap_flow.GapFlowService``，本路由只做
参数接收与结果搬运。接口前缀 ``/api/gap`` 必须在通用资源路由之前注册，
避免 ``/api/{module}/{entry_id}`` 动态路由抢先匹配。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, model_validator

from app.services.gap_flow import gap_flow

router = APIRouter(prefix="/api/gap", tags=["缺配额续办"])

# 同一套处理函数在 /api/alert/gap 下提供别名，方便按「告警规则」模块
# 组织验收脚本；两条路由表指向同一领域服务，行为完全一致。
alert_router = APIRouter(prefix="/api/alert/gap", tags=["告警规则-缺配额续办"])


class RegisterEventIn(BaseModel):
    event_no: str | None = None
    quota_key: str | None = None
    rule_name: str | None = None
    source: str | None = None
    demand: Any = 1
    handled_by: str | None = None
    values: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _normalize_aliases(cls, data: Any) -> Any:
        """兼容 event_id/eventNo/缺额事件编号 等常见字段命名。"""
        if not isinstance(data, dict):
            return data
        if not data.get("event_no"):
            for key in (
                "event_id", "eventId", "eventNo", "event_no", "eventCode",
                "event_code", "缺额事件编号", "事件编号", "编号", "event",
            ):
                if data.get(key) not in (None, ""):
                    data["event_no"] = str(data[key])
                    break
        if not data.get("quota_key"):
            for key in (
                "quota_key", "quotaKey", "quota_id", "quotaId", "quota_code",
                "配额标识", "配额编号", "配额名称", "quota_name", "quotaName",
            ):
                if data.get(key) not in (None, ""):
                    data["quota_key"] = str(data[key])
                    break
        return data


class HandleIn(BaseModel):
    handled_by: str | None = None


class ReplenishIn(BaseModel):
    quota_name: str | None = None
    period_type: str | None = None
    max_calls: Any = None
    remaining: Any = None
    amount: Any = None
    owner: str | None = None
    note: str | None = None
    operator: str | None = None
    values: dict[str, Any] = Field(default_factory=dict)


class GrantIn(BaseModel):
    dispatcher_id: str | None = None
    dispatcher_name: str | None = None
    amount: Any = None
    operator: str | None = None


class ResendIn(BaseModel):
    dispatcher_id: str | None = None
    dispatcher_name: str | None = None
    reason: str | None = None
    operator: str | None = None


class ClaimIn(BaseModel):
    grant_no: str | None = None
    dispatcher_id: str | None = None
    dispatcher_name: str | None = None
    claimed_amount: Any = None


class ClaimResultIn(BaseModel):
    dispatcher_id: str | None = None
    dispatcher_name: str | None = None
    picked_up: bool = True
    amount: Any = None
    result: dict[str, Any] | None = None
    note: str | None = None


class CloseIn(BaseModel):
    closed_by: str | None = None
    reason: str | None = None
    resend: bool = False
    dispatcher_id: str | None = None
    dispatcher_name: str | None = None


class ActorIn(BaseModel):
    operator: str | None = None
    handled_by: str | None = None


@router.get("/overview")
def gap_overview() -> dict[str, Any]:
    return gap_flow.overview()


@router.get("/todos")
def gap_todos(only_actionable: bool = True) -> dict[str, Any]:
    items = gap_flow.list_todos(only_actionable=only_actionable)
    return {"items": items, "total": len(items)}


@router.get("/events")
def list_gap_events() -> dict[str, Any]:
    items = gap_flow.list_events()
    return {"items": items, "total": len(items)}


@router.post("/events")
def register_gap_event(payload: RegisterEventIn) -> dict[str, Any]:
    return gap_flow.register_event(
        event_no=payload.event_no or "",
        quota_key=payload.quota_key,
        rule_name=payload.rule_name,
        source=payload.source,
        demand=payload.demand,
        handled_by=payload.handled_by,
        values=payload.values,
    )


@router.get("/events/{event_no}")
def get_gap_event(event_no: str) -> dict[str, Any]:
    case = gap_flow.get_case(event_no)
    if case is None:
        raise HTTPException(status_code=404, detail=f"缺额事件 {event_no} 不存在")
    return case


@router.post("/events/{event_no}/handle")
def handle_gap_receipt(event_no: str, payload: HandleIn | None = None) -> dict[str, Any]:
    return gap_flow.handle_event(event_no, handled_by=(payload or HandleIn()).handled_by)


@router.post("/events/{event_no}/replenish")
def replenish_quota(event_no: str, payload: ReplenishIn) -> dict[str, Any]:
    return gap_flow.replenish_quota(
        event_no,
        quota_name=payload.quota_name,
        period_type=payload.period_type,
        max_calls=payload.max_calls,
        remaining=payload.remaining,
        amount=payload.amount,
        owner=payload.owner,
        note=payload.note,
        operator=payload.operator,
        values=payload.values,
    )


@router.post("/events/{event_no}/grant")
def grant_quota(event_no: str, payload: GrantIn | None = None) -> dict[str, Any]:
    payload = payload or GrantIn()
    return gap_flow.grant(
        event_no,
        dispatcher_id=payload.dispatcher_id,
        dispatcher_name=payload.dispatcher_name,
        amount=payload.amount,
        operator=payload.operator,
    )


@router.post("/events/{event_no}/resend")
def resend_application(event_no: str, payload: ResendIn | None = None) -> dict[str, Any]:
    payload = payload or ResendIn()
    return gap_flow.resend(
        event_no,
        dispatcher_id=payload.dispatcher_id,
        dispatcher_name=payload.dispatcher_name,
        reason=payload.reason,
        operator=payload.operator,
    )


@router.post("/events/{event_no}/claim")
def claim_credential(event_no: str, payload: ClaimIn | None = None) -> dict[str, Any]:
    payload = payload or ClaimIn()
    return gap_flow.claim(
        event_no,
        grant_no=payload.grant_no,
        dispatcher_id=payload.dispatcher_id,
        dispatcher_name=payload.dispatcher_name,
        claimed_amount=payload.claimed_amount,
    )


@router.post("/events/{event_no}/claim-result")
def submit_claim_result(event_no: str, payload: ClaimResultIn) -> dict[str, Any]:
    return gap_flow.submit_claim_result(
        event_no,
        dispatcher_id=payload.dispatcher_id,
        dispatcher_name=payload.dispatcher_name,
        picked_up=payload.picked_up,
        amount=payload.amount,
        result=payload.result,
        note=payload.note,
    )


@router.post("/events/{event_no}/close")
def close_case(event_no: str, payload: CloseIn | None = None) -> dict[str, Any]:
    payload = payload or CloseIn()
    return gap_flow.close_case(
        event_no,
        closed_by=payload.closed_by,
        reason=payload.reason,
        resend=payload.resend,
        dispatcher_id=payload.dispatcher_id,
        dispatcher_name=payload.dispatcher_name,
    )


@router.post("/events/{event_no}/verify")
def verify_grant(event_no: str, payload: ActorIn | None = None) -> dict[str, Any]:
    return gap_flow.verify_grant(event_no, operator=(payload or ActorIn()).operator)


@router.post("/events/{event_no}/recover")
def recover_event(event_no: str, payload: ActorIn | None = None) -> dict[str, Any]:
    return gap_flow.recover(event_no, operator=(payload or ActorIn()).operator)


@router.post("/events/{event_no}/end")
def end_event(event_no: str, payload: ActorIn | None = None) -> dict[str, Any]:
    return gap_flow.end_event(event_no, operator=(payload or ActorIn()).operator)


@router.get("/closures/{closure_no}")
def get_closure(closure_no: str) -> dict[str, Any]:
    closure = gap_flow.get_closure(closure_no)
    if closure is None:
        raise HTTPException(status_code=404, detail=f"结案记录 {closure_no} 不存在")
    return closure


# ---- /api/alert/gap/* 别名路由：与 /api/gap/* 共用处理函数 ----

_ALIAS_ROUTES: list[tuple[str, str, Any]] = [
    ("/overview", "GET", gap_overview),
    ("/todos", "GET", gap_todos),
    ("/events", "GET", list_gap_events),
    ("/events", "POST", register_gap_event),
    ("/events/{event_no}", "GET", get_gap_event),
    ("/events/{event_no}/handle", "POST", handle_gap_receipt),
    ("/events/{event_no}/replenish", "POST", replenish_quota),
    ("/events/{event_no}/grant", "POST", grant_quota),
    ("/events/{event_no}/resend", "POST", resend_application),
    ("/events/{event_no}/claim", "POST", claim_credential),
    ("/events/{event_no}/claim-result", "POST", submit_claim_result),
    ("/events/{event_no}/close", "POST", close_case),
    ("/events/{event_no}/verify", "POST", verify_grant),
    ("/events/{event_no}/recover", "POST", recover_event),
    ("/events/{event_no}/end", "POST", end_event),
    ("/closures/{closure_no}", "GET", get_closure),
]
for _path, _method, _func in _ALIAS_ROUTES:
    alert_router.add_api_route(_path, _func, methods=[_method])
