"""巡查批次批量核销剧情测试：A1 阴性先结、A2 阳性迟到、双柜加测工单离线回传。

剧情对应需求：
1. 同批展柜统一收回巡查结果的入口 = 巡查批次的「批量核销」；
2. A1 阴性先上传核销，A2 无回执保留未结；
3. 环境监控按口头报告发出双柜加测工单，安装人员携原单离线量 A1；
4. A2 阳性鉴定迟到 → 批量核销签出点位复查单 → 调控处理重定可核实采样范围；
5. 离线回传收 A1 实测，阴性结案不变，读数作额外观察留存；
6. 同一采集凭据重复上传不再开加测；A2 加测必须实做；
7. 跨模块视图核对原批范围、实际覆盖、参照环境记录与还可办的有效 A2 指派。
"""
from __future__ import annotations

import os
import tempfile

# 必须在导入 app 之前指向独立测试库，避免污染运行数据
os.environ["WORKBENCH_DB"] = os.path.join(
    tempfile.mkdtemp(prefix="patrol_test_"), "test.sqlite3")

import unittest

from app.services import service_for
from app.services.cross_module import patrol_batch_view

BATCHES = service_for("patrol_batch")
RECEIPTS = service_for("patrol_receipt")
ORDERS = service_for("retest_order")


def make_batch(no: str, scope: str = "A1、A2") -> dict:
    entry, missing = BATCHES.create_entry(
        {"批次编号": no, "展柜范围": scope, "巡查人": "王强", "巡查日期": "2026-12-01"})
    assert not missing, missing
    return entry


def upload(batch_no: str, point: str, cred: str, result: str,
           env: str = "1", order: str = "", way: str = "联网直传",
           readings: str = "") -> tuple[dict | None, list[str]]:
    return RECEIPTS.create_entry({
        "批次编号": batch_no, "展柜点位": point, "采集凭据": cred,
        "鉴定结果": result, "参照环境记录": env, "关联工单": order,
        "回传方式": way, "实测读数": readings,
    })


def batch_row(no: str) -> dict:
    return next(row for row in BATCHES.list_entries()[0] if row["批次编号"] == no)


def batch_receipts(no: str) -> list[dict]:
    return [row for row in RECEIPTS.list_entries(size=500)[0] if row["批次编号"] == no]


class PatrolScenarioTest(unittest.TestCase):
    """完整剧情：A1 阴性先结、A2 阳性迟到、双柜工单调控与离线回传。"""

    def test_full_scenario(self):
        no = "PB-T-100"
        batch = make_batch(no)
        self.assertEqual(batch["points"], {"A1": "未结", "A2": "未结"})
        self.assertEqual(batch["status"], "巡查中")

        # 1. A1 阴性先上传（参照环境记录 env_monitor#1）
        receipt, missing = upload(no, "A1", "CRED-T100-A1", "阴性", env="1")
        self.assertFalse(missing)
        self.assertEqual(receipt["status"], "已上传")

        # 2. 批量核销：阴性仅核销实际检查过的 A1，A2 无回执保留未结
        settled, message = BATCHES.run_action(batch["id"], "批量核销")
        self.assertIsNotNone(settled, message)
        self.assertEqual(settled["points"], {"A1": "阴性结案", "A2": "未结"})
        self.assertEqual(settled["status"], "部分核销")
        self.assertIn("保留未结", message)
        self.assertEqual(batch_receipts(no)[0]["status"], "已核销")

        # 3. 环境监控按现场口头报告发出双柜加测工单
        order, missing = ORDERS.create_entry({
            "工单编号": "WO-T100", "关联批次": no, "采样范围": "A1、A2",
            "工单来源": "现场口头报告", "派出人": "刘芳", "派出日期": "2026-12-02"})
        self.assertFalse(missing)
        self.assertEqual(order["assignments"], {"A1": "有效指派", "A2": "有效指派"})
        departed, message = ORDERS.run_action(order["id"], "出发执行")
        self.assertIsNotNone(departed, message)
        self.assertEqual(departed["status"], "现场执行")

        # 4. 安装人员携原双柜工单离线量 A1（还没联网 → 离线待回传）
        offline, missing = upload(no, "A1", "CRED-T100-OFF", "实测",
                                  order="WO-T100", way="离线待回传",
                                  readings="温度21.5°C 湿度48%RH")
        self.assertFalse(missing)
        self.assertEqual(offline["status"], "离线待回传")

        # 离线未回传不参与批量核销
        settled, message = BATCHES.run_action(batch["id"], "批量核销")
        self.assertIsNone(settled)
        self.assertIn("没有待核销", message)
        self.assertEqual(batch_row(no)["points"]["A1"], "阴性结案")

        # 5. A2 阳性鉴定迟到 → 批量核销签出点位复查单
        late, missing = upload(no, "A2", "CRED-T100-A2", "阳性", env="2")
        self.assertFalse(missing)
        self.assertTrue(late["abnormal"])
        settled, message = BATCHES.run_action(batch["id"], "批量核销")
        self.assertIsNotNone(settled, message)
        self.assertEqual(settled["points"]["A2"], "待加测")
        self.assertEqual(settled["status"], "待加测")
        # A1 的阴性结案仍然有效
        self.assertEqual(settled["points"]["A1"], "阴性结案")
        review = next(r for r in batch_receipts(no) if r["采集凭据"] == "CRED-T100-A2")
        self.assertEqual(review["status"], "待调控")

        # 6. 调控处理：从环境监控队列打开已派工单，接收点位复查单
        regulated, message = ORDERS.run_action(order["id"], "调控处理")
        self.assertIsNotNone(regulated, message)
        # 正在使用旧单的巡查人：A1 转额外观察，A2 保持有效指派（必须实做）
        self.assertEqual(regulated["assignments"],
                         {"A1": "额外观察", "A2": "有效指派"})
        revision = regulated["revisions"][-1]
        self.assertEqual(revision["可核实采样范围"], ["A2"])
        self.assertEqual(revision["转额外观察"], ["A1"])
        review = next(r for r in batch_receipts(no) if r["采集凭据"] == "CRED-T100-A2")
        self.assertEqual(review["status"], "加测中")
        # 重复调控没有新的待接收复查单，不会重复改范围
        again, message = ORDERS.run_action(order["id"], "调控处理")
        self.assertIsNone(again)
        self.assertIn("没有待接收", message)

        # 7. 离线回传：收离线原工单实际量过的 A1 结果
        synced, message = ORDERS.run_action(order["id"], "离线回传")
        self.assertIsNotNone(synced, message)
        self.assertIn("CRED-T100-OFF", synced["synced_credentials"])
        # A1 阴性结案不变，读数作为额外观察留存
        self.assertEqual(batch_row(no)["points"]["A1"], "阴性结案")
        offline_row = next(r for r in batch_receipts(no)
                           if r["采集凭据"] == "CRED-T100-OFF")
        self.assertEqual(offline_row["status"], "额外观察")
        self.assertEqual(offline_row["实测读数"], "温度21.5°C 湿度48%RH")

        # 8. 两次上传同一采集凭据不能再开一次加测
        before = len(batch_receipts(no))
        dup, missing = upload(no, "A2", "CRED-T100-A2", "阳性", env="2")
        self.assertFalse(missing)
        self.assertTrue(dup["重复上传"])
        dup_offline, missing = upload(no, "A1", "CRED-T100-OFF", "实测",
                                      order="WO-T100", way="离线待回传")
        self.assertFalse(missing)
        self.assertTrue(dup_offline["重复上传"])
        self.assertEqual(len(batch_receipts(no)), before)
        self.assertFalse([o for o in ORDERS.list_entries()[0]
                          if o["关联批次"] == no and o["工单编号"] != "WO-T100"])

        # 9. A2 的加测必须实做：有效指派未回传实测，工单不能闭环
        closed, message = ORDERS.run_action(order["id"], "闭环")
        self.assertIsNone(closed)
        self.assertIn("A2", message)
        self.assertIn("必须实做", message)

        # 10. 跨模块视图：核对原批范围、实际覆盖、环境记录与有效 A2 指派
        view = patrol_batch_view(no)
        self.assertTrue(view["found"])
        self.assertEqual(view["原批范围"], ["A1", "A2"])
        self.assertEqual(view["实际覆盖"], ["A1", "A2"])
        self.assertEqual(view["点位状态"], {"A1": "阴性结案", "A2": "待加测"})
        self.assertEqual(view["还可办"], {"有效指派": ["A2"], "额外观察": ["A1"]})
        self.assertEqual(set(view["参照环境记录"]), {"1", "2"})
        self.assertEqual(len(view["工单队列"]), 1)
        self.assertEqual(view["工单队列"][0]["有效指派"], ["A2"])
        self.assertEqual(len(view["工单队列"][0]["调控记录"]), 1)

        # 11. A2 加测实做：离线回传阴性实测后核销，工单闭环，批次核销完成
        retest, missing = upload(no, "A2", "CRED-T100-RE2", "阴性",
                                 order="WO-T100", way="离线待回传",
                                 readings="温度20.8°C 湿度47%RH")
        self.assertFalse(missing)
        synced, message = ORDERS.run_action(order["id"], "离线回传")
        self.assertIsNotNone(synced, message)
        self.assertEqual(synced["assignments"]["A2"], "已完成")
        self.assertEqual(batch_row(no)["points"]["A2"], "阴性结案")
        self.assertEqual(batch_row(no)["status"], "已核销")
        closed, message = ORDERS.run_action(order["id"], "闭环")
        self.assertIsNotNone(closed, message)
        self.assertEqual(closed["status"], "已闭环")

    def test_negative_only_settles_inspected_points(self):
        """阴性结果仅核销实际检查过的展柜；范围外点位与未知批次不可上传。"""
        no = "PB-T-200"
        batch = make_batch(no)
        receipt, missing = upload(no, "A1", "CRED-T200-A1", "阴性")
        self.assertFalse(missing)
        settled, _ = BATCHES.run_action(batch["id"], "批量核销")
        self.assertEqual(settled["points"], {"A1": "阴性结案", "A2": "未结"})
        self.assertEqual(settled["status"], "部分核销")
        self.assertEqual(len(batch_receipts(no)), 1)

        # 点位不在原批范围 / 批次不存在：上传被拒
        bad, missing = upload(no, "A3", "CRED-T200-A3", "阴性")
        self.assertIsNone(bad)
        self.assertTrue(any("原批范围" in field for field in missing))
        bad, missing = upload("PB-NONE", "A1", "CRED-T200-X", "阴性")
        self.assertIsNone(bad)
        self.assertTrue(any("不存在" in field for field in missing))

    def test_duplicate_credential_never_reopens_retest(self):
        """同一采集凭据重复上传：不产生新回执，也不再开一次加测。"""
        no = "PB-T-300"
        batch = make_batch(no)
        receipt, _ = upload(no, "A1", "CRED-T300-A1", "阳性")
        settled, _ = BATCHES.run_action(batch["id"], "批量核销")
        self.assertEqual(settled["points"]["A1"], "待加测")

        before = len(batch_receipts(no))
        dup, missing = upload(no, "A1", "CRED-T300-A1", "阳性")
        self.assertFalse(missing)
        self.assertTrue(dup["重复上传"])
        self.assertEqual(len(batch_receipts(no)), before)
        self.assertFalse([o for o in ORDERS.list_entries()[0] if o["关联批次"] == no])
        # 没有新的已上传回执，批量核销无可核销
        settled, message = BATCHES.run_action(batch["id"], "批量核销")
        self.assertIsNone(settled)
        self.assertIn("没有待核销", message)

    def test_closed_point_keeps_closure_and_stores_observation(self):
        """已阴性结案的点位再收到上传：结案保持有效，只作额外观察留存。"""
        no = "PB-T-400"
        batch = make_batch(no, scope="C1")
        upload(no, "C1", "CRED-T400-C1", "阴性")
        settled, _ = BATCHES.run_action(batch["id"], "批量核销")
        self.assertEqual(settled["status"], "已核销")

        late, missing = upload(no, "C1", "CRED-T400-LATE", "阳性")
        self.assertFalse(missing)
        self.assertEqual(late["status"], "额外观察")
        row = batch_row(no)
        self.assertEqual(row["points"]["C1"], "阴性结案")
        self.assertEqual(row["status"], "已核销")


if __name__ == "__main__":
    unittest.main()
