from __future__ import annotations
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from app.db import db
from app.services.common import row_dict
from app.services import handshake as hs

router = APIRouter(tags=["握手轨"])


class StepIn(BaseModel):
    session_id: int
    ok: bool = True
    detail: str | None = None
    # 验收夹具专用故障注入：传 "retry_halfway" 可让重试在事务内半途失败。
    fault: str | None = None


class RetryIn(BaseModel):
    session_id: int
    ok: bool = True
    detail: str | None = None
    fault: str | None = None


def _refuse(session_id: int, code: str, message: str, **extra) -> None:
    """落拒写旁证（独立事务）后抛结构化 409；调用前须已释放主事务锁。"""
    hs.record_rejection(session_id, code, message)
    detail = {"code": code, "message": message, "session_id": session_id, **extra}
    raise HTTPException(status_code=409, detail=detail)


@router.get("/握手轨")
def list_steps():
    with db() as conn:
        return [row_dict(r) for r in conn.execute("SELECT * FROM handshake_steps ORDER BY id DESC").fetchall()]


def _open_locked_session(conn, session_id: int):
    """开 IMMEDIATE 写事务并读会话，返回 (session_row, conn)；不存在则抛 404。"""
    conn.execute("BEGIN IMMEDIATE")
    s = conn.execute("SELECT * FROM join_sessions WHERE id=?", (session_id,)).fetchone()
    if not s:
        conn.rollback()
        raise HTTPException(404, "会话不存在")
    return s


@router.post("/握手轨/推进一步")
def advance(body: StepIn):
    """通用推进一步。

    遇到 ``握手失败`` 会话时，语义完全由站规 retry_policy 决定（唯一听法）：
    同会话重试臂 → 对原失败步号落一条新 attempt 回执；
    关闸再开臂 → 拒写并留旁证，要求关闸另开。
    """
    with db() as conn:
        s = _open_locked_session(conn, body.session_id)
        status = s["status"]
        policy = hs.get_retry_policy(conn)

        if status in ("已关闸", "已回退"):
            conn.rollback()
            code = hs.CODE_SESSION_CLOSED if status == "已关闸" else hs.CODE_SESSION_ROLLED_BACK
            _refuse(
                body.session_id,
                code,
                f"会话{body.session_id}已收口（{status}），握手推进一步被拒；不得在旧会话上续握，须另开新会话",
                session_status=status,
            )
        if status == "已入网":
            conn.rollback()
            _refuse(
                body.session_id,
                hs.CODE_ALREADY_JOINED,
                f"会话{body.session_id}已入网，无需再推",
                session_status=status,
            )

        is_retry = False
        if status == "握手失败":
            target = hs.pending_failed_step(conn, body.session_id)
            if policy == hs.POLICY_CLOSE_AND_REOPEN:
                conn.rollback()
                _refuse(
                    body.session_id,
                    hs.CODE_RETRY_FORBIDDEN,
                    f"站规={hs.POLICY_CLOSE_AND_REOPEN}：会话{body.session_id}第{target}步失败后"
                    "禁止同会话再推同一步，必须关闸作废后另开新会话重握",
                    policy=policy,
                    step_no=target,
                )
            if target is None:
                conn.rollback()
                _refuse(
                    body.session_id,
                    hs.CODE_NO_FAILED_STEP,
                    f"会话{body.session_id}处于握手失败但找不到未通过的失败步，水位异常",
                    policy=policy,
                )
            is_retry = True
        elif status in ("开闸中", "握手中"):
            target = hs.next_forward_step(conn, body.session_id)
        else:
            conn.rollback()
            _refuse(
                body.session_id,
                hs.CODE_BAD_STATUS,
                f"会话{body.session_id}状态={status}，不可握手",
                session_status=status,
                policy=policy,
            )

        row = hs.perform_attempt(
            conn,
            s,
            target,
            body.ok,
            body.detail,
            is_retry=is_retry,
            fault=body.fault,
        )
        return row_dict(row)


@router.post("/握手轨/重试")
def retry_step(body: RetryIn):
    """失败回执旁「重试钮」对应的同会话重试入口。

    客户端按站规应先 GET /配网闸 读会话状态再调用；服务端在 IMMEDIATE
    事务内复核状态与站规，保证并发交错时不会丢更新/双轨续握。
    """
    with db() as conn:
        s = _open_locked_session(conn, body.session_id)
        status = s["status"]
        policy = hs.get_retry_policy(conn)

        if status in ("已关闸", "已回退"):
            conn.rollback()
            code = hs.CODE_SESSION_CLOSED if status == "已关闸" else hs.CODE_SESSION_ROLLED_BACK
            _refuse(
                body.session_id,
                code,
                f"关后再开路：旧会话{body.session_id}状态为「{status}」，拿旧会话号重试被拒；"
                "请在配网闸对新设备会话开闸后重握",
                session_status=status,
                policy=policy,
            )
        if status == "已入网":
            conn.rollback()
            _refuse(
                body.session_id,
                hs.CODE_ALREADY_JOINED,
                f"会话{body.session_id}已入网，重试无对象",
                session_status=status,
                policy=policy,
            )
        if status != "握手失败":
            conn.rollback()
            _refuse(
                body.session_id,
                hs.CODE_NO_FAILED_STEP,
                f"会话{body.session_id}当前状态为「{status}」，没有失败步可重试；"
                "请先读配网闸会话状态，仅在握手失败时重试原步",
                session_status=status,
                policy=policy,
            )

        target = hs.pending_failed_step(conn, body.session_id)
        if policy == hs.POLICY_CLOSE_AND_REOPEN:
            conn.rollback()
            _refuse(
                body.session_id,
                hs.CODE_RETRY_FORBIDDEN,
                f"站规={hs.POLICY_CLOSE_AND_REOPEN}：会话{body.session_id}第{target}步失败后"
                "不得在本会话重试，必须关闸后再开新会话",
                policy=policy,
                step_no=target,
            )
        if target is None:
            conn.rollback()
            _refuse(
                body.session_id,
                hs.CODE_NO_FAILED_STEP,
                f"会话{body.session_id}握手失败但失败步水位缺失，拒绝重试",
                policy=policy,
            )

        row = hs.perform_attempt(
            conn,
            s,
            target,
            body.ok,
            body.detail,
            is_retry=True,
            fault=body.fault,
        )
        return row_dict(row)
