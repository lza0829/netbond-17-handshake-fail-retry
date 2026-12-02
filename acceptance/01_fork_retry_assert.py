#!/usr/bin/env python3
"""01 · 失败后重试分叉断言脚本（核心交付）。

同一「握手中途某步回执失败」场景，在同一套系统上分别按站规跑两臂：

- 重试臂 R（配网规 retry_policy=同会话重试）：失败后先读配网闸会话状态，
  再点重试 → 必须 200，重试回执带【原会话号 + 原步号】（step_no 仍为失败步），
  不产生新会话，本会话一路走完三步入网。
- 关闸臂 C（retry_policy=关闸再开）：同会话再推同一步 → 必须 409 +
  code=RETRY_FORBIDDEN_CLOSE_REOPEN，核读廊留「拒写」旁证；关闸后拿旧会话号
  再推 → 409 + SESSION_CLOSED + 拒写；只能另开新会话重握，旧会话永远不得入网。

末了产出 fork_matrix：两臂对「本会话能否再推同一步」与「是否必须新开」
的答案必须相反，且都有落库证据可复核（不看失败色）。

复跑：python3 acceptance/01_fork_retry_assert.py
      python3 acceptance/01_fork_retry_assert.py --base-url http://127.0.0.1:12500
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from netbond_harness import (  # noqa: E402
    Ctx, CODE_RETRY_FORBIDDEN, CODE_SESSION_CLOSED,
    POLICY_CLOSE, POLICY_RETRY, Report, click_retry, close_gate,
    corroborate_failure, expect_refused, fail_step, open_session,
    pass_step, read_session, register_device, rejection_rows,
    set_retry_policy, steps_of, unique_serial, verify_kind, run_script,
)


def run(ctx: Ctx) -> int:
    c: Client = ctx.client  # noqa: F821 - 仅类型提示；运行时由 Ctx 提供
    rep: Report = ctx.report
    matrix: dict = {}

    rep.section("0. 配网规现读（分叉开关在站规，不在前端颜色）")
    rules0 = c.rules()
    rep.check(rules0.get("retry_policy") in (POLICY_RETRY, POLICY_CLOSE),
              "配网规存在 retry_policy 且取值合法", evidence=rules0)

    # ============================ 臂 R：同会话重试 ============================
    rep.section("臂 R · 站规=同会话重试：失败后立刻重试，原会话原步号")
    set_retry_policy(c, POLICY_RETRY)
    dR = register_device(c, "分叉臂R-廊灯", serial=unique_serial("NB-FORK-R"))
    rep.check(dR.get("join_state") == "待入网", "R 臂设备入待入网册且态=待入网", evidence=dR)
    sR = c.post("/api/配网闸/开闸", {"device_id": dR["id"]})
    sidR = sR["id"]
    rep.check(sR["status"] == "开闸中", f"R 臂开闸成功 会话{sidR}", evidence=sR)

    fR = fail_step(c, sidR, detail="分叉R·制造第1步回执失败")
    corroborate_failure(rep, c, sidR, fR, "R臂首失败")
    rep.check(fR["session_id"] == sidR and fR["step_no"] == 1 and fR.get("attempt") == 1,
              "R臂失败回执带原会话号与原步号(step_no=1, attempt=1)", evidence=fR)

    # 失败后先读会话状态，再点重试（click_retry 内部强制先读且要求=握手失败）。
    preR = read_session(c, sidR)
    rep.check(preR["status"] == "握手失败", "R臂点重试前已读配网闸：会话停在握手失败",
              evidence=preR)
    rr = click_retry(c, sidR, ok=True, detail="分叉R·立刻重试第1步并通过")
    rep.check(
        rr.get("result") == "通过" and rr["session_id"] == sidR
        and rr["step_no"] == 1 and rr.get("attempt") == 2
        and rr.get("retry_of_step") == 1,
        "R臂重试回执=同会话号+原步号1（不是步2），attempt=2",
        evidence=rr,
    )
    sR_after = read_session(c, sidR)
    rep.check(sR_after["status"] == "握手中",
              f"R臂重试通过后会话{sidR}回到握手中（仍在本会话）", evidence=sR_after)

    # 重试完工证必须三面互证：回执通过 + 会话态 + 核读廊「握手重试」行；失败行仍在。
    rt_rows = verify_kind(c, "握手重试", sidR)
    rep.check(any(f"回执#{rr['id']}" in (r.get("projection") or "") for r in rt_rows),
              "R臂核读廊有重试通过旁证并挂重试回执号", evidence=rt_rows)
    fail_rows_R = verify_kind(c, "握手失败", sidR)
    rep.check(len(fail_rows_R) == 1, "R臂原失败行保留未被抹掉（失败色/失败行不是完工证，也不被覆盖）",
              evidence=fail_rows_R)
    rep.check(rejection_rows(c, sidR) == [], "R臂全程无拒写旁证（同会话重试被允许）")

    # 不产生新会话：该设备在配网闸只有这一条会话。
    sessions_R_dev = [s for s in c.sessions() if int(s["device_id"]) == int(dR["id"])]
    rep.check(len(sessions_R_dev) == 1 and int(sessions_R_dev[0]["id"]) == sidR,
              "R臂失败重试未开新会话（无双轨续握）", evidence=sessions_R_dev)

    # 同会话把第2、3步走完 → 已入网；所有步回执同属 sidR。
    p2 = pass_step(c, sidR, detail="R臂第2步")
    p3 = pass_step(c, sidR, detail="R臂第3步")
    rep.check((p2["step_no"], p2["result"]) == (2, "通过") and p3["step_no"] == 3 and p3["result"] == "通过",
              "R臂原会话连续推进第2/3步通过", evidence=[p2, p3])
    sR_done = read_session(c, sidR)
    dR_done = next(d for d in c.devices() if int(d["id"]) == int(dR["id"]))
    rep.check(sR_done["status"] == "已入网" and dR_done["join_state"] == "已入网",
              f"R臂会话{sidR}与设备{dR['id']}均已入网（同会话收口）",
              evidence=[sR_done, dR_done])
    all_R = steps_of(c, sidR)
    rep.check({(r["step_no"], r["result"]) for r in all_R} >= {(1, "失败"), (1, "通过"), (2, "通过"), (3, "通过")},
              "R臂握手轨步号序列：步1失败+步1重试通过+步2+步3，全部挂原会话",
              evidence=sorted((r["id"], r["step_no"], r["result"], r.get("attempt")) for r in all_R))

    matrix["arm_retry_in_place"] = {
        "station_rule": POLICY_RETRY,
        "same_session_repush_same_step": "ALLOWED",
        "retry_http": 200,
        "retry_receipt": {"session_id": sidR, "step_no": rr["step_no"],
                          "attempt": rr.get("attempt"), "receipt_id": rr["id"]},
        "must_open_new_session": False,
        "sessions_for_device": len(sessions_R_dev),
        "final_session_id": sidR,
        "final_status": sR_done["status"],
        "rejection_evidence_rows": len(rejection_rows(c, sidR)),
    }

    # ============================ 臂 C：关闸再开 ============================
    rep.section("臂 C · 站规=关闸再开：同会话再推必拒 + 拒写旁证 + 旧会话不得握过")
    set_retry_policy(c, POLICY_CLOSE)
    dC = register_device(c, "关闸臂C-门锁", serial=unique_serial("NB-FORK-C"))
    sC = open_session(c, dC["id"])
    sidC = sC["id"]
    # 先给旧会话挂一张凭证（旧证是否仍挂旧会话，脚本04深核；这里留对照）。
    credC = c.post("/api/凭证匣/下发", {"device_id": dC["id"], "session_id": sidC,
                                        "ssid": "home-edge-old"})
    rep.check(credC["session_id"] == sidC and credC["status"] == "有效",
              f"C臂旧凭证#{credC['id']}挂在旧会话{sidC}", evidence=credC)

    fC = fail_step(c, sidC, detail="分叉C·制造第1步回执失败")
    corroborate_failure(rep, c, sidC, fC, "C臂首失败")
    rep.check(fC["session_id"] == sidC and fC["step_no"] == 1,
              "C臂失败回执同样带原会话号与原步号", evidence=fC)
    preC = read_session(c, sidC)
    rep.check(preC["status"] == "握手失败", "C臂重试前现读：会话停在握手失败", evidence=preC)

    # 入口1：重试钮 /握手轨/重试 → 必须结构化拒绝。
    err1 = expect_refused(
        rep, lambda: click_retry(c, sidC, ok=True, detail="C臂试图同会话重试"),
        CODE_RETRY_FORBIDDEN, "C臂·重试钮同会话再推被拒(409 RETRY_FORBIDDEN)",
        session_id=sidC,
    )
    if err1:
        rep.check(err1.detail_obj.get("step_no") == 1 and err1.detail_obj.get("policy") == POLICY_CLOSE,
                  "C臂拒写回带原步号1与站规", evidence=err1.detail_obj)

    # 入口2：通用推进一步 /握手轨/推进一步 → 同一条站规，同样拒绝（只能一种听法）。
    err2 = expect_refused(
        rep, lambda: c.post("/api/握手轨/推进一步",
                            {"session_id": sidC, "ok": True, "detail": "C臂通用入口再推"}),
        CODE_RETRY_FORBIDDEN, "C臂·通用推进一步遇失败态同样被拒（两入口一种听法）",
        session_id=sidC,
    )

    rej_while_failed = rejection_rows(c, sidC, CODE_RETRY_FORBIDDEN)
    rep.check(len(rej_while_failed) >= 2,
              "C臂核读廊留下≥2条拒写旁证（重试入口+推进入口各一）",
              evidence=[{"id": r["id"], "projection": r["projection"]} for r in rej_while_failed])
    steps_C_after_refuse = steps_of(c, sidC)
    rep.check(len(steps_C_after_refuse) == 1 and steps_C_after_refuse[0]["id"] == fC["id"],
              "C臂被拒后握手轨没有多出任何回执（拒写未落步）", evidence=steps_C_after_refuse)

    # 关闸收口。
    closedC = close_gate(c, sidC)
    rep.check(closedC["status"] == "已关闸" and closedC.get("closed_at"),
              f"C臂旧会话{sidC}关闸作废", evidence=closedC)
    rep.check(verify_kind(c, "关闸", sidC) != [], "C臂核读廊有关闸行旁证")

    # 关后拿旧会话号再推（两个入口）→ SESSION_CLOSED + 拒写旁证。
    expect_refused(rep, lambda: c.post("/api/握手轨/重试", {"session_id": sidC, "ok": True}),
                   CODE_SESSION_CLOSED, "C臂·关闸后重试旧会话被拒(SESSION_CLOSED)", session_id=sidC)
    expect_refused(rep, lambda: c.post("/api/握手轨/推进一步",
                                       {"session_id": sidC, "ok": True}),
                   CODE_SESSION_CLOSED, "C臂·关闸后推进旧会话被拒(SESSION_CLOSED)", session_id=sidC)
    rej_closed = rejection_rows(c, sidC, CODE_SESSION_CLOSED)
    rep.check(len(rej_closed) >= 2, "C臂关后旧会话再推留下 SESSION_CLOSED 拒写旁证",
              evidence=[{"id": r["id"], "projection": r["projection"]} for r in rej_closed])

    # 只能另开新会话重握。
    sC2 = open_session(c, dC["id"])
    sidC2 = sC2["id"]
    rep.check(sidC2 != sidC and sidC2 > sidC and sC2["status"] == "开闸中",
              f"C臂为设备{dC['id']}另开新会话{sidC2}（区别于旧会话{sidC}）", evidence=sC2)
    for i, ok in enumerate((True, True, True), start=1):
        r = pass_step(c, sidC2, detail=f"C臂新会话第{i}步")
        rep.check(r["step_no"] == i and r["result"] == "通过",
                  f"C臂新会话{sidC2}第{i}步通过（新轨重握）", evidence=r)
    sC2_done = read_session(c, sidC2)
    dC_done = next(d for d in c.devices() if int(d["id"]) == int(dC["id"]))
    rep.check(sC2_done["status"] == "已入网" and dC_done["join_state"] == "已入网",
              f"C臂新会话{sidC2}走完入网；设备{dC['id']}在册态已入网",
              evidence=[sC2_done, dC_done])

    # 旧会话永远停在已关闸、从未握过（无任何通过行、无入网）。
    sC_old_final = read_session(c, sidC)
    old_passes = [r for r in steps_of(c, sidC) if r["result"] == "通过"]
    rep.check(sC_old_final["status"] == "已关闸" and not old_passes,
              f"C臂旧会话{sidC}始终已关闸且无通过步（不得在旧会话上握过）",
              evidence={"session": sC_old_final, "passes": old_passes})
    # 旧证仍挂旧会话，未被挪挂到新会话（不与「失败后再开用证」题混账）。
    credC_now = next(x for x in c.creds() if int(x["id"]) == int(credC["id"]))
    rep.check(int(credC_now["session_id"]) == sidC,
              f"C臂旧凭证#{credC['id']}仍挂旧会话{sidC}，未迁移到新会话{sidC2}",
              evidence=credC_now)

    matrix["arm_close_reopen"] = {
        "station_rule": POLICY_CLOSE,
        "same_session_repush_same_step": "REJECTED_409",
        "reject_code_when_failed": CODE_RETRY_FORBIDDEN,
        "reject_code_after_close": CODE_SESSION_CLOSED,
        "rejection_evidence_rows_total": len(rejection_rows(c, sidC)),
        "must_open_new_session": True,
        "old_session_id": sidC,
        "old_session_final_status": sC_old_final["status"],
        "old_session_ever_passed": bool(old_passes),
        "new_session_id": sidC2,
        "new_session_final_status": sC2_done["status"],
        "old_cred_still_attached_to_old_session": int(credC_now["session_id"]) == sidC,
    }

    # ============================ 分叉相反可核（总断言） ============================
    rep.section("分叉对拍：两臂对同一问题的答案必须相反")
    a = matrix["arm_retry_in_place"]
    b = matrix["arm_close_reopen"]
    rep.check(
        a["same_session_repush_same_step"] == "ALLOWED"
        and b["same_session_repush_same_step"] == "REJECTED_409",
        "对「本会话能否再推同一步」：R=允许(200原步回执) vs C=拒绝(409+拒写旁证)，相反",
        evidence={"R": a["same_session_repush_same_step"], "C": b["same_session_repush_same_step"]},
    )
    rep.check(
        a["must_open_new_session"] is False and b["must_open_new_session"] is True,
        "对「是否必须新开」：R=否(原会话走完) vs C=是(关闸后新会话重握)，相反",
        evidence={"R": a["must_open_new_session"], "C": b["must_open_new_session"]},
    )
    rep.check(a["final_session_id"] != b["old_session_id"]
              and a["final_session_id"] != b["new_session_id"]
              and b["old_session_id"] != b["new_session_id"],
              "三会话号互不串轨：R臂会话 / C臂旧会话 / C臂新会话 可从配网闸与握手轨分清",
              evidence={"R_sid": sidR, "C_old": sidC, "C_new": sidC2},
    )
    rep.attach("fork_matrix", matrix)
    print("\n分叉矩阵：")
    for arm, m in matrix.items():
        print(f"  {arm}: {json_dumps(m)}")
    return rep.failed


def json_dumps(obj) -> str:
    import json
    return json.dumps(obj, ensure_ascii=False)


if __name__ == "__main__":
    sys.exit(run_script(run, "01_fork_retry_assert"))
