#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨 Python (3.6 ~ 3.14)、跨 Ubuntu (18.04 / 20.04 / 22.04 / 24.04) 与跨 Jetson 全系 (Nano/TX2/Xavier/Orin/Thor) 兼容层。
参照《系统问题排查》项目实践构建，确保不因 Python/JetPack/Conda/内核差异出现兼容异常。
"""

import copy
import os
import re
import socketserver
from http.server import HTTPServer
from typing import Any, Dict, List, Tuple

# ==================== 1. ThreadingHTTPServer (Py3.6 兼容) ====================
try:
    from http.server import ThreadingHTTPServer  # Py3.7+
except ImportError:
    class ThreadingHTTPServer(socketserver.ThreadingMixIn, HTTPServer):  # type: ignore
        daemon_threads = True


# ==================== 2. dataclass (Py3.6 兼容) ====================
try:
    from dataclasses import dataclass, field  # Py3.7+
except ImportError:
    _MISSING = object()

    class _Field(object):
        def __init__(self, default=_MISSING, default_factory=_MISSING):
            self.default = default
            self.default_factory = default_factory

    def field(default=_MISSING, default_factory=_MISSING):  # type: ignore
        return _Field(default=default, default_factory=default_factory)

    def dataclass(cls):  # type: ignore
        annotations = getattr(cls, "__annotations__", {})
        fields = {}
        for name in annotations:
            val = getattr(cls, name, _MISSING)
            fields[name] = val if isinstance(val, _Field) else _Field(default=val)
        cls.__dataclass_fields__ = fields

        def __init__(self, *args, **kwargs):
            names = list(fields.keys())
            assigned = set()
            for name, arg in zip(names, args):
                setattr(self, name, arg)
                assigned.add(name)
            for name in names:
                if name in assigned:
                    continue
                if name in kwargs:
                    setattr(self, name, kwargs.pop(name))
                else:
                    f = fields[name]
                    if f.default_factory is not _MISSING:
                        setattr(self, name, f.default_factory())
                    elif f.default is not _MISSING:
                        setattr(self, name, f.default)
                    else:
                        raise TypeError("{}() missing required argument: '{}'".format(cls.__name__, name))

        cls.__init__ = __init__
        return cls


# ==================== 3. 全系 NVIDIA Jetson 平台与 L4T/JetPack 动态识别 ====================
_TEGRA_CHIP_MAP = {
    "0x21": ("Tegra210", "Jetson Nano / TX1"),
    "33": ("Tegra210", "Jetson Nano / TX1"),
    "0x18": ("Tegra186", "Jetson TX2 系列"),
    "24": ("Tegra186", "Jetson TX2 系列"),
    "0x19": ("Tegra194", "Jetson Xavier / Xavier NX"),
    "25": ("Tegra194", "Jetson Xavier / Xavier NX"),
    "0x23": ("Tegra234", "Jetson Orin / Orin NX / Orin Nano"),
    "35": ("Tegra234", "Jetson Orin / Orin NX / Orin Nano"),
    "0x26": ("Tegra264", "Jetson Thor 系列"),
    "38": ("Tegra264", "Jetson Thor 系列"),
}

_JETSON_MODULE_HINTS = {
    ("3448", "0000"): "Jetson Nano (SD)",
    ("3448", "0002"): "Jetson Nano (eMMC)",
    ("3448", "0003"): "Jetson Nano 2GB",
    ("3310", "1000"): "Jetson TX2",
    ("3636", "0001"): "Jetson TX2 NX",
    ("2888", "0001"): "Jetson AGX Xavier 16GB",
    ("2888", "0004"): "Jetson AGX Xavier 32GB",
    ("2888", "0005"): "Jetson AGX Xavier 64GB",
    ("2888", "0008"): "Jetson AGX Xavier Industrial",
    ("3668", "0000"): "Jetson Xavier NX (SD)",
    ("3668", "0001"): "Jetson Xavier NX (eMMC)",
    ("3668", "0003"): "Jetson Xavier NX 16GB",
    ("3701", "0000"): "Jetson AGX Orin 32GB",
    ("3701", "0004"): "Jetson AGX Orin 32GB",
    ("3701", "0005"): "Jetson AGX Orin 64GB",
    ("3701", "0008"): "Jetson AGX Orin Industrial",
    ("3767", "0000"): "Jetson Orin NX 16GB",
    ("3767", "0001"): "Jetson Orin NX 8GB",
    ("3767", "0003"): "Jetson Orin Nano 8GB",
    ("3767", "0004"): "Jetson Orin Nano 4GB",
    ("3767", "0005"): "Jetson Orin Nano 8GB (DevKit)",
    ("3834", "0008"): "Jetson AGX Thor",
}


def _safe_read(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read().replace("\x00", " ").strip()
    except Exception:
        return ""


def parse_nv_tegra_release(text: str) -> Dict[str, Any]:
    if not text or not text.strip():
        return {"is_l4t": False, "l4t_version": "", "l4t_major": 0, "jetpack_gen": "", "raw": ""}
    first = text.strip().splitlines()[0].lstrip("#").strip()
    m_rel = re.search(r"R(\d+)\s*\(release\)", first, re.I)
    m_rev = re.search(r"REVISION:\s*([0-9.]+)", first, re.I)
    major = int(m_rel.group(1)) if m_rel else 0
    rev = m_rev.group(1) if m_rev else ""
    l4t_ver = "R{}.{}".format(major, rev) if (major and rev) else ("R{}".format(major) if major else "")
    if major == 32:
        jp = "JetPack 4"
    elif major == 35:
        jp = "JetPack 5"
    elif major == 36:
        jp = "JetPack 6"
    elif major >= 37:
        jp = "JetPack 7+"
    elif major > 0:
        jp = "L4T R{}".format(major)
    else:
        jp = ""
    return {"is_l4t": bool(major), "l4t_version": l4t_ver, "l4t_major": major, "jetpack_gen": jp, "raw": first}


def parse_nv_boot_control(text: str) -> Dict[str, Any]:
    res = {"tnspec": "", "board_id": "", "board_sku": "", "carrier": "", "module_hint": ""}
    if not text:
        return res
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("TNSPEC "):
            res["tnspec"] = s[7:].strip()
            break
        if s.startswith("COMPATIBLE_SPEC ") and not res["tnspec"]:
            res["tnspec"] = s[16:].strip()
    spec = res["tnspec"]
    if spec:
        parts = spec.split("-")
        if len(parts) >= 3:
            res["board_id"] = parts[0].strip()
            res["board_sku"] = parts[2].strip()
            hint = _JETSON_MODULE_HINTS.get((res["board_id"], res["board_sku"]), "")
            if not hint:
                for (bid, _sku), hname in _JETSON_MODULE_HINTS.items():
                    if bid == res["board_id"]:
                        hint = hname.split(" (")[0]
                        break
            res["module_hint"] = hint
        m_tail = re.search(r"-\d+-\d+-([a-zA-Z0-9._-]+?)-*$", spec)
        if m_tail:
            res["carrier"] = m_tail.group(1)
    return res


def detect_jetson_platform(
    dt_model: str = None,
    dt_compat: str = None,
    tegra_release: str = None,
    boot_control: str = None,
    chip_id: str = None,
) -> Dict[str, Any]:
    """统一动态识别 Jetson 全代际硬件平台 (Nano / TX2 / Xavier / Orin / Thor) 与非 Jetson Linux。"""
    dt_model = _safe_read("/proc/device-tree/model") if dt_model is None else dt_model
    dt_compat = _safe_read("/proc/device-tree/compatible") if dt_compat is None else dt_compat
    tegra_release = _safe_read("/etc/nv_tegra_release") if tegra_release is None else tegra_release
    boot_control = _safe_read("/etc/nv_boot_control.conf") if boot_control is None else boot_control
    chip_id = _safe_read("/sys/module/tegra_fuse/parameters/tegra_chip_id") if chip_id is None else chip_id

    l4t = parse_nv_tegra_release(tegra_release)
    bc = parse_nv_boot_control(boot_control)
    compat_low = (dt_compat or "").lower()
    chip_low = (chip_id or "").strip().lower()
    model_clean = (dt_model or "").strip()

    soc_name = ""
    family_hint = ""
    if chip_low in _TEGRA_CHIP_MAP:
        soc_name, family_hint = _TEGRA_CHIP_MAP[chip_low]
    if not soc_name:
        m_t = re.search(r"\b(tegra\d+)\b", compat_low)
        if m_t:
            soc_name = "Tegra" + m_t.group(1)[5:]
            for _k, (sn, fh) in _TEGRA_CHIP_MAP.items():
                if sn.lower() == soc_name.lower():
                    family_hint = fh
                    break

    is_jetson = bool(l4t["is_l4t"] or "tegra" in compat_low or "nvidia" in compat_low or chip_low)
    is_thor = (soc_name.lower() == "tegra264") or ("thor" in model_clean.lower()) or (bc["board_id"] == "3834")
    is_orin = (soc_name.lower() == "tegra234") or ("orin" in model_clean.lower()) or (bc["board_id"] in ("3701", "3767"))

    return {
        "is_jetson": is_jetson,
        "is_thor": is_thor,
        "is_orin": is_orin,
        "soc_name": soc_name or "Unknown",
        "family_hint": family_hint,
        "module_hint": bc["module_hint"],
        "carrier": bc["carrier"],
        "board_model": model_clean or bc["module_hint"] or "Linux Host",
        "l4t_version": l4t["l4t_version"],
        "l4t_major": l4t["l4t_major"],
        "jetpack_gen": l4t["jetpack_gen"],
        "l4t_raw": l4t["raw"],
        "tnspec": bc["tnspec"],
    }


# ==================== 4. 传感器与虚拟接口跨型号防误报规则 ====================
VIRTUAL_NET_PREFIXES = ("lo", "l4tbr", "usb", "rndis", "docker", "br-", "virbr", "veth", "dummy", "ap", "p2p", "wifi-aware", "can", "tun", "tap")


def is_virtual_net_iface(iface: str) -> bool:
    return iface in ("lo", "docker0", "l4tbr0", "rndis0", "usb0", "ap0", "p2p0", "wifi-aware0") or iface.startswith(VIRTUAL_NET_PREFIXES)


def is_valid_thermal(zone: str, temp_c: float) -> bool:
    """过滤 Jetson 上异常占位温度（如 -256C / 0C 未启用传感器）。"""
    if temp_c <= -40.0 or temp_c >= 150.0 or temp_c == 0.0:
        return False
    return True


def is_pmic_dummy_thermal(zone: str, temp_c: float) -> bool:
    """Jetson Orin/Xavier 上 PMIC-Die 固定回报 100.0C 属于硬件门限寄存器，非真实过热。"""
    return "pmic" in (zone or "").lower() and temp_c >= 99.0
