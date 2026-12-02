#!/usr/bin/env python3
"""netbond「同会话失败重试」验收夹具共享库。

只依赖 Python 标准库：脚本本身可用系统 python3 直接跑；
需要起服务时，自动使用 /workspace/.venv 里装好 fastapi/uvicorn 的解释器
（可用环境变量 NETBOND_SERVER_PY 覆盖），每个夹具默认起一个
「临时 NETBOND_DB + 随机端口」的隔离服务，跑完即毁，因此可反复复跑。

也支持对已在运行的服务打：  python3 01_fork_retry_assert.py --base-url http://127.0.0.1:12500
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ACCEPTANCE_DIR = Path(__file__).resolve().parent
REPO_ROOT = ACCEPTANCE_DIR.parent
BACKEND_DIR = REPO_ROOT / "backend"
REPORT_DIR = ACCEPTANCE_DIR / "reports"

POLICY_RETRY = "同会话重试"
POLICY_CLOSE = "关闸再开"

CODE_RETRY_FORBIDDEN = "RETRY_FORBIDDEN_CLOSE_REOPEN"
CODE_SESSION_CLOSED = "SESSION_CLOSED"
CODE_SESSION_ROLLED_BACK = "SESSION_ROLLED_BACK"
CODE_ALREADY_JOINED = "ALREADY_JOINED"
CODE_NO_FAILED_STEP = "NO_FAILED_STEP"


class ApiError(Exception):
    """非 2xx 响应；尽量把后端结构化 detail.code/message 剥出来。"""

    def __init__(self, status: int, payload: Any, url: str):
        self.status = status
        self.payload = payload if isinstance(payload, dict) else {}
        self.url = url
        detail = self.payload.get("detail")
        if isinstance(detail, dict):
            self.code = detail.get("code")
            self.message = detail.get("message") or json.dumps(detail, ensure_ascii=False)
            self.detail_obj = detail
        elif isinstance(detail, str):
            self.code = None
            self.message = detail
            self.detail_obj = {"detail": detail}
        else:
            self.code = None
            self.message = f"HTTP {status}"
            self.detail_obj = {}
        super().__init__(f"[{status}] {self.code or '-'} {self.message}")


class Client:
    def __init__(self, base_url: str, timeout: float = 30.0):
        self.base = base_url.rstrip("/")
        self.timeout = timeout

    def _url(self, path: str) -> str:
        # 中文路径必须 percent-quote；safe="/" 保留路径分隔。
        return self.base + urllib.parse.quote(path, safe="/?=&")

    def call(self, method: str, path: str, body: Any = None, timeout: float | None = None):
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(
            self._url(path), data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                return resp.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                payload = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                payload = {"raw": raw}
            raise ApiError(e.code, payload, self._url(path)) from None

    def get(self, path: str):
        _, data = self.call("GET", path)
        return data

    def post(self, path: str, body: Any = None):
        _, data = self.call("POST", path, body if body is not None else {})
        return data

    def post_raw_status(self, path: str, body: Any = None):
        """返回 (status, data)，不把 4xx/5xx 抛成异常（故障注入用）。"""
        try:
            return self.call("POST", path, body if body is not None else {})
        except ApiError as e:
            return e.status, e.payload

    # ---- 六个被摸的面：握手轨 / 配网闸 / 凭证匣 / 核读廊 / 待入网册 / 配网规 ----
    def steps(self) -> list[dict]:
        return self.get("/api/握手轨")

    def sessions(self) -> list[dict]:
        return self.get("/api/配网闸")

    def creds(self) -> list[dict]:
        return self.get("/api/凭证匣")

    def verify(self) -> list[dict]:
        return self.get("/api/核读廊")

    def devices(self) -> list[dict]:
        return self.get("/api/待入网册")

    def rules(self) -> dict:
        return self.get("/api/配网规")

    def health(self) -> dict:
        return self.get("/api/健康")


def find_server_python() -> str:
    env_py = os.environ.get("NETBOND_SERVER_PY")
    if env_py and Path(env_py).exists():
        return env_py
    venv_py = REPO_ROOT / ".venv" / "bin" / "python"
    if venv_py.exists():
        return str(venv_py)
    return sys.executable


def _has_web_deps(py: str) -> bool:
    try:
        r = subprocess.run(
            [py, "-c", "import fastapi, uvicorn, pydantic"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
        )
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def ensure_server_python() -> str:
    """选一个能跑 uvicorn+fastapi 的解释器；缺失时就地建 venv 装 requirements。

    夹具脚本自身只用标准库（系统 python3 即可）；被测服务需要后端依赖。
    """
    candidates = []
    env_py = os.environ.get("NETBOND_SERVER_PY")
    if env_py:
        candidates.append(env_py)
    candidates += [str(REPO_ROOT / ".venv" / "bin" / "python"), sys.executable]
    for py in candidates:
        if Path(py).exists() and _has_web_deps(py):
            return py
    # 兜底：在仓库 .venv 建隔离环境并安装后端固定依赖（需要网络或 pip 缓存）。
    venv_py = REPO_ROOT / ".venv" / "bin" / "python"
    if not venv_py.exists():
        print(f"[harness] 未找到带 fastapi/uvicorn 的解释器，创建 {REPO_ROOT / '.venv'} …")
        subprocess.run([sys.executable, "-m", "venv", str(REPO_ROOT / ".venv")], check=True, timeout=180)
    print("[harness] 安装后端依赖 backend/requirements.txt …")
    subprocess.run(
        [str(REPO_ROOT / ".venv" / "bin" / "pip"), "install", "-q",
         "-r", str(BACKEND_DIR / "requirements.txt")],
        check=True, timeout=600,
    )
    if not _has_web_deps(str(venv_py)):
        raise RuntimeError("后端依赖安装后仍无法 import fastapi/uvicorn，请手工安装 backend/requirements.txt")
    return str(venv_py)


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


@dataclass
class Server:
    base_url: str
    proc: subprocess.Popen | None = None
    db_path: Path | None = None
    workdir: Path | None = None
    log_path: Path | None = None

    @classmethod
    def spawn(cls, startup_timeout: float = 45.0) -> "Server":
        port = free_port()
        workdir = Path(tempfile.mkdtemp(prefix="netbond-accept-"))
        db_path = workdir / "netbond.db"
        log_path = workdir / "server.log"
        log_f = open(log_path, "w", encoding="utf-8")  # noqa: SIM115 - 生命周期随 Server
        env = dict(os.environ)
        env.update(
            {
                "NETBOND_DB": str(db_path),
                "PYTHONPATH": str(BACKEND_DIR),
                "PYTHONUNBUFFERED": "1",
            }
        )
        proc = subprocess.Popen(
            [ensure_server_python(), "-m", "uvicorn", "app.main:app",
             "--host", "127.0.0.1", "--port", str(port)],
            cwd=str(BACKEND_DIR),
            env=env,
            stdout=log_f,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )
        base = f"http://127.0.0.1:{port}"
        # Client 的 base 是站点根；所有调用路径自带 /api 前缀。
        client = Client(base, timeout=5)
        deadline = time.time() + startup_timeout
        last_err = ""
        while time.time() < deadline:
            if proc.poll() is not None:
                log_tail = log_path.read_text(encoding="utf-8", errors="replace")[-4000:]
                raise RuntimeError(f"后端进程提前退出 rc={proc.returncode}\n{log_tail}")
            try:
                client.health()
                return cls(base_url=base, proc=proc, db_path=db_path,
                           workdir=workdir, log_path=log_path)
            except Exception as e:  # noqa: BLE001 - 启动轮询
                last_err = str(e)
                time.sleep(0.25)
        log_tail = log_path.read_text(encoding="utf-8", errors="replace")[-4000:]
        proc.terminate()
        raise RuntimeError(f"后端在 {startup_timeout}s 内未就绪：{last_err}\n{log_tail}")

    @classmethod
    def attach(cls, base_url: str) -> "Server":
        base = base_url.rstrip("/")
        Client(base, timeout=5).health()
        return cls(base_url=base)

    def stop(self) -> None:
        if self.proc is None:
            return
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=10)

    def log_tail(self, n: int = 3000) -> str:
        if not self.log_path or not self.log_path.exists():
            return ""
        return self.log_path.read_text(encoding="utf-8", errors="replace")[-n:]


class Report:
    def __init__(self, script: str, report_dir: Path | None = None):
        self.script = script
        self.checks: list[dict[str, Any]] = []
        self.artifacts: dict[str, Any] = {}
        self.started = time.strftime("%Y-%m-%dT%H:%M:%S")
        self.report_dir = report_dir or REPORT_DIR
        self._failures: list[str] = []

    def check(self, cond: bool, name: str, detail: str = "", evidence: Any = None) -> bool:
        ok = bool(cond)
        self.checks.append({
            "name": name, "ok": ok,
            "detail": detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False),
            "evidence": evidence,
        })
        tag = "PASS" if ok else "FAIL"
        line = f"[{tag}] {name}"
        if detail and not ok:
            line += f" — {detail}"
        print(line)
        if not ok:
            self._failures.append(name)
        return ok

    def section(self, title: str) -> None:
        print(f"\n===== {title} =====")

    def attach(self, key: str, value: Any) -> None:
        self.artifacts[key] = value

    @property
    def failed(self) -> int:
        return len(self._failures)

    def write(self) -> Path:
        self.report_dir.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y%m%d-%H%M%S")
        payload = {
            "script": self.script,
            "started_at": self.started,
            "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "total": len(self.checks),
            "passed": sum(1 for c in self.checks if c["ok"]),
            "failed": self.failed,
            "failures": self._failures,
            "checks": self.checks,
            "artifacts": self.artifacts,
        }
        path = self.report_dir / f"{self.script}-{ts}.json"
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        latest = self.report_dir / f"latest-{self.script}.json"
        latest.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    def finish(self) -> int:
        path = self.write()
        print(f"\n--- {self.script}: {len(self.checks) - self.failed}/{len(self.checks)} 通过；"
              f"证据报告 {path}")
        if self._failures:
            print("失败断言：")
            for n in self._failures:
                print(f"  - {n}")
            return 1
        print("全部断言通过 ✅")
        return 0


# ---------------- 场景辅助（每个脚本共用，保证「先读状态再点重试」等纪律） ----------------

def unique_serial(prefix: str) -> str:
    return f"{prefix}-{time.strftime('%m%d%H%M%S')}-{os.getpid()}-{int(time.time() * 1000) % 100000}"


def register_device(client: Client, name: str, serial: str | None = None) -> dict:
    return client.post("/api/待入网册", {"name": name, "serial": serial or unique_serial("NB-FIX")})


def open_session(client: Client, device_id: int, window_sec: int | None = None) -> dict:
    body: dict[str, Any] = {"device_id": device_id}
    if window_sec is not None:
        body["window_sec"] = window_sec
    return client.post("/api/配网闸/开闸", body)


def set_retry_policy(client: Client, policy: str) -> dict:
    """写站规并立刻现读回证（配网规现读）。"""
    client.post("/api/配网规", {"retry_policy": policy})
    rules = client.rules()
    assert rules.get("retry_policy") == policy, f"站规回读不符：{rules.get('retry_policy')} != {policy}"
    return rules


def read_session(client: Client, session_id: int) -> dict:
    """失败后先读会话状态：从配网闸现读指定会话。"""
    for s in client.sessions():
        if int(s["id"]) == int(session_id):
            return s
    raise AssertionError(f"配网闸读不到会话 {session_id}")


def steps_of(client: Client, session_id: int) -> list[dict]:
    return [r for r in client.steps() if int(r["session_id"]) == int(session_id)]


def verify_kind(client: Client, kind: str, session_id: int | None = None) -> list[dict]:
    rows = [r for r in client.verify() if r["kind"] == kind]
    if session_id is not None:
        rows = [r for r in rows if int(r["ref_id"]) == int(session_id)]
    return rows


def rejection_rows(client: Client, session_id: int, code: str | None = None) -> list[dict]:
    rows = verify_kind(client, "拒写", session_id)
    if code:
        rows = [r for r in rows if code in (r.get("projection") or "")]
    return rows


def fail_step(client: Client, session_id: int, detail: str = "夹具制造一步失败") -> dict:
    return client.post("/api/握手轨/推进一步",
                       {"session_id": session_id, "ok": False, "detail": detail})


def pass_step(client: Client, session_id: int, detail: str = "夹具推进通过") -> dict:
    return client.post("/api/握手轨/推进一步",
                        {"session_id": session_id, "ok": True, "detail": detail})


def click_retry(client: Client, session_id: int, ok: bool = True,
                detail: str = "夹具点重试", fault: str | None = None) -> dict:
    """模拟「失败回执旁重试钮」：先从配网闸读会话状态，确认仍是握手失败，再点重试。

    返回重试回执；若服务端拒绝则抛 ApiError（由调用方用 expect_refused 接）。
    """
    pre = read_session(client, session_id)
    if pre.get("status") != "握手失败":
        raise AssertionError(
            f"点重试前会话{session_id}状态为 {pre.get('status')}，不是『握手失败』；"
            "纪律要求失败后先读会话状态再点重试"
        )
    body: dict[str, Any] = {"session_id": session_id, "ok": ok, "detail": detail}
    if fault:
        body["fault"] = fault
    return client.post("/api/握手轨/重试", body)


def direct_retry(client: Client, session_id: int, ok: bool = True,
                 fault: str | None = None) -> tuple[int, dict]:
    """不做前置状态读取的直推（用于关后旧会话再推等拒写探针）。"""
    body: dict[str, Any] = {"session_id": session_id, "ok": ok}
    if fault:
        body["fault"] = fault
    return client.post_raw_status("/api/握手轨/重试", body)


def close_gate(client: Client, session_id: int) -> dict:
    return client.post(f"/api/配网闸/{session_id}/关闸", {})


def expect_refused(rep: Report, fn, code: str, name: str,
                   status: int = 409, session_id: int | None = None) -> ApiError | None:
    """断言一次写操作被拒：HTTP 409 + 结构化 code，并返回异常对象。"""
    try:
        fn()
    except ApiError as e:
        ok = e.status == status and e.code == code
        extra = ""
        if session_id is not None and e.detail_obj.get("session_id") != session_id:
            extra = f"；回带 session_id={e.detail_obj.get('session_id')} 期望 {session_id}"
            ok = False
        rep.check(ok, name, f"got status={e.status} code={e.code} msg={e.message}{extra}",
                  evidence=e.payload)
        return e
    rep.check(False, name, "操作未被拒绝（服务端放行了本应拒写的请求）")
    return None


def corroborate_failure(rep: Report, client: Client, sid: int, receipt: dict,
                        label: str) -> None:
    """失败三面对证：失败回执(握手轨) + 配网闸会话态 + 核读廊失败行。

    失败色（前端 CSS pill）永远不是完工/失败判定证据；这里只认落库事实。
    """
    rep.check(receipt.get("result") == "失败", f"{label}·失败回执 result=失败",
              evidence=receipt)
    s = read_session(client, sid)
    rep.check(s.get("status") == "握手失败",
              f"{label}·配网闸会话{sid}现读为握手失败", f"status={s.get('status')} detail={s.get('detail')}",
              evidence=s)
    frows = verify_kind(client, "握手失败", sid)
    want = f"回执#{receipt.get('id')}"
    hit = [r for r in frows if want in (r.get("projection") or "")]
    rep.check(bool(hit), f"{label}·核读廊有失败行旁证（ref_id=会话{sid} 且挂回执#{receipt.get('id')}）",
              f"失败行={[(r['id'], r['projection']) for r in frows]}")


def db_readonly(db_path: Path, sql: str, params: tuple = ()) -> list[dict]:
    """夹具自起服务时，直接只读打开临时库做水位深核（--base-url 模式不可用则跳过）。"""
    import sqlite3
    uri = f"file:{db_path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def add_common_args(parser) -> None:
    parser.add_argument("--base-url", default=os.environ.get("NETBOND_BASE_URL"),
                        help="对已运行服务打；缺省则自动起隔离 uvicorn + 临时库")
    parser.add_argument("--report-dir", default=None, help="证据 JSON 输出目录")
    parser.add_argument("--keep-workdir", action="store_true",
                        help="保留自动起服务的临时目录与数据库（排障用）")


def run_script(main_fn, script_name: str, argv: list[str] | None = None) -> int:
    """脚本入口包装：解析参数、起/挂服务、构造 Client+Report，交给 main_fn(ctx)。"""
    import argparse

    parser = argparse.ArgumentParser(description=f"netbond 验收夹具：{script_name}")
    add_common_args(parser)
    args = parser.parse_args(argv)

    report = Report(script_name, Path(args.report_dir) if args.report_dir else None)
    server: Server | None = None
    client: Client | None = None
    rc = 0
    try:
        if args.base_url:
            server = Server.attach(args.base_url)
            client = Client(args.base_url.rstrip("/"))
            print(f"[mode] 附加到已运行服务 {args.base_url}（不做直连库深核）")
        else:
            server = Server.spawn()
            client = Client(server.base_url)
            print(f"[mode] 自动起隔离服务 {server.base_url}；临时库 {server.db_path}")
        ctx = Ctx(client=client, report=report, server=server, args=args)
        rc = main_fn(ctx) or 0
    except Exception as e:  # noqa: BLE001 - 夹具顶层兜底，输出日志便于复跑
        import traceback
        traceback.print_exc()
        report.check(False, "夹具执行异常", repr(e))
        if server is not None and server.log_path:
            print("\n----- server.log tail -----")
            print(server.log_tail())
        rc = 1
    finally:
        if server is not None and not args.base_url:
            if args.keep_workdir:
                print(f"[keep] 保留工作目录 {server.workdir}")
            else:
                server.stop()
                if server.workdir and server.workdir.exists():
                    import shutil
                    shutil.rmtree(server.workdir, ignore_errors=True)
        rc = report.finish()
    return rc


@dataclass
class Ctx:
    client: Client
    report: Report
    server: Server | None
    args: Any

    @property
    def db_path(self) -> Path | None:
        return self.server.db_path if self.server else None
