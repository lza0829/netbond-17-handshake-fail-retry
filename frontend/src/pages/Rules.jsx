import React, { useEffect, useState } from "react";
import { api } from "../api";

export default function Rules() {
  const [rules, setRules] = useState(null);
  const [err, setErr] = useState("");
  const load = () => api("/配网规").then(setRules).catch((e) => setErr(String(e.message || e)));
  useEffect(() => { load(); }, []);
  if (!rules) return <div className="panel"><h2>配网规</h2>{err && <div className="err">{err}</div>}</div>;
  return (
    <div className="panel">
      <h2>配网规</h2>
      <div className="row">
        <label>窗秒 <input type="number" value={rules.window_sec} onChange={(e) => setRules({ ...rules, window_sec: Number(e.target.value) })} /></label>
        <label>争配
          <select value={rules.contend} onChange={(e) => setRules({ ...rules, contend: e.target.value })}>
            <option>互斥拒开</option>
            <option>允许并行</option>
          </select>
        </label>
        <label>回退默认
          <select value={rules.rollback_default} onChange={(e) => setRules({ ...rules, rollback_default: e.target.value })}>
            <option>收回凭证</option>
            <option>废标留行</option>
          </select>
        </label>
        <label>轮换策略
          <select value={rules.rotate_policy} onChange={(e) => setRules({ ...rules, rotate_policy: e.target.value })}>
            <option>旧证即废</option>
            <option>双证宽限</option>
          </select>
        </label>
        <label>失败分叉（站规硬钉，只能一种听法）
          <select value={rules.retry_policy || "同会话重试"} onChange={(e) => setRules({ ...rules, retry_policy: e.target.value })}>
            <option>同会话重试</option>
            <option>关闸再开</option>
          </select>
        </label>
        <button onClick={() => api("/配网规", { method: "POST", body: JSON.stringify(rules) }).then(load).catch((e) => setErr(String(e.message || e)))}>保存</button>
      </div>
      {err && <div className="err">{err}</div>}
      <p className="mono">当前：窗{rules.window_sec}s · {rules.contend} · {rules.rollback_default} · {rules.rotate_policy} · 失败分叉={rules.retry_policy || "同会话重试"}</p>
      <p className="hint">
        「同会话重试」：握手单步失败后，本会话仍可按原步号重试，连失败也不换会话；
        「关闸再开」：失败即收口，同会话再推一律 409 并在核读廊留拒写旁证，只能关闸后另开新会话。
        两臂语义相反，混用即错账（旧会话与新会话双轨续握）。
      </p>
    </div>
  );
}
