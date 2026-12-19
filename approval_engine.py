"""Approval policy and persistence for Track Printer C.

This module records approval decisions. It deliberately does not claim to
intercept or release Windows spooler jobs; see README for the required
Windows integration boundary.
"""
from __future__ import annotations

import json
import os
import secrets
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("TRACKPRINTER_DB", BASE / "jobs.db"))
PENDING_DIR = Path(os.environ.get("TRACKPRINTER_PENDING_DIR", BASE / "pending"))


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript("""
      CREATE TABLE IF NOT EXISTS tp_settings (
        key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL
      );
      CREATE TABLE IF NOT EXISTS tp_requests (
        id TEXT PRIMARY KEY, created_at TEXT NOT NULL, employee TEXT NOT NULL,
        computer TEXT NOT NULL, document TEXT NOT NULL, pages INTEGER NOT NULL,
        color INTEGER NOT NULL, status TEXT NOT NULL, policy_reason TEXT NOT NULL,
        stored_file TEXT NOT NULL, decided_by TEXT, decided_at TEXT, decision_note TEXT,
        released_at TEXT, release_error TEXT
      );
      CREATE TABLE IF NOT EXISTS tp_audit (
        id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL,
        actor TEXT NOT NULL, action TEXT NOT NULL, request_id TEXT, details TEXT NOT NULL
      );
      CREATE INDEX IF NOT EXISTS idx_tp_requests_status ON tp_requests(status, created_at);
      CREATE INDEX IF NOT EXISTS idx_tp_requests_employee ON tp_requests(employee, created_at);
    """)
    c.execute("INSERT OR IGNORE INTO tp_settings(key,value,updated_at) VALUES('bw_page_limit','',?)", (now(),))
    c.commit()
    return c


@contextmanager
def session():
    c = connect()
    try:
        yield c
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def get_settings() -> dict:
    with session() as c:
        values = {r['key']: r['value'] for r in c.execute("SELECT key,value FROM tp_settings")}
    raw = values.get('bw_page_limit', '')
    return {"bw_page_limit": int(raw) if raw.isdigit() else None,
            "color_requires_approval": True,
            "threshold_rule": "pages_greater_than_limit",
            "unconfigured_bw_behavior": "hold_for_approval"}


def set_bw_page_limit(value: int | None, actor: str = "local-admin") -> None:
    if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > 100000):
        raise ValueError("حد الصفحات لازم يكون رقمًا صحيحًا من 1 إلى 100000، أو فارغًا لإلغاء الإعداد.")
    raw = "" if value is None else str(value)
    with session() as c:
        c.execute("INSERT INTO tp_settings(key,value,updated_at) VALUES('bw_page_limit',?,?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at", (raw, now()))
        c.execute("INSERT INTO tp_audit(at,actor,action,details) VALUES(?,?,?,?)",
                  (now(), actor, "settings.bw_page_limit", json.dumps({"value": value}, ensure_ascii=False)))


def evaluate_policy(pages: int, color: bool, limit: int | None) -> tuple[str, str]:
    if pages < 1:
        raise ValueError("عدد الصفحات يجب أن يكون 1 أو أكثر.")
    if color:
        return "pending", "الطباعة الملونة تحتاج موافقة مسبقة دائمًا."
    if limit is None:
        return "pending", "حد صفحات الأبيض والأسود غير مضبوط؛ تم تعليق الطلب لحين المراجعة."
    if pages > limit:
        return "pending", f"عدد الصفحات ({pages}) أكبر من الحد المضبوط ({limit})."
    return "auto_approved", f"أبيض وأسود ضمن الحد ({pages} من {limit})؛ لا تحتاج موافقة حسب السياسة."


def create_request(employee: str, computer: str, document: str, pages: int, color: bool,
                   payload: bytes, actor: str | None = None) -> dict:
    employee, computer, document = (str(x).strip() for x in (employee, computer, document))
    if not employee or not computer or not document:
        raise ValueError("بيانات الموظف والجهاز واسم الملف مطلوبة.")
    if len(payload) == 0 or len(payload) > 50 * 1024 * 1024:
        raise ValueError("حجم الملف يجب أن يكون بين 1 بايت و50 ميجابايت.")
    if not isinstance(pages, int) or isinstance(pages, bool) or pages < 1:
        raise ValueError("عدد الصفحات غير صالح.")
    if len(employee) > 180 or len(computer) > 180 or len(document) > 240:
        raise ValueError("أحد الحقول أطول من المسموح.")
    limit = get_settings()["bw_page_limit"]
    status, reason = evaluate_policy(pages, bool(color), limit)
    request_id = uuid.uuid4().hex
    PENDING_DIR.mkdir(parents=True, exist_ok=True)
    path = PENDING_DIR / f"{request_id}.pdf"
    # Portal accepts PDF only; do not store arbitrary extensions or paths.
    if not payload.startswith(b"%PDF-"):
        raise ValueError("النسخة الحالية من بوابة الطلبات تقبل ملفات PDF فقط.")
    path.write_bytes(payload)
    try:
        with session() as c:
            c.execute("INSERT INTO tp_requests(id,created_at,employee,computer,document,pages,color,status,policy_reason,stored_file) "
                      "VALUES(?,?,?,?,?,?,?,?,?,?)",
                      (request_id, now(), employee, computer, document, pages, int(bool(color)), status, reason, str(path)))
            c.execute("INSERT INTO tp_audit(at,actor,action,request_id,details) VALUES(?,?,?,?,?)",
                      (now(), actor or employee, "request.created", request_id,
                       json.dumps({"pages": pages, "color": bool(color), "status": status}, ensure_ascii=False)))
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return get_request(request_id)


def get_request(request_id: str) -> dict | None:
    with session() as c:
        r = c.execute("SELECT * FROM tp_requests WHERE id=?", (request_id,)).fetchone()
    return dict(r) if r else None


def list_requests(status: str | None = None, limit: int = 200) -> list[dict]:
    limit = max(1, min(int(limit), 500))
    with session() as c:
        if status in {"pending", "approved", "rejected", "auto_approved", "released", "release_failed"}:
            rows = c.execute("SELECT * FROM tp_requests WHERE status=? ORDER BY created_at DESC LIMIT ?", (status, limit)).fetchall()
        else:
            rows = c.execute("SELECT * FROM tp_requests ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def decide(request_id: str, decision: str, actor: str, note: str = "") -> dict:
    if decision not in {"approved", "rejected"}:
        raise ValueError("قرار غير صالح.")
    actor = actor.strip()
    if not actor:
        raise ValueError("هوية المدير مطلوبة.")
    with session() as c:
        r = c.execute("SELECT * FROM tp_requests WHERE id=?", (request_id,)).fetchone()
        if not r:
            raise KeyError("الطلب غير موجود.")
        if r["status"] != "pending":
            raise ValueError("لا يمكن اتخاذ قرار على طلب حالته الحالية: " + r["status"])
        c.execute("UPDATE tp_requests SET status=?,decided_by=?,decided_at=?,decision_note=? WHERE id=? AND status='pending'",
                  (decision, actor, now(), note[:500], request_id))
        c.execute("INSERT INTO tp_audit(at,actor,action,request_id,details) VALUES(?,?,?,?,?)",
                  (now(), actor, "request." + decision, request_id, json.dumps({"note": note[:500]}, ensure_ascii=False)))
    return get_request(request_id)


def audit(limit: int = 200) -> list[dict]:
    with session() as c:
        return [dict(r) for r in c.execute("SELECT * FROM tp_audit ORDER BY id DESC LIMIT ?", (max(1, min(limit, 500)),))]


def verify_admin_token(provided: str) -> bool:
    expected = os.environ.get("TRACKPRINTER_ADMIN_TOKEN", "")
    return bool(expected) and secrets.compare_digest(expected, provided or "")
