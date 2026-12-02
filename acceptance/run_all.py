#!/usr/bin/env python3
"""一键复跑全部五份验收脚本（顺序执行，各自起隔离服务/临时库）。

用法：
  python3 acceptance/run_all.py                # 自动起隔离后端跑全套
  python3 acceptance/run_all.py --base-url http://127.0.0.1:12500
  python3 acceptance/run_all.py --only 03      # 只跑文件名含 03 的脚本

脚本本身只用标准库；被测后端由 netbond_harness 用 /workspace/.venv 的
解释器拉起（或用 NETBOND_SERVER_PY 指定）。
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = [
    "01_fork_retry_assert.py",
    "02_session_crosscheck.py",
    "03_interleave_halfway.py",
    "04_close_reopen_reject.py",
    "05_retry_double_fail.py",
]


def main() -> int:
    args = sys.argv[1:]
    only = None
    if "--only" in args:
        i = args.index("--only")
        only = args[i + 1]
        del args[i:i + 2]
    todo = [s for s in SCRIPTS if (only is None or only in s)]
    if not todo:
        print(f"--only {only!r} 未匹配任何脚本")
        return 2

    results: list[tuple[str, int, float]] = []
    for name in todo:
        path = HERE / name
        print("\n" + "#" * 78)
        print(f"# 运行 {name}")
        print("#" * 78, flush=True)
        t0 = time.time()
        proc = subprocess.run([sys.executable, str(path), *args], cwd=str(HERE.parent))
        dt = time.time() - t0
        results.append((name, proc.returncode, dt))

    print("\n" + "=" * 78)
    print("全套结果汇总")
    print("=" * 78)
    bad = 0
    for name, rc, dt in results:
        tag = "PASS" if rc == 0 else "FAIL"
        if rc != 0:
            bad += 1
        print(f"  [{tag}] {name}  rc={rc}  {dt:.1f}s")
    print("=" * 78)
    print(f"{len(results) - bad}/{len(results)} 份脚本通过")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
