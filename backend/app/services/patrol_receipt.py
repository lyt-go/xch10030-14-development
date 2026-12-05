"""点位复查单（巡查回执）领域服务：现场发现的统一上传入口。

业务规则：
- 采集凭据全局幂等：同一凭据重复上传不产生新记录，也不会再开一次加测。
- 上传校验原批范围：批次必须存在，点位必须属于该批展柜范围。
- 回传方式「离线待回传」的回执挂在加测工单上，暂不参与批量核销，
  由工单的「离线回传」动作统一入账。
- 已阴性结案的点位再收到上传，只作额外观察留存，结案保持有效。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.patrol_batch import POINT_CLOSED, find_batch
from app.store import store


class PatrolReceiptService(BaseModuleService):
    MODULE = "patrol_receipt"
    ENTITY = "点位复查单"
    LIST_FIELDS = ["批次编号", "展柜点位", "采集凭据", "鉴定结果", "参照环境记录",
                   "关联工单", "回传方式", "实测读数", "备注说明"]
    REQUIRED_FIELDS = ["批次编号", "展柜点位", "采集凭据", "鉴定结果"]
    STATUS_ORDER = ["已上传", "已核销", "待调控", "加测中", "额外观察", "离线待回传"]
    ACTION_RULES: dict[str, str] = {}

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing

        # 采集凭据幂等：同一凭据只入账一次，重复上传直接返回原回执
        credential = str(values.get("采集凭据")).strip()
        existing = next(
            (row for row in store.rows(self.MODULE) if row.get("采集凭据") == credential),
            None,
        )
        if existing is not None:
            return {**existing, "重复上传": True}, []

        batch = find_batch(str(values.get("批次编号")).strip())
        if batch is None:
            return None, [f"批次编号（{values.get('批次编号')} 不存在）"]
        point = str(values.get("展柜点位")).strip()
        points: dict[str, str] = batch.get("points") or {}
        if point not in points:
            return None, [f"展柜点位（{point} 不在原批范围）"]

        entry, _ = super()._create_entry(values)
        assert entry is not None  # 必填已校验，必能建档
        if str(entry.get("回传方式") or "").strip() == "离线待回传":
            # 离线原工单上的实测：等工单「离线回传」时再入账
            entry["status"] = "离线待回传"
        elif points.get(point) == POINT_CLOSED:
            # 已阴性结案点位的迟到上传：仅作额外观察留存
            entry["status"] = "额外观察"
            entry["pending"] = False
        entry["abnormal"] = entry.get("鉴定结果") == "阳性"
        return entry, []
