"""巡查批次领域服务：同批展柜统一收回巡查结果的入口（批量核销）。

业务规则：
- 批次按展柜点位建立（展柜范围 → points 台账，初始全部「未结」）。
- 「批量核销」只核销实际检查过（已有点位复查单回执）的展柜：
  阴性 → 点位「阴性结案」，回执「已核销」；
  阳性 → 点位「待加测」，回执转为「待调控」的点位复查单，交环境监控调控处理；
  没有复查回执的点位保留「未结」，不随批次一起核销。
- 离线未回传的回执不参与核销；已阴性结案的点位不再被后续上传改动。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store

POINT_OPEN = "未结"
POINT_CLOSED = "阴性结案"
POINT_RETEST = "待加测"


def split_points(text: str) -> list[str]:
    """把「A1、A2」之类的展柜范围拆成点位列表。"""
    for sep in ("、", "，", ",", " ", "/", "；", ";"):
        text = text.replace(sep, "、")
    return [part.strip() for part in text.split("、") if part.strip()]


def derive_batch_status(points: dict[str, str]) -> str:
    """由点位台账推导批次状态。"""
    values = list(points.values())
    if not values:
        return "巡查中"
    if any(value == POINT_RETEST for value in values):
        return "待加测"
    if all(value == POINT_CLOSED for value in values):
        return "已核销"
    if any(value == POINT_CLOSED for value in values):
        return "部分核销"
    return "巡查中"


def find_batch(batch_no: str) -> dict[str, Any] | None:
    return next(
        (row for row in store.rows("patrol_batch") if row.get("批次编号") == batch_no),
        None,
    )


class PatrolBatchService(BaseModuleService):
    MODULE = "patrol_batch"
    ENTITY = "巡查批次"
    LIST_FIELDS = ["批次编号", "展柜范围", "巡查人", "巡查日期", "备注说明"]
    REQUIRED_FIELDS = ["批次编号", "展柜范围"]
    STATUS_ORDER = ["巡查中", "部分核销", "待加测", "已核销"]
    ACTION_RULES: dict[str, str] = {}

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super()._create_entry(values)
        if entry is None:
            return None, missing
        points = split_points(str(entry.get("展柜范围") or ""))
        if not points:
            store.rows(self.MODULE).remove(entry)
            return None, ["展柜范围（至少一个点位）"]
        if any(row is not entry and row.get("批次编号") == entry.get("批次编号")
               for row in store.rows(self.MODULE)):
            store.rows(self.MODULE).remove(entry)
            return None, ["批次编号（已存在）"]
        entry["points"] = {point: POINT_OPEN for point in points}
        return entry, []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        if action.strip() == "批量核销":
            return self._settle_batch(entry_id)
        return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

    def _settle_batch(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        batch = store.find(self.MODULE, entry_id)
        if batch is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        batch_no = batch.get("批次编号", "")
        points: dict[str, str] = dict(batch.get("points") or {})
        receipts = [
            row for row in store.rows("patrol_receipt")
            if row.get("批次编号") == batch_no and row.get("status") == "已上传"
        ]
        if not receipts:
            return None, f"批次 {batch_no} 没有待核销的复查回执"

        closed: list[str] = []
        retest: list[str] = []
        # 先更新回执：阴性核销、阳性签出点位复查单交环境监控
        with store.edit("patrol_receipt"):
            rows = {row["id"]: row for row in store.rows("patrol_receipt")}
            for receipt in receipts:
                row = rows[receipt["id"]]
                point = str(row.get("展柜点位", ""))
                if point not in points or points[point] == POINT_CLOSED:
                    # 已结案点位的迟到上传只作额外观察留存，结案保持有效
                    row["status"] = "额外观察"
                    row["pending"] = False
                    continue
                if row.get("鉴定结果") == "阴性":
                    row["status"] = "已核销"
                    row["pending"] = False
                    points[point] = POINT_CLOSED
                    closed.append(point)
                else:
                    row["status"] = "待调控"
                    points[point] = POINT_RETEST
                    retest.append(point)

        with store.edit(self.MODULE):
            row = store.find(self.MODULE, entry_id)
            row["points"] = points
            row["status"] = derive_batch_status(points)
            row["pending"] = row["status"] != "已核销"
            batch = dict(row)

        parts: list[str] = []
        if closed:
            parts.append(f"阴性核销 {('、'.join(closed))}")
        if retest:
            parts.append(f"阳性点位 {('、'.join(retest))} 已签出点位复查单，待环境监控调控处理")
        open_points = [point for point, status in points.items() if status == POINT_OPEN]
        if open_points:
            parts.append(f"{('、'.join(open_points))} 无复查回执，保留未结")
        return batch, f"批量核销完成：{'；'.join(parts)}"
