"""缺配额续办领域流程：告警规则从「配额空态」继续办理的完整链路。

业务主线（S11）：

1. 告警规则因缺配额触发，登记「缺额事件」并出具「缺配额处理回执」。
   回执必须区分两种失败原因：
   - ``QUOTA_NOT_FOUND`` 找不到配额（配额配置里没有对应配额，如未定义的 T26）；
   - ``QUOTA_EXHAUSTED`` 配额用尽（配额存在但剩余额度为 0，如余额 0 的 T27）。
2. 同一缺额事件编号重复登记只合并为一条可处理告警（幂等）。
3. 管理员凭缺配额处理回执补建/补足配额配置，再继续发放额度，
   生成「发放凭条 / 调度凭据」并绑定一个远端调度者。
4. 凭条送达后确认迟到，另一岗可结案并重送原申请；重送/断线重试只返回
   原凭条，绝不能向另一个调度者重复发放（发放绑定原调度者）。
5. 远端实际领取凭据后断线；原调度者恢复并补交实际领取结果后，
   「告警回执」判定 ``正常恢复`` 或 ``仍待发放``。
6. 发放结果回写告警待办并关联原缺额事件；值班员只有查到实际发放额度
   才能核验并结束事件；没有实际发放额度的申请不能标记为已恢复。
7. 结案记录持久保存，断线重试可按事件编号/结案号查询原结案。

存储复用 :mod:`app.store` 的同一个 SQLite 库，新增本流程专用表；
告警待办同时镜像一条 ``alert`` 模块记录，供通用工作台与概览使用。
"""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Iterator

from app.store import store

# ---- 原因 / 状态 / 判定码（英文码稳定，中文文案面向值班员与验收断言） ----

REASON_NOT_FOUND = "QUOTA_NOT_FOUND"
REASON_EXHAUSTED = "QUOTA_EXHAUSTED"
REASON_AVAILABLE = "QUOTA_AVAILABLE"

REASON_LABELS: dict[str, str] = {
    REASON_NOT_FOUND: "找不到配额",
    REASON_EXHAUSTED: "配额用尽",
    REASON_AVAILABLE: "配额尚有余额",
}

# 缺额事件生命周期
EVENT_REGISTERED = "REGISTERED"          # 已登记
EVENT_RECEIPTED = "RECEIPTED"            # 缺配额处理回执已出具
EVENT_QUOTA_READY = "QUOTA_READY"         # 配额已补建/补足
EVENT_ISSUED = "ISSUED"                   # 发放凭条已送远端调度者
EVENT_CLAIMED = "CLAIMED"                 # 远端已实际领取凭据
EVENT_LATE_CLOSED = "LATE_CLOSED"        # 确认迟到，另一岗已结案
EVENT_RECOVERY_CONFIRMED = "RECOVERY_CONFIRMED"  # 领取结果核验为正常恢复
EVENT_RECOVERED = "RECOVERED"            # 已标记恢复（有实际发放）
EVENT_CLOSED = "CLOSED"                  # 值班员已结束事件

EVENT_LABELS: dict[str, str] = {
    EVENT_REGISTERED: "已登记",
    EVENT_RECEIPTED: "缺配额回执已出",
    EVENT_QUOTA_READY: "配额已补建",
    EVENT_ISSUED: "发放凭条已送达",
    EVENT_CLAIMED: "远端已领取凭据",
    EVENT_LATE_CLOSED: "迟到确认已结案",
    EVENT_RECOVERY_CONFIRMED: "领取结果正常",
    EVENT_RECOVERED: "已恢复",
    EVENT_CLOSED: "事件已结束",
}

# 告警待办状态
TODO_ACTIONABLE = "actionable"            # 可处理
TODO_QUOTA_READY = "quota_ready"
TODO_GRANT_SENT = "grant_sent"
TODO_CLAIMED = "claimed"
TODO_LATE_CLOSED = "late_closed"
TODO_NORMAL_RECOVERY = "normal_recovery"
TODO_PENDING_GRANT = "pending_grant"
TODO_RECOVERED = "recovered"
TODO_CLOSED = "closed"

VERDICT_NORMAL = "NORMAL_RECOVERY"
VERDICT_PENDING = "PENDING_GRANT"
VERDICT_LABELS: dict[str, str] = {
    VERDICT_NORMAL: "正常恢复",
    VERDICT_PENDING: "仍待发放",
}

GRANT_ISSUED = "ISSUED"
GRANT_CLAIMED = "CLAIMED"
GRANT_CONFIRMED = "CONFIRMED"

CLOSURE_CASE_CLOSE = "case_close"        # 另一岗的结案
CLOSURE_EVENT_END = "event_end"          # 值班员结束事件


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _amount(value: Any) -> int | None:
    """宽容地解析额度：数字、'120'、'剩余 0 次' 都能取到第一个数。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).replace(",", "")
    match = re.search(r"-?\d+(?:\.\d+)?", text)
    return int(float(match.group())) if match else None


def _json_loads(text: Any, default: Any) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


class GapFlowService:
    """缺配额续办流程的全部业务规则；路由层只做参数搬运。"""

    def __init__(self) -> None:
        self.path = store.path
        self._init_tables()

    # ---------- 存储基础设施 ----------

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        db = self.connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _init_tables(self) -> None:
        with self.connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS gap_events (
                    event_no TEXT PRIMARY KEY,
                    quota_key TEXT NOT NULL,
                    rule_name TEXT,
                    source TEXT,
                    demand INTEGER DEFAULT 1,
                    status TEXT NOT NULL,
                    alert_id INTEGER,
                    actionable INTEGER DEFAULT 1,
                    verified INTEGER DEFAULT 0,
                    recovery_verdict TEXT,
                    created_at TEXT,
                    updated_at TEXT,
                    payload TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE IF NOT EXISTS gap_receipts (
                    receipt_no TEXT PRIMARY KEY,
                    event_no TEXT NOT NULL,
                    seq INTEGER DEFAULT 1,
                    kind TEXT DEFAULT 'quota_gap',
                    reason_code TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    quota_key TEXT,
                    quota_id INTEGER,
                    quota_name TEXT,
                    balance_snapshot TEXT,
                    demand INTEGER DEFAULT 1,
                    handled_by TEXT,
                    state TEXT DEFAULT 'ISSUED',
                    created_at TEXT,
                    updated_at TEXT,
                    payload TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE IF NOT EXISTS quota_grants (
                    grant_no TEXT PRIMARY KEY,
                    event_no TEXT NOT NULL,
                    receipt_no TEXT,
                    quota_id INTEGER,
                    quota_name TEXT,
                    amount INTEGER NOT NULL DEFAULT 0,
                    granted_amount INTEGER NOT NULL DEFAULT 0,
                    dispatcher_id TEXT,
                    dispatcher_name TEXT,
                    status TEXT NOT NULL DEFAULT 'ISSUED',
                    issued_at TEXT,
                    claimed_at TEXT,
                    confirmed_at TEXT,
                    claim_result TEXT,
                    created_at TEXT,
                    updated_at TEXT,
                    payload TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE IF NOT EXISTS gap_resends (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_no TEXT NOT NULL,
                    grant_no TEXT,
                    requested_dispatcher_id TEXT,
                    requested_dispatcher_name TEXT,
                    rebound_blocked INTEGER DEFAULT 0,
                    outcome TEXT,
                    reason TEXT,
                    operator TEXT,
                    created_at TEXT
                );
                CREATE TABLE IF NOT EXISTS gap_closures (
                    closure_no TEXT PRIMARY KEY,
                    event_no TEXT NOT NULL,
                    grant_no TEXT,
                    kind TEXT DEFAULT 'case_close',
                    closed_by TEXT,
                    reason TEXT,
                    resend INTEGER DEFAULT 0,
                    status TEXT DEFAULT 'CLOSED',
                    created_at TEXT,
                    payload TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE IF NOT EXISTS gap_alert_receipts (
                    receipt_no TEXT PRIMARY KEY,
                    event_no TEXT NOT NULL,
                    verdict_code TEXT NOT NULL,
                    verdict_label TEXT NOT NULL,
                    message TEXT,
                    claim_result TEXT,
                    created_at TEXT,
                    updated_at TEXT
                );
                CREATE TABLE IF NOT EXISTS gap_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_no TEXT,
                    action TEXT,
                    actor TEXT,
                    detail TEXT,
                    created_at TEXT
                );
                """
            )
            db.commit()

    @staticmethod
    def _module_rows(db: sqlite3.Connection, module: str) -> list[dict[str, Any]]:
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row["records"]) if row else []

    @staticmethod
    def _save_module(db: sqlite3.Connection, module: str, rows: list[dict[str, Any]]) -> None:
        db.execute(
            "UPDATE modules SET records=? WHERE name=?",
            (json.dumps(rows, ensure_ascii=False), module),
        )

    def _audit(
        self,
        db: sqlite3.Connection,
        event_no: str | None,
        action: str,
        actor: str | None = None,
        detail: str = "",
    ) -> None:
        db.execute(
            "INSERT INTO gap_audit (event_no, action, actor, detail, created_at) "
            "VALUES (?,?,?,?,?)",
            (event_no, action, actor, detail, _now()),
        )

    # ---------- 配额匹配（跨 quota 模块记录，字段宽容匹配） ----------

    @staticmethod
    def _match_quota(rows: list[dict[str, Any]], key: str | None) -> dict[str, Any] | None:
        key_s = str(key or "").strip()
        if not key_s:
            return None
        exact_fields = ("配额名称", "配额编号", "配额标识", "quota_key", "编码", "名称")
        for row in rows:
            for field in exact_fields:
                value = row.get(field)
                if value is not None and str(value).strip().casefold() == key_s.casefold():
                    return row
        for row in rows:
            name = str(row.get("配额名称") or row.get("名称") or "").strip()
            # 只允许「配额名称包含事件标识」的模糊匹配（如 key=T26 命中「T26配额」）；
            # 反向包含会让 H-T26 误命中 T26 这类短名，故不采用。
            if name and key_s.casefold() in name.casefold():
                return row
        return None

    @staticmethod
    def _quota_balance(row: dict[str, Any]) -> int | None:
        for field in ("剩余额度", "余额", "剩余", "remaining", "balance"):
            if field in row and row.get(field) not in (None, ""):
                parsed = _amount(row.get(field))
                if parsed is not None:
                    return parsed
        return None

    # ---------- 序列化 ----------

    def _event_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["payload"] = _json_loads(data.get("payload"), {})
        data["status_label"] = EVENT_LABELS.get(data["status"], data["status"])
        data["actionable"] = bool(data["actionable"])
        data["verified"] = bool(data["verified"])
        verdict = data.get("recovery_verdict")
        data["recovery_verdict_label"] = VERDICT_LABELS.get(verdict) if verdict else None
        return data

    @staticmethod
    def _receipt_dict(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["payload"] = _json_loads(data.get("payload"), {})
        data["reason_label"] = REASON_LABELS.get(data["reason_code"], data["reason"])
        return data

    @staticmethod
    def _grant_dict(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["payload"] = _json_loads(data.get("payload"), {})
        data["claim_result"] = _json_loads(data.get("claim_result"), None)
        data["status_label"] = {
            GRANT_ISSUED: "凭条已送达",
            GRANT_CLAIMED: "远端已领取",
            GRANT_CONFIRMED: "领取结果已核验",
        }.get(data["status"], data["status"])
        return data

    @staticmethod
    def _closure_dict(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["payload"] = _json_loads(data.get("payload"), {})
        data["resend"] = bool(data["resend"])
        return data

    def _alert_receipt_dict(self, row: sqlite3.Row | None, event_no: str) -> dict[str, Any]:
        if row is not None:
            data = dict(row)
            data["claim_result"] = _json_loads(data.get("claim_result"), None)
            return data
        # 尚未补交结果时，告警回执的默认判定是「仍待发放」。
        return {
            "receipt_no": f"AR-{event_no}",
            "event_no": event_no,
            "verdict_code": VERDICT_PENDING,
            "verdict_label": VERDICT_LABELS[VERDICT_PENDING],
            "message": "尚未收到原调度者补交的实际领取结果，告警回执判定为「仍待发放」。",
            "claim_result": None,
            "created_at": None,
            "updated_at": None,
        }

    def get_case(self, event_no: str) -> dict[str, Any] | None:
        with self.connect() as db:
            event_row = db.execute(
                "SELECT * FROM gap_events WHERE event_no=?", (event_no,)
            ).fetchone()
            if event_row is None:
                return None
            event = self._event_dict(event_row)
            receipt_rows = db.execute(
                "SELECT * FROM gap_receipts WHERE event_no=? ORDER BY seq, rowid",
                (event_no,),
            ).fetchall()
            receipts = [self._receipt_dict(r) for r in receipt_rows]
            grant_rows = db.execute(
                "SELECT * FROM quota_grants WHERE event_no=? ORDER BY rowid", (event_no,)
            ).fetchall()
            grants = [self._grant_dict(g) for g in grant_rows]
            resend_rows = db.execute(
                "SELECT * FROM gap_resends WHERE event_no=? ORDER BY id", (event_no,)
            ).fetchall()
            resends = [dict(r) for r in resend_rows]
            closure_rows = db.execute(
                "SELECT * FROM gap_closures WHERE event_no=? ORDER BY rowid", (event_no,)
            ).fetchall()
            closures = [self._closure_dict(c) for c in closure_rows]
            alert_receipt_row = db.execute(
                "SELECT * FROM gap_alert_receipts WHERE event_no=?", (event_no,)
            ).fetchone()
            alert_receipt = self._alert_receipt_dict(alert_receipt_row, event_no)
            alert = None
            if event.get("alert_id"):
                alert_rows = self._module_rows(db, "alert")
                alert = next(
                    (r for r in alert_rows if int(r.get("id", 0)) == int(event["alert_id"])),
                    None,
                )
        case_close = next(
            (c for c in closures if c.get("kind") == CLOSURE_CASE_CLOSE), None
        )
        return {
            "event": event,
            "receipt": receipts[0] if receipts else None,
            "receipts": receipts,
            "alert": alert,
            "grants": grants,
            "grant": grants[0] if grants else None,
            "resends": resends,
            "closures": closures,
            "closure": case_close,
            "alert_receipt": alert_receipt,
        }

    def list_events(self) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM gap_events ORDER BY rowid"
            ).fetchall()
            result = []
            for row in rows:
                case = self.get_case(dict(row)["event_no"])
                if case:
                    result.append(self._summary(case))
            return result

    @staticmethod
    def _summary(case: dict[str, Any]) -> dict[str, Any]:
        event = case["event"]
        receipt = case.get("receipt")
        grant = case.get("grant")
        closure = case.get("closure")
        alert_receipt = case.get("alert_receipt")
        return {
            "event_no": event["event_no"],
            "quota_key": event["quota_key"],
            "status": event["status"],
            "status_label": event["status_label"],
            "actionable": event["actionable"] and event["status"] != EVENT_CLOSED,
            "verified": event["verified"],
            "recovery_verdict": event.get("recovery_verdict"),
            "recovery_verdict_label": event.get("recovery_verdict_label"),
            "reason_code": receipt["reason_code"] if receipt else None,
            "reason": receipt["reason"] if receipt else None,
            "reason_label": receipt["reason_label"] if receipt else None,
            "receipt_no": receipt["receipt_no"] if receipt else None,
            "alert_id": event.get("alert_id"),
            "alert_status": (case.get("alert") or {}).get("status"),
            "grant_no": grant["grant_no"] if grant else None,
            "granted_amount": grant["granted_amount"] if grant else 0,
            "dispatcher_id": grant["dispatcher_id"] if grant else None,
            "dispatcher_name": grant["dispatcher_name"] if grant else None,
            "grant_status": grant["status"] if grant else None,
            "closure_no": closure["closure_no"] if closure else None,
            "alert_receipt_verdict": alert_receipt["verdict_code"] if alert_receipt else None,
            "alert_receipt_label": alert_receipt["verdict_label"] if alert_receipt else None,
            "created_at": event.get("created_at"),
            "updated_at": event.get("updated_at"),
        }

    def list_todos(self, *, only_actionable: bool = True) -> list[dict[str, Any]]:
        items = self.list_events()
        if only_actionable:
            items = [
                item
                for item in items
                if item["actionable"]
                and item["status"] not in (EVENT_RECOVERED, EVENT_CLOSED)
            ]
        return items

    def overview(self) -> dict[str, Any]:
        events = self.list_events()
        reason_counts: dict[str, int] = {}
        verdict_counts: dict[str, int] = {}
        total_granted = 0
        grant_count = 0
        closure_count = 0
        with self.connect() as db:
            for row in db.execute("SELECT reason_code, COUNT(*) c FROM gap_receipts GROUP BY reason_code"):
                reason_counts[row["reason_code"]] = row["c"]
            for row in db.execute(
                "SELECT verdict_code, COUNT(*) c FROM gap_alert_receipts GROUP BY verdict_code"
            ):
                verdict_counts[row["verdict_code"]] = row["c"]
            grant_count = db.execute("SELECT COUNT(*) c FROM quota_grants").fetchone()["c"]
            total_granted = db.execute(
                "SELECT COALESCE(SUM(granted_amount),0) s FROM quota_grants"
            ).fetchone()["s"]
            closure_count = db.execute(
                "SELECT COUNT(*) c FROM gap_closures WHERE kind=?", (CLOSURE_CASE_CLOSE,)
            ).fetchone()["c"]
        return {
            "events_total": len(events),
            "actionable_total": sum(1 for e in events if e["actionable"]),
            "reasons": {
                code: {"code": code, "label": REASON_LABELS.get(code, code), "count": count}
                for code, count in reason_counts.items()
            },
            "verdicts": {
                code: {"code": code, "label": VERDICT_LABELS.get(code, code), "count": count}
                for code, count in verdict_counts.items()
            },
            "grants_total": grant_count,
            "granted_amount_total": total_granted,
            "case_closures_total": closure_count,
        }

    # ---------- 1. 登记缺额事件 + 出具缺配额处理回执（幂等） ----------

    def register_event(
        self,
        *,
        event_no: str,
        quota_key: str | None = None,
        rule_name: str | None = None,
        source: str | None = None,
        demand: Any = 1,
        handled_by: str | None = None,
        values: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        event_no = str(event_no or "").strip()
        if not event_no:
            return {"ok": False, "message": "缺少缺额事件编号，无法登记缺额事件"}
        values = values or {}
        quota_key = str(
            quota_key
            or values.get("配额标识")
            or values.get("配额编号")
            or values.get("quota_key")
            or event_no
        ).strip()
        demand_value = _amount(demand if demand is not None else values.get("申请额度")) or 1
        operator = handled_by or str(values.get("负责人") or values.get("值班员") or "").strip() or "值班员"
        now = _now()

        with self.tx() as db:
            existing = db.execute(
                "SELECT * FROM gap_events WHERE event_no=?", (event_no,)
            ).fetchone()
            if existing is not None:
                self._audit(db, event_no, "register_duplicate", operator,
                            "相同缺额事件编号重复提交，合并为同一条可处理告警")
            else:
                quota_rows = self._module_rows(db, "quota")
                quota = self._match_quota(quota_rows, quota_key)
                if quota is None:
                    reason_code = REASON_NOT_FOUND
                    balance_snapshot = None
                    quota_id = None
                    quota_name = None
                    reason_text = (
                        f"找不到配额（未找到配额配置）：配额配置中未定义编号/名称为「{quota_key}」的配额，"
                        f"缺配额处理回执登记失败原因「{REASON_LABELS[REASON_NOT_FOUND]}」。"
                        f"请管理员凭本回执补建配额，值班员再回到原申请（事件 {event_no}）继续办理。"
                    )
                else:
                    quota_id = int(quota.get("id", 0)) if quota.get("id") is not None else None
                    quota_name = str(quota.get("配额名称") or quota_key)
                    balance = self._quota_balance(quota)
                    balance_snapshot = "" if balance is None else str(balance)
                    if balance is not None and balance <= 0:
                        reason_code = REASON_EXHAUSTED
                        reason_text = (
                            f"配额已用尽（配额用尽）：配额「{quota_name}」（{quota_key}）已存在，"
                            f"但剩余额度为 0（余额 0、已用尽），"
                            f"缺配额处理回执登记失败原因「{REASON_LABELS[REASON_EXHAUSTED]}」。"
                            f"请管理员补足额度后凭本回执继续发放原申请（事件 {event_no}）。"
                        )
                    elif balance is not None and balance > 0:
                        reason_code = REASON_AVAILABLE
                        reason_text = (
                            f"配额「{quota_name}」尚有剩余额度 {balance}，未构成缺配额空态；"
                            f"可直接凭回执发放事件 {event_no} 的额度申请。"
                        )
                    else:
                        reason_code = REASON_EXHAUSTED
                        reason_text = (
                            f"配额「{quota_name}」的剩余额度无法识别且按空态处理，"
                            f"回执登记失败原因「{REASON_LABELS[REASON_EXHAUSTED]}」，请管理员核对额度。"
                        )

                receipt_no = f"QGR-{event_no}"
                # 镜像一条告警待办到 alert 模块，关联原缺额事件编号
                alert_rows = self._module_rows(db, "alert")
                alert_id = max((int(r.get("id", 0)) for r in alert_rows), default=0) + 1
                alert_row = {
                    "id": alert_id,
                    "规则名称": rule_name or str(values.get("规则名称") or f"缺配额告警-{event_no}"),
                    "监控指标": source or str(values.get("监控指标") or "配额剩余额度"),
                    "告警阈值": str(values.get("告警阈值") or f"配额 {quota_key} 空态：{REASON_LABELS[reason_code]}"),
                    "通知渠道": str(values.get("通知渠道") or "值班台"),
                    "负责人": operator,
                    "附注": f"缺额事件 {event_no}；{reason_text}；缺配额处理回执 {receipt_no}",
                    "status": "待确认",
                    "pending": True,
                    "abnormal": True,
                    "gap": True,
                    "gap_event_no": event_no,
                    "receipt_no": receipt_no,
                    "gap_reason_code": reason_code,
                    "gap_reason": REASON_LABELS[reason_code],
                    "todo_state": TODO_ACTIONABLE,
                    "recovery_verdict": None,
                    "grant_no": None,
                    "closure_no": None,
                }
                alert_rows.append(alert_row)
                self._save_module(db, "alert", alert_rows)

                db.execute(
                    "INSERT INTO gap_events (event_no, quota_key, rule_name, source, demand, "
                    "status, alert_id, actionable, verified, recovery_verdict, created_at, updated_at, payload) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (event_no, quota_key, alert_row["规则名称"], alert_row["监控指标"],
                     demand_value, EVENT_RECEIPTED, alert_id, 1, 0, None, now, now,
                     json.dumps({"registered_by": operator}, ensure_ascii=False)),
                )
                db.execute(
                    "INSERT INTO gap_receipts (receipt_no, event_no, seq, kind, reason_code, reason, "
                    "quota_key, quota_id, quota_name, balance_snapshot, demand, handled_by, state, "
                    "created_at, updated_at, payload) VALUES (?,?,1,'quota_gap',?,?,?,?,?,?,?,?,?,?,?,?)",
                    (receipt_no, event_no, reason_code, reason_text, quota_key, quota_id,
                     quota_name, balance_snapshot, demand_value, operator, "ISSUED", now, now,
                     json.dumps({"event_no": event_no}, ensure_ascii=False)),
                )
                self._audit(db, event_no, "register", operator,
                            f"登记缺额事件并出具回执 {receipt_no}：{REASON_LABELS[reason_code]}")

        case = self.get_case(event_no)
        assert case is not None
        duplicate = existing is not None
        receipt = case["receipt"]
        message = (
            f"缺额事件 {event_no} 已登记，缺配额处理回执 {receipt['receipt_no']} 判定为"
            f"「{receipt['reason_label']}」。"
            if not duplicate
            else f"缺额事件 {event_no} 重复提交已合并：同一缺额事件编号只保留一条可处理告警"
                 f"（告警待办 #{case['event'].get('alert_id')}，回执 {receipt['receipt_no']}）。"
        )
        return {
            "ok": True,
            "message": message,
            "duplicate": duplicate,
            "case": case,
            "event": case["event"],
            "receipt": receipt,
            "alert": case["alert"],
        }

    # ---------- 2. 再次办理/核验回执（回执原因保持首次判定，不被后续补建覆盖） ----------

    def handle_event(self, event_no: str, *, handled_by: str | None = None) -> dict[str, Any]:
        case = self.get_case(event_no)
        if case is None:
            return {"ok": False, "message": f"缺额事件 {event_no} 不存在，无法办理缺配额回执"}
        operator = handled_by or "值班员"
        with self.tx() as db:
            self._audit(db, event_no, "handle_receipt", operator,
                        f"办理缺配额处理回执 {case['receipt']['receipt_no']}，原因保持："
                        f"{case['receipt']['reason_label']}")
            db.execute(
                "UPDATE gap_receipts SET updated_at=? WHERE receipt_no=?",
                (_now(), case["receipt"]["receipt_no"]),
            )
        case = self.get_case(event_no)
        return {
            "ok": True,
            "message": f"缺配额处理回执 {case['receipt']['receipt_no']} 已办理，失败原因："
                       f"「{case['receipt']['reason_label']}」（{case['receipt']['reason_code']}）。",
            "case": case,
            "receipt": case["receipt"],
            "alert": case["alert"],
        }

    # ---------- 3. 管理员凭回执补建/补足配额 ----------

    def replenish_quota(
        self,
        event_no: str,
        *,
        quota_name: str | None = None,
        period_type: str | None = None,
        max_calls: Any = None,
        remaining: Any = None,
        amount: Any = None,
        owner: str | None = None,
        note: str | None = None,
        operator: str | None = None,
        values: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        values = values or {}
        case = self.get_case(event_no)
        if case is None:
            return {"ok": False, "message": f"缺额事件 {event_no} 不存在，无法凭回执补建配额"}
        receipt = case["receipt"]
        quota_key = case["event"]["quota_key"]
        operator = operator or owner or str(values.get("负责人") or "管理员")
        name = str(quota_name or values.get("配额名称") or receipt.get("quota_name") or quota_key).strip()
        period = str(period_type or values.get("周期类型") or "周期额度").strip()
        remaining_value = _amount(
            remaining if remaining is not None else (amount if amount is not None else values.get("剩余额度"))
        )
        if remaining_value is None:
            remaining_value = _amount(values.get("申请额度")) or 100
        max_value = _amount(max_calls if max_calls is not None else values.get("最大调用"))
        if max_value is None:
            max_value = max(remaining_value, 100)
        now = _now()

        with self.tx() as db:
            quota_rows = self._module_rows(db, "quota")
            quota = self._match_quota(quota_rows, quota_key) or self._match_quota(quota_rows, name)
            if quota is None:
                quota_id = max((int(r.get("id", 0)) for r in quota_rows), default=0) + 1
                quota = {
                    "id": quota_id,
                    "配额名称": name,
                    "周期类型": period,
                    "最大调用": max_value,
                    "剩余额度": remaining_value,
                    "负责人": owner or str(values.get("负责人") or operator),
                    "附注": note or f"凭缺配额处理回执 {receipt['receipt_no']} 补建（原缺额事件 {event_no}）",
                    "status": "已确认",
                    "pending": False,
                    "abnormal": False,
                    "gap_receipt_no": receipt["receipt_no"],
                    "gap_event_no": event_no,
                    "补建来源": "缺配额处理回执",
                }
                quota_rows.append(quota)
                created = True
            else:
                quota["配额名称"] = name
                quota["周期类型"] = period or quota.get("周期类型") or period
                if max_calls is not None or values.get("最大调用") is not None:
                    quota["最大调用"] = max_value
                quota["剩余额度"] = remaining_value
                quota.setdefault("负责人", owner or operator)
                quota["附注"] = note or f"凭缺配额处理回执 {receipt['receipt_no']} 补足额度（原缺额事件 {event_no}）"
                quota["status"] = "已确认"
                quota["pending"] = False
                quota["abnormal"] = False
                quota["gap_receipt_no"] = receipt["receipt_no"]
                quota["gap_event_no"] = event_no
                quota["补建来源"] = "缺配额处理回执"
                quota_id = int(quota["id"])
                created = False
            self._save_module(db, "quota", quota_rows)

            db.execute(
                "UPDATE gap_receipts SET quota_id=?, quota_name=?, balance_snapshot=?, state='REPLENISHED', "
                "updated_at=? WHERE receipt_no=?",
                (quota_id, name, str(remaining_value), now, receipt["receipt_no"]),
            )
            db.execute(
                "UPDATE gap_events SET status=?, updated_at=?, payload=json_set(payload, '$.quota_id', ?, '$.quota_name', ?) "
                "WHERE event_no=?",
                (EVENT_QUOTA_READY, now, quota_id, name, event_no),
            )
            self._update_alert_todo_locked(
                db, event_no,
                todo_state=TODO_QUOTA_READY,
                extra={"gap_receipt_no": receipt["receipt_no"], "quota_name": name},
                append_note=f"管理员已凭回执 {receipt['receipt_no']} {'补建' if created else '补足'}配额「{name}」，剩余额度 {remaining_value}。",
            )
            self._audit(db, event_no, "replenish_quota", operator,
                        f"凭回执 {receipt['receipt_no']} {'补建' if created else '补足'}配额 {name}#{quota_id}，"
                        f"剩余额度 {remaining_value}")

        case = self.get_case(event_no)
        action_word = "补建" if created else "补足"
        return {
            "ok": True,
            "message": f"配额配置已凭缺配额处理回执 {receipt['receipt_no']} {action_word}："
                       f"配额「{name}」（#{quota_id}）剩余额度 {remaining_value}，可回到原申请 {event_no} 继续发放。",
            "created": created,
            "case": case,
            "receipt": case["receipt"],
            "quota": quota,
            "alert": case["alert"],
        }

    # ---------- 4. 凭回执发放额度（发放凭条/调度凭据，绑定原调度者，幂等） ----------

    def grant(
        self,
        event_no: str,
        *,
        dispatcher_id: str | None = None,
        dispatcher_name: str | None = None,
        amount: Any = None,
        operator: str | None = None,
    ) -> dict[str, Any]:
        case = self.get_case(event_no)
        if case is None:
            return {"ok": False, "message": f"缺额事件 {event_no} 不存在，无法发放额度"}
        event = case["event"]
        receipt = case["receipt"]
        if receipt is None:
            return {"ok": False, "message": f"缺额事件 {event_no} 缺少缺配额处理回执，不能发放"}

        existing = case["grant"]
        if existing is not None and existing["status"] != "VOID":
            return {
                "ok": True,
                "duplicate": True,
                "message": f"事件 {event_no} 的发放凭条 {existing['grant_no']} 已发放给原调度者"
                           f"「{existing['dispatcher_name']}」（{existing['dispatcher_id']}），"
                           f"实际发放额度 {existing['granted_amount']}；不重复发放。",
                "case": case,
                "grant": existing,
                "alert": case["alert"],
            }

        grant_amount = _amount(amount) or event.get("demand") or receipt.get("demand") or 1
        dispatcher_id = str(dispatcher_id or "DISPATCHER-DEFAULT").strip()
        dispatcher_name = str(dispatcher_name or "远端调度者").strip()
        operator = operator or "管理员"
        now = _now()
        grant_no = f"GRANT-{event_no}"

        with self.tx() as db:
            quota_rows = self._module_rows(db, "quota")
            quota = self._match_quota(quota_rows, event["quota_key"])
            if quota is None:
                self._audit(db, event_no, "grant_blocked_not_found", operator,
                            f"凭回执 {receipt['receipt_no']} 发放时仍找不到配额 {event['quota_key']}")
                return {"ok": False, "reason_code": REASON_NOT_FOUND,
                        "message": f"找不到配额：回执 {receipt['receipt_no']} 对应的配额「{event['quota_key']}」"
                                   f"尚未补建，请先凭回执补建配额再发放。"}
            quota_id = int(quota["id"]) if quota.get("id") is not None else None
            quota_name = str(quota.get("配额名称") or event["quota_key"])
            balance = self._quota_balance(quota)
            if balance is not None and balance <= 0:
                self._audit(db, event_no, "grant_blocked_exhausted", operator,
                            f"凭回执 {receipt['receipt_no']} 发放时配额 {quota_name} 已用尽（余额 0）")
                return {"ok": False, "reason_code": REASON_EXHAUSTED,
                        "message": f"配额用尽：配额「{quota_name}」剩余额度为 0，无法凭回执 {receipt['receipt_no']} 发放，"
                                   f"请先补足额度。"}
            if balance is not None and grant_amount > balance:
                return {"ok": False, "message": f"配额余额不足：申请发放 {grant_amount}，配额「{quota_name}」剩余 {balance}。"}

            if balance is not None:
                quota["剩余额度"] = balance - grant_amount
            self._save_module(db, "quota", quota_rows)

            db.execute(
                "INSERT INTO quota_grants (grant_no, event_no, receipt_no, quota_id, quota_name, amount, "
                "granted_amount, dispatcher_id, dispatcher_name, status, issued_at, created_at, updated_at, payload) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (grant_no, event_no, receipt["receipt_no"], quota_id, quota_name, grant_amount,
                 grant_amount, dispatcher_id, dispatcher_name, GRANT_ISSUED, now, now, now,
                 json.dumps({"operator": operator}, ensure_ascii=False)),
            )
            db.execute(
                "UPDATE gap_events SET status=?, updated_at=? WHERE event_no=?",
                (EVENT_ISSUED, now, event_no),
            )
            db.execute(
                "UPDATE gap_receipts SET state='GRANTED', updated_at=? WHERE receipt_no=?",
                (now, receipt["receipt_no"]),
            )
            self._update_alert_todo_locked(
                db, event_no,
                todo_state=TODO_GRANT_SENT,
                extra={"grant_no": grant_no, "granted_amount": grant_amount,
                       "dispatcher_id": dispatcher_id, "dispatcher_name": dispatcher_name},
                append_note=f"发放结果已回写告警待办：凭条/调度凭据 {grant_no} 已送远端调度者"
                            f"「{dispatcher_name}」（{dispatcher_id}），实际发放额度 {grant_amount}，等待领取确认。",
            )
            self._audit(db, event_no, "grant", operator,
                        f"凭回执 {receipt['receipt_no']} 发放 {grant_amount} 额度，凭条 {grant_no} "
                        f"绑定调度者 {dispatcher_id}/{dispatcher_name}，配额余额 {balance}->{(balance - grant_amount) if balance is not None else '不限'}")

        case = self.get_case(event_no)
        grant = case["grant"]
        return {
            "ok": True,
            "message": f"发放凭条（调度凭据）{grant_no} 已送给远端调度者「{dispatcher_name}」（{dispatcher_id}），"
                       f"关联原缺额事件 {event_no} 与回执 {receipt['receipt_no']}，实际发放额度 {grant_amount}；"
                       f"请等待远端领取与确认。",
            "case": case,
            "grant": grant,
            "alert": case["alert"],
        }

    # ---------- 5. 重送原申请 / 断线重试：返回原凭条，不得改派另一调度者 ----------

    def resend(
        self,
        event_no: str,
        *,
        dispatcher_id: str | None = None,
        dispatcher_name: str | None = None,
        reason: str | None = None,
        operator: str | None = None,
    ) -> dict[str, Any]:
        case = self.get_case(event_no)
        if case is None:
            return {"ok": False, "message": f"缺额事件 {event_no} 不存在，无法重送原申请"}
        operator = operator or "同岗值班员"
        grant = case["grant"]

        if grant is None:
            # 还没有原凭条：重送即首次发放。
            issued = self.grant(
                event_no,
                dispatcher_id=dispatcher_id,
                dispatcher_name=dispatcher_name,
                operator=operator,
            )
            if not issued.get("ok"):
                return issued
            with self.tx() as db:
                self._insert_resend_locked(
                    db, event_no, issued["grant"]["grant_no"],
                    dispatcher_id, dispatcher_name, False, "issued_new", reason, operator,
                )
            case = self.get_case(event_no)
            return {
                "ok": True,
                "message": f"原申请重送时尚未存在凭条，已首次发放 {issued['grant']['grant_no']}。",
                "case": case,
                "grant": case["grant"],
                "resend": case["resends"][-1] if case["resends"] else None,
            }

        requested_id = str(dispatcher_id or "").strip() or None
        requested_name = str(dispatcher_name or "").strip() or None
        rebound_blocked = bool(
            requested_id and grant.get("dispatcher_id") and requested_id != grant["dispatcher_id"]
        )
        with self.tx() as db:
            resend_id = self._insert_resend_locked(
                db, event_no, grant["grant_no"], requested_id, requested_name,
                rebound_blocked, "original_returned",
                reason or "确认迟到/断线重试，重送原申请", operator,
            )
            self._update_alert_todo_locked(
                db, event_no,
                todo_state=TODO_LATE_CLOSED if case["event"]["status"] == EVENT_LATE_CLOSED else TODO_GRANT_SENT,
                extra={"last_resend_id": resend_id, "rebound_blocked": rebound_blocked},
                append_note=(
                    f"重送原申请：返回原凭条 {grant['grant_no']}，仍归属原调度者"
                    f"「{grant['dispatcher_name']}」（{grant['dispatcher_id']}）。"
                    + ("检测到另一调度者请求，已阻止改派/重复发放。" if rebound_blocked else "")
                ),
            )
            self._audit(db, event_no, "resend", operator,
                        f"重送原申请，返回原凭条 {grant['grant_no']}；"
                        f"请求调度者={requested_id or '未指定'}，改派拦截={rebound_blocked}")

        case = self.get_case(event_no)
        resend_record = next((r for r in case["resends"] if r["id"] == resend_id), None)
        if rebound_blocked:
            message = (
                f"重送未产生新发放：原凭条 {grant['grant_no']} 已归属原远端调度者"
                f"「{grant['dispatcher_name']}」（{grant['dispatcher_id']}），"
                f"不能向另一调度者（{requested_id or requested_name}）发放；断线重试可查原结案与原凭条。"
            )
        else:
            message = (
                f"原申请已重送（断线重试）：系统返回原发放凭条 {grant['grant_no']}，"
                f"仍由原调度者「{grant['dispatcher_name']}」（{grant['dispatcher_id']}）接收，未重复发放额度。"
            )
        return {
            "ok": True,
            "message": message,
            "rebound_blocked": rebound_blocked,
            "duplicate_grant": True,
            "case": case,
            "grant": case["grant"],
            "resend": resend_record,
            "alert": case["alert"],
        }

    @staticmethod
    def _insert_resend_locked(
        db: sqlite3.Connection,
        event_no: str,
        grant_no: str | None,
        requested_id: str | None,
        requested_name: str | None,
        rebound_blocked: bool,
        outcome: str,
        reason: str | None,
        operator: str | None,
    ) -> int:
        cur = db.execute(
            "INSERT INTO gap_resends (event_no, grant_no, requested_dispatcher_id, "
            "requested_dispatcher_name, rebound_blocked, outcome, reason, operator, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (event_no, grant_no, requested_id, requested_name, int(rebound_blocked),
             outcome, reason, operator, _now()),
        )
        return int(cur.lastrowid)

    # ---------- 6. 远端实际领取凭据 ----------

    def claim(
        self,
        event_no: str,
        *,
        grant_no: str | None = None,
        dispatcher_id: str | None = None,
        dispatcher_name: str | None = None,
        claimed_amount: Any = None,
    ) -> dict[str, Any]:
        case = self.get_case(event_no)
        if case is None:
            return {"ok": False, "message": f"缺额事件 {event_no} 不存在，无法登记领取"}
        grant = case["grant"]
        if grant is None or (grant_no and grant["grant_no"] != grant_no):
            return {"ok": False, "message": f"事件 {event_no} 尚无对应的发放凭条，不能登记远端领取"}
        requested_id = str(dispatcher_id or "").strip()
        if requested_id and grant.get("dispatcher_id") and requested_id != grant["dispatcher_id"]:
            return {
                "ok": False,
                "message": f"调度凭据 {grant['grant_no']} 已归属原调度者"
                           f"「{grant['dispatcher_name']}」（{grant['dispatcher_id']}），"
                           f"调度者 {requested_id} 不能领取该凭据。",
                "grant": grant,
            }
        now = _now()
        amount = _amount(claimed_amount)
        with self.tx() as db:
            db.execute(
                "UPDATE quota_grants SET status=?, claimed_at=COALESCE(claimed_at, ?), updated_at=? "
                "WHERE grant_no=?",
                (GRANT_CLAIMED, now, now, grant["grant_no"]),
            )
            db.execute(
                "UPDATE gap_events SET status=?, updated_at=? WHERE event_no=? AND status NOT IN (?, ?, ?)",
                (EVENT_CLAIMED, now, event_no, EVENT_RECOVERED, EVENT_CLOSED, EVENT_RECOVERY_CONFIRMED),
            )
            self._update_alert_todo_locked(
                db, event_no,
                todo_state=TODO_CLAIMED,
                extra={"claimed_at": now},
                append_note=f"远端调度者「{grant['dispatcher_name']}」（{grant['dispatcher_id']}）"
                            f"已实际领取凭据 {grant['grant_no']}（额度 {grant['granted_amount']}），随后连接中断。",
            )
            self._audit(db, event_no, "claim", grant["dispatcher_id"],
                        f"远端实际领取凭条 {grant['grant_no']}"
                        + (f"，申报领取额度 {amount}" if amount is not None else ""))
        case = self.get_case(event_no)
        return {
            "ok": True,
            "message": f"远端调度者「{grant['dispatcher_name']}」已实际领取调度凭据 {grant['grant_no']}；"
                       f"领取事实已登记，等待其恢复后补交实际领取结果。",
            "case": case,
            "grant": case["grant"],
            "alert": case["alert"],
        }

    # ---------- 7. 原调度者恢复后补交实际领取结果 → 告警回执判定 ----------

    def submit_claim_result(
        self,
        event_no: str,
        *,
        dispatcher_id: str | None = None,
        dispatcher_name: str | None = None,
        picked_up: bool = True,
        amount: Any = None,
        result: dict[str, Any] | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        case = self.get_case(event_no)
        if case is None:
            return {"ok": False, "message": f"缺额事件 {event_no} 不存在，无法补交领取结果"}
        grant = case["grant"]
        result = dict(result or {})
        picked = bool(result.get("picked_up", picked_up))
        result_amount = _amount(result.get("amount") if result.get("amount") is not None else amount)
        submitted_id = str(
            dispatcher_id or result.get("dispatcher_id") or ""
        ).strip() or None
        submitted_name = str(
            dispatcher_name or result.get("dispatcher_name") or ""
        ).strip() or None
        now = _now()
        result_payload = {
            "picked_up": picked,
            "amount": result_amount,
            "dispatcher_id": submitted_id,
            "dispatcher_name": submitted_name,
            "note": note or result.get("note"),
            "submitted_at": now,
        }

        matched = bool(
            grant
            and grant.get("granted_amount", 0) > 0
            and picked
            and (not submitted_id or not grant.get("dispatcher_id")
                 or submitted_id == grant["dispatcher_id"])
        )
        if matched:
            verdict = VERDICT_NORMAL
            verdict_label = VERDICT_LABELS[VERDICT_NORMAL]
            message = (
                f"告警回执：原调度者「{grant['dispatcher_name']}」（{grant['dispatcher_id']}）恢复并补交实际领取结果，"
                f"与发放凭条 {grant['grant_no']} 及实际发放额度 {grant['granted_amount']} 核对一致，"
                f"判定为「{verdict_label}」；值班员查到实际发放后可结束事件 {event_no}。"
            )
            grant_status = GRANT_CONFIRMED
            event_status = EVENT_RECOVERY_CONFIRMED
            todo_state = TODO_NORMAL_RECOVERY
        else:
            verdict = VERDICT_PENDING
            verdict_label = VERDICT_LABELS[VERDICT_PENDING]
            reasons = []
            if not grant:
                reasons.append("尚无发放凭条")
            elif grant.get("granted_amount", 0) <= 0:
                reasons.append("没有实际发放额度")
            if not picked:
                reasons.append("补交结果表明未实际领取")
            if submitted_id and grant and grant.get("dispatcher_id") and submitted_id != grant["dispatcher_id"]:
                reasons.append(f"补交者 {submitted_id} 与原调度者 {grant['dispatcher_id']} 不一致")
            message = (
                f"告警回执：补交的领取结果暂不能对应到原缺额事件 {event_no} 的实际发放"
                f"（{'、'.join(reasons) or '核对未通过'}），判定为「{verdict_label}」，告警保持可处理。"
            )
            grant_status = grant["status"] if grant else GRANT_ISSUED
            event_status = None  # 不推进事件阶段
            todo_state = TODO_PENDING_GRANT

        alert_receipt_no = f"AR-{event_no}"
        with self.tx() as db:
            if grant is not None:
                db.execute(
                    "UPDATE quota_grants SET status=?, confirmed_at=COALESCE(confirmed_at, ?), "
                    "claim_result=?, updated_at=? WHERE grant_no=?",
                    (grant_status, now if matched else None,
                     json.dumps(result_payload, ensure_ascii=False), now, grant["grant_no"]),
                )
            db.execute(
                "INSERT INTO gap_alert_receipts (receipt_no, event_no, verdict_code, verdict_label, "
                "message, claim_result, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?) "
                "ON CONFLICT(receipt_no) DO UPDATE SET verdict_code=excluded.verdict_code, "
                "verdict_label=excluded.verdict_label, message=excluded.message, "
                "claim_result=excluded.claim_result, updated_at=excluded.updated_at",
                (alert_receipt_no, event_no, verdict, verdict_label, message,
                 json.dumps(result_payload, ensure_ascii=False), now, now),
            )
            if event_status is not None:
                db.execute(
                    "UPDATE gap_events SET status=?, recovery_verdict=?, updated_at=? WHERE event_no=?",
                    (event_status, verdict, now, event_no),
                )
            else:
                db.execute(
                    "UPDATE gap_events SET recovery_verdict=?, updated_at=? WHERE event_no=?",
                    (verdict, now, event_no),
                )
            self._update_alert_todo_locked(
                db, event_no,
                todo_state=todo_state,
                extra={"recovery_verdict": verdict, "alert_receipt_no": alert_receipt_no},
                append_note=message,
            )
            self._audit(db, event_no, "submit_claim_result", submitted_id or "原调度者",
                        f"补交实际领取结果，告警回执判定 {verdict_label}")

        case = self.get_case(event_no)
        return {
            "ok": True,
            "message": message,
            "verdict": {"code": verdict, "label": verdict_label},
            "normal_recovery": matched,
            "case": case,
            "alert_receipt": case["alert_receipt"],
            "grant": case["grant"],
            "alert": case["alert"],
        }

    # ---------- 8. 另一岗结案（可同时重送原申请），结案记录可查 ----------

    def close_case(
        self,
        event_no: str,
        *,
        closed_by: str | None = None,
        reason: str | None = None,
        resend: bool = False,
        dispatcher_id: str | None = None,
        dispatcher_name: str | None = None,
    ) -> dict[str, Any]:
        case = self.get_case(event_no)
        if case is None:
            return {"ok": False, "message": f"缺额事件 {event_no} 不存在，无法结案"}
        operator = closed_by or "另一岗值班员"
        close_reason = reason or "发放凭条确认迟到，另一岗启动结案并重送原申请"
        now = _now()
        seq = sum(1 for c in case["closures"] if c.get("kind") == CLOSURE_CASE_CLOSE) + 1
        closure_no = f"CLS-{event_no}-{seq}"
        grant = case["grant"]

        with self.tx() as db:
            resend_id = None
            rebound_blocked = False
            if resend:
                requested_id = str(dispatcher_id or "").strip() or None
                requested_name = str(dispatcher_name or "").strip() or None
                rebound_blocked = bool(
                    grant and requested_id and grant.get("dispatcher_id")
                    and requested_id != grant["dispatcher_id"]
                )
                resend_id = self._insert_resend_locked(
                    db, event_no, grant["grant_no"] if grant else None,
                    requested_id, requested_name, rebound_blocked,
                    "original_returned" if grant else "pending_grant",
                    f"结案触发重送：{close_reason}", operator,
                )
            db.execute(
                "INSERT INTO gap_closures (closure_no, event_no, grant_no, kind, closed_by, reason, "
                "resend, status, created_at, payload) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (closure_no, event_no, grant["grant_no"] if grant else None, CLOSURE_CASE_CLOSE,
                 operator, close_reason, int(bool(resend)), "CLOSED", now,
                 json.dumps({"resend_id": resend_id, "rebound_blocked": rebound_blocked},
                            ensure_ascii=False)),
            )
            db.execute(
                "UPDATE gap_events SET status=?, updated_at=? WHERE event_no=? "
                "AND status NOT IN (?, ?, ?)",
                (EVENT_LATE_CLOSED, now, event_no, EVENT_RECOVERED, EVENT_CLOSED,
                 EVENT_RECOVERY_CONFIRMED),
            )
            self._update_alert_todo_locked(
                db, event_no,
                todo_state=TODO_LATE_CLOSED,
                extra={"closure_no": closure_no},
                append_note=f"另一岗 {operator} 对事件 {event_no} 结案（{closure_no}）：{close_reason}"
                            + ("；已重送原申请并返回原凭条。" if resend else "。"),
            )
            self._audit(db, event_no, "close_case", operator,
                        f"结案 {closure_no}，resend={resend}，rebound_blocked={rebound_blocked}")

        case = self.get_case(event_no)
        closure = next(c for c in case["closures"] if c["closure_no"] == closure_no)
        message = f"原结案 {closure_no} 已登记（结案人：{operator}），断线重试可按事件 {event_no} 或结案号查询。"
        if resend:
            message += " 已同步重送原申请，发放仍绑定原调度者。"
        return {
            "ok": True,
            "message": message,
            "closure": closure,
            "case": case,
            "resend": case["resends"][-1] if resend and case["resends"] else None,
            "rebound_blocked": rebound_blocked,
            "alert": case["alert"],
        }

    def get_closure(self, closure_no: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM gap_closures WHERE closure_no=?", (closure_no,)
            ).fetchone()
            return self._closure_dict(row) if row else None

    # ---------- 9. 值班员核验实际发放 → 恢复 / 结束事件（硬守卫） ----------

    def verify_grant(self, event_no: str, *, operator: str | None = None) -> dict[str, Any]:
        case = self.get_case(event_no)
        if case is None:
            return {"ok": False, "message": f"缺额事件 {event_no} 不存在，无法核验发放"}
        grant = case["grant"]
        operator = operator or "值班员"
        actual = grant["granted_amount"] if grant else 0
        if not grant or actual <= 0:
            with self.tx() as db:
                db.execute("UPDATE gap_events SET verified=0, updated_at=? WHERE event_no=?",
                           (_now(), event_no))
                self._audit(db, event_no, "verify_failed", operator, "未查到实际发放额度")
            return {
                "ok": False,
                "verified": False,
                "message": f"值班员查询结果：事件 {event_no} 没有实际发放额度记录，不能结束该事件。",
                "case": self.get_case(event_no),
            }
        now = _now()
        with self.tx() as db:
            db.execute("UPDATE gap_events SET verified=1, updated_at=? WHERE event_no=?",
                       (now, event_no))
            self._update_alert_todo_locked(
                db, event_no,
                todo_state=case["event"].get("recovery_verdict") == VERDICT_NORMAL
                and TODO_NORMAL_RECOVERY or TODO_GRANT_SENT,
                extra={"verified": True},
                append_note=f"值班员 {operator} 已查到实际发放：凭条 {grant['grant_no']} "
                            f"实际发放 {actual} 至「{grant['dispatcher_name']}」，满足结束事件条件。",
            )
            self._audit(db, event_no, "verify_grant", operator,
                        f"核验到实际发放 {actual}（凭条 {grant['grant_no']}）")
        case = self.get_case(event_no)
        return {
            "ok": True,
            "verified": True,
            "message": f"已查到实际发放：凭条 {grant['grant_no']} 实际发放额度 {actual}，"
                       f"归属调度者「{grant['dispatcher_name']}」；现在可以结束缺额事件 {event_no}。",
            "case": case,
            "grant": case["grant"],
            "alert": case["alert"],
        }

    def recover(self, event_no: str, *, operator: str | None = None) -> dict[str, Any]:
        case = self.get_case(event_no)
        if case is None:
            return {"ok": False, "message": f"缺额事件 {event_no} 不存在，无法标记恢复"}
        grant = case["grant"]
        actual = grant["granted_amount"] if grant else 0
        if not grant or actual <= 0:
            # 核心不变量：没有实际发放额度的申请不能被标记为已恢复。
            return {
                "ok": False,
                "recovered": False,
                "message": f"没有实际发放额度的申请不能被标记为已恢复（事件 {event_no} 无有效发放凭条或发放额度为 0）。",
                "case": case,
            }
        operator = operator or "值班员"
        now = _now()
        with self.tx() as db:
            db.execute(
                "UPDATE gap_events SET status=?, recovery_verdict=COALESCE(recovery_verdict, ?), "
                "updated_at=? WHERE event_no=?",
                (EVENT_RECOVERED, VERDICT_NORMAL, now, event_no),
            )
            self._update_alert_todo_locked(
                db, event_no,
                todo_state=TODO_RECOVERED,
                status_value="已确认",
                pending=False,
                abnormal=False,
                extra={"recovered_at": now},
                append_note=f"值班员 {operator} 凭实际发放 {actual}（凭条 {grant['grant_no']}）"
                            f"将缺额事件 {event_no} 标记为已恢复。",
            )
            self._audit(db, event_no, "recover", operator,
                        f"标记已恢复，实际发放 {actual}")
        case = self.get_case(event_no)
        return {
            "ok": True,
            "recovered": True,
            "message": f"缺额事件 {event_no} 已标记为「已恢复」：关联凭条 {grant['grant_no']}，"
                       f"实际发放额度 {actual}。",
            "case": case,
            "alert": case["alert"],
        }

    def end_event(self, event_no: str, *, operator: str | None = None) -> dict[str, Any]:
        case = self.get_case(event_no)
        if case is None:
            return {"ok": False, "message": f"缺额事件 {event_no} 不存在，无法结束事件"}
        if not case["event"]["verified"]:
            return {
                "ok": False,
                "message": f"值班员尚未查到实际发放记录（事件 {event_no} 未核验），不能结束该事件；"
                           f"请先执行「核验实际发放」。",
                "case": case,
            }
        operator = operator or "值班员"
        now = _now()
        end_no = f"END-{event_no}"
        with self.tx() as db:
            db.execute("UPDATE gap_events SET status=?, actionable=0, updated_at=? WHERE event_no=?",
                       (EVENT_CLOSED, now, event_no))
            db.execute(
                "INSERT OR REPLACE INTO gap_closures (closure_no, event_no, grant_no, kind, closed_by, "
                "reason, resend, status, created_at, payload) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (end_no, event_no, case["grant"]["grant_no"] if case["grant"] else None,
                 CLOSURE_EVENT_END, operator, "值班员核验实际发放后结束缺额事件", 0, "CLOSED", now, "{}"),
            )
            self._update_alert_todo_locked(
                db, event_no,
                todo_state=TODO_CLOSED,
                status_value="已确认",
                pending=False,
                abnormal=False,
                extra={"ended_at": now, "end_closure_no": end_no},
                append_note=f"值班员 {operator} 已核验实际发放并结束缺额事件 {event_no}（{end_no}）。",
            )
            self._audit(db, event_no, "end_event", operator, "核验通过，事件结束")
        case = self.get_case(event_no)
        return {
            "ok": True,
            "message": f"缺额事件 {event_no} 已结束：告警待办关联原缺额事件，实际发放已核验归档（{end_no}）。",
            "closure": next((c for c in case["closures"] if c["closure_no"] == end_no), None),
            "case": case,
            "alert": case["alert"],
        }

    # ---------- 告警待办镜像更新 ----------

    @staticmethod
    def _update_alert_todo_locked(
        db: sqlite3.Connection,
        event_no: str,
        *,
        todo_state: str | None = None,
        status_value: str | None = None,
        pending: bool | None = None,
        abnormal: bool | None = None,
        extra: dict[str, Any] | None = None,
        append_note: str | None = None,
    ) -> None:
        event_row = db.execute(
            "SELECT alert_id FROM gap_events WHERE event_no=?", (event_no,)
        ).fetchone()
        if event_row is None or not event_row["alert_id"]:
            return
        alert_rows = GapFlowService._module_rows(db, "alert")
        alert = next(
            (r for r in alert_rows if int(r.get("id", 0)) == int(event_row["alert_id"])),
            None,
        )
        if alert is None:
            return
        if todo_state is not None:
            alert["todo_state"] = todo_state
        if status_value is not None:
            alert["status"] = status_value
        if pending is not None:
            alert["pending"] = pending
        if abnormal is not None:
            alert["abnormal"] = abnormal
        if extra:
            alert.update(extra)
        if append_note:
            alert["附注"] = f"{alert.get('附注', '')} | {append_note}"[-2000:]
        GapFlowService._save_module(db, "alert", alert_rows)


gap_flow = GapFlowService()
