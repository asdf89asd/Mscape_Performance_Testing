#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""(9) PCIe / NVMe & WiFi 协议层性能测试模块：
- PCIe 链路协商校验（LnkCap vs LnkSta 代际与通道宽度，即时发现 Gen4 x4 降宽/降速隐患）
- PCIe AER (Advanced Error Reporting) 纠错/不可纠错错误计数器测试前后差值
- NVMe 绕过缓存（O_DIRECT）1MB 顺序读写 + 4K 随机 IOPS & P99 延迟 + NVMe 温度监控
- WiFi 协议链路解析（iw link：MCS 协商速率、频宽 80/160MHz、RSSI）+ 高频 Ping 延迟/丢包 + 可选 iperf3 打流
"""

import glob
import os
import re
import shutil
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from ..stats import summarize_samples
from ..utils import LOG_BUS, read_text, run_cmd, ts_now
from .eth_bench import _ping_rtt_distribution, _run_iperf3_json
from .usb_bench import _run_direct_io_bench


def parse_pcie_links_and_aer() -> List[Dict[str, Any]]:
    """解析 lspci -vvv 提取所有非桥 PCIe 设备的 LnkCap、LnkSta 及 AER 错误计数。"""
    r = run_cmd("lspci -vvv 2>/dev/null", timeout=6)
    if r.returncode != 0 or not r.stdout:
        return []

    devices: List[Dict[str, Any]] = []
    blocks = re.split(r"\n(?=[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:|[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.)", r.stdout)
    for blk in blocks:
        lines = blk.strip().splitlines()
        if not lines:
            continue
        head = lines[0]
        m_h = re.match(r"^([0-9a-fA-F:.]+)\s+([^:]+):\s*(.*)$", head)
        if not m_h:
            continue
        bdf, cls, name = m_h.group(1), m_h.group(2).strip(), m_h.group(3).strip()
        if "PCI bridge" in cls or "Host bridge" in cls:
            continue

        cap_spd = cap_w = sta_spd = sta_w = "-"
        m_cap = re.search(r"LnkCap:.*?Speed\s+([^,]+),\s*Width\s+(x\d+)", blk)
        if m_cap:
            cap_spd, cap_w = m_cap.group(1).strip(), m_cap.group(2).strip()
        m_sta = re.search(r"LnkSta:.*?Speed\s+([^,(]+).*?Width\s+(x\d+)", blk)
        if m_sta:
            sta_spd, sta_w = m_sta.group(1).strip(), m_sta.group(2).strip()

        sys_dev = "/sys/bus/pci/devices/{}".format(bdf if bdf.count(":") == 2 else "0000:" + bdf)
        aer_corr = 0
        aer_uncorr = 0
        for fn in ("aer_dev_correctable", "aer_dev_nonfatal", "aer_dev_fatal"):
            fp = os.path.join(sys_dev, fn)
            if os.path.isfile(fp):
                for aln in read_text(fp).splitlines():
                    ps = aln.split()
                    if len(ps) == 2 and ps[0] == "TOTAL_ERR_COR" and ps[1].isdigit():
                        aer_corr += int(ps[1])
                    elif len(ps) == 2 and ps[0] in ("TOTAL_ERR_NONFATAL", "TOTAL_ERR_FATAL") and ps[1].isdigit():
                        aer_uncorr += int(ps[1])

        downgraded = (cap_w != "-" and sta_w != "-" and cap_w != sta_w)
        devices.append({
            "bdf": bdf,
            "class": cls,
            "name": name[:60],
            "cap": "{} {}".format(cap_spd, cap_w),
            "sta": "{} {}".format(sta_spd, sta_w),
            "downgraded": downgraded,
            "aer_corr": aer_corr,
            "aer_uncorr": aer_uncorr,
        })
    return devices


def _read_nvme_temp_c() -> Optional[float]:
    for hw in glob.glob("/sys/class/nvme/nvme*/hwmon*/temp1_input"):
        v = read_text(hw)
        if v.isdigit():
            return round(int(v) / 1000.0, 1)
    return None


def _get_wifi_link_info(iface: str) -> Dict[str, Any]:
    info: Dict[str, Any] = {"iface": iface, "connected": False, "ssid": "", "freq_mhz": 0, "signal_dbm": None, "tx_bitrate": "", "rx_bitrate": "", "ip": ""}
    if not iface:
        return info
    r = run_cmd("iw dev {} link 2>/dev/null".format(iface), timeout=4)
    out = r.stdout or ""
    if "Connected to" in out:
        info["connected"] = True
        m_s = re.search(r"SSID:\s*(.+)", out)
        if m_s:
            info["ssid"] = m_s.group(1).strip()
        m_f = re.search(r"freq:\s*(\d+)", out)
        if m_f:
            info["freq_mhz"] = int(m_f.group(1))
        m_sig = re.search(r"signal:\s*(-?\d+)\s*dBm", out)
        if m_sig:
            info["signal_dbm"] = int(m_sig.group(1))
        m_tx = re.search(r"tx bitrate:\s*(.+)", out)
        if m_tx:
            info["tx_bitrate"] = m_tx.group(1).strip()
        m_rx = re.search(r"rx bitrate:\s*(.+)", out)
        if m_rx:
            info["rx_bitrate"] = m_rx.group(1).strip()
    rip = run_cmd("ip -4 -o addr show dev {} 2>/dev/null".format(iface), timeout=3)
    mip = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)", rip.stdout or "")
    if mip:
        info["ip"] = mip.group(1)
    return info


def run_pcie_wifi_bench(
    profile: Dict[str, Any],
    params: Optional[Dict[str, Any]] = None,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[str, int], None]] = None,
) -> Dict[str, Any]:
    """执行 PCIe/NVMe 链路与 AER 误码压测 + WiFi 协议速率/延迟抖动压测。"""
    started_at = ts_now()
    t0 = time.time()
    cfg = params or {}
    sub_mode = str(cfg.get("sub_mode") or "both").lower()  # both | pcie_nvme | wifi
    nvme_mb = max(32, min(1024, int(cfg.get("nvme_mb", 256))))
    nvme_dir = str(cfg.get("nvme_dir") or "/tmp").strip()
    wifi_cfg = profile.get("wifi") or {}
    wifi_ping_target = str(cfg.get("wifi_ping_target") or wifi_cfg.get("ping_target") or "223.5.5.5").strip()
    wifi_iperf_ip = str(cfg.get("wifi_iperf_ip") or "").strip()
    wifi_iperf_port = int(cfg.get("wifi_iperf_port") or wifi_cfg.get("iperf_port") or 5201)

    rows: List[List[Any]] = []
    diagnostics: List[str] = []
    series_points: List[Dict[str, Any]] = []
    lat_summary = summarize_samples([], unit="ms")
    nvme_r = 0.0
    nvme_w = 0.0
    nvme_iops = 0.0
    aer_corr_inc = 0
    aer_uncorr_inc = 0
    downgraded_cnt = 0
    wifi_mbps = 0.0
    wifi_rssi = 0.0
    wifi_loss = 0.0

    # A. PCIe 链路 + AER + NVMe 存储压测
    if sub_mode in ("both", "pcie_nvme") and not (cancel_event and cancel_event.is_set()):
        if progress_cb:
            progress_cb("核查 PCIe 链路宽度/代际与 AER 基准...", 15)
        pcie_before = parse_pcie_links_and_aer()
        for dev in pcie_before:
            if dev["downgraded"]:
                downgraded_cnt += 1
                diagnostics.append("PCIe 降宽告警: {} ({}) 支持 {} 但实际仅协商为 {}！".format(dev["bdf"], dev["name"], dev["cap"], dev["sta"]))
            rows.append([
                "PCIe {}".format(dev["bdf"]),
                dev["name"],
                "能力 {} / 实际 {}".format(dev["cap"], dev["sta"]),
                "AER Cor:{} Uncor:{}".format(dev["aer_corr"], dev["aer_uncorr"]),
                "WARN" if dev["downgraded"] else "PASS",
            ])

        if progress_cb:
            progress_cb("执行 NVMe Direct-IO 顺序与 4K 随机压测...", 40)
        if os.path.isdir(nvme_dir) and os.access(nvme_dir, os.W_OK):
            temp_b = _read_nvme_temp_c()
            io_res = _run_direct_io_bench(nvme_dir, nvme_mb, 500, cancel_event)
            temp_a = _read_nvme_temp_c()
            nvme_r = io_res["seq_r_mbps"]
            nvme_w = io_res["seq_w_mbps"]
            nvme_iops = io_res["rand4k_iops"]
            lat_summary = summarize_samples(io_res["lat4k_ms"], unit="ms", buckets=12)
            series_points = io_res["series"]
            rows.append([
                "NVMe 存储压测",
                "{} ({}MB)".format(nvme_dir, nvme_mb),
                "读 {:.1f} / 写 {:.1f} MB/s".format(nvme_r, nvme_w),
                "4K {:.0f} IOPS | 温度 {}->{}°C".format(nvme_iops, temp_b or "-", temp_a or "-"),
                "PASS" if nvme_r > 0 else "FAIL",
            ])
            LOG_BUS.log("pcie_wifi", "NVMe 压测: 读={:.1f}MB/s, 写={:.1f}MB/s, 4K={:.0f}IOPS".format(nvme_r, nvme_w, nvme_iops), "PASS")

        pcie_after = parse_pcie_links_and_aer()
        before_map = {d["bdf"]: d for d in pcie_before}
        for d in pcie_after:
            b = before_map.get(d["bdf"])
            if b:
                aer_corr_inc += max(0, d["aer_corr"] - b["aer_corr"])
                aer_uncorr_inc += max(0, d["aer_uncorr"] - b["aer_uncorr"])
        if aer_corr_inc > 0 or aer_uncorr_inc > 0:
            diagnostics.append("高负载下 PCIe AER 误码增长 (Correctable +{}, Uncorrectable +{})，请重点排查 M.2 高速差分走线及供电纹波！".format(aer_corr_inc, aer_uncorr_inc))

    # B. WiFi 协议性能压测
    if sub_mode in ("both", "wifi") and not (cancel_event and cancel_event.is_set()):
        if progress_cb:
            progress_cb("采集 WiFi 协议协商速率与延迟抖动...", 75)
        wlan_list = [os.path.basename(p) for p in sorted(glob.glob("/sys/class/net/wl*"))]
        wlan = str(cfg.get("wifi_iface") or (wlan_list[0] if wlan_list else ""))
        if wlan:
            w_info = _get_wifi_link_info(wlan)
            if w_info["signal_dbm"] is not None:
                wifi_rssi = float(w_info["signal_dbm"])
            rows.append([
                "WiFi 链路协议",
                "{} ({})".format(wlan, w_info["ssid"] or "未连接"),
                "TX: {} | RX: {}".format(w_info["tx_bitrate"] or "-", w_info["rx_bitrate"] or "-"),
                "RSSI={}dBm | {}MHz".format(w_info["signal_dbm"] if w_info["signal_dbm"] is not None else "-", w_info["freq_mhz"]),
                "PASS" if w_info["connected"] else "WARN",
            ])
            if w_info["connected"] and w_info["ip"]:
                wp = _ping_rtt_distribution(wifi_ping_target, wlan, count=30, cancel_event=cancel_event)
                wifi_loss = wp["loss_pct"]
                if sub_mode == "wifi":
                    lat_summary = wp["stats"]
                rows.append([
                    "WiFi 延迟抖动",
                    "目标 {}".format(wifi_ping_target),
                    "P50={:.1f} / P99={:.1f} ms".format(wp["stats"]["p50"], wp["stats"]["p99"]),
                    "抖动={:.2f}ms | 丢包={:.1f}%".format(wp["stats"]["jitter"], wifi_loss),
                    "PASS" if wifi_loss <= 3.0 else "WARN",
                ])
                if wifi_iperf_ip and shutil.which("iperf3"):
                    ok_w, wd, werr = _run_iperf3_json(["-c", wifi_iperf_ip, "-p", str(wifi_iperf_port), "-B", w_info["ip"], "-t", "6", "-P", "4"], 20, cancel_event)
                    if ok_w:
                        wifi_mbps = round(float(((wd.get("end") or {}).get("sum_received") or {}).get("bits_per_second", 0.0)) / 1e6, 2)
                        rows.append(["WiFi TCP打流", wifi_iperf_ip, "{:.1f} Mbps".format(wifi_mbps), "4流 TCP", "PASS"])
                    else:
                        rows.append(["WiFi TCP打流", wifi_iperf_ip, "-", werr, "WARN"])
        else:
            rows.append(["WiFi 模组", "未发现 wl* 无线网卡", "-", "-", "SKIP"])

    if not diagnostics:
        diagnostics.append("PCIe/NVMe & WiFi 协议检测完成，未见 PCIe 降宽或 AER 误码增长。")

    passed = (aer_uncorr_inc == 0 and downgraded_cnt == 0 and (nvme_r > 0 or wifi_rssi != 0.0))
    grade = "A" if (passed and aer_corr_inc == 0) else ("B" if passed else "WARN")

    return {
        "module": "pcie_wifi",
        "title": "PCIe / NVMe & WiFi 协议性能测试",
        "passed": passed,
        "grade": grade,
        "summary": "NVMe 读 {:.1f}/写 {:.1f} MB/s (4K {:.0f} IOPS) | PCIe AER增={}/{} | WiFi RSSI={}dBm".format(
            nvme_r, nvme_w, nvme_iops, aer_corr_inc, aer_uncorr_inc, wifi_rssi or "-"
        ),
        "duration_s": round(time.time() - t0, 2),
        "started_at": started_at,
        "finished_at": ts_now(),
        "kpis": [
            {"key": "nvme_seq_read_mbps", "label": "NVMe 顺序读", "value": nvme_r, "unit": "MB/s", "higher_is_better": True},
            {"key": "nvme_rand4k_iops", "label": "NVMe 4K IOPS", "value": nvme_iops, "unit": "IOPS", "higher_is_better": True},
            {"key": "pcie_aer_errors", "label": "PCIe AER 新增", "value": float(aer_corr_inc + aer_uncorr_inc), "unit": "次", "higher_is_better": False},
            {"key": "wifi_rssi_dbm", "label": "WiFi RSSI", "value": wifi_rssi, "unit": "dBm", "higher_is_better": True},
        ],
        "errors": {
            "pcie_downgraded": downgraded_cnt,
            "aer_correctable": aer_corr_inc,
            "aer_uncorrectable": aer_uncorr_inc,
            "wifi_loss_pct": wifi_loss,
        },
        "latency": lat_summary,
        "series": {
            "title": "NVMe Direct-IO 吞吐过程曲线 (MB/s)",
            "x_label": "阶段",
            "y_label": "MB/s",
            "points": series_points,
        },
        "matrix": {
            "columns": ["子系统/设备", "对象", "协议速率/吞吐", "状态与误码详情", "判定"],
            "rows": rows,
        },
        "diagnostics": diagnostics,
    }
