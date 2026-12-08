# -*- coding: utf-8 -*-
"""SQLite 持久化：账号、志愿、配置、日志、抢课结果。"""
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional

from .config import DB_PATH, DEFAULTS
from . import crypto

_lock = threading.RLock()
_conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
_conn.row_factory = sqlite3.Row
_conn.execute("PRAGMA journal_mode=WAL")
_conn.execute("PRAGMA synchronous=NORMAL")

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL,
    pwd_enc TEXT NOT NULL,
    name TEXT DEFAULT '',
    class_name TEXT DEFAULT '',
    enabled INTEGER DEFAULT 1,
    note TEXT DEFAULT '',
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS wishes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT DEFAULT '',
    sort INTEGER NOT NULL,
    kcm TEXT DEFAULT '',
    kch TEXT DEFAULT '',
    kxh TEXT DEFAULT '',
    term TEXT DEFAULT '',
    label TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS class_map (
    class_name TEXT PRIMARY KEY,
    kxh TEXT, time TEXT, term TEXT
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT, level TEXT, username TEXT, msg TEXT
);
CREATE TABLE IF NOT EXISTS results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT, username TEXT, name TEXT, wish TEXT,
    kch TEXT, kxh TEXT, kcm TEXT, status TEXT, detail TEXT, elapsed REAL
);
CREATE INDEX IF NOT EXISTS idx_logs_id ON logs(id DESC);
CREATE INDEX IF NOT EXISTS idx_results_user ON results(username);
"""

with _lock:
    _conn.executescript(SCHEMA)
    # 兼容旧库：wishes 增加 username 列（每个账号独立志愿队列）
    cols = [r[1] for r in _conn.execute("PRAGMA table_info(wishes)").fetchall()]
    if "username" not in cols:
        _conn.execute("ALTER TABLE wishes ADD COLUMN username TEXT DEFAULT ''")
    _conn.commit()


def now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


# ---------------- 账号 ----------------
def list_accounts() -> List[Dict[str, Any]]:
    with _lock:
        rows = _conn.execute(
            "SELECT id,username,name,class_name,enabled,note,created_at FROM accounts ORDER BY id"
        ).fetchall()
    return [dict(r) for r in rows]


def get_account(username: str) -> Optional[Dict[str, Any]]:
    with _lock:
        r = _conn.execute("SELECT * FROM accounts WHERE username=?", (username,)).fetchone()
    return dict(r) if r else None


def get_password(username: str) -> str:
    acc = get_account(username)
    if not acc:
        raise KeyError(username)
    return crypto.decrypt(acc["pwd_enc"])


def upsert_account(username: str, password: str, note: str = "") -> bool:
    """新增或更新账号，返回是否为新增。"""
    with _lock:
        exist = _conn.execute("SELECT id FROM accounts WHERE username=?", (username,)).fetchone()
        enc = crypto.encrypt(password)
        if exist:
            _conn.execute("UPDATE accounts SET pwd_enc=?, note=COALESCE(NULLIF(?,''),note) WHERE username=?",
                          (enc, note, username))
            _conn.commit()
            return False
        _conn.execute(
            "INSERT INTO accounts(username,pwd_enc,enabled,note,created_at) VALUES(?,?,1,?,?)",
            (username, enc, note, now()),
        )
        _conn.commit()
        return True


def update_meta(username: str, name: str = "", class_name: str = ""):
    with _lock:
        _conn.execute("UPDATE accounts SET name=?, class_name=? WHERE username=?",
                      (name, class_name, username))
        _conn.commit()


def set_enabled(username: str, enabled: bool):
    with _lock:
        _conn.execute("UPDATE accounts SET enabled=? WHERE username=?", (1 if enabled else 0, username))
        _conn.commit()


def delete_account(username: str):
    with _lock:
        _conn.execute("DELETE FROM accounts WHERE username=?", (username,))
        _conn.commit()


def clear_accounts():
    with _lock:
        _conn.execute("DELETE FROM accounts")
        _conn.commit()


# ---------------- 志愿（每个账号独立队列） ----------------
def list_wishes(username: str = "") -> List[Dict[str, Any]]:
    with _lock:
        if username:
            rows = _conn.execute(
                "SELECT * FROM wishes WHERE username=? ORDER BY sort, id", (username,)
            ).fetchall()
        else:
            rows = _conn.execute("SELECT * FROM wishes ORDER BY username, sort, id").fetchall()
    return [dict(r) for r in rows]


def add_wish(username: str, kcm: str, kch: str = "", kxh: str = "", term: str = "",
             label: str = "") -> int:
    with _lock:
        mx = _conn.execute("SELECT COALESCE(MAX(sort),0) AS m FROM wishes WHERE username=?",
                           (username,)).fetchone()["m"]
        cur = _conn.execute(
            "INSERT INTO wishes(username,sort,kcm,kch,kxh,term,label) VALUES(?,?,?,?,?,?,?)",
            (username, mx + 1, kcm, kch, kxh, term, label),
        )
        _conn.commit()
        return cur.lastrowid


def delete_wish(wid: int):
    with _lock:
        _conn.execute("DELETE FROM wishes WHERE id=?", (wid,))
        _conn.commit()


def move_wish(wid: int, direction: int):
    """direction: -1 上移, +1 下移（仅在同一账号队列内移动）"""
    with _lock:
        row = _conn.execute("SELECT username FROM wishes WHERE id=?", (wid,)).fetchone()
        if not row:
            return
        rows = [dict(r) for r in _conn.execute(
            "SELECT * FROM wishes WHERE username=? ORDER BY sort, id", (row["username"],)
        ).fetchall()]
        idx = next((i for i, r in enumerate(rows) if r["id"] == wid), None)
        if idx is None:
            return
        j = idx + direction
        if j < 0 or j >= len(rows):
            return
        rows[idx], rows[j] = rows[j], rows[idx]
        for i, r in enumerate(rows):
            _conn.execute("UPDATE wishes SET sort=? WHERE id=?", (i + 1, r["id"]))
        _conn.commit()


def clear_wishes(username: str = ""):
    with _lock:
        if username:
            _conn.execute("DELETE FROM wishes WHERE username=?", (username,))
        else:
            _conn.execute("DELETE FROM wishes")
        _conn.commit()


# ---------------- 班级 → 课序号对照表 ----------------
def replace_class_map(items: List[Dict[str, str]]):
    with _lock:
        _conn.execute("DELETE FROM class_map")
        _conn.executemany(
            "INSERT INTO class_map(class_name,kxh,time,term) VALUES(?,?,?,?)",
            [(i["class_name"], i["kxh"], i.get("time", ""), i.get("term", "")) for i in items],
        )
        _conn.commit()


def get_class_map() -> Dict[str, Dict[str, str]]:
    with _lock:
        rows = _conn.execute("SELECT * FROM class_map").fetchall()
    return {r["class_name"]: dict(r) for r in rows}


def clear_class_map():
    with _lock:
        _conn.execute("DELETE FROM class_map")
        _conn.commit()


# ---------------- 配置 ----------------
def get_settings() -> Dict[str, Any]:
    with _lock:
        rows = _conn.execute("SELECT key,value FROM settings").fetchall()
    cfg = dict(DEFAULTS)
    for r in rows:
        k, v = r["key"], r["value"]
        if k not in DEFAULTS:
            continue
        default = DEFAULTS[k]
        try:
            if isinstance(default, bool):
                cfg[k] = v in ("1", "true", "True")
            elif isinstance(default, int):
                cfg[k] = int(v)
            elif isinstance(default, float):
                cfg[k] = float(v)
            else:
                cfg[k] = v
        except Exception:
            pass
    return cfg


def set_settings(patch: Dict[str, Any]):
    with _lock:
        for k, v in patch.items():
            if k not in DEFAULTS:
                continue
            if isinstance(v, bool):
                v = "1" if v else "0"
            _conn.execute("INSERT INTO settings(key,value) VALUES(?,?) "
                          "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, str(v)))
        _conn.commit()


# ---------------- 日志 ----------------
def add_log(level: str, username: str, msg: str):
    with _lock:
        _conn.execute("INSERT INTO logs(ts,level,username,msg) VALUES(?,?,?,?)",
                      (now(), level, username, msg))
        _conn.commit()


def get_logs(limit: int = 500, username: str = "") -> List[Dict[str, Any]]:
    with _lock:
        if username:
            rows = _conn.execute(
                "SELECT * FROM logs WHERE username=? ORDER BY id DESC LIMIT ?", (username, limit)
            ).fetchall()
        else:
            rows = _conn.execute("SELECT * FROM logs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in reversed(rows)]


def clear_logs():
    with _lock:
        _conn.execute("DELETE FROM logs")
        _conn.commit()


# ---------------- 结果 ----------------
def add_result(username: str, name: str, wish: str, kch: str, kxh: str, kcm: str,
               status: str, detail: str, elapsed: float):
    with _lock:
        _conn.execute(
            "INSERT INTO results(ts,username,name,wish,kch,kxh,kcm,status,detail,elapsed) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (now(), username, name, wish, kch, kxh, kcm, status, detail, elapsed),
        )
        _conn.commit()


def list_results() -> List[Dict[str, Any]]:
    with _lock:
        rows = _conn.execute("SELECT * FROM results ORDER BY id DESC").fetchall()
    return [dict(r) for r in rows]


def clear_results():
    with _lock:
        _conn.execute("DELETE FROM results")
        _conn.commit()
