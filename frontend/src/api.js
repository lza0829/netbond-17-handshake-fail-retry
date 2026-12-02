export async function api(path, opts = {}) {
  const res = await fetch(`/api${path}`, {
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  const text = await res.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = { raw: text };
  }
  if (!res.ok) {
    const detail = data && data.detail;
    // 后端拒写返回结构化 detail：{ code, message, session_id, ... }；
    // 失败色/HTTP 状态都不能当判定依据，调用方按 e.code + 落库行复核。
    const message =
      typeof detail === "string"
        ? detail
        : (detail && detail.message) || (data && data.message) || text || res.statusText;
    const err = new Error(typeof message === "string" ? message : JSON.stringify(message));
    err.status = res.status;
    if (detail && typeof detail === "object") {
      err.code = detail.code || null;
      err.detail = detail;
    }
    throw err;
  }
  return data;
}

export function formatApiError(e) {
  if (!e) return "";
  return e.code ? `[${e.code}] ${e.message || e}` : String(e.message || e);
}
