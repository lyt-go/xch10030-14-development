"""加测工单领域服务：环境监控的工单队列与调控处理。

业务规则：
- 工单可按现场口头报告先行派出（来源「现场口头报告」），也可由点位复查单触发。
- 「调控处理」是环境监控接收点位复查单的入口：打开同批已派工单，
  按批次点位台账重定采样范围——已阴性结案的点位转「额外观察」，
  待加测点位保持「有效指派」（必须实做），并把可核实采样范围记入调控记录，
  留给已出发、还没联网的现场人员核对。
- 「离线回传」收离线原工单实际量过的结果：同一采集凭据只入账一次；
  已结案点位的读数作为额外观察留存（结案不变）；有效指派点位必须实做，
  阴性才核销，阳性退回环境监控待调控。
- 「闭环」校验：仍有有效指派未实做的工单不能闭环。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.patrol_batch import (
    POINT_CLOSED,
    POINT_RETEST,
    derive_batch_status,
    find_batch,
    split_points,
)
from app.store import store

ASSIGN_VALID = "有效指派"
ASSIGN_OBSERVE = "额外观察"
ASSIGN_DONE = "已完成"


class RetestOrderService(BaseModuleService):
    MODULE = "retest_order"
    ENTITY = "加测工单"
    LIST_FIELDS = ["工单编号", "关联批次", "采样范围", "工单来源", "派出人", "派出日期", "备注说明"]
    REQUIRED_FIELDS = ["工单编号", "关联批次", "采样范围"]
    STATUS_ORDER = ["已派出", "现场执行", "已闭环"]
    ACTION_RULES: dict[str, str] = {}

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super()._create_entry(values)
        if entry is None:
            return None, missing
        batch = find_batch(str(entry.get("关联批次") or ""))
        points = split_points(str(entry.get("采样范围") or ""))
        if batch is None or not points:
            store.rows(self.MODULE).remove(entry)
            return None, ["关联批次（不存在）"] if batch is None else ["采样范围（至少一个点位）"]
        entry["assignments"] = {point: ASSIGN_VALID for point in points}
        entry["revisions"] = []
        entry["synced_credentials"] = []
        return entry, []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        action = action.strip()
        handlers = {
            "出发执行": self._depart,
            "调控处理": self._regulate,
            "离线回传": self._sync_offline,
            "闭环": self._close,
        }
        handler = handlers.get(action)
        if handler is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        return handler(entry_id)

    def _get_open_order(self, entry_id: int) -> tuple[dict[str, Any] | None, str | None]:
        order = store.find(self.MODULE, entry_id)
        if order is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if order.get("status") == "已闭环":
            return None, f"工单 {order.get('工单编号')} 已闭环，不能再处理"
        return order, None

    def _depart(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        order, error = self._get_open_order(entry_id)
        if error:
            return None, error
        if order.get("status") != "已派出":
            return None, f"工单 {order.get('工单编号')} 当前状态不支持出发执行"
        with store.edit(self.MODULE):
            row = store.find(self.MODULE, entry_id)
            row["status"] = "现场执行"
            order = dict(row)
        return order, f"工单 {order.get('工单编号')} 已出发执行，现场人员可离线作业"

    def _regulate(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        """调控处理：接收点位复查单，给已出发人员留可核实的采样范围。"""
        order, error = self._get_open_order(entry_id)
        if error:
            return None, error
        batch = find_batch(str(order.get("关联批次") or ""))
        if batch is None:
            return None, f"关联批次 {order.get('关联批次')} 不存在"
        points: dict[str, str] = batch.get("points") or {}
        reviews = [
            row for row in store.rows("patrol_receipt")
            if row.get("批次编号") == batch.get("批次编号") and row.get("status") == "待调控"
        ]
        if not reviews:
            return None, f"工单 {order.get('工单编号')} 没有待接收的点位复查单"

        assignments: dict[str, str] = dict(order.get("assignments") or {})
        to_observe: list[str] = []
        kept_valid: list[str] = []
        for point in assignments:
            if points.get(point) == POINT_CLOSED:
                # 已阴性结案：原指派转额外观察，量过的读数只留存
                assignments[point] = ASSIGN_OBSERVE
                to_observe.append(point)
            else:
                # 待加测或未结：保持有效指派，必须实做
                assignments[point] = ASSIGN_VALID
                kept_valid.append(point)

        revision = {
            "次序": len(order.get("revisions") or []) + 1,
            "依据复查单": [row["id"] for row in reviews],
            "可核实采样范围": kept_valid,
            "转额外观察": to_observe,
            "说明": "按点位复查单重定采样范围，供已出发人员核实",
        }

        with store.edit("patrol_receipt"):
            rows = {row["id"]: row for row in store.rows("patrol_receipt")}
            for review in reviews:
                rows[review["id"]]["status"] = "加测中"

        with store.edit(self.MODULE):
            row = store.find(self.MODULE, entry_id)
            row["assignments"] = assignments
            row["revisions"] = [*(row.get("revisions") or []), revision]
            order = dict(row)

        parts = [f"已接收 {len(reviews)} 张点位复查单"]
        if to_observe:
            parts.append(f"{('、'.join(to_observe))} 已阴性结案，转额外观察")
        if kept_valid:
            parts.append(f"可核实采样范围 {('、'.join(kept_valid))} 已留给已出发人员")
        return order, f"调控处理完成：{'；'.join(parts)}"

    def _sync_offline(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        """离线回传：收离线原工单实际量过的结果，同一采集凭据只入账一次。"""
        order, error = self._get_open_order(entry_id)
        if error:
            return None, error
        batch = find_batch(str(order.get("关联批次") or ""))
        if batch is None:
            return None, f"关联批次 {order.get('关联批次')} 不存在"
        points: dict[str, str] = dict(batch.get("points") or {})
        offline = [
            row for row in store.rows("patrol_receipt")
            if row.get("关联工单") == order.get("工单编号") and row.get("status") == "离线待回传"
        ]
        if not offline:
            return None, f"工单 {order.get('工单编号')} 没有待回传的离线记录"

        synced: list[str] = list(order.get("synced_credentials") or [])
        assignments: dict[str, str] = dict(order.get("assignments") or {})
        observed: list[str] = []
        closed: list[str] = []
        bounced: list[str] = []
        skipped: list[str] = []

        with store.edit("patrol_receipt"):
            rows = {row["id"]: row for row in store.rows("patrol_receipt")}
            for receipt in offline:
                row = rows[receipt["id"]]
                credential = str(row.get("采集凭据") or "")
                if credential in synced:
                    # 同一采集凭据不再入账，也不会再开一次加测
                    skipped.append(credential)
                    continue
                synced.append(credential)
                point = str(row.get("展柜点位") or "")
                if points.get(point) == POINT_CLOSED or assignments.get(point) == ASSIGN_OBSERVE:
                    # 已阴性结案：读数作为额外观察留存，结案保持有效
                    row["status"] = "额外观察"
                    row["pending"] = False
                    assignments[point] = ASSIGN_OBSERVE
                    observed.append(point)
                    continue
                # 有效指派：加测必须实做，按实测鉴定结果入账
                if row.get("鉴定结果") == "阴性":
                    row["status"] = "已核销"
                    row["pending"] = False
                    points[point] = POINT_CLOSED
                    assignments[point] = ASSIGN_DONE
                    closed.append(point)
                elif row.get("鉴定结果") == "阳性":
                    row["status"] = "待调控"
                    points[point] = POINT_RETEST
                    bounced.append(point)
                else:
                    row["status"] = "额外观察"
                    row["pending"] = False
                    observed.append(point)

        with store.edit("patrol_batch"):
            batch_row = find_batch(str(order.get("关联批次") or ""))
            if batch_row is not None:
                batch_row["points"] = points
                batch_row["status"] = derive_batch_status(points)
                batch_row["pending"] = batch_row["status"] != "已核销"

        with store.edit(self.MODULE):
            row = store.find(self.MODULE, entry_id)
            row["assignments"] = assignments
            row["synced_credentials"] = synced
            order = dict(row)

        parts: list[str] = []
        if observed:
            parts.append(f"{('、'.join(observed))} 读数作为额外观察留存（阴性结案不变）")
        if closed:
            parts.append(f"{('、'.join(closed))} 加测实做阴性，已核销")
        if bounced:
            parts.append(f"{('、'.join(bounced))} 实测阳性，退回环境监控待调控")
        if skipped:
            parts.append(f"凭据 {('、'.join(skipped))} 已入账过，未重复处理")
        return order, f"离线回传完成：{'；'.join(parts)}"

    def _close(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        order, error = self._get_open_order(entry_id)
        if error:
            return None, error
        assignments: dict[str, str] = order.get("assignments") or {}
        open_points = [point for point, state in assignments.items() if state == ASSIGN_VALID]
        if open_points:
            return None, f"{('、'.join(open_points))} 的加测必须实做，存在有效指派未回传实测，不能闭环"
        with store.edit(self.MODULE):
            row = store.find(self.MODULE, entry_id)
            row["status"] = "已闭环"
            row["pending"] = False
            order = dict(row)
        return order, f"工单 {order.get('工单编号')} 已闭环"
