from __future__ import annotations
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from app.db import db
from app.services.common import now_iso, row_dict

router = APIRouter(tags=["配网闸"])


class OpenIn(BaseModel):
    device_id: int
    window_sec: int | None = None


@router.get("/配网闸")
def list_sessions():
    with db() as conn:
        rows = conn.execute("SELECT * FROM join_sessions ORDER BY id DESC").fetchall()
        return [row_dict(r) for r in rows]


@router.post("/配网闸/开闸")
def open_session(body: OpenIn):
    with db() as conn:
        # IMMEDIATE 串行化「查互斥 → 插入」，避免并发开闸产生双会话。
        conn.execute("BEGIN IMMEDIATE")
        d = conn.execute("SELECT * FROM devices WHERE id=?", (body.device_id,)).fetchone()
        if not d:
            conn.rollback()
            raise HTTPException(404, "设备不存在")
        if d["join_state"] == "已撤":
            conn.rollback()
            raise HTTPException(409, "已撤设备不可开闸")
        rules = conn.execute("SELECT * FROM join_rules WHERE id=1").fetchone()
        contend = rules["contend"] if rules else "互斥拒开"
        existing = conn.execute(
            "SELECT id FROM join_sessions WHERE device_id=? AND status IN ('开闸中','握手中')",
            (body.device_id,),
        ).fetchone()
        if existing and contend == "互斥拒开":
            conn.rollback()
            raise HTTPException(409, "已有开闸会话，互斥拒开")
        win = body.window_sec or (rules["window_sec"] if rules else 120)
        cur = conn.execute(
            "INSERT INTO join_sessions(device_id, status, window_sec, opened_at, detail) VALUES (?,?,?,?,?)",
            (body.device_id, "开闸中", win, now_iso(), "配网窗已开"),
        )
        sid = cur.lastrowid
        conn.execute(
            "INSERT INTO verify_proj(kind, ref_id, projection, at) VALUES (?,?,?,?)",
            ("会话", sid, f"开闸中·窗{win}s·设备{body.device_id}", now_iso()),
        )
        return row_dict(conn.execute("SELECT * FROM join_sessions WHERE id=?", (sid,)).fetchone())


@router.post("/配网闸/{session_id}/关闸")
def close_session(session_id: int):
    with db() as conn:
        # 与握手轨重试走同一把写锁：交错并发时只有一个线性化结果，
        # 不会出现「重试已落库又被旧关闸覆盖」或反向丢更新。
        conn.execute("BEGIN IMMEDIATE")
        s = conn.execute("SELECT * FROM join_sessions WHERE id=?", (session_id,)).fetchone()
        if not s:
            conn.rollback()
            raise HTTPException(404, "会话不存在")
        if s["status"] in ("已关闸", "已回退"):
            conn.rollback()
            raise HTTPException(409, "会话已收口")
        at = now_iso()
        conn.execute(
            "UPDATE join_sessions SET status='已关闸', closed_at=? WHERE id=?",
            (at, session_id),
        )
        conn.execute(
            "INSERT INTO verify_proj(kind, ref_id, projection, at) VALUES (?,?,?,?)",
            ("关闸", session_id, f"会话{session_id}关闸作废（收口前状态={s['status']}）", at),
        )
        return row_dict(conn.execute("SELECT * FROM join_sessions WHERE id=?", (session_id,)).fetchone())
