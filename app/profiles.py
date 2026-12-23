#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多型号产测配置管理（profiles/*.json）。"""

import copy
import json
import os
import re
from typing import Any, Dict, List, Optional

from .utils import BASE_DIR, PROFILES_DIR

TEMPLATE_JSON_PATH = os.path.join(BASE_DIR, "templates", "model_template.json")

DEFAULT_PROFILE_TEMPLATE: Dict[str, Any] = {
    "model": "Custom-Model",
    "series": "自定义系列",
    "product": "Custom",
    "hw_rev": "A1.0",
    "description": "通用 Jetson 产测配置模板",
    "gpio": {
        "mode": "name",  # "name" = 形式1(如 PQ.04), "number" = 形式2(如 677)
        "settle_ms": 100,
        "marquee_delay_ms": 200,
        "groups": [
            {"id": 0, "enabled": True, "do_name": "PQ.04", "do_num": 452, "di_name": "PA.01", "di_num": 349},
            {"id": 1, "enabled": True, "do_name": "PN.02", "do_num": 434, "di_name": "PA.02", "di_num": 350},
            {"id": 2, "enabled": True, "do_name": "PP.06", "do_num": 446, "di_name": "PZ.02", "di_num": 480},
            {"id": 3, "enabled": True, "do_name": "PM.07", "do_num": 431, "di_name": "PZ.01", "di_num": 479},
        ],
    },
    "serial": {
        "baudrate": 115200,
        "frame_count": 5,
        "timeout_s": 1.0,
        "rs485_level": 0,  # 默认 RS485 低电平
        "rs232_level": 1,  # 默认 RS232 高电平
        "gpio_mode": "name",
        "rs485_groups": [
            {
                "name": "组1 (COM1 <-> COM2)",
                "enabled": True,
                "port_a": "/dev/ttyTHS1",
                "gpio_a_name": "PAA.04",
                "gpio_a_num": 320,
                "port_b": "/dev/ttyTHS4",
                "gpio_b_name": "PBB.01",
                "gpio_b_num": 325,
            }
        ],
        "rs232_groups": [
            {
                "name": "RS232-1 (自回环)",
                "enabled": False,
                "port": "/dev/ttyTHS1",
                "gpio_name": "PAA.04",
                "gpio_num": 320,
            }
        ],
    },
    "spi": {
        "enabled": True,
        "auto_scan": True,
        "devices": ["/dev/spidev0.0", "/dev/spidev0.1"],
        "speed_hz": 2000000,
        "mode": 0,
        "sensor": "bme280",
    },
    "i2c": {
        "auto_scan": True,
        "oled_addr": "0x3C",
        "oled_buses": [],  # 空列表表示自动扫描全部 /dev/i2c-*
        "gmsl_addr": "0x6B",
        "gmsl_buses": [2],
        "check_gmsl": True,
        "oled_text": "TEST PASS",
    },
    "can": {
        "frame_count": 10,
        "timeout_s": 1.0,
        "groups": [
            {"name": "组1 (can0 <-> can1)", "enabled": True, "tx": "can0", "rx": "can1"}
        ],
        "profiles": [
            {"label": "经典CAN 500K", "fd": False, "bitrate": 500000, "dbitrate": 0, "enabled": True},
            {"label": "经典CAN 1M", "fd": False, "bitrate": 1000000, "dbitrate": 0, "enabled": False},
            {"label": "CANFD 500K/2M", "fd": True, "bitrate": 500000, "dbitrate": 2000000, "enabled": False},
            {"label": "CANFD 1M/5M", "fd": True, "bitrate": 1000000, "dbitrate": 5000000, "enabled": True},
        ],
    },
    "stress": {
        "cpu_duration_s": 30,
        "custom_script": "",
        "gmsl_script": "",
        "d435_cmd": "realsense-viewer",
    },
    "usb": {
        "expected_usb3_count": 0,  # 0 表示仅展示不强制数量报错
        "expected_usb2_count": 0,
        "min_speed_mbps": 5000,
    },
    "audio": {
        "audio_file": "",
        "volume": 80,
        "duration_s": 10,
        "sink": "",
    },
    "ethernet": {
        "ping_target": "223.5.5.5",
        "ping_count": 10,
        "min_speed_mbps": 1000,
        "iperf_server_ip": "10.10.1.89",
        "iperf_port": 5201,
        "iperf_duration_s": 10,
        "iperf_parallel": 4,
        "iperf_protocol": "tcp",
        "iperf_reverse": False,
    },
    "wifi": {
        "ssid": "MscapeTest",
        "password": "test@123",
        "ping_target": "www.baidu.com",
        "ping_count": 5,
        "iperf_server_ip": "10.10.1.89",
        "iperf_port": 5201,
        "iperf_duration_s": 10,
        "iperf_parallel": 4,
    },
    "peripherals": {
        "nvme_dev": "nvme0n1",
        "modem_5g_keyword": "RM500U-CNV",
        "expect_wifi": True,
        "expect_nvme": True,
        "expect_5g": False,
    },
    "suite_items": [
        "gpio",
        "rs485",
        "spi",
        "i2c",
        "can",
        "usb",
        "audio",
        "ethernet",
        "wifi",
    ],
}


def _safe_filename(name: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9._\-]+", "_", name.strip())
    if not clean:
        clean = "custom_profile"
    return clean if clean.endswith(".json") else f"{clean}.json"


def deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _natural_sort_key(text: str):
    """自然排序键：确保 N60 < N100 < N201 < N210 < N1100，A1.0 < A1.2 < A2 < A10。"""
    parts = re.split(r"(\d+)", str(text or ""))
    out = []
    for p in parts:
        if p.isdigit():
            out.append((0, int(p), ""))
        else:
            out.append((1, 0, p.lower()))
    return tuple(out)


def infer_model_meta(model_name: str, raw: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """根据型号名与已有字段自动推断：产品系列(series)、产品机型(product)、硬件修订版(hw_rev)。
    示例：
      N210-A1.2       -> series='N系列',   product='N210',     hw_rev='A1.2'
      N1100-A1.2      -> series='N系列',   product='N1100',    hw_rev='A1.2'
      N201-A3         -> series='N系列',   product='N201',     hw_rev='A3'
      AGX-Thor-Default-> series='AGX系列', product='AGX-Thor', hw_rev='Default'
    """
    src = raw or {}
    full = str(src.get("model") or model_name or "Custom-Model").strip()

    product = str(src.get("product") or "").strip()
    hw_rev = str(src.get("hw_rev") or "").strip()
    series = str(src.get("series") or "").strip()

    if not product or not hw_rev:
        # 优先匹配 "-A1.2" / "-V2.0" / "-RevB" / "-Default" 等尾部硬件版本标识
        m = re.match(r"^(.+?)-([A-Za-z]\d+(?:\.\d+)*[A-Za-z]?|Default|Std|Base|Rev[A-Za-z0-9.]+)$", full, re.I)
        if m:
            if not product:
                product = m.group(1).strip()
            if not hw_rev:
                hw_rev = m.group(2).strip()
        elif "-" in full:
            head, tail = full.rsplit("-", 1)
            if not product:
                product = head.strip() or full
            if not hw_rev:
                hw_rev = tail.strip() or "A1.0"
        else:
            if not product:
                product = full
            if not hw_rev:
                hw_rev = "A1.0"

    if not series:
        up = product.upper()
        if re.match(r"^N\d+", up):
            series = "N系列"
        elif up.startswith(("AGX", "ORIN", "XAVIER", "THOR", "JETSON")):
            series = "AGX/Jetson系列"
        elif re.match(r"^[A-Z]{1,3}\d+", up):
            prefix = re.match(r"^([A-Z]{1,3})", up).group(1)
            series = "{}系列".format(prefix)
        else:
            series = "自定义系列"

    return {
        "model": full,
        "series": series,
        "product": product,
        "hw_rev": hw_rev,
    }


def list_profiles() -> List[Dict[str, Any]]:
    items = []
    if not os.path.isdir(PROFILES_DIR):
        return items
    import time as _t
    for fname in sorted(os.listdir(PROFILES_DIR)):
        if not fname.endswith(".json"):
            continue
        path = os.path.join(PROFILES_DIR, fname)
        if not os.path.isfile(path):
            continue
        pid = fname[:-5]
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            meta = infer_model_meta(pid, data)
            summary = summarize_profile_groups(deep_merge(DEFAULT_PROFILE_TEMPLATE, data))
            try:
                mtime_str = _t.strftime("%Y-%m-%d %H:%M", _t.localtime(os.path.getmtime(path)))
            except Exception:
                mtime_str = ""
            items.append({
                "id": pid,
                "filename": fname,
                "model": meta["model"],
                "series": meta["series"],
                "product": meta["product"],
                "hw_rev": meta["hw_rev"],
                "mtime": mtime_str,
                "description": data.get("description", ""),
                "summary": summary,
            })
        except Exception:
            meta = infer_model_meta(pid, None)
            items.append({
                "id": pid,
                "filename": fname,
                "model": pid,
                "series": meta["series"],
                "product": meta["product"],
                "hw_rev": meta["hw_rev"],
                "mtime": "",
                "description": "配置文件解析异常",
                "summary": {},
            })
    items.sort(key=lambda x: (_natural_sort_key(x["series"]), _natural_sort_key(x["product"]), _natural_sort_key(x["hw_rev"])))
    return items


def load_profile(profile_id: str) -> Dict[str, Any]:
    fname = _safe_filename(profile_id)
    path = os.path.join(PROFILES_DIR, fname)
    if not os.path.isfile(path):
        raise FileNotFoundError(f"未找到型号配置: {profile_id}")
    with open(path, "r", encoding="utf-8") as f:
        raw = json.load(f)
    merged = deep_merge(DEFAULT_PROFILE_TEMPLATE, raw)
    meta = infer_model_meta(fname[:-5], raw)
    for k in ("model", "series", "product", "hw_rev"):
        merged[k] = meta[k]
    merged["_id"] = fname[:-5]
    return merged


def _is_scalar(v: Any) -> bool:
    return v is None or isinstance(v, (bool, int, float, str))


def _is_flat_dict(v: Any) -> bool:
    return isinstance(v, dict) and all(_is_scalar(val) for val in v.values())


def _is_scalar_list(v: Any) -> bool:
    return isinstance(v, list) and all(_is_scalar(item) for item in v)


def format_profile_json(data: Dict[str, Any], indent: int = 2) -> str:
    """将型号配置序列化为「紧凑易读单行风格」JSON：
    - 一级模块清晰分层缩进
    - 每组 GPIO / RS485 / RS232 / CAN / 波特率各占单独一行，复制一行即可增组
    - 简单标量数组（如 suite_items / devices / buses）单行显示
    """
    def _dump(obj: Any, level: int) -> str:
        pad = " " * (indent * level)
        child_pad = " " * (indent * (level + 1))

        if isinstance(obj, dict):
            if not obj:
                return "{}"
            if level >= 2 and _is_flat_dict(obj):
                return json.dumps(obj, ensure_ascii=False)
            lines = ["{"]
            items = list(obj.items())
            for idx, (k, v) in enumerate(items):
                comma = "," if idx < len(items) - 1 else ""
                k_str = json.dumps(k, ensure_ascii=False)
                v_str = _dump(v, level + 1)
                lines.append("{}{}: {}{}".format(child_pad, k_str, v_str, comma))
            lines.append("{}}}".format(pad))
            return "\n".join(lines)

        if isinstance(obj, list):
            if not obj:
                return "[]"
            if _is_scalar_list(obj):
                single = json.dumps(obj, ensure_ascii=False)
                if len(single) <= 110:
                    return single
            lines = ["["]
            for idx, item in enumerate(obj):
                comma = "," if idx < len(obj) - 1 else ""
                if _is_flat_dict(item):
                    lines.append("{}{}{}".format(child_pad, json.dumps(item, ensure_ascii=False), comma))
                else:
                    lines.append("{}{}{}".format(child_pad, _dump(item, level + 1), comma))
            lines.append("{}]".format(pad))
            return "\n".join(lines)

        return json.dumps(obj, ensure_ascii=False)

    return _dump(data, 0) + "\n"


def get_json_template_text() -> str:
    """读取标准唯一 JSON 型号模板文本。"""
    if os.path.isfile(TEMPLATE_JSON_PATH):
        try:
            with open(TEMPLATE_JSON_PATH, "r", encoding="utf-8") as f:
                return format_profile_json(json.load(f))
        except Exception:
            pass
    return format_profile_json(DEFAULT_PROFILE_TEMPLATE)


def save_profile(profile_id: str, data: Dict[str, Any]) -> Dict[str, Any]:
    fname = _safe_filename(profile_id)
    safe_id = fname[:-5]
    path = os.path.join(PROFILES_DIR, fname)
    clean_data = copy.deepcopy(data)
    for drop_k in ("_id", "config_version", "based_on", "change_note", "updated_at"):
        clean_data.pop(drop_k, None)
    if not clean_data.get("model"):
        clean_data["model"] = safe_id

    meta = infer_model_meta(safe_id, clean_data)

    # 仅保留最清爽直白的身份字段置顶，便于人工打开 JSON 一眼看清
    ordered: Dict[str, Any] = {
        "model": meta["model"],
        "series": meta["series"],
        "product": meta["product"],
        "hw_rev": meta["hw_rev"],
        "description": clean_data.get("description", ""),
    }
    for k, v in clean_data.items():
        if k not in ordered:
            ordered[k] = v

    with open(path, "w", encoding="utf-8") as f:
        f.write(format_profile_json(ordered))
    return load_profile(safe_id)


def derive_profile(
    base_id: str,
    new_product: str,
    new_hw_rev: str,
    new_series: str = "",
    new_description: str = "",
    overwrite: bool = False,
) -> Dict[str, Any]:
    """基于已有配置文件一键复制派生新硬件版本（如 N210-A1.0 -> N210-A1.2）。"""
    base = load_profile(base_id)
    prod = (new_product or base.get("product") or "").strip()
    rev = (new_hw_rev or "").strip()
    if not prod:
        raise ValueError("请填写机型名称（如 N210）")
    if not rev:
        raise ValueError("请填写硬件版本号（如 A1.2）")

    new_model = "{}-{}".format(prod, rev)
    fname = _safe_filename(new_model)
    target_path = os.path.join(PROFILES_DIR, fname)
    if os.path.isfile(target_path) and not overwrite:
        raise ValueError("配置文件 [{}] 已存在，请更换版本号或直接编辑已有文件".format(new_model))

    derived = copy.deepcopy(base)
    derived.pop("_id", None)
    derived["model"] = new_model
    derived["product"] = prod
    derived["hw_rev"] = rev
    derived["series"] = (new_series or "").strip() or infer_model_meta(new_model, {"product": prod, "hw_rev": rev})["series"]
    if (new_description or "").strip():
        derived["description"] = new_description.strip()
    else:
        old_desc = str(base.get("description") or "").strip()
        old_model = str(base.get("model") or "")
        derived["description"] = old_desc.replace(old_model, new_model) if old_model and old_model in old_desc else "{} 产测配置（复制自 {}）".format(new_model, old_model or base_id)

    saved = save_profile(new_model, derived)
    return {
        "ok": True,
        "profile": saved,
        "summary": summarize_profile_groups(saved),
    }


def _fmt_gpio_group(g: Optional[Dict[str, Any]]) -> str:
    if not g:
        return "(无此组)"
    en = "启" if g.get("enabled", True) is not False else "停"
    do_cl = " [{}:{}]".format(g["do_chip"], g["do_line"]) if g.get("do_chip") is not None and g.get("do_line") is not None else ""
    di_cl = " [{}:{}]".format(g["di_chip"], g["di_line"]) if g.get("di_chip") is not None and g.get("di_line") is not None else ""
    return "[{}] DO={}#{}{} -> DI={}#{}{}".format(
        en, g.get("do_name") or "-", g.get("do_num") if g.get("do_num") is not None else "-", do_cl,
        g.get("di_name") or "-", g.get("di_num") if g.get("di_num") is not None else "-", di_cl,
    )


def _fmt_rs485_group(g: Optional[Dict[str, Any]]) -> str:
    if not g:
        return "(无此组)"
    en = "启" if g.get("enabled", True) is not False else "停"
    return "[{}] {}({}#{}) <-> {}({}#{})".format(
        en,
        g.get("port_a") or "-", g.get("gpio_a_name") or "-", g.get("gpio_a_num") if g.get("gpio_a_num") is not None else "-",
        g.get("port_b") or "-", g.get("gpio_b_name") or "-", g.get("gpio_b_num") if g.get("gpio_b_num") is not None else "-",
    )


def _fmt_rs232_group(g: Optional[Dict[str, Any]]) -> str:
    if not g:
        return "(无此组)"
    en = "启" if g.get("enabled", True) is not False else "停"
    return "[{}] {} (控制脚={}#{})".format(
        en, g.get("port") or "-", g.get("gpio_name") or "-", g.get("gpio_num") if g.get("gpio_num") is not None else "-",
    )


def diff_profiles(id_a: str, id_b: str) -> Dict[str, Any]:
    """按硬件模块逐项对比两个型号/版本配置，清晰标出全部差异与一致模块。"""
    pa = load_profile(id_a)
    pb = load_profile(id_b)
    diffs: List[Dict[str, str]] = []
    changed_mods = set()

    def _cmp(mod: str, field: str, va: Any, vb: Any):
        sa = str(va)
        sb = str(vb)
        if sa != sb:
            changed_mods.add(mod)
            kind = "added" if sa == "(无此组)" else ("removed" if sb == "(无此组)" else "changed")
            diffs.append({"module": mod, "field": field, "val_a": sa, "val_b": sb, "kind": kind})

    # 1. GPIO
    ga, gb = pa.get("gpio") or {}, pb.get("gpio") or {}
    _cmp("GPIO", "引脚模式", ga.get("mode", "name"), gb.get("mode", "name"))
    gla, glb = ga.get("groups") or [], gb.get("groups") or []
    _cmp("GPIO", "组数", "{} 组".format(len(gla)), "{} 组".format(len(glb)))
    for i in range(max(len(gla), len(glb))):
        _cmp("GPIO", "组 {}".format(i), _fmt_gpio_group(gla[i] if i < len(gla) else None), _fmt_gpio_group(glb[i] if i < len(glb) else None))

    # 2. COM 串口 (RS485 / RS232)
    sa, sb = pa.get("serial") or {}, pb.get("serial") or {}
    _cmp("COM串口", "波特率/控制脚模式", "{} / {}".format(sa.get("baudrate"), sa.get("gpio_mode")), "{} / {}".format(sb.get("baudrate"), sb.get("gpio_mode")))
    _cmp("COM串口", "485电平 / 232电平", "{} / {}".format(sa.get("rs485_level"), sa.get("rs232_level")), "{} / {}".format(sb.get("rs485_level"), sb.get("rs232_level")))
    r4a, r4b = sa.get("rs485_groups") or [], sb.get("rs485_groups") or []
    for i in range(max(len(r4a), len(r4b))):
        _cmp("COM串口", "RS485 组{}".format(i + 1), _fmt_rs485_group(r4a[i] if i < len(r4a) else None), _fmt_rs485_group(r4b[i] if i < len(r4b) else None))
    r2a, r2b = sa.get("rs232_groups") or [], sb.get("rs232_groups") or []
    for i in range(max(len(r2a), len(r2b))):
        _cmp("COM串口", "RS232 组{}".format(i + 1), _fmt_rs232_group(r2a[i] if i < len(r2a) else None), _fmt_rs232_group(r2b[i] if i < len(r2b) else None))

    # 3. SPI
    spa, spb = pa.get("spi") or {}, pb.get("spi") or {}
    _cmp("SPI", "启用 / 自动扫描", "{} / {}".format(spa.get("enabled"), spa.get("auto_scan")), "{} / {}".format(spb.get("enabled"), spb.get("auto_scan")))
    _cmp("SPI", "设备列表 / 频率", "{} @ {}Hz".format(spa.get("devices"), spa.get("speed_hz")), "{} @ {}Hz".format(spb.get("devices"), spb.get("speed_hz")))
    if spa.get("cs_gpio_chip") or spb.get("cs_gpio_chip"):
        _cmp("SPI", "CS片选脚", "{}:{}".format(spa.get("cs_gpio_chip", "-"), spa.get("cs_gpio_line", "-")), "{}:{}".format(spb.get("cs_gpio_chip", "-"), spb.get("cs_gpio_line", "-")))

    # 4. I2C
    ia, ib = pa.get("i2c") or {}, pb.get("i2c") or {}
    _cmp("I2C", "OLED 地址 / 总线", "{} / {}".format(ia.get("oled_addr"), ia.get("oled_buses") or "全总线"), "{} / {}".format(ib.get("oled_addr"), ib.get("oled_buses") or "全总线"))
    _cmp("I2C", "GMSL 校验 / 总线", "{} / {}".format(ia.get("check_gmsl"), ia.get("gmsl_buses")), "{} / {}".format(ib.get("check_gmsl"), ib.get("gmsl_buses")))

    # 5. CAN
    ca, cb = pa.get("can") or {}, pb.get("can") or {}
    cga = ["{}({}<->{})".format("启" if g.get("enabled", True) else "停", g.get("tx"), g.get("rx")) for g in (ca.get("groups") or [])]
    cgb = ["{}({}<->{})".format("启" if g.get("enabled", True) else "停", g.get("tx"), g.get("rx")) for g in (cb.get("groups") or [])]
    _cmp("CAN", "CAN 分组", ", ".join(cga) or "(无)", ", ".join(cgb) or "(无)")
    cpa = [p.get("label") for p in (ca.get("profiles") or []) if p.get("enabled", True)]
    cpb = [p.get("label") for p in (cb.get("profiles") or []) if p.get("enabled", True)]
    _cmp("CAN", "启用波特率方案", ", ".join(cpa) or "(无)", ", ".join(cpb) or "(无)")

    # 6. USB / 外设 / ETH
    ua, ub = pa.get("usb") or {}, pb.get("usb") or {}
    _cmp("USB/外设", "期望 USB3 数量", ua.get("expected_usb3_count", 0), ub.get("expected_usb3_count", 0))
    pera, perb = pa.get("peripherals") or {}, pb.get("peripherals") or {}
    _cmp("USB/外设", "期望 WiFi/NVMe/5G", "{}/{}/{}({})".format(pera.get("expect_wifi"), pera.get("expect_nvme"), pera.get("expect_5g"), pera.get("modem_5g_keyword", "")), "{}/{}/{}({})".format(perb.get("expect_wifi"), perb.get("expect_nvme"), perb.get("expect_5g"), perb.get("modem_5g_keyword", "")))
    ea, eb = pa.get("ethernet") or {}, pb.get("ethernet") or {}
    _cmp("ETH", "默认模式 / 对端", "{} -> {}:{}".format(ea.get("aging_mode", "tcp"), ea.get("iperf_server_ip", ""), ea.get("iperf_port", 5201)), "{} -> {}:{}".format(eb.get("aging_mode", "tcp"), eb.get("iperf_server_ip", ""), eb.get("iperf_port", 5201)))

    all_mods = ["GPIO", "COM串口", "SPI", "I2C", "CAN", "USB/外设", "ETH"]
    same_mods = [m for m in all_mods if m not in changed_mods]
    return {
        "ok": True,
        "model_a": {"id": pa["_id"], "model": pa["model"], "hw_rev": pa.get("hw_rev", "")},
        "model_b": {"id": pb["_id"], "model": pb["model"], "hw_rev": pb.get("hw_rev", "")},
        "identical": len(diffs) == 0,
        "diff_count": len(diffs),
        "same_modules": same_mods,
        "diffs": diffs,
    }


def delete_profile(profile_id: str) -> bool:
    fname = _safe_filename(profile_id)
    path = os.path.join(PROFILES_DIR, fname)
    if os.path.isfile(path):
        os.remove(path)
        return True
    return False


def summarize_profile_groups(prof: Dict[str, Any]) -> Dict[str, Any]:
    """自动分析配置中各测试功能的组数与关键参数，供导入后自动回显与联动。"""
    gpio_groups = prof.get("gpio", {}).get("groups") or []
    rs485_groups = prof.get("serial", {}).get("rs485_groups") or []
    rs232_groups = prof.get("serial", {}).get("rs232_groups") or []
    spi_cfg = prof.get("spi", {})
    i2c_cfg = prof.get("i2c", {})
    can_groups = prof.get("can", {}).get("groups") or []
    usb_cfg = prof.get("usb", {})
    return {
        "model": prof.get("model", ""),
        "gpio_count": len(gpio_groups),
        "gpio_mode": prof.get("gpio", {}).get("mode", "name"),
        "rs485_count": len(rs485_groups),
        "rs232_count": len(rs232_groups),
        "spi_enabled": spi_cfg.get("enabled", True) is not False,
        "spi_device_count": len(spi_cfg.get("devices") or []),
        "i2c_oled_buses": i2c_cfg.get("oled_buses") or [],
        "i2c_check_gmsl": bool(i2c_cfg.get("check_gmsl", False)),
        "can_count": len(can_groups),
        "usb3_expected": int(usb_cfg.get("expected_usb3_count", 0)),
    }


def import_profile_content(content: str, filename: str = "imported.json") -> Dict[str, Any]:
    """统一导入标准 JSON 型号配置文件，自动校验并统计各功能组数后落盘保存。"""
    base_name = os.path.splitext(os.path.basename(filename or "imported"))[0]
    text = (content or "").lstrip("\ufeff").strip()
    if not text:
        raise ValueError("导入的配置文件内容为空")
    if filename.lower().endswith(".csv") or not text.startswith("{"):
        raise ValueError("当前已统一使用 JSON 配置文件格式，请上传有效的 .json 型号配置文件（可在配置中心下载标准 JSON 模板）")

    try:
        raw = json.loads(text)
    except Exception as e:
        raise ValueError("JSON 语法解析失败，请检查括号与逗号: {}".format(e))

    if not isinstance(raw, dict):
        raise ValueError("JSON 顶层必须是对象结构 {...}")

    if not raw.get("model"):
        raw["model"] = base_name

    # 自动去除旧版 suite_items 中的 sysinfo/devices；未填时按硬件组数自动推断勾选
    if isinstance(raw.get("suite_items"), list):
        raw["suite_items"] = [x for x in raw["suite_items"] if x not in ("sysinfo", "devices")]
    else:
        auto_items = []
        if (raw.get("gpio") or {}).get("groups"):
            auto_items.append("gpio")
        if (raw.get("serial") or {}).get("rs485_groups"):
            auto_items.append("rs485")
        if (raw.get("serial") or {}).get("rs232_groups") and "rs485" not in auto_items:
            auto_items.append("rs232")
        if (raw.get("spi") or {}).get("enabled", True) is not False:
            auto_items.append("spi")
        auto_items.extend(["i2c", "can", "usb", "audio", "ethernet", "wifi"])
        raw["suite_items"] = auto_items

    saved = save_profile(raw["model"], raw)
    return {
        "ok": True,
        "profile": saved,
        "summary": summarize_profile_groups(saved),
    }

