#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""硬件诊断三大工具模块：
6) 类 jtop 实时系统监控：CPU 各核利用率/频率、GPU 利用率/频率、内存/Swap、电压(mV)/电流(mA)/功耗(W)、温度、风扇
7) 智能内核日志监控 (类 dmesg -w)：自动分级提取关键告警/错误/硬件事件（USB、PCIe/网卡/WiFi、存储/5G、I2C/SPI/CAN/串口、相机/GPU）
8) PCIe & USB 链路与驱动拓扑 (lspci & lsusb)：展示每个硬件的物理位置、绑定驱动、协商链路速率/宽度、关联设备节点及异常标记
"""

import glob
import os
import re
import subprocess
import threading
import time
from collections import deque
from typing import Any, Dict, List, Optional, Tuple

from .compat import detect_jetson_platform, is_pmic_dummy_thermal, is_valid_thermal
from .utils import read_text, run_cmd, ts_now

# ==================== (6) 类 jtop 实时监控 ====================
_CPU_STAT_LOCK = threading.Lock()
_LAST_CPU_TICKS: Dict[str, Tuple[int, int]] = {}


def _read_cpu_usage_and_freqs() -> Dict[str, Any]:
    """读取 /proc/stat 差值计算 CPU 总利用率及每个核心的实时利用率 + 频率。"""
    global _LAST_CPU_TICKS
    curr: Dict[str, Tuple[int, int]] = {}
    stat_text = read_text("/proc/stat")
    for ln in stat_text.splitlines():
        if not ln.startswith("cpu"):
            continue
        parts = ln.split()
        key = parts[0]
        vals = [int(x) for x in parts[1:9] if x.isdigit()]
        if len(vals) >= 4:
            idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
            total = sum(vals)
            curr[key] = (idle, total)

    with _CPU_STAT_LOCK:
        prev = dict(_LAST_CPU_TICKS)
        _LAST_CPU_TICKS = curr

    def _pct(key: str) -> float:
        if key not in curr or key not in prev:
            return 0.0
        di = curr[key][0] - prev[key][0]
        dt = curr[key][1] - prev[key][1]
        if dt <= 0:
            return 0.0
        return round(max(0.0, min(100.0, (1.0 - di / dt) * 100.0)), 1)

    total_pct = _pct("cpu")
    cores = []
    core_keys = sorted(
        (k for k in curr if k != "cpu" and k[3:].isdigit()),
        key=lambda x: int(x[3:]),
    )
    for ck in core_keys:
        idx = int(ck[3:])
        freq_khz = (
            read_text(f"/sys/devices/system/cpu/cpu{idx}/cpufreq/scaling_cur_freq")
            or read_text(f"/sys/devices/system/cpu/cpu{idx}/cpufreq/cpuinfo_cur_freq")
        )
        max_khz = (
            read_text(f"/sys/devices/system/cpu/cpu{idx}/cpufreq/scaling_max_freq")
            or read_text(f"/sys/devices/system/cpu/cpu{idx}/cpufreq/cpuinfo_max_freq")
        )
        cores.append({
            "id": idx,
            "name": f"CPU{idx}",
            "usage_pct": _pct(ck),
            "freq_mhz": round(int(freq_khz) / 1000.0, 0) if freq_khz.isdigit() else None,
            "max_mhz": round(int(max_khz) / 1000.0, 0) if max_khz.isdigit() else None,
        })

    return {"total_pct": total_pct, "core_count": len(cores) or (os.cpu_count() or 0), "cores": cores}


def _read_gpu_metrics() -> Dict[str, Any]:
    """读取 GPU 实时利用率、当前/最大频率、温度与功耗（兼容 Orin/Xavier 与 AGX Thor）。"""
    util_pct = None
    cur_mhz = None
    max_mhz = None
    temp_c = None
    power_w = None
    name = "Jetson GPU"

    # 1. devfreq 频率
    for pat in ("/sys/class/devfreq/*gpu*", "/sys/devices/platform/gpu.0/devfreq/*", "/sys/devices/gpu.0/devfreq/*"):
        for d in sorted(glob.glob(pat)):
            cf = read_text(os.path.join(d, "cur_freq"))
            mf = read_text(os.path.join(d, "max_freq"))
            if cf.isdigit():
                cur_mhz = round(int(cf) / 1e6, 1)
                if mf.isdigit():
                    max_mhz = round(int(mf) / 1e6, 1)
                if int(cf) > 0:
                    break

    # 2. Orin/Xavier sysfs load (0~1000 对应 0~100%)
    for lp in ("/sys/devices/gpu.0/load", "/sys/devices/platform/gpu.0/load", "/sys/devices/platform/17000000.ga10b/load"):
        if os.path.isfile(lp):
            v = read_text(lp)
            if v.isdigit():
                util_pct = round(int(v) / 10.0, 1)
                break

    # 3. nvidia-smi（AGX Thor 等新一代平台）
    smi = run_cmd(
        "nvidia-smi --query-gpu=name,utilization.gpu,temperature.gpu,power.draw,clocks.gr,clocks.max.gr "
        "--format=csv,noheader,nounits 2>/dev/null",
        timeout=3,
    )
    if smi.returncode == 0 and smi.stdout.strip():
        parts = [p.strip() for p in smi.stdout.strip().splitlines()[0].split(",")]
        if len(parts) >= 1 and parts[0]:
            name = parts[0]
        if len(parts) >= 2 and parts[1].replace(".", "", 1).isdigit():
            util_pct = float(parts[1])
        if len(parts) >= 3 and parts[2].replace(".", "", 1).isdigit():
            temp_c = float(parts[2])
        if len(parts) >= 4 and parts[3].replace(".", "", 1).isdigit():
            power_w = float(parts[3])
        if len(parts) >= 5 and parts[4].replace(".", "", 1).isdigit():
            cur_mhz = float(parts[4])
        if len(parts) >= 6 and parts[5].replace(".", "", 1).isdigit():
            max_mhz = float(parts[5])

    return {
        "name": name,
        "util_pct": util_pct if util_pct is not None else 0.0,
        "cur_mhz": cur_mhz,
        "max_mhz": max_mhz,
        "temp_c": temp_c,
        "power_w": power_w,
    }


def _read_power_rails_and_fans() -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """扫描 /sys/class/hwmon 读取所有 INA3221 / 电源轨的电压(mV)、电流(mA)、功耗(W) 及风扇转速。"""
    rails: List[Dict[str, Any]] = []
    fans: List[Dict[str, Any]] = []

    for hdir in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        hname = read_text(os.path.join(hdir, "name"), os.path.basename(hdir))
        # 查找该 hwmon 下所有电压/电流/功耗通道编号
        ch_nums = set()
        for f in glob.glob(os.path.join(hdir, "*_input")):
            bn = os.path.basename(f)
            m = re.match(r"(?:in|curr|power)(\d+)_input$", bn)
            if m:
                ch_nums.add(int(m.group(1)))
            m_fan = re.match(r"fan(\d+)_input$", bn)
            if m_fan:
                rpm = read_text(f)
                fans.append({
                    "name": f"{hname}-fan{m_fan.group(1)}",
                    "rpm": int(rpm) if rpm.isdigit() else 0,
                    "pwm_pct": None,
                })

        for pwm_f in sorted(glob.glob(os.path.join(hdir, "pwm[0-9]*"))):
            bn = os.path.basename(pwm_f)
            if not re.match(r"^pwm\d+$", bn):
                continue
            v = read_text(pwm_f)
            if v.isdigit():
                pct = round(int(v) * 100.0 / 255.0, 1)
                if fans and fans[-1]["pwm_pct"] is None:
                    fans[-1]["pwm_pct"] = pct
                else:
                    fans.append({"name": f"{hname}-{bn}", "rpm": None, "pwm_pct": pct})

        for ch in sorted(ch_nums):
            v_raw = read_text(os.path.join(hdir, f"in{ch}_input"))
            c_raw = read_text(os.path.join(hdir, f"curr{ch}_input"))
            p_raw = read_text(os.path.join(hdir, f"power{ch}_input"))
            label = (
                read_text(os.path.join(hdir, f"in{ch}_label"))
                or read_text(os.path.join(hdir, f"curr{ch}_label"))
                or read_text(os.path.join(hdir, f"power{ch}_label"))
                or f"{hname}_CH{ch}"
            )
            mv = int(v_raw) if v_raw.lstrip("-").isdigit() else None
            ma = int(c_raw) if c_raw.lstrip("-").isdigit() else None
            mw = round(int(p_raw) / 1000.0, 1) if p_raw.lstrip("-").isdigit() else None
            if mw is None and mv is not None and ma is not None:
                mw = round((mv * ma) / 1000.0, 1)
            if mv is not None or ma is not None or mw is not None:
                rails.append({
                    "chip": hname,
                    "channel": label,
                    "voltage_mv": mv,
                    "voltage_v": round(mv / 1000.0, 3) if mv is not None else None,
                    "current_ma": ma,
                    "power_mw": mw,
                    "power_w": round(mw / 1000.0, 2) if mw is not None else None,
                })

    # 若 hwmon 没暴露电源轨，兜底采样 1 帧 tegrastats 解析 VDD_* 功耗
    if not rails:
        ts_r = run_cmd("timeout 1.5 tegrastats --interval 500 2>/dev/null | head -n 1", timeout=3)
        line = ts_r.stdout.strip()
        for m in re.finditer(r"\b(VDD_[A-Za-z0-9_]+|VIN_[A-Za-z0-9_]+|POM_[A-Za-z0-9_]+)\s+(\d+)mW/(\d+)mW", line):
            mw = float(m.group(2))
            rails.append({
                "chip": "tegrastats",
                "channel": m.group(1),
                "voltage_mv": None,
                "voltage_v": None,
                "current_ma": None,
                "power_mw": mw,
                "power_w": round(mw / 1000.0, 2),
            })

    return rails, fans


def _read_memory_and_thermals() -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    mem = read_text("/proc/meminfo")
    vals: Dict[str, int] = {}
    for ln in mem.splitlines():
        m = re.match(r"^(\w+):\s+(\d+)\s+kB", ln)
        if m:
            vals[m.group(1)] = int(m.group(2))
    tot = vals.get("MemTotal", 0)
    avail = vals.get("MemAvailable", 0)
    used = max(0, tot - avail)
    swap_tot = vals.get("SwapTotal", 0)
    swap_free = vals.get("SwapFree", 0)
    swap_used = max(0, swap_tot - swap_free)
    mem_info = {
        "ram_total_gb": round(tot / 1024 / 1024, 2),
        "ram_used_gb": round(used / 1024 / 1024, 2),
        "ram_pct": round(used * 100.0 / tot, 1) if tot else 0.0,
        "swap_total_gb": round(swap_tot / 1024 / 1024, 2),
        "swap_used_gb": round(swap_used / 1024 / 1024, 2),
        "swap_pct": round(swap_used * 100.0 / swap_tot, 1) if swap_tot else 0.0,
    }

    thermals = []
    for tz in sorted(glob.glob("/sys/class/thermal/thermal_zone*")):
        t_type = read_text(os.path.join(tz, "type"))
        t_raw = read_text(os.path.join(tz, "temp"))
        if t_type and t_raw.lstrip("-").isdigit():
            c = round(int(t_raw) / 1000.0, 1)
            if is_valid_thermal(t_type, c):
                thermals.append({
                    "zone": t_type,
                    "temp_c": c,
                    "pmic_dummy": is_pmic_dummy_thermal(t_type, c),
                })
    return mem_info, thermals


def get_jtop_metrics() -> Dict[str, Any]:
    """综合类 jtop 监控快照：CPU、GPU、内存、电压/电流/功耗、温度、风扇、功耗模式。"""
    cpu = _read_cpu_usage_and_freqs()
    gpu = _read_gpu_metrics()
    memory, thermals = _read_memory_and_thermals()
    power_rails, fans = _read_power_rails_and_fans()

    uptime_raw = read_text("/proc/uptime").split()
    uptime_s = int(float(uptime_raw[0])) if uptime_raw else 0
    load_avg = " ".join(read_text("/proc/loadavg").split()[:3])

    nvp = run_cmd("nvpmodel -q 2>/dev/null | head -n 3", timeout=2).stdout
    power_mode = "默认"
    for ln in nvp.splitlines():
        if "NV Power Mode:" in ln:
            power_mode = ln.split(":", 1)[1].strip()
            break

    total_power_w = None
    in_rails = [r for r in power_rails if any(k in r["channel"].upper() for k in ("VDD_IN", "VIN", "TOTAL", "SYS_5V")) and r.get("power_w") is not None]
    if in_rails:
        total_power_w = round(sum(r["power_w"] for r in in_rails), 2)
    elif gpu.get("power_w") is not None:
        total_power_w = gpu["power_w"]

    valid_temps = [t["temp_c"] for t in thermals if isinstance(t.get("temp_c"), (int, float)) and not t.get("dummy")]
    max_temp_c = round(max(valid_temps), 1) if valid_temps else (gpu.get("temp_c") or 0.0)
    cpu_avg_pct = cpu.get("total_pct", 0.0) if isinstance(cpu, dict) else 0.0
    gpu_pct = gpu.get("load_pct", 0.0) if isinstance(gpu, dict) and gpu.get("load_pct") is not None else 0.0

    return {
        "ts": ts_now(),
        "uptime_s": uptime_s,
        "load_avg": load_avg,
        "power_mode": power_mode,
        "total_power_w": total_power_w if total_power_w is not None else 0.0,
        "cpu_avg_pct": cpu_avg_pct,
        "gpu_pct": gpu_pct,
        "max_temp_c": max_temp_c,
        "cpu": cpu,
        "gpu": gpu,
        "memory": memory,
        "power_rails": power_rails,
        "thermals": thermals,
        "fans": fans,
    }


# ==================== (7) 智能内核日志监控 (类 dmesg -w) ====================
_DMESG_CATEGORY_RULES = [
    ("usb", re.compile(r"(usb|xhci|tegra-xusb|usb-storage|uas|hub|typec|ucsi|over-current)", re.I)),
    ("net", re.compile(r"(eth\d+|mgbe|igb|r8169|wlan|wifi|ath1[012]k|iwlwifi|rtw\d*|btusb|bluetooth|link is|carrier|pcie|aer)", re.I)),
    ("storage", re.compile(r"(nvme|blk_update|ext4|mmcblk|scsi|quectel|rm500|cdc_ether|qmi_wwan|option1|modem)", re.I)),
    ("bus", re.compile(r"(i2c|spi|spidev|mttcan|\bcan\d|socketcan|ttyths|ttyama|ttyusb|gpio|uart)", re.I)),
    ("camera", re.compile(r"(gmsl|max967|max929|tegra-cam|vi5|nvcsi|v4l2|uvcvideo|realsense|video\d|nvgpu|nvidia|drm)", re.I)),
    ("power", re.compile(r"(thermal|overheat|throttl|ina3221|regulator|under-?voltage|oc alarm|watchdog|oom|killed process)", re.I)),
]

_DMESG_ERR_RE = re.compile(r"\b(error|err:|fail|failed|fatal|panic|oops|bug:|call trace|timeout|timed out|nack|bus-off|i/o error|unable to|cannot|corrupt|over-current|thermal shutdown|oom|segfault|unhandled)\b", re.I)
_DMESG_WARN_RE = re.compile(r"\b(warn|warning|reset|disconnect|retrying|degraded|downgrade|not found|missing|firmware|throttle|undervoltage|link down|no carrier|suspended|probe of .* failed)\b", re.I)
_DMESG_EVENT_RE = re.compile(r"\b(new super.?speed|new high-speed|usb disconnect|link is up|link is down|registered|attached|probed|initialized|detected|bound|nvme\d|can\d)\b", re.I)


def _classify_dmesg_line(raw: str) -> Dict[str, Any]:
    """为每一条内核日志自动打上严重级别、硬件分类和是否属于「重点关注信息」。"""
    line = raw.rstrip()
    m_ts = re.match(r"^\[([^\]]+)\]\s*(.*)$", line)
    ktime = m_ts.group(1).strip() if m_ts else ""
    body = m_ts.group(2).strip() if m_ts else line

    # 识别硬件分类
    category = "system"
    for cat, pat in _DMESG_CATEGORY_RULES:
        if pat.search(body):
            category = cat
            break

    # 识别级别与重要性
    if _DMESG_ERR_RE.search(body):
        severity = "ERR"
        important = True
    elif _DMESG_WARN_RE.search(body):
        severity = "WARN"
        important = True
    elif _DMESG_EVENT_RE.search(body) and category != "system":
        severity = "EVENT"
        important = True
    else:
        severity = "INFO"
        important = False

    return {
        "ktime": ktime,
        "text": body,
        "raw": line,
        "severity": severity,
        "category": category,
        "important": important,
    }


class DmesgStreamManager:
    """后台运行 dmesg -w 持续抓取内核日志，自动分级归类供前端秒级过滤查看。"""

    def __init__(self, maxlen: int = 2500):
        self._lock = threading.Lock()
        self._entries: deque = deque(maxlen=maxlen)
        self._seq = 0
        self._started = False
        self._proc: Optional[subprocess.Popen] = None

    def ensure_started(self):
        with self._lock:
            if self._started:
                return
            self._started = True
        threading.Thread(target=self._run_loop, daemon=True).start()

    def _append(self, raw_line: str):
        if not raw_line.strip():
            return
        item = _classify_dmesg_line(raw_line)
        with self._lock:
            self._seq += 1
            item["seq"] = self._seq
            self._entries.append(item)

    def _run_loop(self):
        # 1. 先加载最近 600 行历史内核日志
        r = run_cmd("dmesg -T 2>/dev/null | tail -n 600", timeout=8)
        if r.returncode != 0 or not r.stdout:
            r = run_cmd("dmesg 2>/dev/null | tail -n 600", timeout=8)
        for ln in r.stdout.splitlines():
            self._append(ln)

        # 2. 启动 dmesg -w -T 实时流式监听（兼容不支持 -T 的内核）
        while True:
            try:
                cmd = ["dmesg", "-w", "-T", "--since", "now"]
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True, errors="replace")
                time.sleep(0.3)
                if proc.poll() is not None:
                    # 旧版 dmesg 不支持 --since，退化为 tail 增量跟踪
                    proc = subprocess.Popen(["dmesg", "-w", "-T"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True, errors="replace")
                    # 跳过前 50 行避免大量重复
                    skip_until = time.time() + 0.6
                    self._proc = proc
                    if proc.stdout:
                        for ln in iter(proc.stdout.readline, ""):
                            if time.time() < skip_until:
                                continue
                            self._append(ln)
                else:
                    self._proc = proc
                    if proc.stdout:
                        for ln in iter(proc.stdout.readline, ""):
                            self._append(ln)
                proc.wait()
            except Exception:
                pass
            time.sleep(3.0)

    def query(
        self,
        after_seq: int = 0,
        category: str = "all",
        only_important: bool = True,
        severity: str = "all",
        keyword: str = "",
        limit: int = 400,
    ) -> Dict[str, Any]:
        self.ensure_started()
        kw = (keyword or "").strip().lower()
        with self._lock:
            all_items = list(self._entries)
            last_seq = self._seq

        # 统计全量摘要计数（方便顶部异常卡片）
        counts = {
            "total": len(all_items),
            "important": 0,
            "err": 0,
            "warn": 0,
            "event": 0,
            "by_cat": {"usb": 0, "net": 0, "storage": 0, "bus": 0, "camera": 0, "power": 0},
        }
        for e in all_items:
            if e["important"]:
                counts["important"] += 1
            if e["severity"] == "ERR":
                counts["err"] += 1
                if e["category"] in counts["by_cat"]:
                    counts["by_cat"][e["category"]] += 1
            elif e["severity"] == "WARN":
                counts["warn"] += 1
                if e["category"] in counts["by_cat"]:
                    counts["by_cat"][e["category"]] += 1
            elif e["severity"] == "EVENT":
                counts["event"] += 1

        filtered = []
        for e in all_items:
            if e["seq"] <= after_seq:
                continue
            if only_important and not e["important"]:
                continue
            if category != "all" and e["category"] != category:
                continue
            if severity != "all" and e["severity"] != severity:
                continue
            if kw and kw not in e["raw"].lower():
                continue
            filtered.append(e)

        if len(filtered) > limit:
            filtered = filtered[-limit:]
        return {"last_seq": last_seq, "counts": counts, "items": filtered}

    def clear_buffer(self):
        with self._lock:
            self._entries.clear()


DMESG_MONITOR = DmesgStreamManager()


# ==================== (8) PCIe & USB 链路与驱动拓扑 (lspci & lsusb) ====================
def _find_pci_bound_nodes(slot: str) -> List[str]:
    """根据 PCIe BDF 槽位反查对应的网卡名、NVMe 块设备名等。"""
    nodes: List[str] = []
    dev_dir = f"/sys/bus/pci/devices/{slot}"
    if not os.path.isdir(dev_dir):
        return nodes
    net_d = os.path.join(dev_dir, "net")
    if os.path.isdir(net_d):
        nodes.extend(sorted(os.listdir(net_d)))
    nvme_d = os.path.join(dev_dir, "nvme")
    if os.path.isdir(nvme_d):
        for n in sorted(os.listdir(nvme_d)):
            nodes.append(f"/dev/{n}")
    for blk in sorted(glob.glob(os.path.join(dev_dir, "nvme", "*", "nvme*n*"))):
        nodes.append(f"/dev/{os.path.basename(blk)}")
    return sorted(set(nodes))


def _classify_pci_device(cls_name: str, dev_name: str, driver: str) -> str:
    txt = f"{cls_name} {dev_name} {driver}".lower()
    if "network controller" in txt or "wi-fi" in txt or "wifi" in txt or "wireless" in txt or "ath1" in txt or "iwlwifi" in txt:
        return "WiFi"
    if "ethernet" in txt or "igb" in txt or "mgbe" in txt or "r8169" in txt:
        return "以太网卡"
    if "non-volatile" in txt or "nvme" in txt or "sata" in txt:
        return "存储/NVMe"
    if "usb controller" in txt or "xhci" in txt:
        return "USB控制器"
    if "3d controller" in txt or "vga" in txt or "display" in txt:
        return "GPU/显示"
    if "pci bridge" in txt:
        return "PCIe桥"
    return "其他外设"


def get_pci_topology() -> Dict[str, Any]:
    """解析 lspci -vvnnk 与 sysfs，输出每个 PCIe 设备的槽位、类别、型号、驱动、协商链路状态及关联节点。"""
    raw_nnk = run_cmd("lspci -nnk", timeout=6).stdout
    raw_vv = run_cmd("lspci -vv 2>/dev/null", timeout=8).stdout

    # 从 lspci -vv 解析 LnkCap 与 LnkSta
    link_map: Dict[str, Dict[str, str]] = {}
    cur_slot = ""
    for ln in raw_vv.splitlines():
        if not ln.startswith(("\t", " ")):
            m = re.match(r"^([0-9a-fA-F:.]+)\s+", ln)
            cur_slot = m.group(1) if m else ""
            if cur_slot:
                link_map.setdefault(cur_slot, {})
        elif cur_slot:
            if "LnkCap:" in ln:
                ms = re.search(r"Speed\s+([^,]+),\s+Width\s+(x\d+)", ln)
                if ms:
                    link_map[cur_slot]["lnk_cap"] = f"{ms.group(1)} {ms.group(2)}"
            elif "LnkSta:" in ln:
                ms = re.search(r"Speed\s+([^,]+),\s+Width\s+(x\d+)", ln)
                if ms:
                    link_map[cur_slot]["lnk_sta"] = f"{ms.group(1)} {ms.group(2)}"

    devices: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    for ln in raw_nnk.splitlines():
        if not ln.startswith(("\t", " ")):
            if cur:
                devices.append(cur)
            m = re.match(r"^([0-9a-fA-F:.]+)\s+([^:]+):\s+(.*)$", ln)
            if m:
                slot = m.group(1)
                # 补齐 0000: 前缀方便查 /sys/bus/pci/devices
                sys_slot = slot if slot.count(":") == 2 else f"0000:{slot}"
                cur = {
                    "slot": slot,
                    "sys_slot": sys_slot,
                    "class_raw": m.group(2).strip(),
                    "name": m.group(3).strip(),
                    "driver": "",
                    "modules": "",
                }
            else:
                cur = None
        elif cur:
            if "Kernel driver in use:" in ln:
                cur["driver"] = ln.split(":", 1)[1].strip()
            elif "Kernel modules:" in ln:
                cur["modules"] = ln.split(":", 1)[1].strip()
    if cur:
        devices.append(cur)

    for d in devices:
        d["category"] = _classify_pci_device(d["class_raw"], d["name"], d["driver"])
        linfo = link_map.get(d["slot"]) or link_map.get(d["sys_slot"]) or {}
        d["lnk_cap"] = linfo.get("lnk_cap", "-")
        d["lnk_sta"] = linfo.get("lnk_sta", "-")
        # 检测是否降速/降宽
        cap_s = d["lnk_cap"].replace(" (ok)", "").replace(" (downgraded)", "")
        sta_s = d["lnk_sta"].replace(" (ok)", "").replace(" (downgraded)", "")
        d["link_downgraded"] = ("downgraded" in d["lnk_sta"].lower()) or (
            d["lnk_cap"] != "-" and d["lnk_sta"] != "-" and cap_s != sta_s and d["category"] != "PCIe桥"
        )
        d["nodes"] = _find_pci_bound_nodes(d["sys_slot"])
        d["driver_missing"] = (not d["driver"]) and (d["category"] != "PCIe桥")

    return {"devices": devices, "raw_lspci": raw_nnk.strip()}


def get_usb_topology() -> Dict[str, Any]:
    """解析 lsusb + lsusb -t + /sys/bus/usb/devices，输出每个 USB 设备的物理路径、驱动、速率、供电及关联系统节点。"""
    raw_lsusb = run_cmd("lsusb", timeout=5).stdout
    raw_tree = run_cmd("lsusb -t", timeout=5).stdout

    # 建立 bus:dev -> 描述表
    desc_map: Dict[Tuple[int, int], Dict[str, str]] = {}
    for ln in raw_lsusb.splitlines():
        m = re.match(r"Bus\s+(\d+)\s+Device\s+(\d+):\s+ID\s+([0-9a-fA-F:]+)\s*(.*)", ln.strip())
        if m:
            desc_map[(int(m.group(1)), int(m.group(2)))] = {
                "vid_pid": m.group(3),
                "desc": m.group(4).strip() or m.group(3),
            }

    # 扫描 /sys/bus/usb/devices/* 精确匹配拓扑路径、驱动、供电电流与关联 /dev 节点
    devices: List[Dict[str, Any]] = []
    for dpath in sorted(glob.glob("/sys/bus/usb/devices/*")):
        bname = os.path.basename(dpath)
        if ":" in bname or bname.startswith("usb"):
            continue
        bus_s = read_text(os.path.join(dpath, "busnum"))
        dev_s = read_text(os.path.join(dpath, "devnum"))
        if not (bus_s.isdigit() and dev_s.isdigit()):
            continue
        bus_n, dev_n = int(bus_s), int(dev_s)
        vid = read_text(os.path.join(dpath, "idVendor"))
        pid = read_text(os.path.join(dpath, "idProduct"))
        manuf = read_text(os.path.join(dpath, "manufacturer"))
        prod = read_text(os.path.join(dpath, "product"))
        speed = read_text(os.path.join(dpath, "speed"), "0")
        max_pwr = read_text(os.path.join(dpath, "bMaxPower"), "-")

        # 查找下属所有 interface 的驱动与绑定的 tty/net/block/video/bt 节点
        ifaces: List[str] = []
        drivers: List[str] = []
        nodes: List[str] = []
        for if_dir in sorted(glob.glob(os.path.join(dpath, f"{bname}:*"))):
            if_name = os.path.basename(if_dir)
            drv_link = os.path.join(if_dir, "driver")
            drv = os.path.basename(os.path.realpath(drv_link)) if os.path.islink(drv_link) else "无驱动"
            ifaces.append(f"{if_name.split(':')[-1]}:{drv}")
            if drv != "无驱动" and drv not in drivers:
                drivers.append(drv)
            # 关联节点
            for tty in glob.glob(os.path.join(if_dir, "tty*")) + glob.glob(os.path.join(if_dir, "tty", "tty*")):
                t = os.path.basename(tty)
                if t != "tty":
                    nodes.append(f"/dev/{t}")
            for net in glob.glob(os.path.join(if_dir, "net", "*")):
                nodes.append(os.path.basename(net))
            for bt in glob.glob(os.path.join(if_dir, "bluetooth", "hci*")):
                nodes.append(os.path.basename(bt))
            for vid_d in glob.glob(os.path.join(if_dir, "video4linux", "video*")):
                nodes.append(f"/dev/{os.path.basename(vid_d)}")
            for blk in glob.glob(os.path.join(if_dir, "host*", "target*", "*", "block", "*")):
                nodes.append(f"/dev/{os.path.basename(blk)}")

        meta = desc_map.get((bus_n, dev_n), {})
        label = " ".join(x for x in (manuf, prod) if x).strip() or meta.get("desc", f"{vid}:{pid}")
        low = f"{label} {' '.join(drivers)}".lower()
        if any(k in low for k in ("rm500", "quectel", "fibocom", "5g", "cdc_ether", "qmi_wwan", "option")):
            cat = "5G/通信模组"
        elif "btusb" in low or "bluetooth" in low:
            cat = "蓝牙模块"
        elif any(k in low for k in ("usb-storage", "uas", "storage", "disk")):
            cat = "USB存储"
        elif any(k in low for k in ("uvcvideo", "realsense", "camera", "video")):
            cat = "摄像头"
        elif "hub" in low:
            cat = "USB Hub"
        elif "usbhid" in low or "keyboard" in low or "mouse" in low:
            cat = "键鼠/HID"
        else:
            cat = "其他USB"

        devices.append({
            "sys_path": bname,
            "bus": bus_n,
            "dev": dev_n,
            "vid_pid": f"{vid}:{pid}" if vid and pid else meta.get("vid_pid", ""),
            "name": label,
            "category": cat,
            "speed_mbps": speed,
            "max_power": max_pwr,
            "drivers": drivers,
            "interfaces": ifaces,
            "nodes": sorted(set(nodes)),
            "driver_missing": len(drivers) == 0,
        })

    return {"devices": devices, "raw_lsusb": raw_lsusb.strip(), "raw_tree": raw_tree.strip()}


def get_full_topology() -> Dict[str, Any]:
    return {
        "ts": ts_now(),
        "pci": get_pci_topology(),
        "usb": get_usb_topology(),
    }
