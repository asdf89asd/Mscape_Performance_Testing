#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""02_性能测试_deb 独立构建与 SSH 部署入口（支持单仓独立构建 .deb）。"""

from pathlib import Path
import json
import subprocess
import sys

PROJECT_DIR = Path(__file__).resolve().parent
SHARED_DIR = PROJECT_DIR.parent / "_shared_deploy"


def _standalone_build_deb() -> None:
    """独立克隆本仓库且无上级 _shared_deploy 时，直接调用内置构建脚本产出 .deb。"""
    cfg = json.loads((PROJECT_DIR / "deploy_config.json").read_text(encoding="utf-8"))
    script = (PROJECT_DIR / cfg["deb_build_script"]).resolve()
    print(f"[独立仓库模式] 未检测到上级 _shared_deploy，直接构建板端 .deb: {script.name}", flush=True)
    res = subprocess.run([sys.executable, str(script)], cwd=str(script.parent))
    if res.returncode != 0:
        raise SystemExit(res.returncode)
    print("[提示] 如需 Windows 统一部署总控台，请使用 Mscape_Hub_Console 仓库的 release 分支。", flush=True)


if __name__ == "__main__":
    if (SHARED_DIR / "project_builder.py").is_file():
        if str(SHARED_DIR) not in sys.path:
            sys.path.insert(0, str(SHARED_DIR))
        from project_builder import run_cli

        run_cli(PROJECT_DIR)
    else:
        _standalone_build_deb()
