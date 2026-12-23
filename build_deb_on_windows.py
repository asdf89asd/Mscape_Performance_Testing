#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在 Windows 上零依赖一键构建「Jetson 协议层性能测试台」单文件离线安装包 (.deb)。
- 独立包名：jetson-protocol-bench
- 独立安装目录：/opt/jetson_protocol_bench
- 独立监听端口：8688（与产线版 jetson-factory-tester:8686 完美共存，互不冲突）
- 独立桌面图标：「Jetson 协议性能测试台」
"""

import io
import os
import sys
import tarfile
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DIST_DIR = os.path.join(BASE_DIR, "dist")
TEXT_EXTS = (".py", ".sh", ".json", ".html", ".css", ".js", ".md", ".c", ".desktop", ".service", ".txt", ".svg")
EXEC_EXTS = (".sh",)

SYSTEMD_SERVICE = """[Unit]
Description=Jetson Protocol Layer Performance Benchmark Service
After=network-online.target graphical.target
Wants=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=/opt/jetson_protocol_bench
UnsetEnvironment=PYTHONHOME CONDA_PREFIX CONDA_DEFAULT_ENV VIRTUAL_ENV
ExecStart=/usr/bin/env -u PYTHONHOME /usr/bin/python3 /opt/jetson_protocol_bench/server.py --host 0.0.0.0 --port 8688
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
"""

DESKTOP_ENTRY = """[Desktop Entry]
Version=1.0
Type=Application
Name=Jetson 协议性能测试台
Comment=Jetson DVT 协议层深度性能压测与分析系统（端口 8688）
Exec=/usr/local/bin/jetson-protocol-bench
Icon=utilities-system-monitor
Terminal=false
Categories=Development;Utility;
"""

CLI_LAUNCHER = """#!/usr/bin/env bash
set -e

if ! systemctl is-active --quiet jetson-protocol-bench.service 2>/dev/null; then
    if command -v pkexec >/dev/null 2>&1 && [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]]; then
        pkexec systemctl start jetson-protocol-bench.service || true
    else
        sudo systemctl start jetson-protocol-bench.service || sudo bash /opt/jetson_protocol_bench/start_bench.sh --daemon
    fi
fi

if [[ -n "${DISPLAY:-}" && -z "${XAUTHORITY:-}" && -n "${SUDO_USER:-}" ]]; then
    SUDO_UID_VAL="$(id -u "$SUDO_USER" 2>/dev/null || true)"
    SUDO_HOME_VAL="$(eval echo "~$SUDO_USER" 2>/dev/null || true)"
    for xauth_cand in "/run/user/${SUDO_UID_VAL}/gdm/Xauthority" "${SUDO_HOME_VAL}/.Xauthority"; do
        if [[ -r "$xauth_cand" ]]; then
            export XAUTHORITY="$xauth_cand"
            break
        fi
    done
fi

if [[ -n "${WAYLAND_DISPLAY:-}" && -n "${DISPLAY:-}" ]]; then
    export GDK_BACKEND="${GDK_BACKEND:-x11}"
    export QT_QPA_PLATFORM="${QT_QPA_PLATFORM:-xcb}"
fi

echo "Jetson 协议性能测试台已运行: http://127.0.0.1:8688"

if [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]]; then
    if [[ -x /usr/bin/python3 ]]; then
        exec env -u PYTHONHOME -u CONDA_PREFIX /usr/bin/python3 /opt/jetson_protocol_bench/desktop_app.py http://127.0.0.1:8688
    fi
    for py in python3 python3.12 python3.11 python3.10 python3.9 python3.8 python3.7 python3.6; do
        if command -v "$py" >/dev/null 2>&1; then
            exec env -u PYTHONHOME "$py" /opt/jetson_protocol_bench/desktop_app.py http://127.0.0.1:8688
        fi
    done
fi
"""

POSTINST_SCRIPT = """#!/usr/bin/env bash
set -e

mkdir -p /opt/jetson_protocol_bench/logs /opt/jetson_protocol_bench/baselines /opt/jetson_protocol_bench/reports /opt/jetson_protocol_bench/assets/native_bins
chmod +x /opt/jetson_protocol_bench/*.sh /opt/jetson_protocol_bench/server.py /opt/jetson_protocol_bench/desktop_app.py /opt/jetson_protocol_bench/assets/stress_bins/* /usr/local/bin/jetson-protocol-bench 2>/dev/null || true

# 若板卡有 gcc，静默预编译高精度原生 C 探针（失败不影响纯 Python 引擎运行）
if command -v gcc >/dev/null 2>&1 && [[ -f /opt/jetson_protocol_bench/native_src/gpio_can_probe.c ]]; then
    gcc -O2 -o /opt/jetson_protocol_bench/assets/native_bins/gpio_can_probe /opt/jetson_protocol_bench/native_src/gpio_can_probe.c 2>/dev/null || true
    chmod +x /opt/jetson_protocol_bench/assets/native_bins/gpio_can_probe 2>/dev/null || true
fi

if command -v systemctl >/dev/null 2>&1; then
    systemctl daemon-reload || true
    systemctl enable jetson-protocol-bench.service || true
    systemctl restart jetson-protocol-bench.service || true
fi

for uhome in /home/*; do
    [[ -d "$uhome/Desktop" ]] || continue
    uname="$(basename "$uhome")"
    id "$uname" >/dev/null 2>&1 || continue
    target="$uhome/Desktop/Jetson协议性能测试台.desktop"
    cp /usr/share/applications/jetson-protocol-bench.desktop "$target"
    chown "$uname:$uname" "$target"
    chmod +x "$target"
    su - "$uname" -c "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$(id -u "$uname")/bus gio set '$target' metadata::trusted true" 2>/dev/null || true
done

echo "============================================================"
echo "  ✅ Jetson 协议层性能测试台安装完成！"
echo "  • 独立后台服务已开机自启（监听 :8688，不与产线版 :8686 冲突）"
echo "  • 双击桌面「Jetson 协议性能测试台」图标即可启动"
echo "  • 局域网浏览器访问: http://<Jetson-IP>:8688"
echo "============================================================"
exit 0
"""

PRERM_SCRIPT = """#!/usr/bin/env bash
set -e
if [[ "$1" == "remove" || "$1" == "purge" ]]; then
    if command -v systemctl >/dev/null 2>&1; then
        systemctl stop jetson-protocol-bench.service 2>/dev/null || true
        systemctl disable jetson-protocol-bench.service 2>/dev/null || true
    fi
fi
exit 0
"""


def read_version() -> str:
    vf = os.path.join(BASE_DIR, "VERSION")
    if os.path.isfile(vf):
        with open(vf, "r", encoding="utf-8") as f:
            v = f.read().strip()
            if v:
                return v
    return "1.0.0"


def _add_bytes(tar: tarfile.TarFile, arcname: str, data: bytes, mode: int = 0o644, mtime: int = 0):
    ti = tarfile.TarInfo(name=arcname)
    ti.size = len(data)
    ti.mode = mode
    ti.uid = 0
    ti.gid = 0
    ti.uname = "root"
    ti.gname = "root"
    ti.mtime = mtime or int(time.time())
    tar.addfile(ti, io.BytesIO(data))


def _add_dir(tar: tarfile.TarFile, arcname: str, mode: int = 0o755, mtime: int = 0):
    ti = tarfile.TarInfo(name=arcname)
    ti.type = tarfile.DIRTYPE
    ti.mode = mode
    ti.uid = 0
    ti.gid = 0
    ti.uname = "root"
    ti.gname = "root"
    ti.mtime = mtime or int(time.time())
    tar.addfile(ti)


def _ar_member(name: str, data: bytes, mtime: int) -> bytes:
    header = "{:<16}{:<12}{:<6}{:<6}{:<8}{:<10}`\n".format(name, mtime, "0", "0", "100644", len(data)).encode("ascii")
    assert len(header) == 60
    pad = b"\n" if len(data) % 2 == 1 else b""
    return header + data + pad


def build_deb(version: str) -> str:
    os.makedirs(DIST_DIR, exist_ok=True)
    now = int(time.time())
    data_buf = io.BytesIO()
    installed_bytes = 0

    include_roots = [
        "app", "web", "profiles", "templates", "assets", "native_src", "offline_packages",
        "server.py", "desktop_app.py", "VERSION", "branding.json", "start_bench.sh", "README.md",
    ]

    with tarfile.open(fileobj=data_buf, mode="w:gz", format=tarfile.GNU_FORMAT) as tar:
        for d in (
            "./opt",
            "./opt/jetson_protocol_bench",
            "./opt/jetson_protocol_bench/logs",
            "./opt/jetson_protocol_bench/baselines",
            "./opt/jetson_protocol_bench/reports",
            "./opt/jetson_protocol_bench/assets",
            "./opt/jetson_protocol_bench/assets/native_bins",
            "./etc",
            "./etc/mscape-tools.d",
            "./etc/systemd",
            "./etc/systemd/system",
            "./usr",
            "./usr/local",
            "./usr/local/bin",
            "./usr/share",
            "./usr/share/applications",
        ):
            _add_dir(tar, d, 0o755, now)

        for entry in include_roots:
            src = os.path.join(BASE_DIR, entry)
            if not os.path.exists(src):
                continue
            if os.path.isfile(src):
                with open(src, "rb") as f:
                    raw = f.read()
                if entry.endswith(TEXT_EXTS) or entry == "VERSION":
                    raw = raw.replace(b"\r\n", b"\n")
                mode = 0o755 if (entry.endswith(EXEC_EXTS) or entry in ("server.py", "desktop_app.py")) else 0o644
                _add_bytes(tar, "./opt/jetson_protocol_bench/" + entry, raw, mode=mode, mtime=now)
                installed_bytes += len(raw)
            else:
                for root, dirs, files in os.walk(src):
                    dirs[:] = sorted(d for d in dirs if d not in ("__pycache__", "native_bins"))
                    rel_dir = os.path.relpath(root, BASE_DIR).replace("\\", "/")
                    _add_dir(tar, "./opt/jetson_protocol_bench/" + rel_dir, 0o755, now)
                    for fn in sorted(files):
                        if fn.endswith(".pyc"):
                            continue
                        fpath = os.path.join(root, fn)
                        rel_file = os.path.relpath(fpath, BASE_DIR).replace("\\", "/")
                        with open(fpath, "rb") as f:
                            raw = f.read()
                        if fn.endswith(TEXT_EXTS):
                            raw = raw.replace(b"\r\n", b"\n")
                        mode = 0o755 if (fn.endswith(EXEC_EXTS) or "stress_bins/" in rel_file) else 0o644
                        _add_bytes(tar, "./opt/jetson_protocol_bench/" + rel_file, raw, mode=mode, mtime=now)
                        installed_bytes += len(raw)

        import json as _json
        plugin_manifest = _json.dumps(
            {
                "schema_version": 1,
                "package_name": "jetson-protocol-bench",
                "display_name": "性能测试上位机",
                "category": "性能测试",
                "description": "多协议吞吐、延迟与系统综合性能基准测试平台",
                "version": version,
                "service_name": "jetson-protocol-bench.service",
                "web_port": 8688,
                "web_path": "/",
                "health_endpoint": "/api/health",
                "remote_install_dir": "/opt/jetson_protocol_bench",
                "desktop_cmd": "/usr/local/bin/jetson-protocol-bench",
            },
            ensure_ascii=False,
            indent=2,
        ) + "\n"
        for arc, text, mode in [
            ("./etc/systemd/system/jetson-protocol-bench.service", SYSTEMD_SERVICE, 0o644),
            ("./etc/mscape-tools.d/jetson-protocol-bench.json", plugin_manifest, 0o644),
            ("./usr/share/applications/jetson-protocol-bench.desktop", DESKTOP_ENTRY, 0o644),
            ("./usr/local/bin/jetson-protocol-bench", CLI_LAUNCHER, 0o755),
        ]:
            b = text.replace("\r\n", "\n").encode("utf-8")
            _add_bytes(tar, arc, b, mode=mode, mtime=now)
            installed_bytes += len(b)

    data_tgz = data_buf.getvalue()
    installed_kb = max(1, installed_bytes // 1024)
    control_text = (
        "Package: jetson-protocol-bench\n"
        "Version: {}\n"
        "Section: devel\n"
        "Priority: optional\n"
        "Architecture: all\n"
        "Installed-Size: {}\n"
        "Depends: python3\n"
        "Maintainer: Mscape R&D Team\n"
        "Description: Jetson Protocol Layer Performance Benchmark Suite\n"
        " Deep protocol-layer performance & DVT benchmark workbench for NVIDIA Jetson\n"
        " (GPIO, RS485/232, CAN/CANFD, USB 3.2, Ethernet, SPI, I2C, 5G Modem, PCIe/NVMe/WiFi,\n"
        " Cross-Interference, Baseline Comparison & Self-contained HTML/CSV DVT Reports).\n"
    ).format(version, installed_kb)

    ctrl_buf = io.BytesIO()
    with tarfile.open(fileobj=ctrl_buf, mode="w:gz", format=tarfile.GNU_FORMAT) as tar:
        _add_bytes(tar, "./control", control_text.encode("utf-8"), mode=0o644, mtime=now)
        _add_bytes(tar, "./postinst", POSTINST_SCRIPT.replace("\r\n", "\n").encode("utf-8"), mode=0o755, mtime=now)
        _add_bytes(tar, "./prerm", PRERM_SCRIPT.replace("\r\n", "\n").encode("utf-8"), mode=0o755, mtime=now)
    ctrl_tgz = ctrl_buf.getvalue()

    deb_path = os.path.join(DIST_DIR, "jetson-protocol-bench_{}_offline_all.deb".format(version))
    with open(deb_path, "wb") as out:
        out.write(b"!<arch>\n")
        out.write(_ar_member("debian-binary", b"2.0\n", now))
        out.write(_ar_member("control.tar.gz", ctrl_tgz, now))
        out.write(_ar_member("data.tar.gz", data_tgz, now))
    return deb_path


def main():
    version = sys.argv[1].strip() if len(sys.argv) > 1 else read_version()
    print(">>> 开始构建 Jetson 协议层性能测试台离线安装包 (.deb), 版本: v{}".format(version))
    deb_path = build_deb(version)
    size_mb = os.path.getsize(deb_path) / (1024.0 * 1024.0)
    print("\n[OK] 构建成功！")
    print("   输出文件: {} ({:.2f} MB)".format(deb_path, size_mb))
    print("\n>>> 板卡安装方式（与产线版并存，互不冲突）：")
    print("    1) sudo dpkg -i {}".format(os.path.basename(deb_path)))
    print("    2) 双击桌面「Jetson 协议性能测试台」图标，或局域网访问 http://<Jetson-IP>:8688")


if __name__ == "__main__":
    main()
