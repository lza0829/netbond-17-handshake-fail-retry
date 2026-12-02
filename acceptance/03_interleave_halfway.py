#!/usr/bin/env python3
"""03 · 夹具① 重试与关闸交错半截（可复跑）。

三层覆盖：
1. 确定性两种线性化顺序：
   - 关闸先落库 → 重试旧会话必被拒(SESSION_CLOSED)+拒写旁证，步水位不动；
   - 重试先落库（原会话原步号 attempt2 通过）→ 关闸随后收口，两条回执同会话。
2. 真并发交错：屏障后两线程同时打「重试」与「关闸」，跑 N 轮，
   每轮只允许落入两种一致世界之一，任何脏半截/丢更新/串态都判失败。
3. 半截重试回滚：故障注入 retry_halfway 让重试在事务内写一半时抛错，
   断言 HTTP 500 后六个面快照与失败判定前完全一致、直连库水位退回
   （通过水位=0、失败步仍=1、attempt 计数未被消耗），随后不带故障重试
   仍得到 attempt=2 并能走完——证明水位真的退到了失败判定前。

复跑：python3 acceptance/03_interleave_halfway.py
"""
from __future__ import annotations

import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from netbond_harness import (  # noqa: E402
    Ctx, CODE_SESSION_CLOSED, POLICY_RETRY, Report, click_retry,
    close_gate, db_readonly, fail_step, pass_step, read_session,
    register_device, rejection_rows, set_retry_policy, steps_of,
    unique_serial, verify_kind, run_script,
)

RACE_ROUNDS = 10


def full_surface_snapshot(c) -> dict:
    return {
        "sessions": c.sessions(),
        "steps": c.steps(),
        "verify": c.verify(),
        "creds": c.creds(),
        "devices": c.devices(),
    }


def run_race_round(c, rep: Report, idx: int) -> str:
    d = register_device(c, f"交错Race-{idx}", serial=unique_serial(f"NB-RACE-{idx}"))
    s = c.post("/api/配网闸/开闸", {"device_id": d["id"]})
    sid = s["id"]
    f = fail_step(c, sid, detail=f"Race{idx}·第1步失败")
    barrier = threading.Barrier(2)
    outcomes: dict[str, dict] = {}

    def do_retry():
        barrier.wait()
        status, payload = c.post_raw_status(
            "/api/握手轨/重试", {"session_id": sid, "ok": True, "detail": f"Race{idx}重试"})
        code = None
        detail = payload.get("detail") if isinstance(payload, dict) else None
        if isinstance(detail, dict):
            code = detail.get("code")
            data = None
        else:
            data = payload
        outcomes["retry"] = {"status": status, "code": code, "receipt": data if status == 200 else None,
                             "payload": payload}

    def do_close():
        barrier.wait()
        try:
            data = c.post(f"/api/配网闸/{sid}/关闸", {})
            outcomes["close"] = {"status": 200, "row": data}
        except Exception as e:  # noqa: BLE001
            outcomes["close"] = {"status": getattr(e, "status", -1), "error": str(e)}

    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = [pool.submit(do_retry), pool.submit(do_close)]
        for fut in futs:
            fut.result(timeout=60)

    rc = outcomes["retry"]
    cc = outcomes["close"]
    final_s = read_session(c, sid)
    rows = steps_of(c, sid)
    name_pref = f"Race#{idx} 会话{sid}"

    rep.check(cc["status"] == 200, f"{name_pref}·关闸请求最终成功（status={cc['status']}）",
              evidence=cc)

    if rc["status"] == 200:
        # 线性化世界 W1：重试事务先提交（步1 attempt2 通过），关闸随后收口。
        receipt = rc["receipt"] or {}
        rep.check(receipt.get("session_id") == sid and receipt.get("step_no") == 1
                  and receipt.get("attempt") == 2 and receipt.get("result") == "通过",
                  f"{name_pref}·W1重试先落库：原会话原步1 attempt2 通过", evidence=receipt)
        rep.check(final_s["status"] == "已关闸", f"{name_pref}·W1最终态=已关闸（关闸收口在后）",
                  evidence=final_s)
        rep.check(len(rows) == 2
                  and {(r["step_no"], r["result"], r.get("attempt")) for r in rows}
                  == {(1, "失败", 1), (1, "通过", 2)},
                  f"{name_pref}·W1步表恰为 败(attempt1)+重试通过(attempt2)，无脏半截",
                  evidence=[(r["id"], r["step_no"], r["result"], r.get("attempt")) for r in rows])
        rep.check(rejection_rows(c, sid) == [], f"{name_pref}·W1无拒写旁证")
        outcome = "retry_first_then_close"
    else:
        # 线性化世界 W2：关闸事务先提交，重试在 IMMEDIATE 锁后读到已关闸 → 拒写留证。
        rep.check(rc["status"] == 409 and rc["code"] == CODE_SESSION_CLOSED,
                  f"{name_pref}·W2关闸先落库：重试被拒 409 SESSION_CLOSED（got {rc['status']}/{rc['code']}）",
                  evidence=rc["payload"])
        rep.check(final_s["status"] == "已关闸", f"{name_pref}·W2最终态=已关闸", evidence=final_s)
        rep.check(len(rows) == 1 and rows[0]["id"] == f["id"] and rows[0]["result"] == "失败",
                  f"{name_pref}·W2步表只有原失败回执，重试未落任何行",
                  evidence=[(r["id"], r["step_no"], r["result"]) for r in rows])
        rej = rejection_rows(c, sid, CODE_SESSION_CLOSED)
        rep.check(len(rej) >= 1, f"{name_pref}·W2核读廊翻出 SESSION_CLOSED 拒写旁证",
                  evidence=[{"id": r["id"], "projection": r["projection"]} for r in rej])
        outcome = "close_first_then_retry_rejected"

    # 通用脏态扫描：任何一轮都不允许出现非法步号/结果或悬挂投影。
    rep.check(all(int(r["step_no"]) >= 1 and r["result"] in ("通过", "失败") for r in rows),
              f"{name_pref}·无脏步行（步号/结果合法）")
    vrows = [r for r in c.verify() if int(r["ref_id"]) == sid]
    rep.check(all(r.get("projection") for r in vrows), f"{name_pref}·核读廊投影无空行")
    return outcome


def run(ctx: Ctx) -> int:
    c = ctx.client
    rep: Report = ctx.report
    set_retry_policy(c, POLICY_RETRY)

    # ---------- 1. 确定性顺序 A：关闸先，重试后 ----------
    rep.section("1A · 确定性交错：先关闸 → 旧会话重试必拒 + 旁证 + 水位不动")
    d1 = register_device(c, "交错序A", serial=unique_serial("NB-ILK-A"))
    s1 = c.post("/api/配网闸/开闸", {"device_id": d1["id"]})
    sid1 = s1["id"]
    f1 = fail_step(c, sid1, detail="序A·步1失败")
    closed1 = close_gate(c, sid1)
    rep.check(closed1["status"] == "已关闸", f"序A 会话{sid1} 关闸成功", evidence=closed1)
    st, payload = c.post_raw_status("/api/握手轨/重试", {"session_id": sid1, "ok": True})
    code1 = (payload.get("detail") or {}).get("code") if isinstance(payload, dict) else None
    rep.check(st == 409 and code1 == CODE_SESSION_CLOSED,
              f"序A 关后重试旧会话被拒（{st}/{code1}）", evidence=payload)
    rep.check(len(steps_of(c, sid1)) == 1, "序A 水位仍停在失败步1（无重试行）")
    rep.check(len(rejection_rows(c, sid1, CODE_SESSION_CLOSED)) >= 1, "序A 拒写旁证已落核读廊")

    # ---------- 1B. 确定性顺序 B：重试先，关闸后 ----------
    rep.section("1B · 确定性交错：先重试成功（原步号）→ 关闸收口")
    d2 = register_device(c, "交错序B", serial=unique_serial("NB-ILK-B"))
    s2 = c.post("/api/配网闸/开闸", {"device_id": d2["id"]})
    sid2 = s2["id"]
    fail_step(c, sid2, detail="序B·步1失败")
    r2 = click_retry(c, sid2, ok=True, detail="序B·重试先落库")
    rep.check(r2["session_id"] == sid2 and r2["step_no"] == 1 and r2.get("attempt") == 2,
              f"序B 重试先落库：{sid2} 原步1 attempt2 通过", evidence=r2)
    closed2 = close_gate(c, sid2)
    rep.check(closed2["status"] == "已关闸", f"序B 重试后关闸收口成功 会话{sid2}", evidence=closed2)
    rows2 = steps_of(c, sid2)
    rep.check(len(rows2) == 2 and any(r["result"] == "通过" and r["step_no"] == 1 for r in rows2),
              "序B 两条回执同挂原会话原步1（失败+重试通过）", evidence=[(r["id"], r["result"]) for r in rows2])
    rep.check(rejection_rows(c, sid2) == [], "序B 无拒写（重试合法先赢）")

    # ---------- 2. 真并发 race ----------
    rep.section(f"2 · 真并发交错：屏障同时发重试与关闸 × {RACE_ROUNDS} 轮")
    distribution: dict[str, int] = {}
    outcomes_detail = []
    for i in range(1, RACE_ROUNDS + 1):
        outcome = run_race_round(c, rep, i)
        distribution[outcome] = distribution.get(outcome, 0) + 1
        outcomes_detail.append(outcome)
    rep.attach("race_distribution", distribution)
    rep.attach("race_outcomes", outcomes_detail)
    rep.check(sum(distribution.values()) == RACE_ROUNDS,
              f"全部 {RACE_ROUNDS} 轮都落入合法线性化世界，分布={distribution}")
    print(f"[race] 线性化分布：{json.dumps(distribution, ensure_ascii=False)}")

    # ---------- 3. 半截重试回滚 ----------
    rep.section("3 · 半截重试失败 → 水位退回失败判定前（故障注入 + 六面快照 + 直连库）")
    d3 = register_device(c, "半截回滚", serial=unique_serial("NB-ROLLBACK"))
    s3 = c.post("/api/配网闸/开闸", {"device_id": d3["id"]})
    sid3 = s3["id"]
    f3 = fail_step(c, sid3, detail="回滚·第1步失败（失败判定点）")
    before = full_surface_snapshot(c)
    db_before = None
    if ctx.db_path is not None:
        db_before = db_readonly(ctx.db_path,
            "SELECT status, detail FROM join_sessions WHERE id=?", (sid3,))
        w_before = db_readonly(ctx.db_path,
            "SELECT COALESCE(MAX(step_no),0) AS w FROM handshake_steps "
            "WHERE session_id=? AND result='通过'", (sid3,))
        cnt_before = db_readonly(ctx.db_path,
            "SELECT COUNT(*) AS c FROM handshake_steps WHERE session_id=?", (sid3,))
        rep.check(w_before[0]["w"] == 0 and cnt_before[0]["c"] == 1,
                  f"回滚前直连库水位：通过水位={w_before[0]['w']}、回执数={cnt_before[0]['c']}（失败步1）",
                  evidence=db_before)

    # 带故障的半截重试：事务内写了回执/更新后抛错 → 期望 500。
    st_fault, payload_fault = c.post_raw_status(
        "/api/握手轨/重试", {"session_id": sid3, "ok": True, "fault": "retry_halfway",
                            "detail": "注入半截失败"})
    rep.check(st_fault == 500, f"故障注入请求返回 500（实际 {st_fault}）", evidence=payload_fault)

    after = full_surface_snapshot(c)
    rep.check(before == after,
              "半截失败后五个读面（配网闸/握手轨/核读廊/凭证匣/待入网册）快照与失败判定前逐行一致",
              detail="快照差异见 evidence",
              evidence={
                  "sessions_equal": before["sessions"] == after["sessions"],
                  "steps_equal": before["steps"] == after["steps"],
                  "verify_equal": before["verify"] == after["verify"],
                  "creds_equal": before["creds"] == after["creds"],
                  "devices_equal": before["devices"] == after["devices"],
              })

    s3_after = read_session(c, sid3)
    rep.check(s3_after["status"] == "握手失败" and s3_after.get("detail") == "第1步失败",
              f"回滚后会话{sid3}仍为握手失败、闸明细回到失败判定水位「第1步失败」，实际 detail={s3_after.get('detail')}",
              evidence=s3_after)
    rows3 = steps_of(c, sid3)
    rep.check(len(rows3) == 1 and rows3[0]["id"] == f3["id"] and rows3[0].get("attempt") == 1,
              "回滚后握手轨只剩原失败回执（半截 attempt 行被回滚，计数未消耗）",
              evidence=[(r["id"], r["step_no"], r["result"], r.get("attempt")) for r in rows3])
    frows3 = [r for r in verify_kind(c, "握手失败", sid3)]
    rep.check(len(frows3) == 1 and frows3[0]["projection"].find(f"回执#{f3['id']}") >= 0,
              "回滚后核读廊只有原失败行，无半截重试投影", evidence=frows3)

    if ctx.db_path is not None:
        db_sess = db_readonly(ctx.db_path,
            "SELECT status, detail FROM join_sessions WHERE id=?", (sid3,))
        w_after = db_readonly(ctx.db_path,
            "SELECT COALESCE(MAX(step_no),0) AS w FROM handshake_steps "
            "WHERE session_id=? AND result='通过'", (sid3,))
        cnt_after = db_readonly(ctx.db_path,
            "SELECT COUNT(*) AS c, COALESCE(MAX(attempt),0) AS max_attempt "
            "FROM handshake_steps WHERE session_id=?", (sid3,))
        integ = db_readonly(ctx.db_path, "PRAGMA integrity_check")
        rep.check(db_sess == db_before, "直连库会话行与失败判定前一致", evidence={"before": db_before, "after": db_sess})
        rep.check(w_after[0]["w"] == 0 and cnt_after[0]["c"] == 1 and cnt_after[0]["max_attempt"] == 1,
                  f"直连库水位退回：通过水位={w_after[0]['w']}、行数={cnt_after[0]['c']}、max_attempt={cnt_after[0]['max_attempt']}",
                  evidence=cnt_after)
        rep.check(integ and integ[0].get("integrity_check") == "ok",
                  "SQLite integrity_check=ok（回滚无库损坏）", evidence=integ)

    # 回滚后轨道可继续：不带故障重试 → attempt 必须仍是 2（而非 3），随后走完。
    r3 = click_retry(c, sid3, ok=True, detail="回滚后正式重试通过")
    rep.check(r3["result"] == "通过" and r3["step_no"] == 1 and r3.get("attempt") == 2,
              f"回滚后重试落在原步1且 attempt=2（证明半截计数已随事务回滚），回执#{r3['id']}",
              evidence=r3)
    pass_step(c, sid3, "回滚后第2步")
    pass_step(c, sid3, "回滚后第3步")
    s3_done = read_session(c, sid3)
    rep.check(s3_done["status"] == "已入网",
              f"水位退回后同会话{sid3}可继续并走完三步入网（重试轨未被半截失败卡死）",
              evidence=s3_done)

    rep.attach("interleave_summary", {
        "race_rounds": RACE_ROUNDS, "race_distribution": distribution,
        "rollback_session": sid3, "rollback_recovered_final": s3_done["status"],
    })
    return rep.failed


if __name__ == "__main__":
    sys.exit(run_script(run, "03_interleave_halfway"))
