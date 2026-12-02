from __future__ import annotations
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from app.db import db
from app.services.common import row_dict
from app.services.handshake import RETRY_POLICIES

router = APIRouter(tags=["配网规"])


class RulesIn(BaseModel):
    window_sec: int | None = None
    contend: str | None = None
    rollback_default: str | None = None
    rotate_policy: str | None = None
    retry_policy: str | None = None


@router.get("/配网规")
def get_rules():
    with db() as conn:
        return row_dict(conn.execute("SELECT * FROM join_rules WHERE id=1").fetchone())


@router.post("/配网规")
def set_rules(body: RulesIn):
    with db() as conn:
        cur = conn.execute("SELECT * FROM join_rules WHERE id=1").fetchone()
        window_sec = body.window_sec if body.window_sec is not None else cur["window_sec"]
        contend = body.contend or cur["contend"]
        rollback_default = body.rollback_default or cur["rollback_default"]
        rotate_policy = body.rotate_policy or cur["rotate_policy"]
        retry_policy = body.retry_policy if body.retry_policy is not None else cur["retry_policy"]
        # 站规硬钉：失败分叉只能两种听法，写入非法值直接打回，杜绝混用。
        if retry_policy not in RETRY_POLICIES:
            raise HTTPException(
                400,
                f"retry_policy 只能是 {'/'.join(RETRY_POLICIES)}，收到：{retry_policy!r}",
            )
        conn.execute(
            "UPDATE join_rules SET window_sec=?, contend=?, rollback_default=?, "
            "rotate_policy=?, retry_policy=? WHERE id=1",
            (window_sec, contend, rollback_default, rotate_policy, retry_policy),
        )
        return row_dict(conn.execute("SELECT * FROM join_rules WHERE id=1").fetchone())
