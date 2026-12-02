#!/usr/bin/env python3
"""02 · 会话号对拍脚本（配网闸 × 握手轨 × 核读廊 × 凭证匣 × 待入网册）。

目标：重试臂与关后再开臂的会话号必须能从「配网闸现读」和「握手轨回执」
同屏分清，且每个回执带原会话号/原步号；任何跨面 join 不上、串号、
旧证挪挂、设备册态错位都算错账。

做法：同一隔离服务上并行铺两条轨——
  A 轨（同会话重试）：开闸→发凭证→第1步失败→旁路拨灯→读各面→重试原步通过
                    →第2/3步走完→设备已入网；
  B 轨（关闸再开）：  开闸→发旧凭证→第1步失败→重试被拒留旁证→关旧闸
                    →旧会话再推被拒→另开新会话走完。
然后用与前端两个页面相同的两份列表（/配网闸 + /握手轨）做同屏 join 对拍。

复跑：python3 acceptance/02_session_crosscheck.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from netbond_harness import (  # noqa: E402
    Ctx, CODE_RETRY_FORBIDDEN, CODE_SESSION_CLOSED,
    POLICY_CLOSE, POLICY_RETRY, Report, click_retry, close_gate,
    expect_refused, fail_step, pass_step, read_session, register_device,
    rejection_rows, set_retry_policy, steps_of, unique_serial, verify_kind,
    run_script,
)


def build_same_screen(client) -> list[dict]:
    """复刻前端 Handshake/Sessions 页面「会话下拉 + 步表」的同屏拼法。"""
    sessions = {int(s["id"]): s for s in client.sessions()}
    screen = []
    for sid, s in sorted(sessions.items(), reverse=True):
        rows = sorted(steps_of(client, sid), key=lambda r: r["id"])
        screen.append({
            "配网闸会话号": sid,
            "设备号": s["device_id"],
            "配网闸状态": s["status"],
            "闸明细": s.get("detail"),
            "握手轨步序列": [
                {"回执号": r["id"], "步号": r["step_no"], "结果": r["result"],
                 "尝试": r.get("attempt", 1), "重试自步": r.get("retry_of_step")}
                for r in rows
            ],
        })
    return screen


def run(ctx: Ctx) -> int:
    c = ctx.client
    rep: Report = ctx.report

    # ---------------- A 轨：同会话重试 ----------------
    rep.section("A 轨 · 同会话重试：旁路操作不丢原会话号，四面会签")
    set_retry_policy(c, POLICY_RETRY)
    dA = register_device(c, "对拍A-温感", serial=unique_serial("NB-XCHECK-A"))
    sA = c.post("/api/配网闸/开闸", {"device_id": dA["id"]})
    sidA = sA["id"]
    credA = c.post("/api/凭证匣/下发",
                   {"device_id": dA["id"], "session_id": sidA, "ssid": "home-edge-A"})
    rep.check(credA["session_id"] == sidA, f"A轨凭证#{credA['id']}挂会话{sidA}", evidence=credA)

    fA = fail_step(c, sidA, detail="对拍A·第1步失败")
    rep.check(fA["session_id"] == sidA and fA["step_no"] == 1,
              "A轨失败回执会话号/步号齐全且为原值", evidence=fA)
    read_session(c, sidA)  # 纪律：点重试前先读

    # 失败后先做旁路操作（拨灯 + 只读各面），再重试。
    lamp = c.post("/api/在线灯/拨灯", {"device_id": dA["id"], "lamp": "闪"})
    _ = c.devices(); _ = c.creds(); _ = c.verify(); _ = c.rules()
    rep.check(lamp["lamp"] == "闪", f"A轨旁路拨灯成功（设备{dA['id']}→闪），不触碰会话", evidence=lamp)

    rA = click_retry(c, sidA, ok=True, detail="对拍A·旁路后重试原步通过")
    rep.check(rA["session_id"] == sidA and rA["step_no"] == 1 and rA.get("attempt") == 2,
              "A轨旁路后重试仍带原会话号与原步号1（未丢号、未跳步）", evidence=rA)
    pass_step(c, sidA, "对拍A·第2步")
    pass_step(c, sidA, "对拍A·第3步")
    sA_done = read_session(c, sidA)
    dA_now = next(d for d in c.devices() if int(d["id"]) == int(dA["id"]))
    rep.check(sA_done["status"] == "已入网" and dA_now["join_state"] == "已入网",
              f"A轨会话{sidA}走完，设备册态=已入网", evidence=[sA_done, dA_now])
    lampA = next(l for l in c.get("/api/在线灯") if int(l["device_id"]) == int(dA["id"]))
    rep.check(lampA["lamp"] == "亮", "A轨入网后在线灯=亮（旁路的闪被收口覆盖）", evidence=lampA)

    # ---------------- B 轨：关闸再开 ----------------
    rep.section("B 轨 · 关闸再开：旧会话号拒写留证，新会话号独立成轨")
    set_retry_policy(c, POLICY_CLOSE)
    dB = register_device(c, "对拍B-门锁", serial=unique_serial("NB-XCHECK-B"))
    sB = open_session_safe(c, dB["id"])
    sidB_old = sB["id"]
    credB = c.post("/api/凭证匣/下发",
                   {"device_id": dB["id"], "session_id": sidB_old, "ssid": "home-edge-B-old"})
    fB = fail_step(c, sidB_old, detail="对拍B·旧会话第1步失败")
    expect_refused(rep, lambda: click_retry(c, sidB_old),
                   CODE_RETRY_FORBIDDEN, "B轨旧会话失败态重试被拒并留证", session_id=sidB_old)
    close_gate(c, sidB_old)
    expect_refused(rep, lambda: c.post("/api/握手轨/重试", {"session_id": sidB_old}),
                   CODE_SESSION_CLOSED, "B轨关闸后旧会话号再推被拒并留证", session_id=sidB_old)
    sB_new = c.post("/api/配网闸/开闸", {"device_id": dB["id"]})
    sidB_new = sB_new["id"]
    rep.check(sidB_new != sidB_old, f"B轨新会话号{sidB_new}≠旧会话号{sidB_old}", evidence=[sB, sB_new])
    for i in (1, 2, 3):
        rr = pass_step(c, sidB_new, f"对拍B·新轨第{i}步")
        rep.check(rr["step_no"] == i, f"B轨新会话{sidB_new}步号从1重新计数到{i}", evidence=rr)
    sBn_done = read_session(c, sidB_new)
    dB_now = next(d for d in c.devices() if int(d["id"]) == int(dB["id"]))
    rep.check(sBn_done["status"] == "已入网" and dB_now["join_state"] == "已入网",
              f"B轨新会话{sidB_new}入网、设备{dB['id']}册态已入网", evidence=[sBn_done, dB_now])

    # ---------------- 同屏对拍 ----------------
    rep.section("同屏对拍：配网闸会话号 ↔ 握手轨步号 ↔ 核读廊引用 ↔ 凭证匣/待入网册")
    screen = build_same_screen(c)
    rep.attach("same_screen", screen)
    by_sid = {row["配网闸会话号"]: row for row in screen}

    # 1) 握手轨每条回执的 session_id 都能在配网闸找到（无孤儿步）。
    gate_ids = {int(s["id"]) for s in c.sessions()}
    step_sids = {int(r["session_id"]) for r in c.steps()}
    rep.check(step_sids <= gate_ids,
              f"握手轨全部会话号 {sorted(step_sids)} 均存在于配网闸 {sorted(gate_ids)}",
              evidence={"orphan": sorted(step_sids - gate_ids)})

    # 2) A 轨同屏行：一个会话号贯穿失败/重试/2/3，步号身份正确。
    rowA = by_sid.get(sidA)
    seqA = [(x["步号"], x["结果"], x["尝试"]) for x in rowA["握手轨步序列"]]
    rep.check(rowA is not None and rowA["配网闸状态"] == "已入网"
              and (1, "失败", 1) in seqA and (1, "通过", 2) in seqA
              and (2, "通过", 1) in seqA and (3, "通过", 1) in seqA,
              f"A轨同屏行会话{sidA}：原步1失败→原步1重试通过(attempt2)→步2→步3",
              evidence=rowA)

    # 3) B 轨旧/新两行同屏可分清：旧行只有失败、状态已关闸；新行 1/2/3 通过。
    rowBold = by_sid.get(sidB_old)
    rowBnew = by_sid.get(sidB_new)
    seqBold = [(x["步号"], x["结果"]) for x in rowBold["握手轨步序列"]] if rowBold else []
    seqBnew = [(x["步号"], x["结果"]) for x in rowBnew["握手轨步序列"]] if rowBnew else []
    rep.check(rowBold is not None and rowBold["配网闸状态"] == "已关闸"
              and seqBold == [(1, "失败")],
              f"B轨旧会话{sidB_old}同屏：已关闸且仅一条步1失败回执", evidence=rowBold)
    rep.check(rowBnew is not None and rowBnew["配网闸状态"] == "已入网"
              and seqBnew == [(1, "通过"), (2, "通过"), (3, "通过")],
              f"B轨新会话{sidB_new}同屏：已入网且步1/2/3全通过（步号在新会话重新起算）",
              evidence=rowBnew)

    # 4) 核读廊引用号与配网闸会话号对得上：失败行挂 A/B旧；拒写只挂 B旧；重试行只挂 A。
    fail_refs = {int(r["ref_id"]) for r in verify_kind(c, "握手失败")}
    rej_refs = {int(r["ref_id"]) for r in c.verify() if r["kind"] == "拒写"}
    retry_refs = {int(r["ref_id"]) for r in verify_kind(c, "握手重试")}
    rep.check({sidA, sidB_old} <= fail_refs,
              "核读廊失败行 ref_id 覆盖 A会话与B旧会话（可从配网闸会话号翻出失败行）",
              evidence=sorted(fail_refs))
    rep.check(rej_refs == {sidB_old},
              f"核读廊拒写旁证只挂 B 旧会话{sidB_old}（不污染 A 与 B 新会话）",
              evidence=sorted(rej_refs))
    rep.check(retry_refs == {sidA},
              f"核读廊握手重试通过行只挂 A 会话{sidA}", evidence=sorted(retry_refs))

    # 5) 凭证匣/待入网册对拍：A 凭证挂 A；B 旧证仍挂 B旧、未挪到 B新。
    credA_now = next(x for x in c.creds() if int(x["id"]) == int(credA["id"]))
    credB_now = next(x for x in c.creds() if int(x["id"]) == int(credB["id"]))
    rep.check(int(credA_now["session_id"]) == sidA
              and int(credB_now["session_id"]) == sidB_old,
              "凭证匣：A证挂A会话、B旧证仍挂B旧会话（跨轨不挪挂）",
              evidence=[credA_now, credB_now])
    dev_by_id = {int(d["id"]): d for d in c.devices()}
    rep.check(dev_by_id[int(dA["id"])]["join_state"] == "已入网"
              and dev_by_id[int(dB["id"])]["join_state"] == "已入网",
              "待入网册：两台设备最终均已入网，且各自只由本轨完成",
              evidence=dev_by_id)

    # 6) 三会话号同屏互不相同、且配网闸列表与握手轨分组一致。
    rep.check(len({sidA, sidB_old, sidB_new}) == 3,
              f"同屏三个会话号 {sidA}/{sidB_old}/{sidB_new} 两两不同，两臂不串轨")
    grouped = {}
    for r in c.steps():
        grouped.setdefault(int(r["session_id"]), 0)
        grouped[int(r["session_id"])] += 1
    rep.check(grouped.get(sidA) == 4 and grouped.get(sidB_old) == 1
              and grouped.get(sidB_new) == 3,
              "握手轨按会话分组回执数：A=4(败+重试过+2+3)、B旧=1(败)、B新=3",
              evidence=grouped)

    rep.attach("crosscheck_ids", {"A_retry_session": sidA,
                                  "B_old_session": sidB_old,
                                  "B_new_session": sidB_new})
    print("\n同屏对拍表（JSON）：")
    print(json.dumps([{k: v for k, v in r.items() if k != "握手轨步序列"} for r in screen],
                     ensure_ascii=False, indent=2))
    return rep.failed


def open_session_safe(c, device_id: int) -> dict:
    return c.post("/api/配网闸/开闸", {"device_id": device_id})


if __name__ == "__main__":
    sys.exit(run_script(run, "02_session_crosscheck"))
