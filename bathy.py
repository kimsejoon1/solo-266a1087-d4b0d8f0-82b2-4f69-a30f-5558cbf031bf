"""测深成果分片交付质检 —— 核心数据与核算逻辑。

瓦片：64×64 水深格网，按 (行, 列) 坐标管理，先录入“应交”清单，再按坐标交图/换交。
缺测格：CSV 中的空单元格。
缺测片：上下左右相连（可跨瓦片）的缺测格集合。

缺测片状态：
  待核   —— 缺测片沿边碰到“应交未交”的瓦片，需等邻片交付后再定；
  待补测 —— 缺测片四周没有应交未交瓦片，可安排补测。

核算原则：
  * 每次交图只扫描本次上传的格网：受影响的是“在本瓦片内有缺测格”或
    “沿边与本瓦片相邻”的缺测片，其余缺测片不动；
  * 受影响缺测片随之合并、拆分或改变状态；
  * 交图状态与缺测片清单在同一事务中更新，失败一起回滚、保留原状；
  * 核算（读取）与写入分离，配合 SQLite WAL，核算期间其他请求仍可读旧清单。

实测水深与基期：
  * 交图/换交保存以米计的有限实测水深，与交图状态、缺测清单在同一事务生效；
  * 基期＝开始固定那一刻全部已交实测水深的快照；“复制 + 生效”在同一事务，
    新基期完整保存后才生效，失败或中断重启后仍可查上一次完整基期；
  * 方量核算在同一读事务快照内进行（同一基期、同一现期），
    只比较两期都有实测值的同址格。
"""
from __future__ import annotations

import csv
import io
import json
import math
import sqlite3
from datetime import datetime

TILE_SIZE = 64

STATUS_EXPECTED = "expected"    # 应交未交
STATUS_DELIVERED = "delivered"  # 已交

GAP_PENDING_CHECK = "pending_check"        # 待核
GAP_PENDING_RESURVEY = "pending_resurvey"  # 待补测

GAP_STATUS_LABELS = {
    GAP_PENDING_CHECK: "待核",
    GAP_PENDING_RESURVEY: "待补测",
}

TILE_STATUS_LABELS = {
    STATUS_EXPECTED: "应交未交",
    STATUS_DELIVERED: "已交",
}

BASELINE_BUILDING = "building"  # 正在固定（未生效）
BASELINE_ACTIVE = "active"      # 完整保存（可核算）

NEIGHBORS = ((-1, 0), (1, 0), (0, -1), (0, 1))

SCHEMA = """
CREATE TABLE IF NOT EXISTS tiles (
    tile_row      INTEGER NOT NULL,
    tile_col      INTEGER NOT NULL,
    status        TEXT NOT NULL DEFAULT 'expected',
    missing_count INTEGER NOT NULL DEFAULT 0,
    delivered_at  TEXT,
    PRIMARY KEY (tile_row, tile_col)
);

CREATE TABLE IF NOT EXISTS gaps (
    gap_id           INTEGER PRIMARY KEY AUTOINCREMENT,
    status           TEXT NOT NULL,
    cell_count       INTEGER NOT NULL,
    min_row          INTEGER NOT NULL,
    max_row          INTEGER NOT NULL,
    min_col          INTEGER NOT NULL,
    max_col          INTEGER NOT NULL,
    adjacent_missing TEXT NOT NULL DEFAULT '[]',
    updated_at       TEXT NOT NULL
);

-- 每个缺测格属于且只属于一个缺测片；以全局格网坐标为主键。
CREATE TABLE IF NOT EXISTS gap_cells (
    gap_id     INTEGER NOT NULL REFERENCES gaps(gap_id) ON DELETE CASCADE,
    tile_row   INTEGER NOT NULL,
    tile_col   INTEGER NOT NULL,
    cell_row   INTEGER NOT NULL,
    cell_col   INTEGER NOT NULL,
    global_row INTEGER NOT NULL,
    global_col INTEGER NOT NULL,
    PRIMARY KEY (global_row, global_col)
);

CREATE INDEX IF NOT EXISTS idx_gap_cells_gap ON gap_cells(gap_id);
CREATE INDEX IF NOT EXISTS idx_gap_cells_tile ON gap_cells(tile_row, tile_col);

-- 现期实测水深（米）：交图/换交时与交图状态、缺测清单同一事务写入；
-- 缺测格没有记录。旧库中本表建立前已交的瓦片没有水深，核算时计为不可比。
CREATE TABLE IF NOT EXISTS depths (
    global_row INTEGER NOT NULL,
    global_col INTEGER NOT NULL,
    depth      REAL NOT NULL,
    PRIMARY KEY (global_row, global_col)
);

-- 基期：building 表示正在固定（未生效），active 表示完整保存、可用于核算。
-- 查询只认最近一次 active 基期，故失败或中断重启后仍可查上一次完整基期。
CREATE TABLE IF NOT EXISTS baselines (
    baseline_id INTEGER PRIMARY KEY AUTOINCREMENT,
    state       TEXT NOT NULL,
    cell_count  INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);

-- 基期水深快照：随基期在同一事务整体写入并生效。
CREATE TABLE IF NOT EXISTS baseline_depths (
    baseline_id INTEGER NOT NULL REFERENCES baselines(baseline_id) ON DELETE CASCADE,
    global_row  INTEGER NOT NULL,
    global_col  INTEGER NOT NULL,
    depth       REAL NOT NULL,
    PRIMARY KEY (baseline_id, global_row, global_col)
);
"""


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")  # 写入期间读请求仍可见旧快照
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------- CSV 解析

def parse_depth_csv(data: bytes) -> tuple[dict[tuple[int, int], float],
                                          set[tuple[int, int]]]:
    """解析 64×64 水深 CSV，返回 (实测水深, 缺测格集合)。

    实测水深为 {(cell_row, cell_col): 水深米数}；空单元格记入缺测格集合；
    非空单元格必须是以米计的有限数值（拒绝 NaN、±Inf）。
    任何格式错误都抛出 ValueError，调用方据此保留原状、不写库。
    """
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"文件不是有效的 UTF-8 编码：{exc}") from exc
    rows = [row for row in csv.reader(io.StringIO(text)) if row]  # 跳过空行
    if len(rows) != TILE_SIZE:
        raise ValueError(f"应为 {TILE_SIZE} 行，实际 {len(rows)} 行")
    depths: dict[tuple[int, int], float] = {}
    missing: set[tuple[int, int]] = set()
    for i, row in enumerate(rows):
        if len(row) != TILE_SIZE:
            raise ValueError(f"第 {i + 1} 行应为 {TILE_SIZE} 列，实际 {len(row)} 列")
        for j, raw in enumerate(row):
            value = raw.strip()
            if not value:
                missing.add((i, j))
                continue
            try:
                depth = float(value)
            except ValueError as exc:
                raise ValueError(
                    f"第 {i + 1} 行第 {j + 1} 列不是有效水深数值：{value!r}"
                ) from exc
            if not math.isfinite(depth):
                raise ValueError(
                    f"第 {i + 1} 行第 {j + 1} 列水深必须是以米计的有限数值：{value!r}")
            depths[(i, j)] = depth
    return depths, missing


# ---------------------------------------------------------------- 缺测片核算

def _ring_gap_ids(conn: sqlite3.Connection, tr: int, tc: int) -> set[int]:
    """与瓦片 (tr, tc) 沿边相邻（四连通）的既有缺测片编号。"""
    r0, r1 = tr * TILE_SIZE, tr * TILE_SIZE + TILE_SIZE - 1
    c0, c1 = tc * TILE_SIZE, tc * TILE_SIZE + TILE_SIZE - 1
    rows = conn.execute(
        """
        SELECT DISTINCT gap_id FROM gap_cells
        WHERE global_row BETWEEN ? AND ? AND global_col BETWEEN ? AND ?
          AND NOT (global_row BETWEEN ? AND ? AND global_col BETWEEN ? AND ?)
          AND (global_row BETWEEN ? AND ? OR global_col BETWEEN ? AND ?)
        """,
        (r0 - 1, r1 + 1, c0 - 1, c1 + 1, r0, r1, c0, c1, r0, r1, c0, c1),
    )
    return {row[0] for row in rows}


def _undelivered_tiles(conn: sqlite3.Connection) -> set[tuple[int, int]]:
    return {(row[0], row[1]) for row in conn.execute(
        "SELECT tile_row, tile_col FROM tiles WHERE status = ?", (STATUS_EXPECTED,))}


def _connected_components(cells: set[tuple[int, int]]) -> list[list[tuple[int, int]]]:
    """全局格网坐标集合的四连通分量。"""
    comps: list[list[tuple[int, int]]] = []
    while cells:
        seed = cells.pop()
        comp = [seed]
        stack = [seed]
        while stack:
            gr, gc = stack.pop()
            for dr, dc in NEIGHBORS:
                nb = (gr + dr, gc + dc)
                if nb in cells:
                    cells.discard(nb)
                    comp.append(nb)
                    stack.append(nb)
        comps.append(comp)
    return comps


def _gap_stats(comp: list[tuple[int, int]],
               undelivered: set[tuple[int, int]]) -> dict:
    """由一片缺测格（全局坐标）计算清单条目：范围、格数、相邻未交瓦片、状态。"""
    adj: set[tuple[int, int]] = set()
    for gr, gc in comp:
        for dr, dc in NEIGHBORS:
            tile = ((gr + dr) // TILE_SIZE, (gc + dc) // TILE_SIZE)
            if tile in undelivered:
                adj.add(tile)
    rows = [c[0] for c in comp]
    cols = [c[1] for c in comp]
    return {
        "cells": comp,
        "cell_count": len(comp),
        "min_row": min(rows),
        "max_row": max(rows),
        "min_col": min(cols),
        "max_col": max(cols),
        "adjacent": sorted(adj),
        "status": GAP_PENDING_CHECK if adj else GAP_PENDING_RESURVEY,
    }


def recompute_tile(conn: sqlite3.Connection, tr: int, tc: int,
                   depths: dict[tuple[int, int], float],
                   new_missing: set[tuple[int, int]]) -> None:
    """瓦片 (tr, tc) 交图/换交后的局部重算。

    depths 为本瓦片新的实测水深（瓦片内坐标，米），new_missing 为新的缺测格
    集合（瓦片内坐标）。只扫描本次上传的格网：受影响的是“在本瓦片内有缺测格”
    或“沿边与本瓦片相邻”的缺测片；这些片连同本瓦片新缺测格一起重新划分连通
    分量，从而实现跨瓦片的合并、拆分与状态变更，其余缺测片保持不动。

    调用方负责事务：本函数先读后写，实测水深、缺测片清单与瓦片交图状态的全部
    写入落在同一事务，任一步失败回滚即保留原状。
    """
    # 1) 受影响的既有缺测片：本瓦片内的 + 沿边相邻的
    affected = {row[0] for row in conn.execute(
        "SELECT DISTINCT gap_id FROM gap_cells WHERE tile_row = ? AND tile_col = ?",
        (tr, tc))}
    affected |= _ring_gap_ids(conn, tr, tc)

    # 2) 受影响片的全部格网单元（全局坐标）：剔除本瓦片旧格，并入新缺测格
    cells: set[tuple[int, int]] = set()
    if affected:
        marks = ",".join("?" * len(affected))
        for gr, gc in conn.execute(
                f"SELECT global_row, global_col FROM gap_cells WHERE gap_id IN ({marks})",
                tuple(affected)):
            if (gr // TILE_SIZE, gc // TILE_SIZE) == (tr, tc):
                continue  # 本瓦片旧缺测格作废，以新格网为准
            cells.add((gr, gc))
    base_r, base_c = tr * TILE_SIZE, tc * TILE_SIZE
    for cr, cc in new_missing:
        cells.add((base_r + cr, base_c + cc))

    # 3) 重新划分连通分量并计算清单条目（本瓦片本次即视为已交）
    undelivered = _undelivered_tiles(conn)
    undelivered.discard((tr, tc))
    new_gaps = [_gap_stats(comp, undelivered)
                for comp in _connected_components(cells)]

    # 4) 写入：先删旧片，再插新片，最后更新瓦片状态（同事务）
    if affected:
        marks = ",".join("?" * len(affected))
        conn.execute(f"DELETE FROM gap_cells WHERE gap_id IN ({marks})", tuple(affected))
        conn.execute(f"DELETE FROM gaps WHERE gap_id IN ({marks})", tuple(affected))
    ts = now_str()
    for g in new_gaps:
        cur = conn.execute(
            """INSERT INTO gaps
               (status, cell_count, min_row, max_row, min_col, max_col,
                adjacent_missing, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (g["status"], g["cell_count"], g["min_row"], g["max_row"],
             g["min_col"], g["max_col"], json.dumps(g["adjacent"]), ts))
        gap_id = cur.lastrowid
        conn.executemany(
            """INSERT INTO gap_cells
               (gap_id, tile_row, tile_col, cell_row, cell_col, global_row, global_col)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            [(gap_id, gr // TILE_SIZE, gc // TILE_SIZE,
              gr % TILE_SIZE, gc % TILE_SIZE, gr, gc) for gr, gc in g["cells"]])
    # 实测水深：先删本瓦片旧值，再按新格网写入（与交图状态、缺测清单同事务）
    conn.execute(
        """DELETE FROM depths
           WHERE global_row BETWEEN ? AND ? AND global_col BETWEEN ? AND ?""",
        (base_r, base_r + TILE_SIZE - 1, base_c, base_c + TILE_SIZE - 1))
    conn.executemany(
        "INSERT INTO depths (global_row, global_col, depth) VALUES (?, ?, ?)",
        [(base_r + cr, base_c + cc, d) for (cr, cc), d in depths.items()])
    conn.execute(
        """UPDATE tiles SET status = ?, missing_count = ?, delivered_at = ?
           WHERE tile_row = ? AND tile_col = ?""",
        (STATUS_DELIVERED, len(new_missing), ts, tr, tc))


def register_tile(conn: sqlite3.Connection, tr: int, tc: int) -> None:
    """录入应交瓦片；沿边碰到它的既有缺测片改标为“待核”。"""
    if conn.execute("SELECT 1 FROM tiles WHERE tile_row = ? AND tile_col = ?",
                    (tr, tc)).fetchone():
        raise ValueError(f"瓦片 ({tr}, {tc}) 已在应交清单中")
    conn.execute("INSERT INTO tiles (tile_row, tile_col, status) VALUES (?, ?, ?)",
                 (tr, tc, STATUS_EXPECTED))
    undelivered = _undelivered_tiles(conn)
    for gap_id in _ring_gap_ids(conn, tr, tc):
        _refresh_gap_status(conn, gap_id, undelivered)


def _refresh_gap_status(conn: sqlite3.Connection, gap_id: int,
                        undelivered: set[tuple[int, int]]) -> None:
    """按当前应交未交瓦片集合，重算某缺测片的相邻未交瓦片与状态。"""
    adj: set[tuple[int, int]] = set()
    for gr, gc in conn.execute(
            "SELECT global_row, global_col FROM gap_cells WHERE gap_id = ?", (gap_id,)):
        for dr, dc in NEIGHBORS:
            tile = ((gr + dr) // TILE_SIZE, (gc + dc) // TILE_SIZE)
            if tile in undelivered:
                adj.add(tile)
    status = GAP_PENDING_CHECK if adj else GAP_PENDING_RESURVEY
    conn.execute(
        "UPDATE gaps SET status = ?, adjacent_missing = ?, updated_at = ? WHERE gap_id = ?",
        (status, json.dumps(sorted(adj)), now_str(), gap_id))


# ---------------------------------------------------------------- 基期与方量核算

def fix_baseline(conn: sqlite3.Connection) -> tuple[int, int]:
    """把当前已交的实测水深固定为新基期，返回 (基期编号, 水深格数)。

    复制与生效在同一事务（调用方负责，并需持写锁串行于交图）：
    快照以开始固定时已交的水深为准；新基期完整保存后才生效；
    失败或中断时事务回滚，上一次完整基期保持可查。
    """
    cur = conn.execute(
        "INSERT INTO baselines (state, cell_count, created_at) VALUES (?, 0, ?)",
        (BASELINE_BUILDING, now_str()))
    baseline_id = cur.lastrowid
    conn.execute(
        """INSERT INTO baseline_depths (baseline_id, global_row, global_col, depth)
           SELECT ?, global_row, global_col, depth FROM depths""",
        (baseline_id,))
    cell_count = conn.execute(
        "SELECT COUNT(*) FROM baseline_depths WHERE baseline_id = ?",
        (baseline_id,)).fetchone()[0]
    conn.execute(
        "UPDATE baselines SET state = ?, cell_count = ? WHERE baseline_id = ?",
        (BASELINE_ACTIVE, cell_count, baseline_id))
    return baseline_id, cell_count


def latest_baseline(conn: sqlite3.Connection) -> sqlite3.Row | None:
    """当前生效的基期（最近一次完整保存的）；没有则为 None。"""
    return conn.execute(
        """SELECT baseline_id, cell_count, created_at FROM baselines
           WHERE state = ? ORDER BY baseline_id DESC LIMIT 1""",
        (BASELINE_ACTIVE,)).fetchone()


def compute_volume(conn: sqlite3.Connection, r0: int, r1: int,
                   c0: int, c1: int, cell_area: float) -> dict | None:
    """疏浚方量核算：同一读事务快照内对比当前基期与现期实测水深。

    范围为全局格网 [r0, r1] × [c0, c1]（含端点），cell_area 为每格面积
    （平方米）。只比较两期都有实测值的同址格：水深增加幅度乘格面积累加为
    挖深体积，减少幅度乘格面积累加为回淤体积；其余格（含旧库未保存水深的）
    计为不可比。没有基期时返回 None；没有可比格时体积为 0，由调用方决定
    不报方量。
    """
    if r1 < r0:
        raise ValueError("起行不能大于止行")
    if c1 < c0:
        raise ValueError("起列不能大于止列")
    if not math.isfinite(cell_area) or cell_area <= 0:
        raise ValueError("每格面积必须是正数（平方米）")
    conn.execute("BEGIN")  # 读事务：把基期与现期绑定到同一快照
    try:
        base = latest_baseline(conn)
        if base is None:
            return None
        row = conn.execute(
            """
            SELECT COUNT(*) AS n,
                   COALESCE(SUM(CASE WHEN d.depth > b.depth
                                     THEN d.depth - b.depth END), 0.0) AS deepened,
                   COALESCE(SUM(CASE WHEN d.depth < b.depth
                                     THEN b.depth - d.depth END), 0.0) AS silted
            FROM baseline_depths b
            JOIN depths d
              ON d.global_row = b.global_row AND d.global_col = b.global_col
            WHERE b.baseline_id = ?
              AND b.global_row BETWEEN ? AND ?
              AND b.global_col BETWEEN ? AND ?
            """,
            (base["baseline_id"], r0, r1, c0, c1)).fetchone()
    finally:
        conn.execute("ROLLBACK")  # 只读事务，回滚即释放快照
    total = (r1 - r0 + 1) * (c1 - c0 + 1)
    return {
        "baseline_id": base["baseline_id"],
        "baseline_time": base["created_at"],
        "r0": r0, "r1": r1, "c0": c0, "c1": c1,
        "cell_area": cell_area,
        "comparable": row["n"],
        "incomparable": total - row["n"],
        "dig_volume": row["deepened"] * cell_area,
        "silt_volume": row["silted"] * cell_area,
    }
