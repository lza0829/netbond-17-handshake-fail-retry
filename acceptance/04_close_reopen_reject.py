#!/usr/bin/env python3
"""04 · 外写夹具②：关后再开路 —— 拿旧会话号再推必须被拒并留下拒写旁证（可复跑）。

严格只走「关闸再开」臂，不与同会话失败重试混账：

  配网规现读=关闸再开
  → 待入网册登记设备 → 配网闸开旧会话 S_old
  → 凭证匣给 S_old 下发旧证（随后核对旧证始终挂旧会话）
  → 握手轨制造第1步失败回执（带原会话号/原步号）
  → 配网闸现读=握手失败 + 核读廊失败行互证（不只看失败色）
  → 用「重试钮」入口拿 S_old 再推 → 409 RETRY_FORBIDDEN_CLOSE_REOPEN + 拒写旁证
  → 用「通用推进一步」入口拿 S_old 再推 → 同样 409 + 拒写旁证（一种听法）
  → 配网闸关闸 S_old=已关闸（核读廊关闸行）
  → 关后再拿 S_old 走两个入口 → 409 SESSION_CLOSED + 拒写旁证
  → 为同设备开新会话 S_new 并走完三步 → S_new 已入网、设备已入网
  → 终判：S_old 永远已关闸、零通过步；旧证仍挂 S_old 未挪挂 S_new；
          核读廊拒写旁证可按 ref_id=S_old 逐条翻出。

复跑：python3 acceptance/04_close_reopen_reject.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from netbond_harness import (  # noqa: E402
    Ctx, CODE_RETRY_FORBIDDEN, CODE_SESSION_CLOSED, POLICY_CLOSE,
    Report, close_gate, corroborate_failure, expect_refused, fail_step,
    pass_step, read_session, register_device, rejection_rows,
    set_retry_policy, steps_of, unique_serial, verify_kind, run_script,
)


def run(ctx: Ctx) -> int:
    c = ctx.client
    rep: Report = ctx.report
    evidence: dict = {}

    rep.section("1. 配网规现读：钉死关闸再开（分叉唯一听法）")
    rules = set_retry_policy(c, POLICY_CLOSE)
    rep.check(rules["retry_policy"] == POLICY_CLOSE, "GET /配网规 现读 retry_policy=关闸再开",
              evidence=rules)
    evidence["rules_after_set"] = rules

    rep.section("2. 待入网册登记 + 配网闸开旧会话 + 凭证匣挂旧证")
    dev = register_device(c, "夹具②-旧会话拒推", serial=unique_serial("NB-FIX2"))
    rep.check(dev["join_state"] == "待入网", f"设备#{dev['id']} 登记入待入网册", evidence=dev)
    s_old = c.post("/api/配网闸/开闸", {"device_id": dev["id"]})
    sid_old = s_old["id"]
    rep.check(s_old["status"] == "开闸中", f"旧会话 S_old=#{sid_old} 开闸", evidence=s_old)

    cred_old = c.post("/api/凭证匣/下发",
                      {"device_id": dev["id"], "session_id": sid_old, "ssid": "home-edge-fixture2"})
    rep.check(cred_old["session_id"] == sid_old and cred_old["status"] == "有效",
              f"旧凭证#{cred_old['id']} 下发并挂旧会话{sid_old}", evidence=cred_old)
    evidence["old_credential"] = cred_old

    rep.section("3. 制造一步失败：失败回执 + 配网闸现读 + 核读廊失败行 三面互证")
    f = fail_step(c, sid_old, detail="夹具②·旧会话第1步失败")
    rep.check(f["session_id"] == sid_old and f["step_no"] == 1 and f["result"] == "失败",
              f"失败回执#{f['id']} 带原会话号{sid_old}与原步号1", evidence=f)
    corroborate_failure(rep, c, sid_old, f, "夹具②")
    rules_again = c.rules()
    rep.check(rules_again["retry_policy"] == POLICY_CLOSE,
              "失败后再次现读配网规，站规未被任何操作改写", evidence=rules_again)

    rep.section("4. 失败态下旧会话再推：两个入口都必须拒写并留旁证")
    e1 = expect_refused(
        rep,
        lambda: c.post("/api/握手轨/重试", {"session_id": sid_old, "ok": True,
                                            "detail": "夹具②·重试钮旧会话再推"}),
        CODE_RETRY_FORBIDDEN, "重试钮入口：旧会话失败态再推 → 409 RETRY_FORBIDDEN",
        session_id=sid_old,
    )
    if e1:
        rep.check(e1.detail_obj.get("step_no") == 1, "拒写回带原步号=1", evidence=e1.detail_obj)

    e2 = expect_refused(
        rep,
        lambda: c.post("/api/握手轨/推进一步", {"session_id": sid_old, "ok": True}),
        CODE_RETRY_FORBIDDEN, "通用推进入口：同一旧会话同样 409（站规一种听法）",
        session_id=sid_old,
    )
    rej_failed = rejection_rows(c, sid_old, CODE_RETRY_FORBIDDEN)
    rep.check(len(rej_failed) >= 2,
              f"核读廊翻出 {len(rej_failed)} 条 RETRY_FORBIDDEN 拒写旁证（≥2 个入口）",
              evidence=rej_failed)
    rep.check(all(POLICY_CLOSE in (r["projection"] or "") for r in rej_failed),
              "每条拒写旁证投影都写明站规=关闸再开")
    rep.check(len(steps_of(c, sid_old)) == 1, "拒写未落任何握手回执（步表仍只有失败行）")
    evidence["rejections_while_failed"] = rej_failed

    rep.section("5. 配网闸关闸作废旧会话")
    closed = close_gate(c, sid_old)
    rep.check(closed["status"] == "已关闸" and bool(closed.get("closed_at")),
              f"旧会话{sid_old} 关闸 → 已关闸", evidence=closed)
    gate_rows = verify_kind(c, "关闸", sid_old)
    rep.check(len(gate_rows) == 1, "核读廊有关闸行旁证", evidence=gate_rows)

    rep.section("6. 关后拿旧会话号再推：必须拒 SESSION_CLOSED 并继续留拒写旁证")
    expect_refused(rep,
                   lambda: c.post("/api/握手轨/重试", {"session_id": sid_old, "ok": True}),
                   CODE_SESSION_CLOSED, "关后·重试入口旧会话号再推 → 409 SESSION_CLOSED",
                   session_id=sid_old)
    expect_refused(rep,
                   lambda: c.post("/api/握手轨/推进一步", {"session_id": sid_old, "ok": True}),
                   CODE_SESSION_CLOSED, "关后·推进入口旧会话号再推 → 409 SESSION_CLOSED",
                   session_id=sid_old)
    rej_closed = rejection_rows(c, sid_old, CODE_SESSION_CLOSED)
    rep.check(len(rej_closed) >= 2,
              f"核读廊翻出 {len(rej_closed)} 条 SESSION_CLOSED 拒写旁证", evidence=rej_closed)
    all_rej = rejection_rows(c, sid_old)
    rep.check(len(all_rej) >= 4,
              f"旧会话{sid_old} 拒写旁证合计 {len(all_rej)} 条（失败态2+关后2），可逐条复核",
              evidence=[{"id": r["id"], "kind": r["kind"], "projection": r["projection"]}
                        for r in all_rej])
    evidence["rejections_after_close"] = rej_closed

    rep.section("7. 另开新会话重握（新会话号），旧轨不得续握")
    s_new = c.post("/api/配网闸/开闸", {"device_id": dev["id"]})
    sid_new = s_new["id"]
    rep.check(sid_new != sid_old and sid_new > sid_old and s_new["status"] == "开闸中",
              f"为设备{dev['id']}另开新会话 {sid_new}（旧={sid_old}）", evidence=s_new)
    for i in (1, 2, 3):
        r = pass_step(c, sid_new, f"夹具②·新会话第{i}步")
        rep.check(r["session_id"] == sid_new and r["step_no"] == i and r["result"] == "通过",
                  f"新会话{sid_new} 第{i}步通过", evidence=r)
    s_new_done = read_session(c, sid_new)
    dev_now = next(d for d in c.devices() if int(d["id"]) == int(dev["id"]))
    rep.check(s_new_done["status"] == "已入网" and dev_now["join_state"] == "已入网",
              f"新会话{sid_new} 已入网；待入网册设备{dev['id']}=已入网",
              evidence=[s_new_done, dev_now])

    rep.section("8. 终判：旧会话从未握过 + 旧证不挪挂 + 两路会话号同屏可分")
    s_old_final = read_session(c, sid_old)
    old_rows = steps_of(c, sid_old)
    old_passes = [r for r in old_rows if r["result"] == "通过"]
    rep.check(s_old_final["status"] == "已关闸", f"旧会话{sid_old} 终态=已关闸", evidence=s_old_final)
    rep.check(not old_passes and len(old_rows) == 1 and old_rows[0]["id"] == f["id"],
              "旧会话上没有任何通过步/重试行——关后再开路不得在旧会话上握过",
              evidence=old_rows)
    cred_old_now = next(x for x in c.creds() if int(x["id"]) == int(cred_old["id"]))
    rep.check(int(cred_old_now["session_id"]) == sid_old,
              f"旧凭证#{cred_old['id']} 仍挂旧会话{sid_old}（未随新开迁移；用证另题，此处只证不混账）",
              evidence=cred_old_now)
    new_cred_on_old = [x for x in c.creds() if int(x.get("session_id") or 0) == sid_old
                       and int(x["id"]) != int(cred_old["id"])]
    rep.check(new_cred_on_old == [], "旧会话下没有新增凭证（新轨用证不在本夹具范围）")

    gate = {int(s["id"]): s for s in c.sessions()}
    rep.check(sid_old in gate and sid_new in gate and gate[sid_old]["status"] == "已关闸"
              and gate[sid_new]["status"] == "已入网",
              "配网闸同屏：旧号已关闸 / 新号已入网，会话号与状态一屏分清",
              evidence={"old": gate[sid_old], "new": gate[sid_new]})
    rep.attach("fixture_close_reopen_evidence", {
        "device_id": dev["id"], "old_session_id": sid_old, "new_session_id": sid_new,
        "failure_receipt_id": f["id"], "old_credential_id": cred_old["id"],
        "rejection_rows": all_rej,
        "old_final_status": s_old_final["status"],
        "new_final_status": s_new_done["status"],
    })
    print("\n[夹具②] 拒写旁证清单：")
    for r in all_rej:
        print(f"  核读廊#{r['id']} ref={r['ref_id']} {r['projection']}")
    print("\n[夹具②] 证据 JSON：")
    print(json.dumps(rep.artifacts["fixture_close_reopen_evidence"], ensure_ascii=False, indent=2))
    return rep.failed


if __name__ == "__main__":
    sys.exit(run_script(run, "04_close_reopen_reject"))
