"""握手轨失败重试分叉的领域核心。

站规硬钉（join_rules.retry_policy）只允许两种听法：

- ``同会话重试``：某一步回执失败后，本会话仍可再推「同一个步号」；
  重试回执带原会话号 + 原步号，attempt 挂在 (session_id, step_no) 上，
  重试计数怎么挂由本实现自定（这里用 attempt 序号）。
- ``关闸再开``：失败即本会话收口，同会话再推同一步一律拒写，
  必须关闸后另开新会话；拿旧会话号再推必须被拒并在核读廊留拒写旁证。

所有状态推进都在调用方开启的 ``BEGIN IMMEDIATE`` 事务内完成，
任一步失败整体回滚，会话/步号水位退到本次判定前。
"""
from __future__ import annotations

import sqlite3

from app.db import db
from app.services.common import now_iso

STEP_TOTAL = 3

POLICY_RETRY_IN_PLACE = "同会话重试"
POLICY_CLOSE_AND_REOPEN = "关闸再开"
RETRY_POLICIES = (POLICY_RETRY_IN_PLACE, POLICY_CLOSE_AND_REOPEN)

# 拒写/失败码，供夹具与前端机器复核（不只看失败色）。
CODE_RETRY_FORBIDDEN = "RETRY_FORBIDDEN_CLOSE_REOPEN"
CODE_SESSION_CLOSED = "SESSION_CLOSED"
CODE_SESSION_ROLLED_BACK = "SESSION_ROLLED_BACK"
CODE_ALREADY_JOINED = "ALREADY_JOINED"
CODE_NO_FAILED_STEP = "NO_FAILED_STEP"
CODE_BAD_STATUS = "BAD_SESSION_STATUS"
CODE_NOT_FOUND = "SESSION_NOT_FOUND"


def get_retry_policy(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT retry_policy FROM join_rules WHERE id=1").fetchone()
    policy = row["retry_policy"] if row and row["retry_policy"] else POLICY_RETRY_IN_PLACE
    if policy not in RETRY_POLICIES:
        # 配网规写入侧已校验；读到非法值时按最保守的关闸再开处理，绝不混听。
        return POLICY_CLOSE_AND_REOPEN
    return policy


def passed_watermark(conn: sqlite3.Connection, session_id: int) -> int:
    """失败判定前水位：已通过的最大 canonical 步号（通过步连续成前缀）。"""
    return conn.execute(
        "SELECT COALESCE(MAX(step_no), 0) AS w FROM handshake_steps "
        "WHERE session_id=? AND result='通过'",
        (session_id,),
    ).fetchone()["w"]


def pending_failed_step(conn: sqlite3.Connection, session_id: int) -> int | None:
    """当前阻塞步：仍有失败回执、且高于已通过水位的那个原步号。"""
    row = conn.execute(
        """
        SELECT step_no FROM handshake_steps
        WHERE session_id=? AND result='失败'
          AND step_no > COALESCE((
              SELECT MAX(step_no) FROM handshake_steps
              WHERE session_id=? AND result='通过'
          ), 0)
        ORDER BY id DESC LIMIT 1
        """,
        (session_id, session_id),
    ).fetchone()
    return int(row["step_no"]) if row else None


def next_forward_step(conn: sqlite3.Connection, session_id: int) -> int:
    """健康推进时的下一个 canonical 步号。"""
    return passed_watermark(conn, session_id) + 1


def record_rejection(session_id: int, code: str, message: str) -> None:
    """把拒写旁证独立提交到核读廊。

    必须在主事务回滚/释放锁之后调用：``db()`` 上下文在异常时会回滚，
    若在同一事务里先写旁证再抛 HTTPException，旁证会被一起回滚。
    """
    with db() as conn:
        conn.execute(
            "INSERT INTO verify_proj(kind, ref_id, projection, at) VALUES (?,?,?,?)",
            ("拒写", session_id, f"[{code}] {message}", now_iso()),
        )


def _upsert_lamp_lit(conn: sqlite3.Connection, device_id: int, at: str) -> None:
    lamp = conn.execute("SELECT id FROM online_lamps WHERE device_id=?", (device_id,)).fetchone()
    if lamp:
        conn.execute(
            "UPDATE online_lamps SET lamp='亮', updated_at=? WHERE device_id=?",
            (at, device_id),
        )
    else:
        conn.execute(
            "INSERT INTO online_lamps(device_id, lamp, updated_at) VALUES (?,?,?)",
            (device_id, "亮", at),
        )


def perform_attempt(
    conn: sqlite3.Connection,
    session: sqlite3.Row,
    target_step: int,
    ok: bool,
    detail: str | None,
    *,
    is_retry: bool,
    fault: str | None = None,
) -> sqlite3.Row:
    """在已持 IMMEDIATE 锁的事务内落一条步回执并推进会话/投影。

    重试与首推共用同一 canonical 步号空间：同一 (session, step_no)
    的第 N 条回执 ``attempt=N``，重试行带 ``retry_of_step=原步号``。
    """
    sid = int(session["id"])
    device_id = int(session["device_id"])
    at = now_iso()
    prev_attempts = conn.execute(
        "SELECT COUNT(*) AS c FROM handshake_steps WHERE session_id=? AND step_no=?",
        (sid, target_step),
    ).fetchone()["c"]
    attempt = int(prev_attempts) + 1
    result = "通过" if ok else "失败"

    cur = conn.execute(
        "INSERT INTO handshake_steps"
        "(session_id, step_no, result, at, detail, attempt, retry_of_step) "
        "VALUES (?,?,?,?,?,?,?)",
        (
            sid,
            target_step,
            result,
            at,
            detail or ("同会话重试" if is_retry else ""),
            attempt,
            target_step if attempt > 1 else None,
        ),
    )
    receipt_id = int(cur.lastrowid)

    # 测试故障注入：模拟「重试做到一半失败」。异常向上穿透 db() 上下文，
    # 本次事务的 INSERT/UPDATE/投影全部回滚，水位回到调用前。
    if fault == "retry_halfway":
        raise RuntimeError("注入故障：重试半截失败（retry_halfway），事务应整体回滚")

    if not ok:
        if attempt == 1:
            session_detail = f"第{target_step}步失败"
        else:
            session_detail = f"第{target_step}步第{attempt}次尝试失败（同会话）"
        conn.execute(
            "UPDATE join_sessions SET status='握手失败', detail=? WHERE id=?",
            (session_detail, sid),
        )
        conn.execute(
            "INSERT INTO verify_proj(kind, ref_id, projection, at) VALUES (?,?,?,?)",
            (
                "握手失败",
                sid,
                f"会话{sid}·原步{target_step}·失败回执#{receipt_id}·第{attempt}次尝试·{result}",
                at,
            ),
        )
    elif target_step >= STEP_TOTAL:
        # 三步走完：会话入网、设备入册、灯亮、核读廊留痕。
        conn.execute(
            "UPDATE join_sessions SET status='已入网', closed_at=?, detail=? WHERE id=?",
            (at, f"握手满{STEP_TOTAL}步", sid),
        )
        conn.execute(
            "UPDATE devices SET join_state='已入网' WHERE id=?",
            (device_id,),
        )
        _upsert_lamp_lit(conn, device_id, at)
        conn.execute(
            "INSERT INTO verify_proj(kind, ref_id, projection, at) VALUES (?,?,?,?)",
            ("在线", device_id, f"亮·握手满步·会话{sid}", at),
        )
        conn.execute(
            "INSERT INTO verify_proj(kind, ref_id, projection, at) VALUES (?,?,?,?)",
            (
                "握手完成",
                sid,
                f"会话{sid}·第{target_step}步通过回执#{receipt_id}·第{attempt}次尝试·满{STEP_TOTAL}步",
                at,
            ),
        )
    else:
        if attempt > 1:
            session_detail = f"第{target_step}步第{attempt}次尝试通过（同会话重试）"
            conn.execute(
                "INSERT INTO verify_proj(kind, ref_id, projection, at) VALUES (?,?,?,?)",
                (
                    "握手重试",
                    sid,
                    f"会话{sid}·原步{target_step}·重试通过回执#{receipt_id}·第{attempt}次尝试",
                    at,
                ),
            )
        else:
            session_detail = f"已至第{target_step}步"
        conn.execute(
            "UPDATE join_sessions SET status='握手中', detail=? WHERE id=?",
            (session_detail, sid),
        )

    return conn.execute(
        "SELECT * FROM handshake_steps WHERE id=?", (receipt_id,)
    ).fetchone()
