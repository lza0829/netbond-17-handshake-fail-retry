#!/usr/bin/env python3
"""05 · 外写夹具③ 同会话重试路：连续两次同步失败仍停本会话（可复跑）。

场景序列（站规=同会话重试）：
  开会话 S → 第1步回执失败（原始失败，attempt1）
  → 失败后【立刻】重试，回执同步返回失败（重试连续失败①，attempt2，同 S 同步1）
  → 再重试一次仍同步失败（重试连续失败②，attempt3，同 S 同步1）
  → 关键判定点：此时会话号仍是 S、配网闸状态仍是「握手失败」且本会话仍可重试，
    设备未被关闸/未另开新会话，核读廊有三条失败行互证，无拒写行。
  → 失败后先做旁路操作（拨灯=闪 + 翻凭证匣/待入网册/核读廊/配网规）
  → 再重试成功：回执必须带原会话号 S 与原步号 1（attempt4），不丢号
  → 凭证匣给 S 下发凭证 → 推进第2/3步 → S 已入网、待入网册设备已入网、灯亮。

复跑：python3 acceptance/05_retry_double_fail.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from netbond_harness import (  # noqa: E402
    Ctx, POLICY_RETRY, Report, click_retry, corroborate_failure,
    fail_step, pass_step, read_session, register_device, rejection_rows,
    set_retry_policy, steps_of, unique_serial, verify_kind, run_script,
)


def run(ctx: Ctx) -> int:
    c = ctx.client
    rep: Report = ctx.report

    rep.section("1. 站规钉死同会话重试 + 登记设备 + 开闸")
    rules = set_retry_policy(c, POLICY_RETRY)
    rep.check(rules["retry_policy"] == POLICY_RETRY, "配网规现读=同会话重试", evidence=rules)
    dev = register_device(c, "夹具③-连失败", serial=unique_serial("NB-FIX3"))
    s = c.post("/api/配网闸/开闸", {"device_id": dev["id"]})
    sid = s["id"]
    rep.check(s["status"] == "开闸中", f"会话 S=#{sid} 开闸", evidence=s)

    rep.section("2. 制造第1步失败（失败判定点 / 水位=步0）")
    f0 = fail_step(c, sid, detail="夹具③·原始第1步失败")
    corroborate_failure(rep, c, sid, f0, "夹具③原始失败")
    rep.check(f0["session_id"] == sid and f0["step_no"] == 1 and f0.get("attempt") == 1,
              "原始失败回执带原会话号与原步号1", evidence=f0)

    rep.section("3. 失败后立刻重试 —— 第1次重试同步失败（连续失败①）")
    r1 = click_retry(c, sid, ok=False, detail="夹具③·重试1仍同步失败")
    rep.check(
        r1.get("result") == "失败" and r1["session_id"] == sid
        and r1["step_no"] == 1 and r1.get("attempt") == 2
        and r1.get("retry_of_step") == 1,
        "重试①失败回执：仍挂原会话S、原步号1、attempt=2（没有跳成步2/新会话）",
        evidence=r1,
    )
    s_after_r1 = read_session(c, sid)
    rep.check(s_after_r1["status"] == "握手失败",
              f"重试①失败后配网闸会话{sid}仍=握手失败（未收口）", evidence=s_after_r1)

    rep.section("4. 第2次重试仍同步失败（连续两次重试失败）—— 核心终态")
    r2 = click_retry(c, sid, ok=False, detail="夹具③·重试2仍同步失败")
    rep.check(
        r2.get("result") == "失败" and r2["session_id"] == sid
        and r2["step_no"] == 1 and r2.get("attempt") == 3,
        "重试②失败回执：仍挂原会话S、原步号1、attempt=3", evidence=r2,
    )
    s_checkpoint = read_session(c, sid)
    sessions_for_dev = [x for x in c.sessions() if int(x["device_id"]) == int(dev["id"])]
    rep.check(
        s_checkpoint["status"] == "握手失败"
        and int(s_checkpoint["id"]) == sid
        and len(sessions_for_dev) == 1,
        f"★连失败两次后仍停在本会话：会话号={s_checkpoint['id']}（原S={sid}），"
        f"状态={s_checkpoint['status']}，该设备会话数={len(sessions_for_dev)}（无新开/无关闸）",
        evidence={"session": s_checkpoint, "sessions_for_device": sessions_for_dev},
    )

    # 三面对证：三条失败回执（原始+两次重试）+ 核读廊三条失败行，全部 ref=S。
    fail_receipts = sorted((r for r in steps_of(c, sid) if r["result"] == "失败"),
                           key=lambda r: r["id"])
    fail_verify = verify_kind(c, "握手失败", sid)
    rep.check(
        [(r["step_no"], r.get("attempt")) for r in fail_receipts] == [(1, 1), (1, 2), (1, 3)]
        and len(fail_verify) == 3,
        "握手轨三条失败回执均为步1 attempt1/2/3；核读廊三条握手失败行互证",
        evidence={"receipts": [(r["id"], r["step_no"], r.get("attempt")) for r in fail_receipts],
                 "verify": [(r["id"], r["projection"]) for r in fail_verify]},
    )
    rep.check(rejection_rows(c, sid) == [],
              "重试臂连失败期间没有任何拒写旁证（本会话始终允许再推同一步）")
    rep.check(verify_kind(c, "关闸", sid) == [],
              "连失败期间配网闸没有关闸行（本会话未被作废）")
    dev_checkpoint = next(d for d in c.devices() if int(d["id"]) == int(dev["id"]))
    rep.check(dev_checkpoint["join_state"] == "待入网",
              f"待入网册设备{dev['id']} 仍=待入网（失败重试不改变入网册态）", evidence=dev_checkpoint)

    rep.section("5. 失败后先旁路操作（拨灯 + 翻四个面）再重试 —— 不得丢原会话号")
    lamp = c.post("/api/在线灯/拨灯", {"device_id": dev["id"], "lamp": "闪"})
    rep.check(lamp["lamp"] == "闪", "旁路操作：在线灯拨为闪（与握手会话正交）", evidence=lamp)
    # 旁路只读巡检：凭证匣/待入网册/核读廊/配网规 现读都要能翻到本轨痕迹。
    creds_before = c.creds()
    devs_before = c.devices()
    verify_before = c.verify()
    rules_now = c.rules()
    rep.check(any(int(x["id"]) == int(dev["id"]) for x in devs_before),
              "旁路巡检·待入网册能翻到本设备", evidence=devs_before)
    rep.check(rules_now["retry_policy"] == POLICY_RETRY, "旁路巡检·配网规仍为同会话重试",
              evidence=rules_now)
    rep.check(any(r["kind"] == "握手失败" and int(r["ref_id"]) == sid for r in verify_before),
              "旁路巡检·核读廊失败行仍可按会话号翻出", evidence=verify_before)
    _ = creds_before  # 此时尚未给本会话发凭证，仅确认凭证匣可读

    r3 = click_retry(c, sid, ok=True, detail="夹具③·旁路后重试通过")
    rep.check(
        r3.get("result") == "通过" and r3["session_id"] == sid
        and r3["step_no"] == 1 and r3.get("attempt") == 4
        and r3.get("retry_of_step") == 1,
        "★旁路后重试成功：回执仍带原会话号S与原步号1（attempt4），原号未丢",
        evidence=r3,
    )
    s_after_ok = read_session(c, sid)
    rep.check(s_after_ok["status"] == "握手中", f"重试成功后会话{sid}=握手中，继续本轨",
              evidence=s_after_ok)
    rep.check(any(f"回执#{r3['id']}" in (v["projection"] or "")
                  for v in verify_kind(c, "握手重试", sid)),
              "核读廊有重试通过旁证并挂本次回执号（完工靠回执+会话+投影互证，非失败色）")

    rep.section("6. 对照凭证匣与待入网册：发凭证 → 走完第2/3步 → 同会话入网")
    cred = c.post("/api/凭证匣/下发",
                  {"device_id": dev["id"], "session_id": sid, "ssid": "home-edge-fix3"})
    rep.check(cred["session_id"] == sid and cred["status"] == "有效" and cred["token_ver"] == 1,
              f"凭证匣下发凭证#{cred['id']} 挂原会话{sid}", evidence=cred)
    p2 = pass_step(c, sid, "夹具③·第2步")
    p3 = pass_step(c, sid, "夹具③·第3步")
    rep.check(p2["step_no"] == 2 and p2["result"] == "通过"
              and p3["step_no"] == 3 and p3["result"] == "通过",
              "原会话第2/3步依次通过", evidence=[p2, p3])
    s_done = read_session(c, sid)
    dev_done = next(d for d in c.devices() if int(d["id"]) == int(dev["id"]))
    lamp_done = next(l for l in c.get("/api/在线灯") if int(l["device_id"]) == int(dev["id"]))
    cred_now = next(x for x in c.creds() if int(x["id"]) == int(cred["id"]))
    rep.check(s_done["status"] == "已入网" and dev_done["join_state"] == "已入网"
              and lamp_done["lamp"] == "亮" and int(cred_now["session_id"]) == sid
              and cred_now["status"] == "有效",
              f"收口：会话{sid}已入网 / 设备{dev['id']}已入网 / 灯亮 / 凭证#{cred['id']}仍挂本会话有效",
              evidence={"session": s_done, "device": dev_done, "lamp": lamp_done, "cred": cred_now})

    # 全程会话号唯一性终检：所有回执/投影/凭证都指向同一个 S。
    all_step_sids = {int(r["session_id"]) for r in steps_of(c, sid)}
    all_verify_sids = {int(r["ref_id"]) for r in c.verify()
                       if r["kind"] in ("握手失败", "握手重试", "握手完成", "关闸", "拒写")}
    rep.check(all_step_sids == {sid}, "握手轨本夹具全部回执 session_id 唯一=S",
              evidence=sorted(all_step_sids))
    rep.check(sid in all_verify_sids and not (rejection_rows(c, sid)),
              "核读廊本会话轨迹齐全且无拒写（重试臂自始至终可在本会话消费同一步）",
              evidence=sorted(all_verify_sids))

    rep.attach("double_fail_summary", {
        "session_id": sid, "device_id": dev["id"],
        "failure_receipts": [f0["id"], r1["id"], r2["id"]],
        "checkpoint_status_after_two_retry_failures": s_checkpoint["status"],
        "retry_success_receipt": r3["id"],
        "final_status": s_done["status"],
        "sessions_for_device": len(sessions_for_dev),
    })
    print("\n[夹具③] 连失败判定点快照：",
          f"会话#{sid} 状态={s_checkpoint['status']}；两条重试失败回执=#{r1['id']}(attempt2)/#{r2['id']}(attempt3)")
    return rep.failed


if __name__ == "__main__":
    sys.exit(run_script(run, "05_retry_double_fail"))
