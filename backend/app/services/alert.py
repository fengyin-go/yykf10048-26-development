"""告警规则领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

在通用告警规则骨架之上，本服务承接「缺配额续办」场景：
- 登记告警时若带 ``缺额事件编号``，直接进入缺配额流程并返回告警待办镜像；
- 针对缺额事件待办执行的中文场景动作（办理回执、补建配额、发放、重送、
  领取、补交结果、结案、核验、恢复、结束）分派给
  :class:`app.services.gap_flow.GapFlowService`；
- 其余通用动作（告警确认/提交确认/撤回记录）仍走基类状态流转。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.gap_flow import gap_flow
from app.store import store


class AlertService(BaseModuleService):
    MODULE = "alert"
    ENTITY = "告警规则"
    OPERATION_TERM = "告警确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["规则名称", "监控指标", "告警阈值", "通知渠道", "负责人", "附注"]
    REQUIRED_FIELDS = ["规则名称", "监控指标", "告警阈值"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"告警确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    # 通用动作接口上可用的缺配额续办动作别名 → gap_flow 方法名。
    GAP_ACTION_ALIASES: dict[str, str] = {
        "办理缺配额回执": "handle",
        "缺配额办理": "handle",
        "补建配额": "replenish",
        "凭回执补建配额": "replenish",
        "凭回执发放": "grant",
        "发放额度": "grant",
        "重送原申请": "resend",
        "断线重送": "resend",
        "远端领取凭据": "claim",
        "远端领取": "claim",
        "领取凭据": "claim",
        "补交领取结果": "claim_result",
        "告警回执": "claim_result",
        "另一岗结案": "close",
        "结案": "close",
        "结案并重送": "close_resend",
        "核验实际发放": "verify",
        "核验发放": "verify",
        "标记已恢复": "recover",
        "恢复告警": "recover",
        "结束缺额事件": "end",
        "结束事件": "end",
    }

    def create_entry(
        self, values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, list[str]]:
        event_no = str(
            values.get("缺额事件编号") or values.get("event_no") or ""
        ).strip()
        if not event_no:
            return super().create_entry(values)
        outcome = gap_flow.register_event(
            event_no=event_no,
            quota_key=str(
                values.get("配额标识")
                or values.get("配额编号")
                or values.get("quota_key")
                or event_no
            ),
            rule_name=str(values.get("规则名称") or ""),
            source=str(values.get("监控指标") or ""),
            demand=values.get("申请额度") or values.get("demand") or 1,
            handled_by=str(values.get("负责人") or ""),
            values=values,
        )
        if outcome.get("ok"):
            return outcome["alert"], []
        return None, [outcome.get("message", "缺额事件登记失败")]

    def run_action(
        self,
        entry_id: int,
        action: str,
        remark: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        action = (action or "").strip()
        operation = self.GAP_ACTION_ALIASES.get(action)
        if operation is None:
            return super().run_action(entry_id, action, remark, params)

        entry = store.find(self.MODULE, entry_id)
        params = dict(params or {})
        event_no = str(
            (entry or {}).get("gap_event_no")
            or params.get("event_no")
            or ""
        ).strip()
        if not event_no:
            return None, "该告警记录未关联缺额事件编号，不能执行缺配额续办动作"

        outcome = self._dispatch_gap(operation, event_no, remark, params)
        if outcome.get("ok"):
            return outcome.get("alert") or entry, outcome.get("message", "操作已完成")
        return None, outcome.get("message", "缺配额续办动作未完成")

    @staticmethod
    def _dispatch_gap(
        operation: str,
        event_no: str,
        remark: str | None,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        def first(*keys: str, default: Any = None) -> Any:
            for key in keys:
                if key in params and params[key] not in (None, ""):
                    return params[key]
            return default

        actor = first("operator", "handled_by", "closed_by", "actor", default=remark)

        if operation == "handle":
            return gap_flow.handle_event(event_no, handled_by=actor)
        if operation == "replenish":
            nested = params.get("values") if isinstance(params.get("values"), dict) else {}
            merged = {**nested, **{k: v for k, v in params.items() if k != "values"}}
            return gap_flow.replenish_quota(
                event_no,
                quota_name=merged.get("quota_name") or merged.get("配额名称"),
                period_type=merged.get("period_type") or merged.get("周期类型"),
                max_calls=merged.get("max_calls") or merged.get("最大调用"),
                remaining=merged.get("remaining") or merged.get("剩余额度"),
                amount=merged.get("amount") or merged.get("申请额度"),
                owner=merged.get("owner") or merged.get("负责人"),
                note=merged.get("note") or merged.get("附注"),
                operator=actor,
                values=merged,
            )
        if operation == "grant":
            return gap_flow.grant(
                event_no,
                dispatcher_id=first("dispatcher_id", "调度者编号", "调度者"),
                dispatcher_name=first("dispatcher_name", "调度者名称"),
                amount=first("amount", "额度", "发放额度", default=None),
                operator=actor,
            )
        if operation == "resend":
            return gap_flow.resend(
                event_no,
                dispatcher_id=first("dispatcher_id", "调度者编号"),
                dispatcher_name=first("dispatcher_name", "调度者名称"),
                reason=first("reason", "原因", default=remark),
                operator=actor,
            )
        if operation == "claim":
            return gap_flow.claim(
                event_no,
                grant_no=first("grant_no", "凭条编号"),
                dispatcher_id=first("dispatcher_id", "调度者编号"),
                dispatcher_name=first("dispatcher_name", "调度者名称"),
                claimed_amount=first("claimed_amount", "领取额度"),
            )
        if operation == "claim_result":
            return gap_flow.submit_claim_result(
                event_no,
                dispatcher_id=first("dispatcher_id", "调度者编号"),
                dispatcher_name=first("dispatcher_name", "调度者名称"),
                picked_up=bool(first("picked_up", default=True)),
                amount=first("amount", "领取额度"),
                result=params.get("result") if isinstance(params.get("result"), dict) else None,
                note=remark or first("note"),
            )
        if operation in ("close", "close_resend"):
            return gap_flow.close_case(
                event_no,
                closed_by=actor,
                reason=first("reason", "原因", default=remark),
                resend=operation == "close_resend" or bool(params.get("resend", False)),
                dispatcher_id=first("dispatcher_id", "调度者编号"),
                dispatcher_name=first("dispatcher_name", "调度者名称"),
            )
        if operation == "verify":
            return gap_flow.verify_grant(event_no, operator=actor)
        if operation == "recover":
            return gap_flow.recover(event_no, operator=actor)
        if operation == "end":
            return gap_flow.end_event(event_no, operator=actor)
        return {"ok": False, "message": f"未知缺配额动作：{operation}"}
