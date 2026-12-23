#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Jetson 协议层性能测试台 - 纯 Python 标准库后端服务端（默认端口 8688，不与产线版 8686 冲突）。"""

import argparse
import glob
import json
import mimetypes
import os
import shutil
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler
from typing import Any, Dict

from app import baseline_report, diag_monitor, profiles, sysinfo
from app.bench_runner import BENCH_META, BENCH_RUNNER, PRESET_PARAMS, compile_native_probe
from app.benchmarks.eth_bench import list_physical_eth_ifaces
from app.benchmarks.modem5g_bench import discover_5g_modem
from app.benchmarks.usb_bench import discover_usb_storage_targets
from app.compat import ThreadingHTTPServer
from app.utils import (
    BASE_DIR,
    LOG_BUS,
    REPORTS_DIR,
    WEB_DIR,
    get_app_version,
    get_deb_package_info,
    read_text,
    run_cmd,
)

BRANDING_FILE = os.path.join(BASE_DIR, "branding.json")


def _load_branding() -> Dict[str, Any]:
    default = {
        "app_title": "Jetson 协议层性能测试台",
        "app_subtitle": "DVT 深度协议压测与性能分析系统",
        "company_name": "Mscape R&D Bench",
        "logo_path": "/mscape_logo.png",
        "show_logo": True,
        "show_subtitle": True,
    }
    if os.path.isfile(BRANDING_FILE):
        try:
            with open(BRANDING_FILE, "r", encoding="utf-8") as f:
                default.update(json.load(f))
        except Exception:
            pass
    return default


def _discover_all_hardware(keyword_5g: str = "RM500U-CNV") -> Dict[str, Any]:
    serial_ports = sorted(glob.glob("/dev/ttyTHS*") + glob.glob("/dev/ttyAMA*") + glob.glob("/dev/ttyUSB*"))
    can_ifaces = sorted(os.path.basename(p) for p in glob.glob("/sys/class/net/can*"))
    spi_devs = sorted(glob.glob("/dev/spidev*"))
    i2c_buses = sorted(os.path.basename(p) for p in glob.glob("/dev/i2c-*"))
    wifi_ifaces = sorted(os.path.basename(p) for p in glob.glob("/sys/class/net/wl*"))
    return {
        "eth_ifaces": list_physical_eth_ifaces(),
        "usb_storage": discover_usb_storage_targets(),
        "modem5g": discover_5g_modem(keyword_5g),
        "serial_ports": serial_ports,
        "can_ifaces": can_ifaces,
        "spi_devices": spi_devs,
        "i2c_buses": i2c_buses,
        "wifi_ifaces": wifi_ifaces,
        "tools": {
            "iperf3": bool(shutil.which("iperf3")),
            "ethtool": bool(shutil.which("ethtool")),
            "gpioset": bool(shutil.which("gpioset")),
            "i2cdetect": bool(shutil.which("i2cdetect")),
            "lspci": bool(shutil.which("lspci")),
            "iw": bool(shutil.which("iw")),
            "gcc": bool(shutil.which("gcc")),
        },
    }


def _install_offline_debs() -> Dict[str, Any]:
    """一键静默安装内置 offline_packages/ 中的协议测试依赖包（iperf3/can-utils/ethtool/gpiod/i2c-tools/spidev 等）。"""
    pkg_root = os.path.join(BASE_DIR, "offline_packages")
    if not os.path.isdir(pkg_root):
        return {"ok": False, "error": "未找到 offline_packages 目录"}
    os_rel = read_text("/etc/os-release", "")
    sub = "ubuntu24.04_arm64" if "24.04" in os_rel else "ubuntu22.04_arm64"
    target_dir = os.path.join(pkg_root, sub)
    if not os.path.isdir(target_dir):
        target_dir = os.path.join(pkg_root, "ubuntu24.04_arm64")
    debs = sorted(glob.glob(os.path.join(target_dir, "*.deb")))
    if not debs:
        return {"ok": False, "error": "目录 {} 下未找到 .deb 离线包".format(target_dir)}
    LOG_BUS.log("system", "开始离线安装 {} 个依赖包 ({})...".format(len(debs), sub), "INFO")
    r = run_cmd(["dpkg", "-i", "--force-depends"] + debs, timeout=90)
    ok = (r.returncode == 0)
    LOG_BUS.log("system", "离线依赖安装{}".format("完成" if ok else "存在告警: " + (r.stderr or "")[:160]), "PASS" if ok else "WARN")
    return {"ok": ok, "bundle": sub, "count": len(debs), "output": (r.stdout + "\n" + r.stderr)[-1200:]}


class BenchRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def _send_json(self, data: Any, status: int = 200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: str, download_name: str = ""):
        if not os.path.isfile(path):
            self.send_error(404, "File Not Found")
            return
        ctype, _ = mimetypes.guess_type(path)
        if not ctype:
            ctype = "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        with open(path, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if download_name:
            self.send_header("Content-Disposition", 'attachment; filename="{}"'.format(download_name))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _read_json_body(self) -> Dict[str, Any]:
        cl = int(self.headers.get("Content-Length") or "0")
        if cl <= 0:
            return {}
        raw = self.rfile.read(cl).decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        try:
            if path in ("/", "/index.html"):
                return self._send_file(os.path.join(WEB_DIR, "index.html"))
            if path in ("/styles.css", "/app.js", "/logo.svg", "/mscape_logo.png"):
                return self._send_file(os.path.join(WEB_DIR, path.lstrip("/")))

            if path == "/api/health":
                is_root = (os.geteuid() == 0) if hasattr(os, "geteuid") else True
                return self._send_json({
                    "ok": True,
                    "app": "jetson-protocol-bench",
                    "version": get_app_version(),
                    "is_root": is_root,
                    "deb": get_deb_package_info(),
                    "modules": [{"key": k, "label": v["label"]} for k, v in BENCH_META.items()],
                    "presets": list(PRESET_PARAMS.keys()),
                })

            if path == "/api/branding":
                return self._send_json(_load_branding())

            if path == "/api/sysinfo":
                return self._send_json(sysinfo.get_system_version_info())

            if path == "/api/devices":
                return self._send_json(sysinfo.get_loaded_devices())

            if path == "/api/discover":
                kw = (qs.get("modem_kw") or ["RM500U-CNV"])[0]
                return self._send_json(_discover_all_hardware(kw))

            if path == "/api/jtop":
                return self._send_json(diag_monitor.get_jtop_metrics())

            if path == "/api/topology":
                return self._send_json(diag_monitor.get_full_topology())

            if path == "/api/dmesg":
                level = (qs.get("level") or ["important"])[0]
                kw = (qs.get("q") or [""])[0]
                limit = int((qs.get("limit") or ["200"])[0])
                return self._send_json(diag_monitor.DMESG_MONITOR.query(
                    only_important=(level == "important"), keyword=kw, limit=limit
                ))

            if path == "/api/logs":
                after = int((qs.get("after") or ["0"])[0])
                return self._send_json(LOG_BUS.since(after_seq=after))

            if path == "/api/bench/status":
                return self._send_json(BENCH_RUNNER.get_status())

            # 多型号 / 多硬件版本配置文件接口（与产线版 100% 互通）
            if path == "/api/profiles":
                profs = profiles.list_profiles()
                series_list = []
                for p in profs:
                    s = p.get("series") or "自定义系列"
                    if s not in series_list:
                        series_list.append(s)
                return self._send_json({"profiles": profs, "series_list": series_list})

            if path == "/api/profiles/template":
                tpl_bytes = profiles.get_json_template_text().encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="jetson_model_template.json"')
                self.send_header("Content-Length", str(len(tpl_bytes)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(tpl_bytes)
                return

            if path.startswith("/api/profiles/"):
                pid = urllib.parse.unquote(path[len("/api/profiles/"):])
                return self._send_json(profiles.load_profile(pid))

            if path == "/api/baselines":
                return self._send_json({"baselines": baseline_report.list_baselines()})

            if path == "/api/reports":
                return self._send_json({"files": baseline_report.list_reports()})

            if path.startswith("/api/reports/file/"):
                fname = os.path.basename(urllib.parse.unquote(path[len("/api/reports/file/"):]))
                dl = (qs.get("download") or ["0"])[0] == "1"
                return self._send_file(os.path.join(REPORTS_DIR, fname), download_name=fname if dl else "")

            return self._send_json({"ok": False, "error": "未知接口: " + path}, status=404)
        except FileNotFoundError as e:
            return self._send_json({"ok": False, "error": str(e)}, status=404)
        except Exception as e:
            return self._send_json({"ok": False, "error": str(e)}, status=500)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        try:
            body = self._read_json_body()

            if path == "/api/logs/clear":
                LOG_BUS.clear()
                return self._send_json({"ok": True})

            if path == "/api/dmesg/clear":
                diag_monitor.DMESG_MONITOR.clear_buffer()
                return self._send_json({"ok": True})

            # 协议压测调度
            if path == "/api/bench/start":
                modules = body.get("modules") or []
                prof = body.get("profile") or {}
                preset = str(body.get("preset") or "standard")
                params_map = body.get("params") or {}
                return self._send_json(BENCH_RUNNER.start(modules, prof, preset=preset, params_map=params_map))

            if path == "/api/bench/stop":
                return self._send_json(BENCH_RUNNER.stop())

            if path == "/api/bench/clear":
                return self._send_json(BENCH_RUNNER.clear_results())

            if path == "/api/bench/compile_probe":
                return self._send_json(compile_native_probe())

            if path == "/api/offline/install":
                return self._send_json(_install_offline_debs())

            # 配置文件管理
            if path == "/api/profiles/save":
                pid = body.get("id") or body.get("model") or "Custom"
                data = body.get("profile") or body
                saved = profiles.save_profile(pid, data)
                LOG_BUS.log("profile", "已保存机型配置: {} ({}.json)".format(saved.get("model"), saved.get("_id")), "PASS")
                return self._send_json({"ok": True, "profile": saved})

            if path == "/api/profiles/import":
                res = profiles.import_profile_content(body.get("content", ""), body.get("filename", "imported.json"))
                s = res["summary"]
                LOG_BUS.log("profile", "已导入型号 [{}]: GPIO={}组, 485={}组, CAN={}组".format(
                    s["model"], s["gpio_count"], s["rs485_count"], s["can_count"]
                ), "PASS")
                return self._send_json(res)

            if path == "/api/profiles/derive":
                res = profiles.derive_profile(
                    base_id=body.get("base_id", ""),
                    new_product=body.get("product", ""),
                    new_hw_rev=body.get("hw_rev", ""),
                    new_series=body.get("series", ""),
                    new_description=body.get("description", ""),
                    overwrite=bool(body.get("overwrite", False)),
                )
                return self._send_json(res)

            if path == "/api/profiles/diff":
                return self._send_json(profiles.diff_profiles(body.get("id_a", ""), body.get("id_b", "")))

            if path == "/api/profiles/delete":
                return self._send_json({"ok": profiles.delete_profile(body.get("id", ""))})

            # 性能基线与 DVT 报告
            if path == "/api/baselines/save":
                st = BENCH_RUNNER.get_status()
                results = body.get("results") or st.get("results") or {}
                res = baseline_report.save_baseline(
                    name=body.get("name", ""),
                    model=body.get("model") or st.get("model") or "Unknown",
                    results=results,
                    note=body.get("note", ""),
                )
                LOG_BUS.log("baseline", "已保存性能基线: {}".format(res["baseline"]["name"]), "PASS")
                return self._send_json(res)

            if path == "/api/baselines/compare":
                st = BENCH_RUNNER.get_status()
                results = body.get("results") or st.get("results") or {}
                return self._send_json(baseline_report.compare_with_baseline(body.get("baseline_id", ""), results))

            if path == "/api/baselines/delete":
                return self._send_json({"ok": baseline_report.delete_baseline(body.get("id", ""))})

            if path == "/api/reports/generate":
                st = BENCH_RUNNER.get_status()
                results = body.get("results") or st.get("results") or {}
                model = body.get("model") or st.get("model") or "Unknown"
                base_id = body.get("baseline_id") or ""
                base_cmp = None
                if base_id:
                    try:
                        base_cmp = baseline_report.compare_with_baseline(base_id, results)
                    except Exception:
                        base_cmp = None
                sinfo = sysinfo.get_system_version_info()
                rep = baseline_report.generate_dvt_report(model, sinfo, results, baseline_cmp=base_cmp)
                LOG_BUS.log("report", "已生成 DVT 性能报告: {} / {}".format(rep["html"], rep["csv"]), "PASS")
                return self._send_json(rep)

            if path == "/api/reports/delete":
                return self._send_json({"ok": baseline_report.delete_report(body.get("name", ""))})

            return self._send_json({"ok": False, "error": "未知接口: " + path}, status=404)
        except ValueError as e:
            return self._send_json({"ok": False, "error": str(e)}, status=400)
        except FileNotFoundError as e:
            return self._send_json({"ok": False, "error": str(e)}, status=404)
        except Exception as e:
            return self._send_json({"ok": False, "error": str(e)}, status=500)


def main():
    parser = argparse.ArgumentParser(description="Jetson 协议层性能测试台后端服务")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8688)
    args = parser.parse_args()

    LOG_BUS.log("system", "Jetson 协议层性能测试台 v{} 启动监听 http://{}:{}".format(
        get_app_version(), args.host, args.port
    ), "PASS")
    httpd = ThreadingHTTPServer((args.host, args.port), BenchRequestHandler)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
