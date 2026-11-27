"""批次与作业核对结果的 SQLite 持久化。

设计约定:
- 只存**核对结果**(每个待核压力的 status/delta/reason 等), 不存原始下放/回收
  记录; 对比查询只读已入账的核对结果, 结构上保证"不重读原始记录";
- 同一作业只接受更高修订: 用单条 UPSERT 的 WHERE 守卫原子完成
  (excluded.revision > jobs.revision), 同版重送/低版迟到不会改写现行数据;
  事务失败整体回滚, 写入失败同样不改变现行数据;
- 核对(耗时的温差计算)在写库事务之外完成, 入库只是单条 UPSERT 短事务,
  因此一份作业在核对时, 其他作业仍能入账;
- 查询在单个读事务内一次取回某批次的全部已入账结果, 名单与统计对应同一时点
  的快照;
- 启用 WAL: 读不阻塞写、写不阻塞读; 重启后数据保留在数据库文件中。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone

_SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    batch_id TEXT PRIMARY KEY,
    pressures_json TEXT NOT NULL,
    temp_lag_seconds REAL NOT NULL,
    max_interp_gap_seconds REAL NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    batch_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    results_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (batch_id, job_id)
);
"""

# 单条 UPSERT 完成"只接受更高修订": 冲突时仅当新修订更高才整行替换;
# 同版或低版时 WHERE 不成立, 现行数据不变(rowcount = 0)。
_UPSERT_IF_HIGHER = """
INSERT INTO jobs (batch_id, job_id, revision, results_json, updated_at)
VALUES (?, ?, ?, ?, ?)
ON CONFLICT (batch_id, job_id) DO UPDATE SET
    revision = excluded.revision,
    results_json = excluded.results_json,
    updated_at = excluded.updated_at
WHERE excluded.revision > jobs.revision
"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class BatchStore:
    """批次与作业核对结果的持久化存取。每次操作独立连接, 线程安全。"""

    def __init__(self, db_path: str):
        self._db_path = str(db_path)
        self._init_lock = threading.Lock()
        self._initialized = False

    def _connect(self) -> sqlite3.Connection:
        if not self._initialized:
            with self._init_lock:
                if not self._initialized:
                    conn = sqlite3.connect(self._db_path)
                    try:
                        conn.executescript(_SCHEMA)
                        conn.execute("PRAGMA journal_mode=WAL")
                        conn.commit()
                    finally:
                        conn.close()
                    self._initialized = True
        conn = sqlite3.connect(self._db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000")
        return conn

    # ---------- 批次 ----------

    def create_batch(self, pressures, temp_lag_seconds, max_interp_gap_seconds) -> dict:
        batch = {
            "batch_id": uuid.uuid4().hex,
            "pressures": list(pressures),
            "temp_lag_seconds": temp_lag_seconds,
            "max_interp_gap_seconds": max_interp_gap_seconds,
            "created_at": _utc_now(),
        }
        conn = self._connect()
        try:
            with conn:  # 单事务; 失败整体回滚
                conn.execute(
                    "INSERT INTO batches (batch_id, pressures_json, temp_lag_seconds,"
                    " max_interp_gap_seconds, created_at) VALUES (?, ?, ?, ?, ?)",
                    (
                        batch["batch_id"],
                        json.dumps(batch["pressures"]),
                        temp_lag_seconds,
                        max_interp_gap_seconds,
                        batch["created_at"],
                    ),
                )
        finally:
            conn.close()
        return batch

    def get_batch(self, batch_id: str):
        """返回批次定义及已入账作业数; 批次不存在时返回 None。"""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            if row is None:
                return None
            job_count = conn.execute(
                "SELECT COUNT(*) AS n FROM jobs WHERE batch_id = ?", (batch_id,)
            ).fetchone()["n"]
        finally:
            conn.close()
        return {
            "batch_id": row["batch_id"],
            "pressures": json.loads(row["pressures_json"]),
            "temp_lag_seconds": row["temp_lag_seconds"],
            "max_interp_gap_seconds": row["max_interp_gap_seconds"],
            "created_at": row["created_at"],
            "job_count": job_count,
        }

    # ---------- 作业核对结果 ----------

    def save_job_results(self, batch_id: str, job_id: str, revision: int, results):
        """只接受更高修订的原子入账。

        返回 (accepted, current_revision):
        - accepted=True: 本修订已整次替换旧版(或首次入账), current_revision 即本修订;
        - accepted=False: 同版重送或低版迟到, 现行数据未变,
          current_revision 为现行修订号。
        """
        payload = json.dumps(results, ensure_ascii=False)
        now = _utc_now()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                _UPSERT_IF_HIGHER, (batch_id, job_id, revision, payload, now)
            )
            accepted = cur.rowcount > 0
            if accepted:
                conn.commit()
                return True, revision
            row = conn.execute(
                "SELECT revision FROM jobs WHERE batch_id = ? AND job_id = ?",
                (batch_id, job_id),
            ).fetchone()
            conn.rollback()  # 未写入任何内容, 现行数据不变
            return False, (row["revision"] if row is not None else None)
        except Exception:
            conn.rollback()  # 写入失败: 事务回滚, 现行数据不变
            raise
        finally:
            conn.close()

    def list_job_results(self, batch_id: str):
        """单事务快照读取某批次全部已入账作业的核对结果。

        返回 [(job_id, revision, results)], 按 job_id 排序; 一次查询的名单与
        统计都来自这同一时点的快照。
        """
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            rows = conn.execute(
                "SELECT job_id, revision, results_json FROM jobs"
                " WHERE batch_id = ? ORDER BY job_id",
                (batch_id,),
            ).fetchall()
            conn.commit()
        finally:
            conn.close()
        return [
            (row["job_id"], row["revision"], json.loads(row["results_json"]))
            for row in rows
        ]
