"""S11 验收场景：告警规则从配额空态继续办理（缺配额处理回执全链路）。

用例严格按任务叙述编排：
- 未定义的 T26 → 找不到配额；余额 0 的 T27 → 配额用尽，两笔原因不同；
- 相同缺额事件编号重复登记仍只有一条可处理告警；
- 管理员补建后发放，凭条送远端调度者、确认迟到，另一岗结案并重送；
- 远端实际领取 T26 凭据后断线，同岗重送不得向另一调度者发放；T27 独立补建；
- 原调度者恢复补交实际领取结果后，告警回执区分正常恢复 / 仍待发放；
- 断线重试可查原结案；无实际发放的申请不能标记已恢复、不能结束事件。
"""
from __future__ import annotations

import json
import socket
import threading
import time
import urllib.error
import urllib.request

import pytest

from app.services import SERVICES
from app.services.gap_flow import (
    REASON_EXHAUSTED,
    REASON_NOT_FOUND,
    VERDICT_NORMAL,
    VERDICT_PENDING,
    gap_flow,
)
from app.services.quota import QuotaService
from app.store import store


@pytest.fixture(scope="module")
def quota_service() -> QuotaService:
    return SERVICES["quota"]  # type: ignore[return-value]


@pytest.fixture(scope="module")
def http_base() -> str:
    """在守护线程里启动真实 uvicorn，返回基址；全程使用 conftest 隔离库。"""
    pytest.importorskip("fastapi")
    uvicorn = pytest.importorskip("uvicorn")
    from app.main import app

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(60):
        try:
            with urllib.request.urlopen(f"{base}/api/health", timeout=1) as resp:
                if resp.status == 200:
                    break
        except OSError:
            time.sleep(0.1)
    else:
        server.should_exit = True
        raise RuntimeError("test uvicorn did not start")
    yield base
    server.should_exit = True
    thread.join(timeout=5)


def _create_zero_balance_t27(quota_service: QuotaService) -> None:
    """T27 的配额配置存在但余额为 0（任务设定的「余额 0 的 T27」）。"""
    entry, missing = quota_service.create_entry(
        {
            "配额名称": "T27",
            "周期类型": "按月",
            "最大调用": "100",
            "剩余额度": "0",
            "负责人": "管理员",
            "附注": "T27 余额为 0 的配额",
        }
    )
    assert entry is not None and not missing
    quota_service.run_action(entry["id"], "配额确认")


class TestS11QuotaGapScenario:
    def test_full_narrative_t26_t27(self, quota_service: QuotaService) -> None:
        # ---- 前置：T27 配额已存在且余额 0；T26 配额未定义 ----
        _create_zero_balance_t27(quota_service)
        assert gap_flow._match_quota(store.rows("quota"), "T26") is None

        # ---- 1. 对未定义的 T26 办理一次：找不到配额 ----
        t26 = gap_flow.register_event(
            event_no="T26", quota_key="T26", demand=50, handled_by="值班员-甲"
        )
        assert t26["ok"] is True
        r26 = t26["receipt"]
        assert r26["reason_code"] == REASON_NOT_FOUND
        assert "找不到配额" in r26["reason"] and "T26" in r26["reason"]
        assert r26["receipt_no"] == "QGR-T26"
        assert t26["alert"] is not None and t26["alert"]["gap_event_no"] == "T26"
        assert t26["alert"]["pending"] is True

        # ---- 2. 对余额 0 的 T27 办理一次：配额用尽，原因必须不同 ----
        t27 = gap_flow.register_event(
            event_no="T27", quota_key="T27", demand=20, handled_by="值班员-甲"
        )
        assert t27["ok"] is True
        r27 = t27["receipt"]
        assert r27["reason_code"] == REASON_EXHAUSTED
        assert "用尽" in r27["reason"] or "余额为 0" in r27["reason"]
        assert r27["reason_code"] != r26["reason_code"]
        assert r27["reason"] != r26["reason"]
        # 两条回执各自独立、都能在案件视图中查到
        assert gap_flow.get_case("T26")["receipt"]["reason_code"] == REASON_NOT_FOUND
        assert gap_flow.get_case("T27")["receipt"]["reason_code"] == REASON_EXHAUSTED

        # ---- 3. 相同缺额事件编号再次登记：仍只有一条可处理告警 ----
        t26_dup = gap_flow.register_event(event_no="T26", demand=50)
        assert t26_dup["ok"] is True and t26_dup["duplicate"] is True
        case26 = gap_flow.get_case("T26")
        assert len(case26["receipts"]) == 1
        assert len([a for a in _alert_gap_rows() if a.get("gap_event_no") == "T26"]) == 1
        todos = gap_flow.list_todos()
        t26_todos = [t for t in todos if t["event_no"] == "T26"]
        assert len(t26_todos) == 1 and t26_todos[0]["actionable"] is True
        assert len(gap_flow.list_events()) == 2

        # ---- 4. 管理员凭缺配额处理回执补建 T26 配额 ----
        replenished = gap_flow.replenish_quota(
            "T26", quota_name="T26", period_type="按日",
            max_calls=500, remaining=120, owner="管理员-乙",
        )
        assert replenished["ok"] is True and replenished["created"] is True
        quota_t26 = next(
            r for r in store.rows("quota") if r.get("配额名称") == "T26"
        )
        assert int(quota_t26["剩余额度"]) == 120
        assert quota_t26.get("gap_receipt_no") == "QGR-T26"

        # ---- 5. 管理员尝试发放：凭条送给远端调度者 D1 ----
        granted = gap_flow.grant(
            "T26",
            dispatcher_id="D-REMOTE-01",
            dispatcher_name="远端调度者甲",
            amount=30,
            operator="管理员-乙",
        )
        assert granted["ok"] is True
        grant = granted["grant"]
        assert grant["grant_no"] == "GRANT-T26"
        assert grant["granted_amount"] == 30 and grant["amount"] == 30
        assert grant["dispatcher_id"] == "D-REMOTE-01"
        assert grant["status"] == "ISSUED"
        # 实际扣减配额，发放结果回写告警待办并关联原事件
        quota_t26 = next(
            r for r in store.rows("quota") if r.get("配额名称") == "T26"
        )
        assert int(quota_t26["剩余额度"]) == 90
        alert26 = gap_flow.get_case("T26")["alert"]
        assert alert26["grant_no"] == "GRANT-T26"
        assert alert26["gap_event_no"] == "T26"

        # ---- 6. 确认迟到：另一岗结案并重送原申请（请求改派 D2，必须被拦截） ----
        closed = gap_flow.close_case(
            "T26",
            closed_by="另一岗-丙",
            reason="发放凭条已送达但确认迟到",
            resend=True,
            dispatcher_id="D-REMOTE-02",
            dispatcher_name="另一调度者乙",
        )
        assert closed["ok"] is True
        closure = closed["closure"]
        assert closure["closure_no"] == "CLS-T26-1"
        assert closure["kind"] == "case_close" and closure["status"] == "CLOSED"
        assert closed["rebound_blocked"] is True
        assert closed["resend"]["outcome"] == "original_returned"
        # 只有一张凭条，仍归属原调度者 D1，额度没有第二次扣减
        case26 = gap_flow.get_case("T26")
        assert len(case26["grants"]) == 1
        assert case26["grant"]["dispatcher_id"] == "D-REMOTE-01"
        quota_t26 = next(
            r for r in store.rows("quota") if r.get("配额名称") == "T26"
        )
        assert int(quota_t26["剩余额度"]) == 90

        # ---- 7. 远端实际领取 T26 凭据后断线 ----
        claimed = gap_flow.claim("T26", dispatcher_id="D-REMOTE-01")
        assert claimed["ok"] is True
        assert claimed["grant"]["status"] == "CLAIMED"
        # 其他调度者不能领取绑定给 D1 的凭据
        stolen = gap_flow.claim("T26", dispatcher_id="D-REMOTE-09")
        assert stolen["ok"] is False

        # ---- 8. 同岗断线重送：不能向另一调度者发放；可查原结案 ----
        resent = gap_flow.resend(
            "T26", dispatcher_id="D-REMOTE-02", dispatcher_name="另一调度者乙",
            reason="断线重试", operator="同岗值班员",
        )
        assert resent["ok"] is True and resent["rebound_blocked"] is True
        case26 = gap_flow.get_case("T26")
        assert len(case26["grants"]) == 1
        assert case26["grant"]["dispatcher_id"] == "D-REMOTE-01"
        original_closure = gap_flow.get_closure("CLS-T26-1")
        assert original_closure is not None
        assert original_closure["event_no"] == "T26"
        assert gap_flow.get_case("T26")["closure"]["closure_no"] == "CLS-T26-1"

        # ---- 9. T27 不受 T26 阻塞影响，可独立补建 ----
        rep27 = gap_flow.replenish_quota(
            "T27", remaining=80, owner="管理员-乙", note="T27 独立补建"
        )
        assert rep27["ok"] is True and rep27["created"] is False
        quota_t27 = next(
            r for r in store.rows("quota") if r.get("配额名称") == "T27"
        )
        assert int(quota_t27["剩余额度"]) == 80
        assert gap_flow.get_case("T27")["receipt"]["reason_code"] == REASON_EXHAUSTED

        # ---- 10. 没有实际发放额度的 T27 不能标记已恢复 / 不能结束 ----
        recover27 = gap_flow.recover("T27")
        assert recover27["ok"] is False
        assert "实际发放" in recover27["message"] and "已恢复" in recover27["message"]
        end27 = gap_flow.end_event("T27")
        assert end27["ok"] is False
        assert "实际发放" in end27["message"] or "核验" in end27["message"]
        assert gap_flow.get_case("T27")["event"]["status"] != "CLOSED"

        # ---- 11. 原调度者 D1 恢复并补交实际领取结果 ----
        result26 = gap_flow.submit_claim_result(
            "T26",
            dispatcher_id="D-REMOTE-01",
            result={"picked_up": True, "amount": 30, "credential": "GRANT-T26"},
            note="断线恢复后补交：断线前已实际领取",
        )
        assert result26["ok"] is True
        assert result26["verdict"]["code"] == VERDICT_NORMAL
        assert result26["verdict"]["label"] == "正常恢复"
        assert result26["normal_recovery"] is True
        assert result26["grant"]["status"] == "CONFIRMED"
        alert_receipt26 = gap_flow.get_case("T26")["alert_receipt"]
        assert alert_receipt26["verdict_code"] == VERDICT_NORMAL
        assert alert_receipt26["verdict_label"] == "正常恢复"

        # ---- 12. T27 告警回执仍是「仍待发放」，两笔回执判定不同 ----
        receipt27 = gap_flow.get_case("T27")["alert_receipt"]
        assert receipt27["verdict_code"] == VERDICT_PENDING
        assert receipt27["verdict_label"] == "仍待发放"

        # 补交结果若来自错误调度者/无实际发放，也必须判仍待发放
        weird = gap_flow.submit_claim_result(
            "T27", dispatcher_id="D-OTHER", result={"picked_up": True, "amount": 5}
        )
        assert weird["verdict"]["code"] == VERDICT_PENDING
        assert weird["normal_recovery"] is False

        # ---- 13. 值班员查到实际发放后才能结束 T26 ----
        verify_before_end = gap_flow.verify_grant("T26")
        assert verify_before_end["ok"] is True and verify_before_end["verified"] is True
        assert "30" in verify_before_end["message"]
        recovered26 = gap_flow.recover("T26")
        assert recovered26["ok"] is True and recovered26["recovered"] is True
        ended26 = gap_flow.end_event("T26")
        assert ended26["ok"] is True
        final26 = gap_flow.get_case("T26")
        assert final26["event"]["status"] == "CLOSED"
        assert final26["alert"]["status"] == "已确认"
        assert final26["alert"]["pending"] is False
        # 结束记录可查，原结案仍在
        assert gap_flow.get_closure("END-T26")["kind"] == "event_end"
        assert gap_flow.get_closure("CLS-T26-1")["kind"] == "case_close"

        # ---- 14. 概览计数与最终状态 ----
        overview = gap_flow.overview()
        assert overview["events_total"] == 2
        assert overview["reasons"][REASON_NOT_FOUND]["count"] == 1
        assert overview["reasons"][REASON_EXHAUSTED]["count"] == 1
        assert overview["grants_total"] == 1
        assert overview["granted_amount_total"] == 30
        assert overview["case_closures_total"] == 1


def _alert_gap_rows() -> list[dict]:
    from app.store import store

    return [r for r in store.rows("alert") if r.get("gap_event_no")]


class TestGenericAlertActionDelegation:
    """通用 /api/alert/{id}/actions 动作通道也能驱动缺配额流程。"""

    def test_alert_service_gap_actions(self) -> None:
        alert_svc = SERVICES["alert"]
        outcome = gap_flow.register_event(
            event_no="G-A1", quota_key="G-A1", handled_by="值班员-乙"
        )
        alert_id = outcome["alert"]["id"]

        # 通用动作「办理缺配额回执」
        entry, message = alert_svc.run_action(alert_id, "办理缺配额回执")
        assert entry is not None and "找不到配额" in message

        # 经通用动作补建 + 发放（params 透传）
        entry, message = alert_svc.run_action(
            alert_id,
            "补建配额",
            params={"remaining": 60, "配额名称": "G-A1", "负责人": "管理员-乙"},
        )
        assert entry is not None and "补建" in message
        entry, message = alert_svc.run_action(
            alert_id,
            "发放额度",
            params={"dispatcher_id": "D-GA", "dispatcher_name": "通用通道调度者", "amount": 10},
        )
        assert entry is not None and "GRANT-G-A1" in message

        # 非缺额告警记录执行场景动作应被拒绝
        seed_alert = alert_svc.get_entry(1)
        _, message = alert_svc.run_action(seed_alert["id"], "发放额度", params={})
        assert "未关联缺额事件" in message

        # 通用标准动作不受影响
        entry, _ = alert_svc.run_action(alert_id, "告警确认")
        assert entry is not None and entry["status"] == "已确认"


class TestGapHttpApi:
    """通过真实 uvicorn + urllib 验证路由注册顺序与 HTTP 契约。"""

    def _post(self, base: str, path: str, body: dict | None = None) -> dict:
        data = json.dumps(body or {}).encode("utf-8")
        req = urllib.request.Request(
            f"{base}{path}", data=data, headers={"Content-Type": "application/json"}, method="POST"
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _get(self, base: str, path: str):
        with urllib.request.urlopen(f"{base}{path}", timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_http_routes_and_dedup(self, http_base: str) -> None:
        status, health = self._get(http_base, "/api/health")
        assert status == 200 and health["ok"] is True

        # /api/gap/events 不能被通用 /api/{module}/{entry_id} 抢匹配
        status, listing = self._get(http_base, "/api/gap/events")
        assert status == 200 and "items" in listing

        reg = self._post(http_base, "/api/gap/events", {"event_no": "H-T26"})
        assert reg["ok"] is True
        assert reg["receipt"]["reason_code"] == REASON_NOT_FOUND

        dup = self._post(http_base, "/api/gap/events", {"event_no": "H-T26"})
        assert dup["duplicate"] is True

        status, case = self._get(http_base, "/api/gap/events/H-T26")
        assert status == 200 and case["event"]["event_no"] == "H-T26"

        # 补建 → 发放 → 重送改派拦截 → 结果回执
        rep = self._post(http_base, "/api/gap/events/H-T26/replenish",
                         {"remaining": 40, "quota_name": "H-T26"})
        assert rep["ok"] is True
        grant = self._post(http_base, "/api/gap/events/H-T26/grant",
                           {"dispatcher_id": "D-H1", "dispatcher_name": "HTTP调度者", "amount": 10})
        assert grant["grant"]["dispatcher_id"] == "D-H1"
        resend = self._post(http_base, "/api/gap/events/H-T26/resend",
                            {"dispatcher_id": "D-H2"})
        assert resend["rebound_blocked"] is True
        result = self._post(http_base, "/api/gap/events/H-T26/claim-result",
                            {"dispatcher_id": "D-H1", "result": {"picked_up": True, "amount": 10}})
        assert result["verdict"]["code"] == VERDICT_NORMAL
        blocked_recover = self._post(http_base, "/api/gap/events/H-T27/recover", {})
        assert blocked_recover["ok"] is False

        # 未知事件 404
        with pytest.raises(urllib.error.HTTPError) as exc:
            self._get(http_base, "/api/gap/events/NO-SUCH-EVENT")
        assert exc.value.code == 404
