import React, { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api, formatApiError } from "../api";

export default function Handshake() {
  const [rows, setRows] = useState([]);
  const [sessions, setSessions] = useState([]);
  const [rules, setRules] = useState(null);
  const [sessionId, setSessionId] = useState("");
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState("");

  const load = () =>
    Promise.all([api("/握手轨"), api("/配网闸"), api("/配网规")])
      .then(([h, s, r]) => {
        setRows(h);
        setSessions(s);
        setRules(r);
        setErr("");
        if (!sessionId && s[0]) setSessionId(String(s[0].id));
      })
      .catch((e) => setErr(formatApiError(e)));

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const cur = sessions.find((s) => String(s.id) === String(sessionId));
  const policy = rules?.retry_policy || "同会话重试";
  const isCloseArm = policy === "关闸再开";
  const canRetryHere = cur?.status === "握手失败";

  // 失败后先读会话状态再点重试：重新拉 /配网闸 现读，确认仍是「握手失败」才发重试。
  const retrySession = async (sid, ok = true, tag = "重试") => {
    const id = Number(sid);
    setBusy(`${tag}-${id}`);
    setErr("");
    try {
      const fresh = await api("/配网闸");
      const sNow = fresh.find((x) => Number(x.id) === id);
      if (!sNow) throw new Error(`配网闸读不到会话 ${id}`);
      if (sNow.status !== "握手失败") {
        throw new Error(
          `会话${id}当前状态为「${sNow.status}」，不是握手失败；请先核对失败回执与配网闸状态，再决定重试或关闸新开`
        );
      }
      const receipt = await api("/握手轨/重试", {
        method: "POST",
        body: JSON.stringify({ session_id: id, ok, detail: `界面${tag}` }),
      });
      if (receipt.result === "失败") {
        setErr(`会话${id} 第${receipt.step_no}步第${receipt.attempt}次重试仍失败（回执#${receipt.id}）——失败回执不是完工证，请核对核读廊失败行`);
      }
    } catch (e) {
      setErr(formatApiError(e));
    } finally {
      setBusy("");
      await load();
    }
  };

  const advance = async (ok, tag) => {
    setBusy(tag);
    setErr("");
    try {
      await api("/握手轨/推进一步", {
        method: "POST",
        body: JSON.stringify({ session_id: Number(sessionId), ok, detail: ok ? "界面推进" : "人为失败" }),
      });
    } catch (e) {
      setErr(formatApiError(e));
    } finally {
      setBusy("");
      await load();
    }
  };

  return (
    <div className="panel">
      <h2>握手轨</h2>
      <div className="row">
        <select value={sessionId} onChange={(e) => setSessionId(e.target.value)}>
          {sessions.map((s) => <option key={s.id} value={s.id}>会话{s.id} · 设备{s.device_id} · {s.status}</option>)}
        </select>
        <button onClick={() => advance(true, "推进")} disabled={!!busy}>推进一步</button>
        <button className="warn" onClick={() => advance(false, "故意失败")} disabled={!!busy}>故意失败</button>
        <button
          className="retry-btn"
          onClick={() => retrySession(sessionId, true, "重试失败步")}
          disabled={!!busy || !canRetryHere}
          title={canRetryHere ? "对该会话当前失败步按原步号重试（站规：同会话重试）" : "仅当配网闸现读为「握手失败」时可重试"}
        >
          {busy === `重试失败步-${sessionId}` ? "重试中…" : "↻ 重试失败步"}
        </button>
        <button
          className="ghost"
          onClick={() => retrySession(sessionId, false, "重试仍失败")}
          disabled={!!busy || !canRetryHere}
          title="模拟重试同步再失败，验证连失败仍停本会话"
        >
          重试仍失败
        </button>
        <span className={"rule-chip" + (isCloseArm ? " rule-chip-close" : "")}>
          站规失败分叉：{policy}
        </span>
      </div>
      <p className="hint">
        重试只认回执落库：失败回执带原会话号与原步号；点重试前已现读配网闸会话态，
        完工须与核读廊投影互证，<b>失败色当不了重试完工证</b>。
        {isCloseArm
          ? <> 当前为「关闸再开」：同会话重试会被拒并在核读廊留拒写旁证；请到 <Link to="/sessions">配网闸</Link> 关闸后另开新会话重握。</>
          : <> 当前为「同会话重试」：失败步按原步号在本会话重试，连失败仍停本会话。</>}
        {" "}站规可在 <Link to="/rules">配网规</Link> 切换。
      </p>
      {cur && <p className="mono hint">当前选中：会话{cur.id} · 状态「{cur.status}」{cur.detail ? ` · ${cur.detail}` : ""}</p>}
      {err && <div className="err">{err}</div>}
      <table>
        <thead><tr><th>编号</th><th>会话</th><th>步号</th><th>尝试</th><th>结果</th><th>时间</th><th>操作</th></tr></thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.id}>
              <td className="mono">{r.id}</td>
              <td className="mono">{r.session_id}</td>
              <td className="mono">
                {r.step_no}
                {r.retry_of_step ? <span className="retry-mark" title={`重推原步 ${r.retry_of_step}`}>↻</span> : null}
              </td>
              <td className="mono">第{r.attempt ?? 1}次</td>
              <td><span className={"pill" + (r.result === "失败" ? " bad" : "")}>{r.result}</span></td>
              <td className="mono">{r.at}</td>
              <td>
                {r.result === "失败" ? (
                  <button
                    className="ghost retry-mini"
                    disabled={!!busy}
                    onClick={() => { setSessionId(String(r.session_id)); retrySession(r.session_id, true, "回执旁重试"); }}
                    title={`在失败回执#${r.id}旁对会话${r.session_id}第${r.step_no}步发起重试`}
                  >
                    重试此步
                  </button>
                ) : <span className="muted-text">—</span>}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
