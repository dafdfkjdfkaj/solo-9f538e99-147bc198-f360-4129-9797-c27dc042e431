"""Flask 侧写入回执台账（SQLite）。

每条样例记录在 Redis 中原子写入的同时，把“最终落库的 JSON 载荷”和服务端
等候时间记入台账。封存后的独立 Redis 校验会把恢复出的记录与本台账逐序号比对，
因此校验不依赖线上 Redis（封存期间线上仍在写入也不影响截点判定）。
"""
import hashlib
import json
import sqlite3
import threading
from datetime import datetime


def now_iso() -> str:
    """本地时区 ISO8601 毫秒时间戳。"""
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class Ledger:
    def __init__(self, path):
        self.path = str(path)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS receipts (
                    seq            INTEGER PRIMARY KEY,
                    message        TEXT NOT NULL,
                    payload_json   TEXT NOT NULL,
                    payload_sha256 TEXT NOT NULL,
                    created_at     TEXT NOT NULL,
                    created_ts     REAL NOT NULL,
                    wait_ms        REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS seals (
                    seal_id      TEXT PRIMARY KEY,
                    cutoff       INTEGER,
                    status       TEXT NOT NULL,
                    created_at   TEXT NOT NULL,
                    finished_at  TEXT
                );
                CREATE TABLE IF NOT EXISTS aof_checks (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    seq             INTEGER NOT NULL,
                    verdict         TEXT NOT NULL,
                    reason          TEXT NOT NULL,
                    max_wait_ms     INTEGER NOT NULL,
                    waited_ms       REAL,
                    elapsed_ms      REAL,
                    local_acks      INTEGER,
                    replica_acks    INTEGER,
                    redis_version   TEXT,
                    run_id_before   TEXT,
                    run_id_after    TEXT,
                    receipt_sha256  TEXT,
                    live_sha256     TEXT,
                    message         TEXT,
                    stages_json     TEXT,
                    created_at      TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_aof_checks_seq ON aof_checks(seq, id);
                """
            )
            self._conn.commit()

    def add_receipt(self, seq, message, payload_json, created_at, created_ts, wait_ms):
        digest = sha256_text(payload_json)
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO receipts
                    (seq, message, payload_json, payload_sha256, created_at, created_ts, wait_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (int(seq), message, payload_json, digest, created_at, float(created_ts), float(wait_ms)),
            )
            self._conn.commit()
        return digest

    def receipts(self, limit=50, offset=0):
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT seq, message, payload_json, payload_sha256, created_at, created_ts, wait_ms
                FROM receipts ORDER BY seq DESC LIMIT ? OFFSET ?
                """,
                (int(limit), int(offset)),
            ).fetchall()
        out = []
        for r in rows:
            out.append(
                {
                    "seq": r["seq"],
                    "message": r["message"],
                    "payload_json": r["payload_json"],
                    "payload_sha256": r["payload_sha256"],
                    "created_at": r["created_at"],
                    "wait_ms": round(r["wait_ms"], 2),
                }
            )
        return out

    def receipt_count(self) -> int:
        with self._lock:
            return self._conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0]

    def get_receipt(self, seq: int):
        """按原序号取一条回执（含最终载荷与 sha256）；不存在返回 None。"""
        with self._lock:
            r = self._conn.execute(
                """
                SELECT seq, message, payload_json, payload_sha256,
                       created_at, created_ts, wait_ms
                FROM receipts WHERE seq = ?
                """,
                (int(seq),),
            ).fetchone()
        return dict(r) if r is not None else None

    def add_aof_check(self, check: dict) -> int:
        """持久化一次落盘核对结论（审计/页面最近核对列表），返回自增 id。"""
        stages = check.get("stages") or []
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO aof_checks
                    (seq, verdict, reason, max_wait_ms, waited_ms, elapsed_ms,
                     local_acks, replica_acks, redis_version, run_id_before,
                     run_id_after, receipt_sha256, live_sha256, message,
                     stages_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(check["seq"]),
                    check.get("verdict", ""),
                    check.get("reason", ""),
                    int(check.get("max_wait_ms", 0)),
                    check.get("waited_ms"),
                    check.get("elapsed_ms"),
                    (check.get("waitaof") or {}).get("local"),
                    (check.get("waitaof") or {}).get("replicas"),
                    check.get("redis_version"),
                    check.get("run_id_before"),
                    check.get("run_id_after"),
                    check.get("receipt_sha256"),
                    check.get("live_sha256"),
                    check.get("message"),
                    json.dumps(stages, ensure_ascii=False),
                    check.get("created_at") or now_iso(),
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def aof_checks(self, limit: int = 20) -> list:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, seq, verdict, reason, max_wait_ms, waited_ms, elapsed_ms,
                       local_acks, replica_acks, redis_version, run_id_before,
                       run_id_after, receipt_sha256, live_sha256, message,
                       stages_json, created_at
                FROM aof_checks ORDER BY id DESC LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            try:
                item["stages"] = json.loads(item.pop("stages_json") or "[]")
            except (json.JSONDecodeError, TypeError):
                item["stages"] = []
                item.pop("stages_json", None)
            out.append(item)
        return out

    def latest_aof_checks(self) -> dict:
        """{seq: 该序号最近一次核对记录摘要}，用于回执表行内状态徽标。"""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT c.* FROM aof_checks c
                JOIN (SELECT seq, MAX(id) AS mid FROM aof_checks GROUP BY seq) m
                  ON c.id = m.mid
                """
            ).fetchall()
        result = {}
        for r in rows:
            item = dict(r)
            item.pop("stages_json", None)
            result[int(item["seq"])] = {
                "id": item["id"],
                "verdict": item["verdict"],
                "reason": item["reason"],
                "waited_ms": item["waited_ms"],
                "created_at": item["created_at"],
            }
        return result

    def max_seq(self):
        with self._lock:
            row = self._conn.execute("SELECT MAX(seq) FROM receipts").fetchone()
        return row[0] or 0

    def payloads_up_to(self, cutoff: int) -> dict:
        """{seq: 最终载荷 JSON 字符串}，用于恢复后逐字节比对。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT seq, payload_json FROM receipts WHERE seq <= ? ORDER BY seq",
                (int(cutoff),),
            ).fetchall()
        return {r["seq"]: r["payload_json"] for r in rows}

    def record_seal(self, seal_id, cutoff, status, created_at, finished_at=None):
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO seals (seal_id, cutoff, status, created_at, finished_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(seal_id) DO UPDATE SET
                    cutoff=excluded.cutoff, status=excluded.status, finished_at=excluded.finished_at
                """,
                (seal_id, cutoff, status, created_at, finished_at),
            )
            self._conn.commit()

    def list_seals(self, limit=50):
        with self._lock:
            rows = self._conn.execute(
                "SELECT seal_id, cutoff, status, created_at, finished_at FROM seals ORDER BY created_at DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [dict(r) for r in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()
