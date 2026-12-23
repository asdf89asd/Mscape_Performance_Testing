#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""(8) 5G 模组协议层性能测试模块（兼容移远 RM500U-CNV / RM500Q / RM520N、广和通、芯讯通及通用 3GPP 模组）：
- USB / PCIe 底层连接协议与速率核查（精准抓出 USB3 降速为 USB2 480Mbps 导致 5G 吞吐卡脖子的暗病！）
- AT 协议层深度射频与网络体检：
  * 模组固件 / IMEI / SIM 卡状态 / ICCID / 运营商
  * 5G SA / 5G NSA / LTE 制式、频段 Band、PCI、RSRP(dBm)、RSRQ(dB)、SINR(dB)（支持移远 AT+QENG="servingcell" 及通用 3GPP AT+CESQ/CSQ）
  * 模组内部温度（AT+QTEMP）与 USB 拨号协议模式（ECM / MBIM / QMI / RNDIS）
- 绑定 5G 数据网卡（usb0 / wwan0 / enx*）执行：
  * 高频 Ping 延迟与抖动分布（Min / Avg / P50 / P95 / P99 / Max / Jitter / 丢包率）
  * 5G 上行 / 下行吞吐压测（支持 iperf3 私有对端或 HTTP/HTTPS 测速 URL 下载）
  * 压测前后射频 RSRP/SINR 漂移、模组温升、网卡错包与 dmesg USB 掉链复位捕获
- 可选：AT+CFUN=0 -> 1 射频软复位重连恢复耗时测试
"""

import glob
import json
import os
import re
import shutil
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..stats import summarize_samples
from ..utils import LOG_BUS, parse_dmesg_since, read_text, run_cmd, ts_now
from .eth_bench import _ping_rtt_distribution, _run_iperf3_json, diff_nic_errors, read_nic_hw_errors
from .serial_bench import _open_serial_port

# 主流 5G 模组 USB Vendor ID 白名单
KNOWN_5G_VIDS = {
    "2c7c": "Quectel(移远)",
    "2cb7": "Fibocom(广和通)",
    "1e0e": "SIMCom(芯讯通)",
    "12d1": "Huawei/TDTech",
    "1199": "Sierra Wireless",
    "2dee": "MeiG(美格)",
}


def discover_5g_modem(keyword: str = "RM500U") -> Dict[str, Any]:
    """扫描板卡上接入的 5G 模组：识别 USB/PCIe 总线速率、AT 串口候选与专属数据网卡接口。"""
    info: Dict[str, Any] = {
        "found": False,
        "vendor": "",
        "product": "",
        "vid_pid": "",
        "bus": "",
        "link_speed_mbps": 0,
        "usb_dev_path": "",
        "at_ports": [],
        "net_ifaces": [],
        "ip": "",
    }
    kw = (keyword or "").strip().lower()

    # 1. 扫描 USB 总线上的 5G 模组
    for dev_dir in sorted(glob.glob("/sys/bus/usb/devices/*")):
        vid = read_text(os.path.join(dev_dir, "idVendor")).lower()
        pid = read_text(os.path.join(dev_dir, "idProduct")).lower()
        if not vid:
            continue
        prod = read_text(os.path.join(dev_dir, "product"))
        manu = read_text(os.path.join(dev_dir, "manufacturer"))
        hay = "{} {} {}:{}".format(prod, manu, vid, pid).lower()
        matched = (vid in KNOWN_5G_VIDS) or (kw and kw in hay) or any(k in hay for k in ("rm500", "rm520", "rg500", "fm150", "fm650", "sim8200", "5g"))
        if not matched:
            continue
        spd = read_text(os.path.join(dev_dir, "speed"), "0")
        info["found"] = True
        info["vendor"] = KNOWN_5G_VIDS.get(vid, manu or vid)
        info["product"] = prod or (keyword or "5G Modem")
        info["vid_pid"] = "{}:{}".format(vid, pid)
        info["bus"] = "USB"
        info["link_speed_mbps"] = int(spd) if spd.isdigit() else 0
        info["usb_dev_path"] = os.path.realpath(dev_dir)
        break

    # 2. 若未在 USB 找到，检查 PCIe MHI (wwan0)
    if not info["found"]:
        wwans = sorted(glob.glob("/sys/class/net/wwan*"))
        if wwans:
            info["found"] = True
            info["bus"] = "PCIe/MHI"
            info["product"] = "PCIe 5G Modem"
            info["net_ifaces"] = [os.path.basename(w) for w in wwans]

    # 3. 关联该 5G 模组暴露出来的 AT 串口与数据网卡
    usb_root = info["usb_dev_path"]
    at_cands: List[str] = []
    for p in sorted(glob.glob("/dev/wwan*at*") + glob.glob("/dev/ttyUSB*")):
        if usb_root and p.startswith("/dev/ttyUSB"):
            sys_tty = os.path.realpath("/sys/class/tty/{}/device".format(os.path.basename(p)))
            if usb_root not in sys_tty:
                continue
        at_cands.append(p)
    # 移远 RM500U/RM500Q 通常 ttyUSB2 或 ttyUSB3 为 AT 口，将靠后的接口前置提高命中速度
    if len(at_cands) >= 3:
        at_cands = at_cands[2:] + at_cands[:2]
    info["at_ports"] = at_cands

    net_cands: List[str] = list(info["net_ifaces"])
    if os.path.isdir("/sys/class/net"):
        for n in sorted(os.listdir("/sys/class/net")):
            if n in net_cands or n == "lo":
                continue
            dev_real = os.path.realpath("/sys/class/net/{}/device".format(n))
            if (usb_root and usb_root in dev_real) or n.startswith(("wwan", "rmnet", "usb0")):
                net_cands.append(n)
    info["net_ifaces"] = net_cands

    # 读取首个已获 IP 的 5G 网卡 IP
    for nif in net_cands:
        r = run_cmd("ip -4 -o addr show dev {} 2>/dev/null".format(nif), timeout=3)
        m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)", r.stdout or "")
        if m:
            info["ip"] = m.group(1)
            info["primary_net"] = nif
            break
    if "primary_net" not in info:
        info["primary_net"] = net_cands[0] if net_cands else ""
    return info


def send_at_command(port: str, cmd: str, timeout_s: float = 1.2) -> str:
    """向 5G 模组 AT 串口发送单条 AT 指令并返回响应文本。"""
    ser = None
    try:
        ser, _ = _open_serial_port(port, 115200, 0.25)
        ser.reset_input_buffer()
        ser.write((cmd.strip() + "\r\n").encode("ascii", errors="ignore"))
        ser.flush()
        out = bytearray()
        dl = time.perf_counter() + timeout_s
        while time.perf_counter() < dl:
            chunk = ser.read(256)
            if chunk:
                out.extend(chunk)
                txt = out.decode("utf-8", errors="replace")
                if "\nOK" in txt or "\rOK" in txt or "ERROR" in txt:
                    break
            else:
                time.sleep(0.03)
        return out.decode("utf-8", errors="replace").strip()
    except Exception:
        return ""
    finally:
        if ser is not None:
            ser.close()


def parse_servingcell_response(raw: str) -> Dict[str, Any]:
    """解析移远 AT+QENG="servingcell" 响应（支持 NR5G-SA / NR5G-NSA / LTE）。"""
    out: Dict[str, Any] = {
        "rat": "UNKNOWN",
        "band": "-",
        "pci": "-",
        "rsrp_dbm": None,
        "rsrq_db": None,
        "sinr_db": None,
    }
    if not raw:
        return out
    for ln in raw.splitlines():
        s = ln.strip()
        if "NR5G-SA" in s:
            # 兼容移远 RM500U / RM500Q / RM520N 各固件版本（可能带或不带 TAC 列）
            parts = [p.strip().strip('"') for p in s.split(",")]
            out["rat"] = "5G NR-SA"
            if len(parts) >= 8:
                out["pci"] = parts[7]
            # 通过 6 位 NR-ARFCN（>=100000）自适应定位紧随其后的 Band 字段
            band_found = False
            for idx in range(7, min(len(parts) - 1, 13)):
                if parts[idx].isdigit() and int(parts[idx]) >= 100000 and parts[idx + 1].isdigit():
                    bnum = int(parts[idx + 1])
                    if 1 <= bnum <= 261:
                        out["band"] = "N" + str(bnum)
                        band_found = True
                        break
            if not band_found and len(parts) >= 11 and parts[9].isdigit():
                out["band"] = "N" + parts[9]
            # 自适应定位 RSRP(-140..-40), RSRQ(-30..0), SINR(-20..50) 连续三元组
            for idx in range(9, len(parts) - 2):
                try:
                    v1, v2, v3 = float(parts[idx]), float(parts[idx + 1]), float(parts[idx + 2])
                    if -140.0 <= v1 <= -40.0 and -35.0 <= v2 <= 0.0 and -25.0 <= v3 <= 55.0:
                        out["rsrp_dbm"] = v1
                        out["rsrq_db"] = v2
                        out["sinr_db"] = v3
                        break
                except Exception:
                    continue
            return out
        if "NR5G-NSA" in s:
            # +QENG: "NR5G-NSA",<mcc>,<mnc>,<pci>,<rsrp>,<sinr>,<rsrq>,<arfcn>,<band>
            parts = [p.strip().strip('"') for p in s.split(",")]
            out["rat"] = "5G NR-NSA"
            if len(parts) >= 7:
                out["pci"] = parts[3]
                try:
                    out["rsrp_dbm"] = float(parts[4])
                    out["sinr_db"] = float(parts[5])
                    out["rsrq_db"] = float(parts[6])
                except Exception:
                    pass
                if len(parts) >= 9 and parts[8]:
                    out["band"] = "N" + parts[8] if parts[8].isdigit() else parts[8]
            return out
        if '"LTE"' in s:
            parts = [p.strip().strip('"') for p in s.split(",")]
            out["rat"] = "4G LTE"
            if len(parts) >= 16:
                out["pci"] = parts[7]
                out["band"] = "B" + parts[9] if parts[9].isdigit() else parts[9]
                try:
                    out["rsrp_dbm"] = float(parts[13])
                    out["rsrq_db"] = float(parts[14])
                    out["sinr_db"] = float(parts[16]) if len(parts) > 16 else None
                except Exception:
                    pass
    return out


def parse_qtemp_response(raw: str) -> Optional[float]:
    """解析 AT+QTEMP 响应提取最高模组内部温度 (°C)。"""
    temps: List[float] = []
    for m in re.finditer(r'["\s,](-?\d{1,3})["\s,\r\n]', raw or ""):
        v = float(m.group(1))
        if 5.0 <= v <= 125.0:
            temps.append(v)
    return max(temps) if temps else None


def query_5g_at_telemetry(at_port: str) -> Dict[str, Any]:
    """采集完整的 5G AT 协议层射频、SIM、制式、温度与拨号模式遥测。"""
    telem: Dict[str, Any] = {
        "at_ok": False,
        "at_port": at_port,
        "firmware": "",
        "imei": "",
        "sim_ready": False,
        "operator": "",
        "usbnet_mode": "",
        "rat": "UNKNOWN",
        "band": "-",
        "pci": "-",
        "rsrp_dbm": None,
        "rsrq_db": None,
        "sinr_db": None,
        "csq_rssi_dbm": None,
        "temp_c": None,
    }
    if not at_port or not os.path.exists(at_port):
        return telem

    r_at = send_at_command(at_port, "AT", 0.8)
    if "OK" not in r_at:
        return telem
    telem["at_ok"] = True

    r_fw = send_at_command(at_port, "AT+CGMR", 0.8)
    fw_lines = [ln.strip() for ln in r_fw.splitlines() if ln.strip() and ln.strip() not in ("OK", "AT+CGMR")]
    telem["firmware"] = fw_lines[0] if fw_lines else ""

    r_imei = send_at_command(at_port, "AT+CGSN", 0.8)
    m_imei = re.search(r"\b(\d{15})\b", r_imei)
    if m_imei:
        telem["imei"] = m_imei.group(1)

    r_sim = send_at_command(at_port, "AT+CPIN?", 0.8)
    telem["sim_ready"] = ("READY" in r_sim.upper())

    r_ops = send_at_command(at_port, "AT+COPS?", 1.0)
    m_op = re.search(r'"([^"]+)"', r_ops)
    if m_op:
        telem["operator"] = m_op.group(1)

    r_net = send_at_command(at_port, 'AT+QCFG="usbnet"', 0.8)
    m_un = re.search(r'"usbnet"\s*,\s*(\d+)', r_net)
    if m_un:
        mode_map = {"0": "QMI/RMNET", "1": "ECM", "2": "MBIM", "3": "RNDIS", "5": "NCM"}
        telem["usbnet_mode"] = mode_map.get(m_un.group(1), "Mode {}".format(m_un.group(1)))

    # 优先用移远 AT+QENG="servingcell" 获取完整 5G SA/NSA RSRP/RSRQ/SINR/Band
    r_eng = send_at_command(at_port, 'AT+QENG="servingcell"', 1.2)
    cell = parse_servingcell_response(r_eng)
    telem.update(cell)

    # 通用 3GPP AT+CSQ 兜底（兼容所有品牌 5G 模组）
    r_csq = send_at_command(at_port, "AT+CSQ", 0.8)
    m_csq = re.search(r"\+CSQ:\s*(\d+),(\d+)", r_csq)
    if m_csq:
        rssi_idx = int(m_csq.group(1))
        if 0 <= rssi_idx <= 31:
            telem["csq_rssi_dbm"] = -113 + 2 * rssi_idx
            if telem["rsrp_dbm"] is None:
                telem["rsrp_dbm"] = float(telem["csq_rssi_dbm"])

    # 模组内部温度
    r_tmp = send_at_command(at_port, "AT+QTEMP", 0.8)
    telem["temp_c"] = parse_qtemp_response(r_tmp)
    return telem


def run_5g_bench(
    profile: Dict[str, Any],
    params: Optional[Dict[str, Any]] = None,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[str, int], None]] = None,
) -> Dict[str, Any]:
    """执行 5G 模组协议层深度性能测试（链路协商 + AT 射频体检 + 数据面延迟/吞吐 + 温升/掉链监测）。"""
    started_at = ts_now()
    t0 = time.time()
    cfg = params or {}
    per_cfg = profile.get("peripherals") or {}
    keyword = str(cfg.get("keyword") or per_cfg.get("modem_5g_keyword") or "RM500U-CNV")
    ping_target = str(cfg.get("ping_target") or "223.5.5.5").strip()
    ping_count = max(10, min(200, int(cfg.get("ping_count", 40))))
    iperf_server = str(cfg.get("iperf_server_ip") or "").strip()
    iperf_port = int(cfg.get("iperf_port", 5201))
    duration_s = max(3, min(30, int(cfg.get("duration_s", 8))))
    http_speed_url = str(cfg.get("http_speed_url") or "").strip()
    test_reconnect = bool(cfg.get("test_reconnect", False))

    if progress_cb:
        progress_cb("扫描 5G 模组 USB/PCIe 链路与 AT 控制口...", 10)
    mod = discover_5g_modem(keyword)
    if not mod["found"]:
        return {
            "module": "modem5g",
            "title": "5G 模组协议层与射频性能测试",
            "passed": False,
            "grade": "FAIL",
            "summary": "未检测到 5G 模组（关键词={}，请检查 M.2 模组安装、供电与 SIM 卡）".format(keyword),
            "duration_s": round(time.time() - t0, 2),
            "started_at": started_at,
            "finished_at": ts_now(),
            "kpis": [],
            "errors": {"modem_missing": 1, "usb_resets": 0, "nic_errors": 0, "ping_loss_pct": 100.0},
            "latency": summarize_samples([], unit="ms"),
            "series": {"title": "5G 数据面吞吐/延迟曲线", "x_label": "样本", "y_label": "延迟(ms)/速率(Mbps)", "points": []},
            "matrix": {"columns": [], "rows": []},
            "diagnostics": ["未在 USB/PCIe 总线发现 5G 模组（{}），请通过「PCIe & USB 链路拓扑」核查是否被主板识别。".format(keyword)],
        }

    LOG_BUS.log("modem5g", "发现 5G 模组: {} [{}] 总线={}({}Mbps), 网卡={}, AT候选={}".format(
        mod["product"], mod["vid_pid"], mod["bus"], mod["link_speed_mbps"], mod["net_ifaces"], mod["at_ports"]
    ), "INFO")

    # 1. 自动探测可响应的 AT 串口
    manual_at = str(cfg.get("at_port") or "").strip()
    at_cands = ([manual_at] if manual_at else []) + mod["at_ports"]
    telem_before: Dict[str, Any] = {"at_ok": False}
    active_at_port = ""
    for ap in at_cands:
        t_try = query_5g_at_telemetry(ap)
        if t_try.get("at_ok"):
            telem_before = t_try
            active_at_port = ap
            break

    net_if = str(cfg.get("net_iface") or mod.get("primary_net") or "").strip()
    bind_ip = mod.get("ip", "")
    if net_if and not bind_ip:
        r_ip = run_cmd("ip -4 -o addr show dev {} 2>/dev/null".format(net_if), timeout=3)
        m_ip = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)", r_ip.stdout or "")
        if m_ip:
            bind_ip = m_ip.group(1)

    dmesg_before = set(parse_dmesg_since(r"usb.*disconnect|xhci.*reset|qmi_wwan|cdc_mbim|option.*ttyUSB"))
    nic_before = read_nic_hw_errors(net_if) if net_if else {}

    rows: List[List[Any]] = []
    diagnostics: List[str] = []
    dl_mbps = 0.0
    ul_mbps = 0.0
    tcp_retrans = 0
    ping_loss = 100.0
    lat_summary = summarize_samples([], unit="ms")
    series_points: List[Dict[str, Any]] = []
    reconnect_s: Optional[float] = None

    # 链路物理协议核查
    if mod["bus"] == "USB" and 0 < mod["link_speed_mbps"] < 5000:
        diagnostics.append("重要瓶颈警告：5G 模组当前仅协商在 USB 2.0 ({}Mbps)！这会把 5G 下行速率直接卡死在 300Mbps 以内，请检查 M.2 USB3 差分走线/电容。".format(mod["link_speed_mbps"]))

    rows.append([
        "硬件链路协商",
        "{} ({})".format(mod["product"], mod["vid_pid"] or mod["bus"]),
        "{} {}Mbps".format(mod["bus"], mod["link_speed_mbps"] or "-"),
        "网卡: {} ({})".format(net_if or "未拨号", bind_ip or "无IP"),
        "PASS" if (mod["bus"] != "USB" or mod["link_speed_mbps"] >= 5000) else "WARN",
    ])

    if telem_before.get("at_ok"):
        rf_str = "RSRP={}dBm / RSRQ={}dB / SINR={}dB".format(
            telem_before.get("rsrp_dbm") if telem_before.get("rsrp_dbm") is not None else "-",
            telem_before.get("rsrq_db") if telem_before.get("rsrq_db") is not None else "-",
            telem_before.get("sinr_db") if telem_before.get("sinr_db") is not None else "-",
        )
        rows.append([
            "AT 射频与制式",
            "{} | {} | {}".format(telem_before.get("operator") or "-", telem_before.get("rat"), telem_before.get("band")),
            rf_str,
            "SIM={} | 协议={} | 温度={}°C".format(
                "就绪" if telem_before.get("sim_ready") else "未就绪",
                telem_before.get("usbnet_mode") or "-",
                telem_before.get("temp_c") if telem_before.get("temp_c") is not None else "-",
            ),
            "PASS" if telem_before.get("sim_ready") else "FAIL",
        ])
        LOG_BUS.log("modem5g", "AT体检 ({}): {} {} {}, {}, 温度={}°C".format(
            active_at_port, telem_before.get("operator"), telem_before.get("rat"), telem_before.get("band"), rf_str, telem_before.get("temp_c")
        ), "INFO")
        if not telem_before.get("sim_ready"):
            diagnostics.append("SIM 卡状态未就绪（AT+CPIN? 非 READY），请检查 SIM 卡槽接触与弹片。")
        if telem_before.get("rsrp_dbm") is not None and telem_before["rsrp_dbm"] < -105:
            diagnostics.append("5G 射频接收功率 RSRP={}dBm 偏弱（<-105dBm），请检查 4 根 5G 天线馈线与 IPEX 接口。".format(telem_before["rsrp_dbm"]))
    else:
        rows.append(["AT 射频与制式", "未命中可用 AT 串口", str(at_cands), "可能被 ModemManager 占用或未加载 option 驱动", "WARN"])
        diagnostics.append("未能打开 AT 串口读取 RSRP/SINR（候选={}），如已装 ModemManager 可能导致串口占用。".format(at_cands))

    # 2. 数据面高频 Ping 延迟与抖动（绑定 5G 网卡）
    if net_if and bind_ip and not (cancel_event and cancel_event.is_set()):
        if progress_cb:
            progress_cb("执行 5G 网卡 ({}) 高频延迟抖动测试...".format(net_if), 40)
        p_res = _ping_rtt_distribution(ping_target, net_if, count=ping_count, cancel_event=cancel_event)
        lat_summary = p_res["stats"]
        ping_loss = p_res["loss_pct"]
        for i, rtt in enumerate(p_res["rtts_ms"]):
            series_points.append({"x": "#{}".format(i + 1), "y": round(rtt, 2)})
        rows.append([
            "5G 延迟与抖动",
            "目标 {} ({}包)".format(ping_target, ping_count),
            "P50={:.1f} / P99={:.1f} ms".format(lat_summary["p50"], lat_summary["p99"]),
            "抖动={:.2f}ms | 丢包={:.1f}%".format(lat_summary["jitter"], ping_loss),
            "PASS" if ping_loss <= 2.0 else "WARN",
        ])
        LOG_BUS.log("modem5g", "5G Ping ({}): P50={:.1f}ms, P99={:.1f}ms, 抖动={:.2f}ms, 丢包={:.1f}%".format(
            net_if, lat_summary["p50"], lat_summary["p99"], lat_summary["jitter"], ping_loss
        ), "PASS" if ping_loss <= 2.0 else "WARN")

        # 3. 5G 上下行吞吐压测（iperf3 优先，其次 HTTP 下载 URL）
        if iperf_server and shutil.which("iperf3") and not (cancel_event and cancel_event.is_set()):
            if progress_cb:
                progress_cb("执行 5G 下行/上行 iperf3 吞吐压测...", 65)
            # 下行 (-R)
            ok_dl, dl_data, dl_err = _run_iperf3_json(
                ["-c", iperf_server, "-p", str(iperf_port), "-B", bind_ip, "-t", str(duration_s), "-P", "4", "-R"],
                duration_s + 15, cancel_event,
            )
            if ok_dl:
                dl_mbps = round(float(((dl_data.get("end") or {}).get("sum_received") or {}).get("bits_per_second", 0.0)) / 1e6, 2)
                series_points = [
                    {"x": "{}s".format(i + 1), "y": round(float((iv.get("sum") or {}).get("bits_per_second", 0.0)) / 1e6, 1)}
                    for i, iv in enumerate(dl_data.get("intervals") or [])
                ]
            # 上行
            ok_ul, ul_data, ul_err = _run_iperf3_json(
                ["-c", iperf_server, "-p", str(iperf_port), "-B", bind_ip, "-t", str(duration_s), "-P", "4"],
                duration_s + 15, cancel_event,
            )
            if ok_ul:
                s_tx = (ul_data.get("end") or {}).get("sum_sent") or {}
                ul_mbps = round(float(s_tx.get("bits_per_second", 0.0)) / 1e6, 2)
                tcp_retrans = int(s_tx.get("retransmits", 0))
            rows.append([
                "5G 上下行吞吐",
                "iperf3 {}:{}".format(iperf_server, iperf_port),
                "下行 {:.1f} / 上行 {:.1f} Mbps".format(dl_mbps, ul_mbps),
                "TCP重传={}".format(tcp_retrans) if (ok_dl or ok_ul) else (dl_err or ul_err),
                "PASS" if (dl_mbps > 0 or ul_mbps > 0) else "FAIL",
            ])
        elif http_speed_url and shutil.which("curl") and not (cancel_event and cancel_event.is_set()):
            if progress_cb:
                progress_cb("执行 5G HTTP 下载吞吐测试...", 70)
            r_curl = run_cmd([
                "curl", "--interface", net_if, "-s", "-o", "/dev/null", "--max-time", str(duration_s),
                "-w", "%{speed_download}|%{time_starttransfer}", http_speed_url
            ], timeout=duration_s + 5, cancel_event=cancel_event)
            parts = (r_curl.stdout or "").strip().split("|")
            if len(parts) == 2:
                try:
                    dl_mbps = round(float(parts[0]) * 8.0 / 1e6, 2)
                    ttfb_ms = round(float(parts[1]) * 1000.0, 1)
                    rows.append(["5G HTTP测速", http_speed_url[:40], "下行 {:.1f} Mbps".format(dl_mbps), "首字节 TTFB={}ms".format(ttfb_ms), "PASS" if dl_mbps > 0 else "WARN"])
                except Exception:
                    pass

        # 4. 可选：5G 软复位重连恢复耗时测试
        if test_reconnect and active_at_port and not (cancel_event and cancel_event.is_set()):
            if progress_cb:
                progress_cb("执行 5G 射频复位重连耗时测试...", 85)
            send_at_command(active_at_port, "AT+CFUN=0", 1.5)
            time.sleep(1.0)
            t_rc = time.perf_counter()
            send_at_command(active_at_port, "AT+CFUN=1", 1.5)
            recovered = False
            while time.perf_counter() - t_rc < 30.0:
                if cancel_event and cancel_event.is_set():
                    break
                pr = run_cmd(["ping", "-I", net_if, "-c", "1", "-W", "1", ping_target], timeout=3)
                if pr.returncode == 0:
                    reconnect_s = round(time.perf_counter() - t_rc, 2)
                    recovered = True
                    break
                time.sleep(0.8)
            rows.append(["5G 重连恢复", "AT+CFUN 0->1", "{} s".format(reconnect_s if recovered else ">30s"), "重连恢复时间", "PASS" if recovered else "FAIL"])
    else:
        diagnostics.append("5G 数据网卡({})未获取到 IPv4 地址，仅完成硬件与 AT 协议层检测；请确认已完成拨号(quectel-CM / NetworkManager)。".format(net_if or "未发现"))

    # 5. 压测后复核射频温度漂移、网卡错包与 USB 掉线事件
    telem_after = query_5g_at_telemetry(active_at_port) if active_at_port else {}
    nic_after = read_nic_hw_errors(net_if) if net_if else {}
    nic_delta = diff_nic_errors(nic_before, nic_after) if nic_before else {}
    dmesg_after = set(parse_dmesg_since(r"usb.*disconnect|xhci.*reset|qmi_wwan|cdc_mbim|option.*ttyUSB"))
    usb_resets = len(dmesg_after - dmesg_before)

    if telem_before.get("temp_c") is not None and telem_after.get("temp_c") is not None:
        dt = round(telem_after["temp_c"] - telem_before["temp_c"], 1)
        if telem_after["temp_c"] >= 75.0:
            diagnostics.append("5G 模组高温告警：压测后温度达 {}°C (温升 {:+.1f}°C)，请加强 M.2 导热垫散热防温控降速。".format(telem_after["temp_c"], dt))
    if usb_resets > 0:
        diagnostics.append("压测期间发生 {} 次 5G USB 接口掉线/复位事件！强烈建议排查 M.2 3.3V 瞬态峰值电流（5G 发射峰值需 ≥2.5A~3A）。".format(usb_resets))

    nic_err_sum = sum(nic_delta.values())
    if not diagnostics:
        diagnostics.append("5G 模组协议与数据面测试正常（{} {}，无 USB 复位与网卡错包）。".format(telem_before.get("rat", "-"), telem_before.get("band", "-")))

    rsrp_val = float(telem_before["rsrp_dbm"]) if telem_before.get("rsrp_dbm") is not None else 0.0
    sinr_val = float(telem_before["sinr_db"]) if telem_before.get("sinr_db") is not None else 0.0
    passed = (mod["found"] and usb_resets == 0 and (ping_loss <= 5.0 if bind_ip else telem_before.get("sim_ready", False)))
    grade = "A" if (passed and mod["link_speed_mbps"] >= 5000 and ping_loss == 0) else ("B" if passed else ("C" if mod["found"] else "FAIL"))

    return {
        "module": "modem5g",
        "title": "5G 模组协议层与射频性能测试",
        "passed": passed,
        "grade": grade,
        "summary": "{} ({} {}Mbps) | {} {} | RSRP={}dBm SINR={}dB | P99={:.1f}ms | DL {:.1f}/UL {:.1f}Mbps".format(
            mod["product"], mod["bus"], mod["link_speed_mbps"],
            telem_before.get("rat", "-"), telem_before.get("band", "-"),
            telem_before.get("rsrp_dbm") if telem_before.get("rsrp_dbm") is not None else "-",
            telem_before.get("sinr_db") if telem_before.get("sinr_db") is not None else "-",
            lat_summary["p99"], dl_mbps, ul_mbps,
        ),
        "duration_s": round(time.time() - t0, 2),
        "started_at": started_at,
        "finished_at": ts_now(),
        "kpis": [
            {"key": "m5g_dl_mbps", "label": "5G 下行吞吐", "value": dl_mbps, "unit": "Mbps", "higher_is_better": True},
            {"key": "m5g_ul_mbps", "label": "5G 上行吞吐", "value": ul_mbps, "unit": "Mbps", "higher_is_better": True},
            {"key": "m5g_rsrp_dbm", "label": "射频 RSRP", "value": rsrp_val, "unit": "dBm", "higher_is_better": True},
            {"key": "m5g_rtt_p99_ms", "label": "P99 网络延迟", "value": lat_summary["p99"], "unit": "ms", "higher_is_better": False},
        ],
        "errors": {
            "usb_resets": usb_resets,
            "nic_errors": nic_err_sum,
            "tcp_retransmits": tcp_retrans,
            "ping_loss_pct": ping_loss,
            "sinr_db": sinr_val,
        },
        "latency": lat_summary,
        "series": {
            "title": "5G 实时下行吞吐(Mbps) / Ping 延迟(ms) 曲线",
            "x_label": "采样点",
            "y_label": "Mbps / ms",
            "points": series_points,
        },
        "matrix": {
            "columns": ["检测维度", "对象/配置", "核心指标", "协议/状态详情", "判定"],
            "rows": rows,
        },
        "diagnostics": diagnostics,
        "raw": {"modem": mod, "telemetry_before": telem_before, "telemetry_after": telem_after, "reconnect_s": reconnect_s},
    }
