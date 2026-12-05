"""重构后的验收测试：关联采收批次判定、原料流向、加工复核清单。

覆盖：
- 两个写入入口的原有返回结构与错误次序完全保留（空来源草稿、查无记录、
  未确认、历史悬空引用的确认入口行为、已确认来源入账）；
- 采收记录流向与加工登记共用同一判定；
- 同一采收批次被多个加工记录复用时去重与完整来源路径；
- 双班组清单派发、快照回查、新旧路径差异、责任受理与单一负责班组约束。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_DB_FD, _DB_PATH = tempfile.mkstemp(prefix="workbench-test-", suffix=".sqlite3")
os.close(_DB_FD)
os.unlink(_DB_PATH)
os.environ["WORKBENCH_DB"] = _DB_PATH

from fastapi import HTTPException  # noqa: E402

from app.routers import resource, review  # noqa: E402
from app.schemas import (  # noqa: E402
    ActionPayload,
    ChecklistIssuePayload,
    EntryPayload,
    ReviewSubmitPayload,
)
from app.services import service_for  # noqa: E402
from app.services.harvest_links import (  # noqa: E402
    RefKind,
    material_flow,
    resolve_harvest_ref,
)
from app.store import store  # noqa: E402


def _new_processing(values: dict[str, str]):
    payload = {
        "加工方法": "清洗→干燥",
        "加工日期": "2026-12-02",
        "成品名称": "测试成品",
    }
    payload.update(values)
    return resource.create_entry("processing", EntryPayload(values=payload))


class ProcessingWriteEntryTests(unittest.TestCase):
    """新登记入口的行为保持不变。"""

    def test_missing_harvest_ref_uses_cross_ref_message_first(self):
        result = _new_processing({"关联采收批次": "HARV-NOPE"})
        self.assertFalse(result.ok)
        self.assertEqual(
            result.message,
            "缺少必填字段：跨模块引用校验失败: "
            "关联采收批次=HARV-NOPE 在 harvest 模块中不存在",
        )
        self.assertIsNone(result.entry)

    def test_unconfirmed_harvest_ref_rejected_second(self):
        # 次序保证：先查无记录（上一用例），再记录尚未确认
        result = _new_processing({"关联采收批次": "HARV-003"})
        self.assertFalse(result.ok)
        self.assertEqual(
            result.message,
            "缺少必填字段：采收批次 HARV-003 状态为 待确认，需先确认采收",
        )

    def test_empty_source_remains_optional_draft(self):
        result = _new_processing({})
        self.assertTrue(result.ok)
        self.assertEqual(result.message, "加工记录已登记")
        self.assertEqual(result.entry["status"], "草稿")
        self.assertTrue(result.entry["pending"])
        self.assertNotIn("关联采收批次", result.entry)

    def test_confirmed_source_is_booked_as_draft(self):
        result = _new_processing(
            {"登记编号": "PROC-CONF-1", "关联采收批次": "HARV-001"})
        self.assertTrue(result.ok)
        self.assertEqual(result.entry["status"], "草稿")
        self.assertEqual(result.entry["关联采收批次"], "HARV-001")


class ProcessingActionGateTests(unittest.TestCase):
    """确认入口（动作）的行为保持不变。"""

    def test_dangling_historical_ref_passes_confirm_gate(self):
        created = _new_processing({})
        self.assertTrue(created.ok)
        entry_id = created.entry["id"]
        with store.edit("processing"):
            store.rows("processing")[-1]["关联采收批次"] = "GHOST-999"
        result = resource.run_action(
            "processing", entry_id, ActionPayload(action="提交确认"))
        self.assertTrue(result.ok)
        self.assertEqual(result.message, "加工记录已提交确认")
        self.assertEqual(result.entry["status"], "待确认")

    def test_unconfirmed_source_blocks_confirm(self):
        result = resource.run_action(
            "processing", 3, ActionPayload(action="提交确认"))
        self.assertFalse(result.ok)
        self.assertEqual(result.message, "采收批次 HARV-003 未确认，无法提交确认")

    def test_unconfirmed_source_blocks_register_action(self):
        result = resource.run_action(
            "processing", 3, ActionPayload(action="登记加工"))
        self.assertFalse(result.ok)
        self.assertEqual(result.message, "采收批次 HARV-003 未确认，无法登记加工")

    def test_confirmed_source_action_succeeds(self):
        result = resource.run_action(
            "processing", 1, ActionPayload(action="登记加工"))
        self.assertTrue(result.ok)
        self.assertEqual(result.message, "加工记录已登记加工")
        self.assertEqual(result.entry["status"], "已确认")


class SharedJudgmentTests(unittest.TestCase):
    """采收流向核对与加工登记共用同一份关联采收批次判定。"""

    def test_resolver_kinds(self):
        self.assertEqual(resolve_harvest_ref(None).kind, RefKind.EMPTY)
        self.assertEqual(resolve_harvest_ref("  ").kind, RefKind.EMPTY)
        self.assertEqual(resolve_harvest_ref("HARV-NOPE").kind, RefKind.MISSING)
        unconfirmed = resolve_harvest_ref("HARV-003")
        self.assertEqual(unconfirmed.kind, RefKind.UNCONFIRMED)
        self.assertFalse(unconfirmed.confirmed)
        confirmed = resolve_harvest_ref("HARV-001")
        self.assertEqual(confirmed.kind, RefKind.CONFIRMED)
        self.assertTrue(confirmed.confirmed)

    def test_processing_service_uses_shared_resolver(self):
        service = service_for("processing")
        self.assertEqual(service._validate_entry({}), [])
        self.assertEqual(
            service._validate_entry({"关联采收批次": "HARV-NOPE"}),
            ["采收批次 HARV-NOPE 不存在"],
        )
        self.assertEqual(
            service._validate_entry({"关联采收批次": "HARV-003"}),
            ["采收批次 HARV-003 状态为 待确认，需先确认采收"],
        )
        self.assertIsNone(
            service._validate_action(
                {"关联采收批次": "GHOST-999"}, "提交确认"))
        self.assertEqual(
            service._validate_action(
                {"关联采收批次": "HARV-003"}, "提交确认"),
            "采收批次 HARV-003 未确认，无法提交确认",
        )


class MaterialFlowTests(unittest.TestCase):
    """原料流向、完整来源依据与同次去重。"""

    @classmethod
    def setUpClass(cls):
        first = _new_processing(
            {"登记编号": "PROC-FLOW-1", "关联采收批次": "HARV-002"})
        second = _new_processing(
            {"登记编号": "PROC-FLOW-2", "关联采收批次": "HARV-002"})
        cls.first_id = first.entry["id"]
        cls.second_id = second.entry["id"]

    def test_flow_not_found(self):
        self.assertIsNone(material_flow("HARV-MISSING"))
        with self.assertRaises(HTTPException) as ctx:
            review.harvest_flow("HARV-MISSING")
        self.assertEqual(ctx.exception.status_code, 404)

    def test_flow_contains_reused_processing_without_duplicates(self):
        flow = material_flow("HARV-002")
        self.assertEqual(flow["harvest_id"], "HARV-002")
        self.assertEqual(flow["judgment"]["kind"], "confirmed")
        ids = [d["entry_id"] for d in flow["destinations"]]
        self.assertEqual(len(ids), len(set(ids)))
        mine = [d for d in flow["destinations"]
                if d["登记编号"] in ("PROC-FLOW-1", "PROC-FLOW-2")]
        self.assertEqual(len(mine), 2)
        self.assertEqual(flow["destination_count"], len(flow["destinations"]))

    def test_destination_carries_full_source_path(self):
        flow = material_flow("HARV-002")
        target = next(d for d in flow["destinations"]
                      if d["登记编号"] == "PROC-FLOW-1")
        self.assertEqual(target["link_field"], "关联采收批次")
        self.assertEqual(
            target["source_paths"],
            [[
                {"module": "harvest", "field": "登记编号", "value": "HARV-002"},
                {"module": "processing", "field": "关联采收批次",
                 "value": "HARV-002"},
            ]],
        )

    def test_converging_path_keeps_single_processing_entry(self):
        # 再次查询同一批次，同一加工编号不会因路径汇合出现两次
        for _ in range(2):
            flow = material_flow("HARV-002")
            proc_numbers = [d["登记编号"] for d in flow["destinations"]]
            self.assertEqual(
                len(proc_numbers), len(set(proc_numbers)))


class TwoTeamChecklistScenarioTests(unittest.TestCase):
    """审核员一次向两个班组发出各自有复核责任的清单及后续更正场景。"""

    team_a = "加工一班"
    team_b = "加工二班"

    @classmethod
    def setUpClass(cls):
        cls._restore_harvest = dict(
            store.find_by_field("harvest", "登记编号", "HARV-001"))
        # 先放两条共享加工去向，验证一次多班组派发的轮流分配
        cls.proc1 = "PROC-TEAM-1"
        cls.proc2 = "PROC-TEAM-2"
        for proc_id in (cls.proc1, cls.proc2):
            created = _new_processing(
                {"登记编号": proc_id, "关联采收批次": "HARV-001"})
            assert created.ok
        cls.issue = review.issue(ChecklistIssuePayload(
            teams=[cls.team_a, cls.team_b], harvest_id="HARV-001"))
        cls.by_proc = {
            item["processing_id"]: item for item in cls.issue["issued"]
        }
        cls.team_of = {
            item["processing_id"]: item["team"]
            for item in cls.issue["issued"]
        }
        cls.owner_of_proc1 = cls.team_of[cls.proc1]
        cls.other_team = (
            cls.team_b if cls.owner_of_proc1 == cls.team_a else cls.team_a)

    @classmethod
    def tearDownClass(cls):
        with store.edit("harvest"):
            store.find_by_field(
                "harvest", "登记编号", "HARV-001").update(cls._restore_harvest)

    def _fresh_processing(self, suffix: str) -> str:
        proc_id = f"PROC-ISO-{suffix}"
        created = _new_processing(
            {"登记编号": proc_id, "关联采收批次": "HARV-001"})
        self.assertTrue(created.ok)
        return proc_id

    def _correct_harvest_attribution(self):
        with store.edit("harvest"):
            harvest = store.find_by_field("harvest", "登记编号", "HARV-001")
            harvest["关联地块"] = "PLOT-002"
            harvest["status"] = "待确认"

    def test_issue_splits_destinations_across_teams(self):
        # 种子 PROC-001 + 本类 PROC-TEAM-1/2 共 3 个去向
        self.assertGreaterEqual(self.issue["issued_count"], 3)
        self.assertEqual(
            self.issue["issued_count"] + self.issue["reused_count"],
            len(self.issue["assignments"]),
        )
        owners = [(item["team"], item["processing_id"])
                  for item in self.issue["issued"]]
        self.assertEqual(len(owners), len(set(owners)))
        for item in self.issue["issued"]:
            self.assertEqual(item["status"], "待复核")
            self.assertEqual(
                item["path_snapshot"]["harvest"]["登记编号"], "HARV-001")
            self.assertEqual(
                item["path_snapshot"]["harvest"]["关联地块"], "PLOT-001")
        issued_teams = {item["team"] for item in self.issue["issued"]}
        self.assertEqual(issued_teams, {self.team_a, self.team_b})

    def test_same_team_reissue_is_idempotent(self):
        proc_id = self._fresh_processing("REISSUE")
        first = review.issue(ChecklistIssuePayload(
            teams=[self.team_a], harvest_id="HARV-001",
            processing_id=proc_id))
        self.assertEqual(first["issued_count"], 1)
        again = review.issue(ChecklistIssuePayload(
            teams=[self.team_a], harvest_id="HARV-001",
            processing_id=proc_id))
        self.assertEqual(again["issued_count"], 0)
        self.assertEqual(again["reused_count"], 1)
        self.assertEqual(
            again["reused"][0]["id"], first["issued"][0]["id"])

    def test_single_responsible_team_enforced_on_issue(self):
        proc_id = self._fresh_processing("CONFLICT")
        review.issue(ChecklistIssuePayload(
            teams=[self.team_a], harvest_id="HARV-001",
            processing_id=proc_id))
        with self.assertRaises(HTTPException) as ctx:
            review.issue(ChecklistIssuePayload(
                teams=[self.team_b], harvest_id="HARV-001",
                processing_id=proc_id))
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("同一加工件不得同时有两个负责班组",
                      ctx.exception.detail)

    def test_old_checklist_keeps_snapshot_after_upstream_correction(self):
        proc_id = self._fresh_processing("SNAPSHOT")
        issued = review.issue(ChecklistIssuePayload(
            teams=[self.team_a], harvest_id="HARV-001",
            processing_id=proc_id))
        checklist_id = issued["issued"][0]["id"]
        try:
            self._correct_harvest_attribution()
            snapshot = review.get_checklist(checklist_id)
            self.assertEqual(
                snapshot["path_snapshot"]["harvest"]["关联地块"], "PLOT-001")
            diff = review.get_checklist_diff(checklist_id)
            self.assertTrue(diff["attribution_changed"])
            changed_fields = {(c["scope"], c["field"])
                              for c in diff["changes"]}
            self.assertIn(("harvest", "关联地块"), changed_fields)
            self.assertIn(("harvest", "status"), changed_fields)
            self.assertEqual(
                diff["current_judgment"]["kind"], "unconfirmed")
            self.assertTrue(diff["can_continue"])
        finally:
            with store.edit("harvest"):
                store.find_by_field(
                    "harvest", "登记编号", "HARV-001"
                ).update(self._restore_harvest)

    def test_acceptance_decisions_across_teams(self):
        proc_id = self._fresh_processing("ACCEPT")
        issued = review.issue(ChecklistIssuePayload(
            teams=[self.team_a], harvest_id="HARV-001",
            processing_id=proc_id))
        checklist_id = issued["issued"][0]["id"]
        ok = review.get_acceptance(self.team_a, proc_id)
        self.assertEqual(ok["decision"], "可受理")
        self.assertEqual(
            ok["active_checklist"]["checklist_id"], checklist_id)
        other = review.get_acceptance(self.team_b, proc_id)
        self.assertEqual(other["decision"], "无责任")
        self.assertIn("同一加工件不得同时有两个负责班组", other["reason"])

    def test_corrected_plot_requires_new_review_after_invalidation(self):
        proc_id = self._fresh_processing("CORRECT")
        issued = review.issue(ChecklistIssuePayload(
            teams=[self.team_a], harvest_id="HARV-001",
            processing_id=proc_id))
        checklist_id = issued["issued"][0]["id"]
        try:
            self._correct_harvest_attribution()
            review.post_invalidation(checklist_id)
            snapshot = review.get_checklist(checklist_id)
            self.assertEqual(snapshot["status"], "已失效")
            decision = review.get_acceptance(self.team_a, proc_id)
            self.assertEqual(decision["decision"], "须另发复核")
            self.assertTrue(decision["attribution_changed"])
            self.assertEqual(decision["old_plot"], "PLOT-001")
            self.assertEqual(decision["new_plot"], "PLOT-002")
            reissued = review.issue(ChecklistIssuePayload(
                teams=["加工四班"], harvest_id="HARV-001",
                processing_id=proc_id))
            self.assertEqual(reissued["issued_count"], 1)
            self.assertEqual(
                reissued["issued"][0]["path_snapshot"]["harvest"][
                    "关联地块"],
                "PLOT-002",
            )
        finally:
            with store.edit("harvest"):
                store.find_by_field(
                    "harvest", "登记编号", "HARV-001"
                ).update(self._restore_harvest)

    def test_only_responsible_team_can_submit(self):
        proc_id = self._fresh_processing("SUBMIT")
        issued = review.issue(ChecklistIssuePayload(
            teams=["加工五班"], harvest_id="HARV-001",
            processing_id=proc_id))
        new_id = issued["issued"][0]["id"]
        with self.assertRaises(HTTPException) as ctx:
            review.post_review_submission(
                new_id, ReviewSubmitPayload(team=self.team_a))
        self.assertEqual(ctx.exception.status_code, 400)
        submitted = review.post_review_submission(
            new_id, ReviewSubmitPayload(team="加工五班"))
        self.assertEqual(submitted["status"], "已复核")
        with self.assertRaises(HTTPException):
            review.post_review_submission(
                new_id, ReviewSubmitPayload(team="加工五班"))

    def test_team_workload_lists_reviewable_batches_and_diff(self):
        proc_id = self._fresh_processing("WORKLOAD")
        review.issue(ChecklistIssuePayload(
            teams=[self.team_a], harvest_id="HARV-001",
            processing_id=proc_id))
        try:
            self._correct_harvest_attribution()
            workload = review.get_team_workload(self.team_a)
            self.assertEqual(workload["team"], self.team_a)
            entries = {item["processing_id"]: item
                       for item in workload["items"]}
            self.assertIn(proc_id, entries)
            self.assertTrue(entries[proc_id]["attribution_changed"])
            self.assertTrue(entries[proc_id]["can_continue"])
            self.assertEqual(
                entries[proc_id]["current_judgment"]["kind"], "unconfirmed")
            self.assertGreaterEqual(workload["reviewable_count"], 1)
        finally:
            with store.edit("harvest"):
                store.find_by_field(
                    "harvest", "登记编号", "HARV-001"
                ).update(self._restore_harvest)


class HarvestRelinkAcceptanceTests(unittest.TestCase):
    """采收归属更正但编号不变时，原班组材料的受理判定。"""

    def test_relink_same_harvest_id_flips_acceptance(self):
        from app.services.harvest_links import (
            acceptance_decision,
            invalidate_checklist,
            issue_checklists,
        )
        proc_id = "PROC-RELINK-1"
        created = _new_processing(
            {"登记编号": proc_id, "关联采收批次": "HARV-002"})
        self.assertTrue(created.ok)
        result = issue_checklists(["复核七班"], "HARV-002", proc_id)
        checklist_id = result["issued"][0]["id"]

        # 更正采收归属（同一采收编号换地块，仍需复核）
        with store.edit("harvest"):
            harvest = store.find_by_field("harvest", "登记编号", "HARV-002")
            harvest["关联地块"] = "PLOT-003"
        try:
            invalidate_checklist(checklist_id)
            decision = acceptance_decision("复核七班", proc_id)
            self.assertEqual(decision["decision"], "须另发复核")
            self.assertTrue(decision["attribution_changed"])
            self.assertEqual(decision["old_plot"], "PLOT-002")
            self.assertEqual(decision["new_plot"], "PLOT-003")
            self.assertIsNone(decision["active_checklist"])
        finally:
            with store.edit("harvest"):
                store.find_by_field(
                    "harvest", "登记编号", "HARV-002"
                )["关联地块"] = "PLOT-002"


class ReviewNotFoundTests(unittest.TestCase):
    def test_checklist_endpoints_404(self):
        with self.assertRaises(HTTPException) as ctx:
            review.get_checklist(9999)
        self.assertEqual(ctx.exception.status_code, 404)
        with self.assertRaises(HTTPException) as ctx:
            review.get_checklist_diff(9999)
        self.assertEqual(ctx.exception.status_code, 404)

    def test_issue_requires_existing_harvest(self):
        with self.assertRaises(HTTPException) as ctx:
            review.issue(ChecklistIssuePayload(
                teams=["加工六班"], harvest_id="HARV-MISSING"))
        self.assertEqual(ctx.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
