"""核心核算逻辑与网页流程的自动化测试。

运行：python3 -m unittest discover -s tests -v
"""
import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bathy  # noqa: E402


def make_csv(missing, size=64, value="12.5", values=None):
    """按缺测格集合生成 64×64 CSV 字节串；values 可指定个别格的数值。"""
    values = values or {}
    lines = []
    for r in range(size):
        row = []
        for c in range(size):
            if (r, c) in missing:
                row.append("")
            else:
                row.append(str(values.get((r, c), value)))
        lines.append(",".join(row))
    return "\n".join(lines).encode()


class CoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = bathy.connect(os.path.join(self.tmp.name, "t.db"))
        bathy.init_db(self.conn)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def register(self, *tiles):
        with self.conn:
            for tr, tc in tiles:
                bathy.register_tile(self.conn, tr, tc)

    def upload(self, tr, tc, missing, values=None):
        depths, miss = bathy.parse_depth_csv(make_csv(missing, values=values))
        with self.conn:
            bathy.recompute_tile(self.conn, tr, tc, depths, miss)

    def fix(self):
        with self.conn:
            return bathy.fix_baseline(self.conn)

    def gaps(self):
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM gaps ORDER BY min_row, min_col")]

    def depths(self):
        return {(r["global_row"], r["global_col"]): r["depth"]
                for r in self.conn.execute("SELECT * FROM depths")}

    # ---------- CSV 解析 ----------

    def test_parse_csv_ok(self):
        missing = {(0, 0), (63, 63), (10, 20)}
        depths, miss = bathy.parse_depth_csv(
            make_csv(missing, values={(5, 5): "7.25"}))
        self.assertEqual(miss, missing)
        self.assertEqual(len(depths), 64 * 64 - 3)
        self.assertEqual(depths[(5, 5)], 7.25)
        self.assertEqual(depths[(0, 1)], 12.5)

    def test_parse_csv_rejects_bad_shape_and_value(self):
        with self.assertRaises(ValueError):      # 行数不足
            bathy.parse_depth_csv(b"1,2,3\n")
        with self.assertRaises(ValueError):      # 列数不足
            bathy.parse_depth_csv(make_csv(set()).replace(b"12.5,", b"", 1))
        with self.assertRaises(ValueError):      # 非数值
            bathy.parse_depth_csv(make_csv(set())[:-1] + b"x")

    def test_parse_csv_rejects_non_finite(self):
        for bad in ("nan", "inf", "-inf"):       # 必须是以米计的有限数值
            with self.assertRaises(ValueError):
                bathy.parse_depth_csv(make_csv(set(), values={(0, 0): bad}))

    # ---------- 单片缺测 ----------

    def test_interior_hole_is_resurvey(self):
        self.register((0, 0))
        missing = {(r, c) for r in range(5, 9) for c in range(5, 9)}
        self.upload(0, 0, missing)
        (g,) = self.gaps()
        self.assertEqual(g["status"], bathy.GAP_PENDING_RESURVEY)
        self.assertEqual(
            (g["min_row"], g["max_row"], g["min_col"], g["max_col"]), (5, 8, 5, 8))
        self.assertEqual(g["cell_count"], 16)
        self.assertEqual(json.loads(g["adjacent_missing"]), [])

    def test_hole_touching_undelivered_is_check_then_flips(self):
        self.register((0, 0), (0, 1))
        missing = {(r, c) for r in range(5, 9) for c in range(60, 64)}  # 贴右边
        self.upload(0, 0, missing)
        (g,) = self.gaps()
        self.assertEqual(g["status"], bathy.GAP_PENDING_CHECK)
        self.assertEqual(json.loads(g["adjacent_missing"]), [[0, 1]])
        # 邻片交付且无缺测 → 不再碰未交瓦片，改标待补测
        self.upload(0, 1, set())
        (g,) = self.gaps()
        self.assertEqual(g["status"], bathy.GAP_PENDING_RESURVEY)
        self.assertEqual(json.loads(g["adjacent_missing"]), [])

    # ---------- 跨瓦片合并 / 拆分 ----------

    def test_cross_tile_merge(self):
        self.register((0, 0), (0, 1))
        self.upload(0, 0, {(r, 63) for r in range(10, 21)})
        self.upload(0, 1, {(r, 0) for r in range(10, 21)})
        (g,) = self.gaps()
        self.assertEqual(g["cell_count"], 22)
        self.assertEqual(
            (g["min_row"], g["max_row"], g["min_col"], g["max_col"]), (10, 20, 63, 64))

    def test_merge_two_neighbor_gaps_via_upload(self):
        self.register((0, 0), (-1, 0), (1, 0))
        self.upload(-1, 0, {(63, c) for c in range(30, 34)})  # 上片贴底边
        self.upload(1, 0, {(0, c) for c in range(30, 34)})         # 下片贴顶边
        self.assertEqual(len(self.gaps()), 2)
        # 中间片交付，整列条带把上下两片连成一片
        self.upload(0, 0, {(r, c) for r in range(64) for c in range(30, 34)})
        (g,) = self.gaps()
        self.assertEqual(g["cell_count"], 4 * 64 + 4 + 4)
        self.assertEqual((g["min_row"], g["max_row"]), (-1, 64))

    def test_replace_splits_gap(self):
        self.register((0, 0))
        plus = {(r, 32) for r in range(64)} | {(32, c) for c in range(64)}
        self.upload(0, 0, plus)
        (g,) = self.gaps()
        self.assertEqual(g["cell_count"], 127)
        # 换交：中心格补上 → 裂成 4 片
        self.upload(0, 0, plus - {(32, 32)})
        gaps = self.gaps()
        self.assertEqual(len(gaps), 4)
        self.assertEqual(sorted(g["cell_count"] for g in gaps), [31, 31, 32, 32])

    def test_replace_with_full_grid_removes_gap(self):
        self.register((0, 0))
        self.upload(0, 0, {(1, 1)})
        self.assertEqual(len(self.gaps()), 1)
        self.upload(0, 0, set())
        self.assertEqual(self.gaps(), [])
        tile = dict(self.conn.execute("SELECT * FROM tiles").fetchone())
        self.assertEqual(tile["status"], bathy.STATUS_DELIVERED)
        self.assertEqual(tile["missing_count"], 0)

    # ---------- 录入应交瓦片引起的状态变更 ----------

    def test_register_tile_marks_adjacent_gap_check(self):
        self.register((0, 0))
        self.upload(0, 0, {(0, c) for c in range(10, 13)})  # 贴上边的洞
        (g,) = self.gaps()
        self.assertEqual(g["status"], bathy.GAP_PENDING_RESURVEY)
        self.register((-1, 0))  # 上方出现应交瓦片 → 改标待核
        (g,) = self.gaps()
        self.assertEqual(g["status"], bathy.GAP_PENDING_CHECK)
        self.assertEqual(json.loads(g["adjacent_missing"]), [[-1, 0]])

    def test_register_duplicate_rejected(self):
        self.register((0, 0))
        with self.assertRaises(ValueError):
            self.register((0, 0))

    # ---------- 实测水深保存 ----------

    def test_depths_saved_with_delivery(self):
        self.register((0, 0))
        self.upload(0, 0, {(1, 1)}, values={(2, 2): "8.5"})
        depths = self.depths()
        self.assertEqual(len(depths), 64 * 64 - 1)
        self.assertNotIn((1, 1), depths)  # 缺测格不保存水深
        self.assertEqual(depths[(2, 2)], 8.5)

    def test_redelivery_replaces_depths(self):
        self.register((0, 0))
        self.upload(0, 0, set(), values={(2, 2): "8.5"})
        self.upload(0, 0, {(2, 2)})  # 换交：(2,2) 变为缺测
        depths = self.depths()
        self.assertEqual(len(depths), 64 * 64 - 1)
        self.assertNotIn((2, 2), depths)

    # ---------- 失败保留原状 ----------

    def test_failed_parse_keeps_state(self):
        self.register((0, 0))
        self.upload(0, 0, {(1, 1), (2, 2)})
        before_gaps = self.gaps()
        before_tile = dict(self.conn.execute("SELECT * FROM tiles").fetchone())
        before_depths = self.depths()
        with self.assertRaises(ValueError):
            bathy.parse_depth_csv(b"1,2,3\n")  # 解析失败就不会触碰数据库
        self.assertEqual(self.gaps(), before_gaps)
        self.assertEqual(
            dict(self.conn.execute("SELECT * FROM tiles").fetchone()), before_tile)
        self.assertEqual(self.depths(), before_depths)

    def test_failed_recompute_rolls_back(self):
        self.register((0, 0))
        self.upload(0, 0, {(1, 1)})
        before_gaps = self.gaps()
        before_tile = dict(self.conn.execute("SELECT * FROM tiles").fetchone())
        before_depths = self.depths()
        try:
            with self.conn:  # 模拟同事务中核算后瓦片更新失败
                bathy.recompute_tile(self.conn, 0, 0, {}, {(5, 5), (6, 6)})
                raise RuntimeError("模拟写库失败")
        except RuntimeError:
            pass
        self.assertEqual(self.gaps(), before_gaps)
        self.assertEqual(
            dict(self.conn.execute("SELECT * FROM tiles").fetchone()), before_tile)
        self.assertEqual(self.depths(), before_depths)

    # ---------- 基期 ----------

    def test_fix_baseline_snapshots_current_depths(self):
        self.register((0, 0))
        self.upload(0, 0, {(1, 1)}, values={(2, 2): "8.5"})
        bid, n = self.fix()
        self.assertEqual(n, 64 * 64 - 1)
        base = bathy.latest_baseline(self.conn)
        self.assertEqual(base["baseline_id"], bid)
        # 固定后照常交图/换交，不影响已生效的基期
        self.upload(0, 0, set(), values={(2, 2): "20.0"})
        row = self.conn.execute(
            "SELECT depth FROM baseline_depths"
            " WHERE baseline_id = ? AND global_row = 2 AND global_col = 2",
            (bid,)).fetchone()
        self.assertEqual(row["depth"], 8.5)
        row = self.conn.execute(
            "SELECT 1 FROM baseline_depths"
            " WHERE baseline_id = ? AND global_row = 1 AND global_col = 1",
            (bid,)).fetchone()
        self.assertIsNone(row)  # 基期里 (1,1) 仍是缺测

    def test_second_fix_replaces_active_baseline(self):
        self.register((0, 0))
        self.upload(0, 0, set(), values={(0, 0): "10"})
        self.fix()
        self.upload(0, 0, set(), values={(0, 0): "11"})
        bid2, _ = self.fix()
        base = bathy.latest_baseline(self.conn)
        self.assertEqual(base["baseline_id"], bid2)
        row = self.conn.execute(
            "SELECT depth FROM baseline_depths"
            " WHERE baseline_id = ? AND global_row = 0 AND global_col = 0",
            (bid2,)).fetchone()
        self.assertEqual(row["depth"], 11.0)

    def test_failed_fix_keeps_previous_baseline(self):
        self.register((0, 0))
        self.upload(0, 0, set(), values={(0, 0): "10"})
        bid1, _ = self.fix()
        self.upload(0, 0, set(), values={(0, 0): "11"})
        try:
            with self.conn:  # 模拟固定中断：新基期未完整保存
                bathy.fix_baseline(self.conn)
                raise RuntimeError("模拟固定中断")
        except RuntimeError:
            pass
        base = bathy.latest_baseline(self.conn)
        self.assertEqual(base["baseline_id"], bid1)  # 仍可查上一次完整基期

    # ---------- 方量核算 ----------

    def test_volume_no_baseline(self):
        self.assertIsNone(bathy.compute_volume(self.conn, 0, 63, 0, 63, 25.0))

    def test_volume_basic(self):
        self.register((0, 0))
        self.upload(0, 0, {(0, 0)}, values={(2, 2): "10", (3, 3): "10"})
        self.fix()
        # 开挖后：(2,2) 加深 3.5，(3,3) 淤积 1.0，(0,0) 补测有值，(1,1) 变缺测
        self.upload(0, 0, {(1, 1)}, values={(2, 2): "13.5", (3, 3): "9", (0, 0): "20"})
        res = bathy.compute_volume(self.conn, 0, 63, 0, 63, 4.0)
        self.assertEqual(res["comparable"], 64 * 64 - 2)
        self.assertEqual(res["incomparable"], 2)
        self.assertAlmostEqual(res["dig_volume"], 3.5 * 4.0)
        self.assertAlmostEqual(res["silt_volume"], 1.0 * 4.0)

    def test_volume_range_filter(self):
        self.register((0, 0), (0, 1))
        self.upload(0, 0, set(), values={(2, 2): "10"})
        self.upload(0, 1, set(), values={(2, 2): "10"})  # 全局 (2, 66)
        self.fix()
        self.upload(0, 0, set(), values={(2, 2): "12"})  # +2，在范围内
        self.upload(0, 1, set(), values={(2, 2): "15"})  # +5，在范围外
        res = bathy.compute_volume(self.conn, 0, 63, 0, 63, 2.0)
        self.assertEqual(res["comparable"], 64 * 64)
        self.assertEqual(res["incomparable"], 0)
        self.assertAlmostEqual(res["dig_volume"], 2.0 * 2.0)

    def test_volume_uses_latest_baseline(self):
        self.register((0, 0))
        self.upload(0, 0, set(), values={(0, 0): "10"})
        self.fix()
        self.upload(0, 0, set(), values={(0, 0): "20"})
        bid2, _ = self.fix()  # 重新固定后现期与基期一致
        res = bathy.compute_volume(self.conn, 0, 63, 0, 63, 1.0)
        self.assertEqual(res["baseline_id"], bid2)
        self.assertEqual(res["comparable"], 64 * 64)
        self.assertAlmostEqual(res["dig_volume"], 0.0)
        self.assertAlmostEqual(res["silt_volume"], 0.0)

    def test_volume_no_comparable_cells(self):
        self.fix()  # 先固定：基期为空
        self.register((0, 0))
        self.upload(0, 0, set())
        res = bathy.compute_volume(self.conn, 0, 63, 0, 63, 25.0)
        self.assertEqual(res["comparable"], 0)
        self.assertEqual(res["incomparable"], 64 * 64)

    def test_volume_old_library_depths_incomparable(self):
        # 旧库：瓦片已交但 depths 表建立前未保存水深
        self.register((0, 0))
        with self.conn:
            self.conn.execute(
                "UPDATE tiles SET status = ?, missing_count = 0, delivered_at = ?"
                " WHERE tile_row = 0 AND tile_col = 0",
                (bathy.STATUS_DELIVERED, bathy.now_str()))
        self.fix()
        res = bathy.compute_volume(self.conn, 0, 63, 0, 63, 25.0)
        self.assertEqual(res["comparable"], 0)
        self.assertEqual(res["incomparable"], 64 * 64)

    def test_volume_invalid_input(self):
        self.fix()
        with self.assertRaises(ValueError):      # 起行大于止行
            bathy.compute_volume(self.conn, 10, 5, 0, 63, 25.0)
        with self.assertRaises(ValueError):      # 起列大于止列
            bathy.compute_volume(self.conn, 0, 63, 10, 5, 25.0)
        with self.assertRaises(ValueError):      # 面积非正
            bathy.compute_volume(self.conn, 0, 63, 0, 63, 0.0)
        with self.assertRaises(ValueError):      # 面积非有限
            bathy.compute_volume(self.conn, 0, 63, 0, 63, float("nan"))


class WebTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DB_PATH"] = os.path.join(self.tmp.name, "web.db")
        import app as webapp
        self.client = webapp.create_app().test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def post_upload(self, tr, tc, data):
        return self.client.post(
            f"/tiles/{tr}/{tc}/upload",
            data={"file": (io.BytesIO(data), "tile.csv")},
            content_type="multipart/form-data",
            follow_redirects=True)

    def post_volume(self, r0, r1, c0, c1, area):
        return self.client.post(
            "/volume",
            data={"r0": str(r0), "r1": str(r1), "c0": str(c0), "c1": str(c1),
                  "area": str(area)},
            follow_redirects=True)

    def test_full_flow(self):
        # 录入两片
        r = self.client.post("/tiles", data={"tile_row": "0", "tile_col": "0"},
                             follow_redirects=True)
        self.assertIn("已录入应交瓦片 (0, 0)", r.get_data(as_text=True))
        self.client.post("/tiles", data={"tile_row": "0", "tile_col": "1"},
                         follow_redirects=True)
        # 重复录入被拒
        r = self.client.post("/tiles", data={"tile_row": "0", "tile_col": "0"},
                             follow_redirects=True)
        self.assertIn("已在应交清单中", r.get_data(as_text=True))
        # 未录入的瓦片不能交图
        r = self.post_upload(9, 9, make_csv(set()))
        self.assertIn("尚未录入应交清单", r.get_data(as_text=True))
        # (0,0) 交图：贴右边一个 2×2 的洞 → 待核，相邻未交 (0,1)
        r = self.post_upload(0, 0, make_csv({(3, 63), (3, 62), (4, 63), (4, 62)}))
        text = r.get_data(as_text=True)
        self.assertIn("交图成功", text)
        self.assertIn("待核", text)
        self.assertIn("(0, 1)", text)
        # (0,1) 交图：无缺测 → 原洞改标待补测
        r = self.post_upload(0, 1, make_csv(set()))
        text = r.get_data(as_text=True)
        self.assertIn("待补测", text)
        # 清单页直接展示已算好的条目
        r = self.client.get("/gaps")
        text = r.get_data(as_text=True)
        self.assertIn("3 ~ 4", text)   # 行范围
        self.assertIn("62 ~ 63", text)  # 列范围

    def test_bad_csv_keeps_state(self):
        self.client.post("/tiles", data={"tile_row": "0", "tile_col": "0"})
        self.post_upload(0, 0, make_csv({(1, 1)}))
        r = self.post_upload(0, 0, b"1,2,3\n")  # 行列数都不够
        text = r.get_data(as_text=True)
        self.assertIn("未作任何更改", text)
        # 清单仍是原来那一个洞（页脚图例固定含“待核”字样，故检查状态徽章）
        r = self.client.get("/gaps")
        text = r.get_data(as_text=True)
        self.assertIn('class="badge badge-resurvey"', text)
        self.assertNotIn('class="badge badge-check"', text)

    # ---------- 疏浚方量核算 ----------

    def test_volume_flow(self):
        # 未固定基期时提示先固定
        r = self.client.get("/volume")
        self.assertIn("尚未固定基期", r.get_data(as_text=True))
        # 录入并交图（基期前）
        self.client.post("/tiles", data={"tile_row": "0", "tile_col": "0"})
        self.post_upload(0, 0, make_csv(set(), values={(2, 2): "10"}))
        # 固定基期
        r = self.client.post("/baseline", follow_redirects=True)
        text = r.get_data(as_text=True)
        self.assertIn("已固定", text)
        self.assertIn("当前基期", text)
        # 开挖后换交：(2,2) 加深 3 米
        r = self.post_upload(0, 0, make_csv(set(), values={(2, 2): "13"}))
        self.assertIn("换交成功", r.get_data(as_text=True))
        # 核算：挖深 3 m × 2 ㎡ = 6 m³
        r = self.post_volume(0, 63, 0, 63, 2)
        text = r.get_data(as_text=True)
        self.assertIn("可比格数", text)
        self.assertIn("不可比格数", text)
        self.assertIn("挖深体积", text)
        self.assertIn("回淤体积", text)
        self.assertIn("6.00", text)

    def test_volume_no_baseline_prompt(self):
        r = self.post_volume(0, 63, 0, 63, 2)
        self.assertIn("请先固定基期", r.get_data(as_text=True))

    def test_volume_no_comparable_no_volume(self):
        self.client.post("/baseline", follow_redirects=True)  # 空基期
        self.client.post("/tiles", data={"tile_row": "0", "tile_col": "0"})
        self.post_upload(0, 0, make_csv(set()))
        r = self.post_volume(0, 63, 0, 63, 2)
        text = r.get_data(as_text=True)
        self.assertIn("不报方量", text)
        self.assertNotIn("挖深体积", text)

    def test_volume_bad_input(self):
        self.client.post("/baseline", follow_redirects=True)
        r = self.post_volume(10, 5, 0, 63, 2)  # 起行大于止行
        self.assertIn("起行不能大于止行", r.get_data(as_text=True))
        r = self.post_volume(0, 63, 0, 63, "abc")  # 面积非数值
        self.assertIn("每格面积必须是数值", r.get_data(as_text=True))

    def test_baseline_survives_restart(self):
        self.client.post("/tiles", data={"tile_row": "0", "tile_col": "0"})
        self.post_upload(0, 0, make_csv(set(), values={(2, 2): "10"}))
        self.client.post("/baseline", follow_redirects=True)
        # 模拟中断重启：同一数据库重新创建应用，上一次完整基期仍可查
        import app as webapp
        client2 = webapp.create_app().test_client()
        r = client2.get("/volume")
        text = r.get_data(as_text=True)
        self.assertIn("当前基期", text)
        self.assertIn("#1", text)


if __name__ == "__main__":
    unittest.main()
