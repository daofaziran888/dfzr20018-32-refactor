"""关联采收批次的共享判定与加工复核清单。

产地加工登记（新登记、确认动作）与采收记录原料流向核对共用本模块的
``resolve_harvest_ref`` 判定，避免各处分别查询采收批次状态。

复核清单持久化在与业务库同一个 sqlite 文件的 ``review_checklists`` 表中，
清单发出时固化当时的完整来源依据（来源路径快照），上游更正后旧清单仍可
回查当时看过的路径，并可对照当前路径出具差异。
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import json
import sqlite3
from typing import Any

from app.store import store

HARVEST_MODULE = "harvest"
PROCESSING_MODULE = "processing"
HARVEST_REF_FIELD = "关联采收批次"
CONFIRMED_STATUS = "已确认"

# 清单有效（占住复核责任）状态与终态
ACTIVE_STATUSES = ("待复核", "已受理")
DONE_STATUS = "已复核"
VOID_STATUS = "已失效"


class ReviewChecklistError(ValueError):
    """复核清单业务规则冲突。"""


class RefKind(str, Enum):
    """关联采收批次判定结果。"""

    EMPTY = "empty"            # 未填来源：草稿可不带引用
    MISSING = "missing"        # 编号查无采收记录
    UNCONFIRMED = "unconfirmed"  # 记录存在但尚未确认
    CONFIRMED = "confirmed"    # 记录存在且已确认


@dataclass(frozen=True)
class HarvestRef:
    """一次关联采收批次判定的完整结果。"""

    raw: Any
    kind: RefKind
    record: dict[str, Any] | None

    @property
    def harvest_id(self) -> str | None:
        if self.raw is None or str(self.raw).strip() == "":
            return None
        return str(self.raw)

    @property
    def status_text(self) -> str:
        return str(self.record.get("status", "")) if self.record else ""

    @property
    def confirmed(self) -> bool:
        return self.kind == RefKind.CONFIRMED


def resolve_harvest_ref(raw: Any) -> HarvestRef:
    """判定一个关联采收批次取值：空 / 查无记录 / 未确认 / 已确认。

    采收记录流向核对与产地加工登记的两处写入校验都走这里。
    """
    if raw is None or str(raw).strip() == "":
        return HarvestRef(raw, RefKind.EMPTY, None)
    record = store.find_by_field(HARVEST_MODULE, "登记编号", str(raw))
    if record is None:
        return HarvestRef(raw, RefKind.MISSING, None)
    kind = RefKind.CONFIRMED if record.get("status") == CONFIRMED_STATUS else RefKind.UNCONFIRMED
    return HarvestRef(raw, kind, record)


def registration_errors(ref: HarvestRef) -> list[str]:
    """新登记加工的拒绝说明，保持原有文案与次序：先查无记录，后未确认。

    空来源不在此拦截（草稿可选引用）；路由层的跨模块引用校验仍先于本函数
    执行，查无记录时优先返回跨模块引用校验失败的原文。
    """
    if ref.kind == RefKind.MISSING:
        return [f"采收批次 {ref.harvest_id} 不存在"]
    if ref.kind == RefKind.UNCONFIRMED:
        return [
            f"采收批次 {ref.harvest_id} 状态为 {ref.status_text}，需先确认采收"
        ]
    return []


def action_gate_error(ref: HarvestRef, action: str) -> str | None:
    """确认入口（提交确认/登记加工）的拦截规则。

    仅当来源记录存在且未确认时拒绝；历史引用查无记录沿用确认入口既有
    结果（放行，不套用新登记的拒绝文案），空来源同样放行。
    """
    if ref.kind == RefKind.UNCONFIRMED:
        return f"采收批次 {ref.harvest_id} 未确认，无法{action}"
    return None


def _source_path(harvest_id: str) -> list[dict[str, str]]:
    """一条加工去向的完整来源依据路径。"""
    return [
        {"module": HARVEST_MODULE, "field": "登记编号", "value": str(harvest_id)},
        {"module": PROCESSING_MODULE, "field": HARVEST_REF_FIELD, "value": str(harvest_id)},
    ]


def processing_destinations(harvest_id: str) -> list[dict[str, Any]]:
    """列出以该采收批次为来源的加工去向。

    同一采收批次可被多个加工记录复用；同次查询按加工记录去重，路径汇合时
    合并 ``source_paths``，同一加工编号绝不列两次。
    """
    merged: dict[tuple[str, int], dict[str, Any]] = {}
    for row in store.rows(PROCESSING_MODULE):
        if str(row.get(HARVEST_REF_FIELD, "")) != str(harvest_id):
            continue
        key = (PROCESSING_MODULE, int(row["id"]))
        path = _source_path(harvest_id)
        if key in merged:
            if path not in merged[key]["source_paths"]:
                merged[key]["source_paths"].append(path)
            continue
        merged[key] = {
            "module": PROCESSING_MODULE,
            "entry_id": row["id"],
            "登记编号": row.get("登记编号"),
            "link_field": HARVEST_REF_FIELD,
            "entry": row,
            "source_paths": [path],
        }
    return list(merged.values())


def material_flow(harvest_id: str) -> dict[str, Any] | None:
    """从采收记录展开原料流向；采收记录不存在时返回 None。"""
    ref = resolve_harvest_ref(harvest_id)
    if ref.record is None:
        return None
    destinations = processing_destinations(harvest_id)
    return {
        "harvest_id": str(harvest_id),
        "harvest": ref.record,
        "judgment": {"kind": ref.kind.value, "status": ref.status_text},
        "destinations": destinations,
        "destination_count": len(destinations),
    }


class ReviewChecklistStore:
    """复核清单仓储：独立建表，复用业务库 sqlite 文件。"""

    TABLE = "review_checklists"

    def __init__(self, db_path: Any):
        self.path = str(db_path)
        with closing(self._connect()) as db, db:
            db.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {self.TABLE} (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    checklist_no TEXT NOT NULL UNIQUE,
                    team TEXT NOT NULL,
                    harvest_id TEXT NOT NULL,
                    processing_id TEXT NOT NULL,
                    processing_entry_id INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    issued_at TEXT NOT NULL,
                    snapshot TEXT NOT NULL
                )
                """
            )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=10)

    @staticmethod
    def _decode(row: tuple[Any, ...]) -> dict[str, Any]:
        return {
            "id": row[0],
            "checklist_no": row[1],
            "team": row[2],
            "harvest_id": row[3],
            "processing_id": row[4],
            "processing_entry_id": row[5],
            "status": row[6],
            "issued_at": row[7],
            "path_snapshot": json.loads(row[8]),
        }

    def _insert(self, team: str, harvest_id: str, destination: dict[str, Any],
                flow: dict[str, Any], ref: HarvestRef) -> dict[str, Any]:
        with closing(self._connect()) as db, db:
            next_id = db.execute(
                f"SELECT COALESCE(MAX(id), 0) + 1 FROM {self.TABLE}"
            ).fetchone()[0]
            checklist_no = f"RC-{next_id:04d}"
            snapshot = {
                "issued_for": {"team": team, "checklist_no": checklist_no},
                "harvest": ref.record,
                "judgment": {"kind": ref.kind.value, "status": ref.status_text},
                "destination": destination,
                "flow_at_issue": flow,
            }
            issued_at = datetime.now(timezone.utc).isoformat()
            db.execute(
                f"""INSERT INTO {self.TABLE}
                    (checklist_no, team, harvest_id, processing_id, processing_entry_id,
                     status, issued_at, snapshot)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    checklist_no, team, str(harvest_id),
                    str(destination["登记编号"]), int(destination["entry_id"]),
                    ACTIVE_STATUSES[0], issued_at,
                    json.dumps(snapshot, ensure_ascii=False),
                ),
            )
        return self.get_by_no(checklist_no)  # type: ignore[return-value]

    def get(self, checklist_id: int) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                f"SELECT id, checklist_no, team, harvest_id, processing_id, "
                f"processing_entry_id, status, issued_at, snapshot "
                f"FROM {self.TABLE} WHERE id=?",
                (checklist_id,),
            ).fetchone()
        return self._decode(row) if row else None

    def get_by_no(self, checklist_no: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                f"SELECT id, checklist_no, team, harvest_id, processing_id, "
                f"processing_entry_id, status, issued_at, snapshot "
                f"FROM {self.TABLE} WHERE checklist_no=?",
                (checklist_no,),
            ).fetchone()
        return self._decode(row) if row else None

    def list(self, *, team: str | None = None, harvest_id: str | None = None,
             processing_id: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
        clauses, params = [], []
        if team is not None:
            clauses.append("team=?")
            params.append(team)
        if harvest_id is not None:
            clauses.append("harvest_id=?")
            params.append(str(harvest_id))
        if processing_id is not None:
            clauses.append("processing_id=?")
            params.append(str(processing_id))
        if status is not None:
            clauses.append("status=?")
            params.append(status)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with closing(self._connect()) as db:
            rows = db.execute(
                f"SELECT id, checklist_no, team, harvest_id, processing_id, "
                f"processing_entry_id, status, issued_at, snapshot "
                f"FROM {self.TABLE}{where} ORDER BY id",
                params,
            ).fetchall()
        return [self._decode(row) for row in rows]

    def find_active_by_processing(self, processing_id: str) -> dict[str, Any] | None:
        placeholders = ",".join("?" for _ in ACTIVE_STATUSES)
        with closing(self._connect()) as db:
            row = db.execute(
                f"SELECT id, checklist_no, team, harvest_id, processing_id, "
                f"processing_entry_id, status, issued_at, snapshot "
                f"FROM {self.TABLE} WHERE processing_id=? AND status IN ({placeholders}) "
                f"ORDER BY id LIMIT 1",
                [str(processing_id), *ACTIVE_STATUSES],
            ).fetchone()
        return self._decode(row) if row else None

    def update_status(self, checklist_id: int, status: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db, db:
            cursor = db.execute(
                f"UPDATE {self.TABLE} SET status=? WHERE id=?",
                (status, checklist_id),
            )
            if cursor.rowcount == 0:
                return None
        return self.get(checklist_id)


review_checklists = ReviewChecklistStore(store.path)


# 差异比对关注的字段
_HARVEST_DIFF_FIELDS = ("status", "关联地块", "种源编号", "负责人", "登记编号")
_PROCESSING_DIFF_FIELDS = ("status", HARVEST_REF_FIELD, "登记编号", "负责人")


def _build_diff(checklist: dict[str, Any]) -> dict[str, Any]:
    """对照清单发出时的快照与当前路径，产出新旧路径差异。"""
    snapshot = checklist["path_snapshot"]
    old_harvest = snapshot.get("harvest") or {}
    old_destination = snapshot.get("destination") or {}
    old_processing = old_destination.get("entry") or {}

    current_harvest = store.find_by_field(
        HARVEST_MODULE, "登记编号", checklist["harvest_id"])
    current_processing = store.find_by_field(
        PROCESSING_MODULE, "登记编号", checklist["processing_id"])

    changes: list[dict[str, Any]] = []
    if current_harvest is None:
        changes.append({"scope": HARVEST_MODULE, "field": "*",
                        "old": old_harvest.get("登记编号"), "new": None,
                        "note": "采收批次当前查无记录"})
    else:
        for field in _HARVEST_DIFF_FIELDS:
            if old_harvest.get(field) != current_harvest.get(field):
                changes.append({"scope": HARVEST_MODULE, "field": field,
                                "old": old_harvest.get(field),
                                "new": current_harvest.get(field)})
    if current_processing is None:
        changes.append({"scope": PROCESSING_MODULE, "field": "*",
                        "old": old_processing.get("登记编号"), "new": None,
                        "note": "加工记录当前查无记录"})
    else:
        for field in _PROCESSING_DIFF_FIELDS:
            if old_processing.get(field) != current_processing.get(field):
                changes.append({"scope": PROCESSING_MODULE, "field": field,
                                "old": old_processing.get(field),
                                "new": current_processing.get(field)})

    current_ref = resolve_harvest_ref(checklist["harvest_id"])
    current_flow = material_flow(checklist["harvest_id"])
    attribution_changed = any(
        change["scope"] == HARVEST_MODULE and change["field"] == "关联地块"
        for change in changes
    )
    can_continue = current_harvest is not None and current_processing is not None
    return {
        "checklist_id": checklist["id"],
        "checklist_no": checklist["checklist_no"],
        "team": checklist["team"],
        "status": checklist["status"],
        "old_path": snapshot,
        "current_path": current_flow,
        "changes": changes,
        "attribution_changed": attribution_changed,
        "can_continue": can_continue,
        "current_judgment": {
            "kind": current_ref.kind.value,
            "status": current_ref.status_text,
        },
    }


def issue_checklists(teams: list[str], harvest_id: str,
                     processing_id: str | None = None) -> dict[str, Any]:
    """一次向一个或多个班组发出各自有复核责任的清单。

    同一加工件同时只能有一个负责班组：
    - 单班组派发时，该采收批次的全部（或指定）加工去向都归该班组；
    - 多班组一次派发时，按加工去向的登记顺序轮流（round-robin）分配，
      每个加工去向只落到一个班组，各班组领到各自负责的清单；
    - 已有有效清单时，同班组重复派发幂等返回原清单，换班组则拒绝。
    """
    ref = resolve_harvest_ref(harvest_id)
    if ref.record is None:
        raise ReviewChecklistError(f"采收批次 {harvest_id} 不存在，无法派发复核清单")

    flow = material_flow(harvest_id)
    assert flow is not None
    targets = flow["destinations"]
    if processing_id is not None:
        targets = [d for d in targets if str(d["登记编号"]) == str(processing_id)]
        if not targets:
            raise ReviewChecklistError(
                f"加工批次 {processing_id} 未以采收批次 {harvest_id} 为来源，无法派发"
            )

    clean_teams: list[str] = []
    for team in teams:
        name = str(team or "").strip()
        if name and name not in clean_teams:
            clean_teams.append(name)
    if not clean_teams:
        raise ReviewChecklistError("至少指定一个负责班组")

    # 单班组显式派发：该班组就是全部目标的负责班组（重复派发走幂等）；
    # 多班组一次派发：尚无责任归属的加工去向按登记顺序轮流分配。
    if len(clean_teams) == 1:
        assignments = {
            str(d["登记编号"]): clean_teams[0] for d in targets
        }
    else:
        assignments = {}
        cursor = 0
        for d in targets:
            pid = str(d["登记编号"])
            active = review_checklists.find_active_by_processing(pid)
            if active is not None:
                assignments[pid] = active["team"]
                continue
            assignments[pid] = clean_teams[cursor % len(clean_teams)]
            cursor += 1

    issued: list[dict[str, Any]] = []
    reused: list[dict[str, Any]] = []
    for destination in targets:
        pid = str(destination["登记编号"])
        team = assignments[pid]
        active = review_checklists.find_active_by_processing(pid)
        if active is not None:
            if active["team"] == team:
                reused.append(active)
                continue
            raise ReviewChecklistError(
                f"加工批次 {pid} 已由班组 {active['team']} 负责复核，"
                "同一加工件不得同时有两个负责班组"
            )
        issued.append(
            review_checklists._insert(team, harvest_id, destination, flow, ref)
        )

    return {
        "harvest_id": str(harvest_id),
        "teams": clean_teams,
        "assignments": [
            {"processing_id": str(d["登记编号"]), "team": assignments[str(d["登记编号"])]}
            for d in targets
        ],
        "issued": issued,
        "reused": reused,
        "issued_count": len(issued),
        "reused_count": len(reused),
    }


def review_diff(checklist_id: int) -> dict[str, Any] | None:
    checklist = review_checklists.get(checklist_id)
    if checklist is None:
        return None
    return _build_diff(checklist)


def team_workload(team: str) -> dict[str, Any]:
    """班组按已领到的清单查看可继续核对的批次及新旧路径差异。"""
    name = str(team or "").strip()
    if not name:
        raise ReviewChecklistError("必须指定班组")
    items = []
    for checklist in review_checklists.list(team=name):
        diff = _build_diff(checklist)
        items.append({
            "checklist_id": checklist["id"],
            "checklist_no": checklist["checklist_no"],
            "status": checklist["status"],
            "harvest_id": checklist["harvest_id"],
            "processing_id": checklist["processing_id"],
            "changes": diff["changes"],
            "attribution_changed": diff["attribution_changed"],
            "can_continue": diff["can_continue"],
            "current_judgment": diff["current_judgment"],
        })
    return {
        "team": name,
        "items": items,
        "total": len(items),
        "reviewable_count": sum(
            1 for item in items
            if item["can_continue"] and item["status"] in ACTIVE_STATUSES
        ),
    }


def acceptance_decision(team: str, processing_id: str) -> dict[str, Any]:
    """班组提交加工复核前判定责任是否可受理。

    - 有效清单归属本班组：可受理；
    - 有效清单归属其他班组：无责任（同一加工件不得有两个负责班组）；
    - 无有效清单（如上游更正后原清单失效）：须由更正后的地块另发复核。
    """
    name = str(team or "").strip()
    pid = str(processing_id or "").strip()
    if not name or not pid:
        raise ReviewChecklistError("班组与加工编号均必填")

    active = review_checklists.find_active_by_processing(pid)
    historical = review_checklists.list(processing_id=pid)
    current_processing = store.find_by_field(PROCESSING_MODULE, "登记编号", pid)

    # 采收归属更正：以清单发出时快照中的采收地块，对照加工记录当前来源
    # 采收批次（可能已换编号）的现地块。
    attribution_changed = False
    old_plot = new_plot = None
    if current_processing is not None:
        current_harvest = resolve_harvest_ref(
            current_processing.get(HARVEST_REF_FIELD))
        new_plot = (
            current_harvest.record.get("关联地块")
            if current_harvest.record is not None else None
        )
        for checklist in historical:
            old_harvest = checklist["path_snapshot"].get("harvest") or {}
            if old_harvest and old_harvest.get("关联地块") != new_plot:
                attribution_changed = True
                old_plot = old_harvest.get("关联地块")
                break

    active_summary = None
    if active is not None:
        active_summary = {
            "checklist_id": active["id"],
            "checklist_no": active["checklist_no"],
            "team": active["team"],
            "status": active["status"],
        }
        if active["team"] == name:
            decision = "可受理"
            reason = (
                f"班组 {name} 持有加工批次 {pid} 的有效复核清单 "
                f"{active['checklist_no']}，可受理复核"
            )
        else:
            decision = "无责任"
            reason = (
                f"加工批次 {pid} 由班组 {active['team']} 负责复核，"
                "同一加工件不得同时有两个负责班组"
            )
    else:
        decision = "须另发复核"
        if attribution_changed:
            reason = (
                f"加工批次 {pid} 无有效复核清单，采收归属已由 {old_plot} "
                f"更正为 {new_plot}，须由更正后的地块另发复核"
            )
        elif current_processing is None:
            reason = f"加工批次 {pid} 当前查无记录，须核实后重新派发复核"
        else:
            reason = f"加工批次 {pid} 无有效复核清单，须重新派发复核"

    return {
        "team": name,
        "processing_id": pid,
        "decision": decision,
        "reason": reason,
        "attribution_changed": attribution_changed,
        "old_plot": old_plot,
        "new_plot": new_plot,
        "active_checklist": active_summary,
    }


def submit_review(checklist_id: int, team: str) -> dict[str, Any]:
    """责任班组提交复核：仅清单所属班组可提交，提交后进入已复核终态。"""
    name = str(team or "").strip()
    checklist = review_checklists.get(checklist_id)
    if checklist is None:
        raise ReviewChecklistError(f"复核清单 {checklist_id} 不存在")
    if checklist["team"] != name:
        raise ReviewChecklistError(
            f"清单 {checklist['checklist_no']} 归属班组 {checklist['team']}，"
            f"班组 {name} 无权提交"
        )
    if checklist["status"] not in ACTIVE_STATUSES:
        raise ReviewChecklistError(
            f"清单 {checklist['checklist_no']} 当前状态为 {checklist['status']}，不能提交复核"
        )
    updated = review_checklists.update_status(checklist_id, DONE_STATUS)
    assert updated is not None
    return updated


def invalidate_checklist(checklist_id: int) -> dict[str, Any]:
    """上游更正后作废旧清单；快照仍保留可回查。"""
    checklist = review_checklists.get(checklist_id)
    if checklist is None:
        raise ReviewChecklistError(f"复核清单 {checklist_id} 不存在")
    if checklist["status"] not in ACTIVE_STATUSES:
        raise ReviewChecklistError(
            f"清单 {checklist['checklist_no']} 当前状态为 {checklist['status']}，不能作废"
        )
    updated = review_checklists.update_status(checklist_id, VOID_STATUS)
    assert updated is not None
    return updated
