"""采收批次原料流向与加工复核清单接口。

- 采收记录展开原料流向（含加工去向与完整来源依据，同次去重）；
- 班组复核清单的派发、回查（快照与新旧路径差异）、责任受理判定。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from app.schemas import ChecklistIssuePayload, ReviewSubmitPayload
from app.services.harvest_links import (
    ReviewChecklistError,
    acceptance_decision,
    invalidate_checklist,
    issue_checklists,
    material_flow,
    review_checklists,
    review_diff,
    submit_review,
    team_workload,
)

router = APIRouter(prefix="/api", tags=["采收流向与加工复核"])


@router.get("/harvest-flow/{harvest_id}")
def harvest_flow(harvest_id: str) -> dict[str, Any]:
    """采收记录的流向核对：展开原料到加工的去向及完整来源依据。"""
    flow = material_flow(harvest_id)
    if flow is None:
        raise HTTPException(status_code=404, detail=f"采收批次 {harvest_id} 不存在")
    return flow


@router.post("/review/checklists")
def issue(payload: ChecklistIssuePayload) -> dict[str, Any]:
    """一次向一个或多个班组发出各自有复核责任的加工复核清单。"""
    try:
        return issue_checklists(payload.teams, payload.harvest_id, payload.processing_id)
    except ReviewChecklistError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/review/checklists/{checklist_id}")
def get_checklist(checklist_id: int) -> dict[str, Any]:
    """回查清单发出时固化的来源路径快照。"""
    checklist = review_checklists.get(checklist_id)
    if checklist is None:
        raise HTTPException(
            status_code=404, detail=f"复核清单 {checklist_id} 不存在或已归档")
    return checklist


@router.get("/review/checklists/{checklist_id}/diff")
def get_checklist_diff(checklist_id: int) -> dict[str, Any]:
    """对照清单快照与当前路径，查看新旧路径差异与是否可继续核对。"""
    diff = review_diff(checklist_id)
    if diff is None:
        raise HTTPException(
            status_code=404, detail=f"复核清单 {checklist_id} 不存在或已归档")
    return diff


@router.get("/review/teams/{team}/workload")
def get_team_workload(team: str) -> dict[str, Any]:
    """班组按已领到的清单查看待复核批次、差异与实际可继续核对的批次。"""
    try:
        return team_workload(team)
    except ReviewChecklistError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/review/acceptance/{team}/{processing_id}")
def get_acceptance(team: str, processing_id: str) -> dict[str, Any]:
    """班组提交加工复核前判定责任是否可受理，还是须由更正后地块另发复核。"""
    try:
        return acceptance_decision(team, processing_id)
    except ReviewChecklistError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/review/checklists/{checklist_id}/submit")
def post_review_submission(checklist_id: int, payload: ReviewSubmitPayload) -> dict[str, Any]:
    """责任班组提交加工复核，同加工件不允许非负责班组提交。"""
    try:
        return submit_review(checklist_id, payload.team)
    except ReviewChecklistError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/review/checklists/{checklist_id}/invalidate")
def post_invalidation(checklist_id: int) -> dict[str, Any]:
    """上游更正后作废旧清单（快照保留，可继续回查当时路径）。"""
    try:
        return invalidate_checklist(checklist_id)
    except ReviewChecklistError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
