"""产地加工领域服务：校验采收批次已确认后才允许加工登记。

关联采收批次的状态判定统一走 services.harvest_links，与采收记录原料流向
核对共用同一份判定，不再在本服务内自行查询采收批次状态。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.harvest_links import (
    action_gate_error,
    registration_errors,
    resolve_harvest_ref,
)


class ProcessingService(BaseModuleService):
    MODULE = "processing"
    ENTITY = "加工记录"
    OPERATION_TERM = "登记加工"
    LIST_FIELDS = ["加工方法", "加工日期", "成品名称", "出品率", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["加工方法", "加工日期", "成品名称"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"登记加工": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
    ACTION_HOLD = None

    def _validate_entry(self, values: dict[str, Any]) -> list[str]:
        # 空来源不拦截：草稿可选引用；跨模块引用校验仍在基类先行处理
        # （编号查无记录时由其先返回原文），这里保留原有的两种拒绝说明与次序。
        ref = resolve_harvest_ref(values.get("关联采收批次"))
        return registration_errors(ref)

    def _validate_action(self, entry: dict[str, Any], action: str) -> str | None:
        if action in ("登记加工", "提交确认"):
            ref = resolve_harvest_ref(entry.get("关联采收批次"))
            return action_gate_error(ref, action)
        return None
