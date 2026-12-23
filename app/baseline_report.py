#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""研发性能基线管理（baselines/*.json）与自包含 DVT 报告生成引擎（HTML + SVG 图表 / JSON / CSV）。"""

import csv
import html
import io
import json
import os
import re
from typing import Any, Dict, List, Optional

from .stats import compare_metric_delta
from .utils import BASELINES_DIR, REPORTS_DIR, get_app_version, get_primary_mac, ts_file, ts_now


def _safe_id(name: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fa5]+", "_", (name or "").strip())
    return clean or "baseline_{}".format(ts_file())


def save_baseline(name: str, model: str, results: Dict[str, Any], note: str = "") -> Dict[str, Any]:
    if not results:
        raise ValueError("当前没有任何可保存的压测结果，请先运行至少一项协议性能测试")
    bid = _safe_id(name or "{}_{}".format(model or "Model", ts_file()))
    payload = {
        "id": bid,
        "name": (name or bid).strip(),
        "model": model or "未指定",
        "note": (note or "").strip(),
        "created_at": ts_now(),
        "modules": list(results.keys()),
        "results": results,
    }
    path = os.path.join(BASELINES_DIR, bid + ".json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return {"ok": True, "baseline": {"id": bid, "name": payload["name"], "model": payload["model"], "created_at": payload["created_at"], "modules": payload["modules"]}}


def list_baselines() -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    if not os.path.isdir(BASELINES_DIR):
        return out
    for fn in sorted(os.listdir(BASELINES_DIR), reverse=True):
        if not fn.endswith(".json"):
            continue
        fp = os.path.join(BASELINES_DIR, fn)
        try:
            with open(fp, "r", encoding="utf-8") as f:
                d = json.load(f)
            out.append({
                "id": fn[:-5],
                "name": d.get("name") or fn[:-5],
                "model": d.get("model", ""),
                "note": d.get("note", ""),
                "created_at": d.get("created_at", ""),
                "modules": d.get("modules") or list((d.get("results") or {}).keys()),
            })
        except Exception:
            continue
    return out


def load_baseline(baseline_id: str) -> Dict[str, Any]:
    fp = os.path.join(BASELINES_DIR, _safe_id(baseline_id) + ".json")
    if not os.path.isfile(fp):
        raise FileNotFoundError("未找到性能基线: {}".format(baseline_id))
    with open(fp, "r", encoding="utf-8") as f:
        return json.load(f)


def delete_baseline(baseline_id: str) -> bool:
    fp = os.path.join(BASELINES_DIR, _safe_id(baseline_id) + ".json")
    if os.path.isfile(fp):
        os.remove(fp)
        return True
    return False


def compare_with_baseline(baseline_id: str, current_results: Dict[str, Any]) -> Dict[str, Any]:
    """将当前测试结果与指定基线按模块逐 KPI 对比，返回升降幅度与退化告警。"""
    base = load_baseline(baseline_id)
    base_res = base.get("results") or {}
    rows: List[Dict[str, Any]] = []
    improved_cnt = 0
    degraded_cnt = 0
    same_cnt = 0

    all_mods = list(dict.fromkeys(list(base_res.keys()) + list((current_results or {}).keys())))
    for mod in all_mods:
        b_mod = base_res.get(mod)
        c_mod = (current_results or {}).get(mod)
        if not b_mod or not c_mod:
            continue
        b_kpis = {k["key"]: k for k in (b_mod.get("kpis") or []) if "key" in k}
        for ck in (c_mod.get("kpis") or []):
            key = ck.get("key")
            bk = b_kpis.get(key)
            if not bk:
                continue
            cmp = compare_metric_delta(bk.get("value"), ck.get("value"), higher_is_better=bool(ck.get("higher_is_better", True)))
            st = cmp["status"]
            if st == "improved":
                improved_cnt += 1
            elif st in ("degraded", "degraded_severe"):
                degraded_cnt += 1
            else:
                same_cnt += 1
            rows.append({
                "module": mod,
                "module_title": c_mod.get("title") or mod,
                "metric": ck.get("label") or key,
                "unit": ck.get("unit", ""),
                "base_val": bk.get("value"),
                "curr_val": ck.get("value"),
                "delta": cmp["delta"],
                "pct": cmp["pct"],
                "status": st,
            })

    return {
        "ok": True,
        "baseline": {"id": base.get("id", baseline_id), "name": base.get("name", baseline_id), "model": base.get("model", ""), "created_at": base.get("created_at", "")},
        "summary": {"total": len(rows), "improved": improved_cnt, "degraded": degraded_cnt, "same": same_cnt},
        "rows": rows,
    }


def _svg_line_chart(series: Dict[str, Any], width: int = 520, height: int = 160) -> str:
    """生成纯静态自包含 SVG 折线图，直接嵌入离线 HTML DVT 报告（无需任何 JS/CDN）。"""
    pts = (series or {}).get("points") or []
    if not pts:
        return ""
    ys = [float(p.get("y", 0.0)) for p in pts if p.get("y") is not None]
    if not ys:
        return ""
    y_min = min(0.0, min(ys))
    y_max = max(ys)
    if y_max <= y_min:
        y_max = y_min + 1.0

    pad_l, pad_r, pad_t, pad_b = 46, 16, 18, 28
    w = width - pad_l - pad_r
    h = height - pad_t - pad_b
    n = len(pts)
    coords = []
    for i, p in enumerate(pts):
        x = pad_l + (w * i / float(max(1, n - 1))) if n > 1 else pad_l + w / 2.0
        yv = float(p.get("y", 0.0))
        y = pad_t + h - ((yv - y_min) / (y_max - y_min) * h)
        coords.append((round(x, 1), round(y, 1), str(p.get("x", "")), yv))

    poly = " ".join("{},{}".format(c[0], c[1]) for c in coords)
    circles = "".join('<circle cx="{}" cy="{}" r="3" fill="#38bdf8"><title>{}: {}</title></circle>'.format(
        c[0], c[1], html.escape(c[2]), c[3]
    ) for c in coords)
    x_first = html.escape(coords[0][2])
    x_last = html.escape(coords[-1][2])
    return (
        '<svg viewBox="0 0 {W} {H}" style="width:100%;max-width:{W}px;height:auto;background:#0b1222;border:1px solid #1e293b;border-radius:6px;">'
        '<line x1="{pl}" y1="{pt}" x2="{pl}" y2="{pb}" stroke="#334155"/>'
        '<line x1="{pl}" y1="{pb}" x2="{pr}" y2="{pb}" stroke="#334155"/>'
        '<text x="{pl}" y="12" fill="#94a3b8" font-size="10">{y_max:.1f} {ylab}</text>'
        '<text x="{pl}" y="{H_lbl}" fill="#94a3b8" font-size="10">{xf}</text>'
        '<text x="{pr}" y="{H_lbl}" fill="#94a3b8" font-size="10" text-anchor="end">{xl}</text>'
        '<polyline fill="none" stroke="#38bdf8" stroke-width="2" points="{poly}"/>'
        '{circles}</svg>'
    ).format(
        W=width, H=height, pl=pad_l, pt=pad_t, pb=pad_t + h, pr=pad_l + w,
        y_max=y_max, ylab=html.escape(str(series.get("y_label", ""))),
        H_lbl=height - 8, xf=x_first, xl=x_last, poly=poly, circles=circles,
    )


def generate_dvt_report(
    model: str,
    sysinfo: Dict[str, Any],
    results: Dict[str, Any],
    baseline_cmp: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """一键生成并落盘 DVT 研发协议性能报告（HTML + JSON + CSV 三份）。"""
    if not results:
        raise ValueError("当前没有已完成的协议性能测试结果，无法生成报告")
    mac = get_primary_mac()
    safe_model = _safe_id(model or "Unknown")
    stamp = ts_file()
    base_name = "DVT_{}_{}_{}".format(safe_model, mac, stamp)

    # 1. JSON 报告
    json_name = base_name + ".json"
    json_path = os.path.join(REPORTS_DIR, json_name)
    full_obj = {
        "app_version": get_app_version(),
        "generated_at": ts_now(),
        "model": model,
        "sysinfo": sysinfo,
        "results": results,
        "baseline_compare": baseline_cmp,
    }
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(full_obj, f, ensure_ascii=False, indent=2)

    # 2. CSV 报告（UTF-8 BOM，Excel 直接打开不乱码）
    csv_name = base_name + ".csv"
    csv_path = os.path.join(REPORTS_DIR, csv_name)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["模块", "等级", "结果", "指标名", "实测值", "单位", "耗时(s)", "摘要"])
    for mod, r in results.items():
        kpis = r.get("kpis") or [{"label": "结论", "value": "-", "unit": ""}]
        for k in kpis:
            w.writerow([
                r.get("title", mod),
                r.get("grade", "-"),
                "PASS" if r.get("passed") else "FAIL",
                k.get("label", ""),
                k.get("value", ""),
                k.get("unit", ""),
                r.get("duration_s", 0),
                r.get("summary", ""),
            ])
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        f.write(buf.getvalue())

    # 3. 自包含 HTML 研发报告
    html_name = base_name + ".html"
    html_path = os.path.join(REPORTS_DIR, html_name)
    sections_html = []
    for mod, r in results.items():
        kpi_cards = "".join(
            '<div class="kpi"><div class="kl">{}</div><div class="kv">{} <span>{}</span></div></div>'.format(
                html.escape(str(k.get("label", ""))), html.escape(str(k.get("value", "-"))), html.escape(str(k.get("unit", "")))
            )
            for k in (r.get("kpis") or [])
        )
        errs = r.get("errors") or {}
        err_badges = "".join(
            '<span class="tag {}">{}: {}</span>'.format("bad" if (isinstance(v, (int, float)) and v > 0) else "ok", html.escape(str(k)), html.escape(str(v)))
            for k, v in errs.items()
        )
        mat = r.get("matrix") or {}
        cols = mat.get("columns") or []
        mrows = mat.get("rows") or []
        tbl_html = ""
        if cols and mrows:
            th = "".join("<th>{}</th>".format(html.escape(str(c))) for c in cols)
            tb = "".join("<tr>{}</tr>".format("".join("<td>{}</td>".format(html.escape(str(cell))) for cell in row)) for row in mrows)
            tbl_html = "<table><thead><tr>{}</tr></thead><tbody>{}</tbody></table>".format(th, tb)
        diag_html = "".join("<li>{}</li>".format(html.escape(str(d))) for d in (r.get("diagnostics") or []))
        svg_html = _svg_line_chart(r.get("series") or {})
        grade = html.escape(str(r.get("grade", "-")))
        sections_html.append(
            '<section class="card">'
            '<h2>{} <span class="grade g-{}">{}</span></h2>'
            '<p class="sub">{}</p>'
            '<div class="kpis">{}</div>'
            '<div class="errs">协议错误统计：{}</div>'
            '<div class="chart">{}</div>'
            '{}'
            '<ul class="diag">{}</ul>'
            '</section>'.format(
                html.escape(str(r.get("title", mod))), grade, grade,
                html.escape(str(r.get("summary", ""))),
                kpi_cards, err_badges or "无", svg_html, tbl_html, diag_html,
            )
        )

    cmp_html = ""
    if baseline_cmp and baseline_cmp.get("rows"):
        c_rows = "".join(
            "<tr><td>{}</td><td>{}</td><td>{} {}</td><td>{} {}</td><td>{}%</td><td>{}</td></tr>".format(
                html.escape(str(x["module_title"])), html.escape(str(x["metric"])),
                x["base_val"], html.escape(str(x["unit"])),
                x["curr_val"], html.escape(str(x["unit"])),
                x["pct"], html.escape(str(x["status"])),
            )
            for x in baseline_cmp["rows"]
        )
        cmp_html = (
            '<section class="card"><h2>基线对比（基准：{}）</h2>'
            '<table><thead><tr><th>模块</th><th>指标</th><th>基线值</th><th>本次实测</th><th>变化</th><th>结论</th></tr></thead>'
            '<tbody>{}</tbody></table></section>'
        ).format(html.escape(str((baseline_cmp.get("baseline") or {}).get("name", ""))), c_rows)

    doc = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8"><title>Jetson 协议层性能 DVT 报告 - {model}</title>
<style>
body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;background:#0f172a;color:#e2e8f0;margin:0;padding:24px;}}
h1{{margin:0 0 6px;font-size:22px;color:#38bdf8;}} .meta{{color:#94a3b8;font-size:13px;margin-bottom:18px;}}
.card{{background:#111c33;border:1px solid #243247;border-radius:10px;padding:16px;margin-bottom:16px;}}
h2{{margin:0 0 6px;font-size:16px;display:flex;align-items:center;gap:10px;}} .sub{{color:#cbd5e1;font-size:13px;margin:0 0 12px;}}
.grade{{padding:2px 8px;border-radius:4px;font-size:12px;font-weight:700;background:#1e293b;}}
.g-A{{background:rgba(34,197,94,.2);color:#86efac;}} .g-B{{background:rgba(56,189,248,.2);color:#7dd3fc;}} .g-FAIL{{background:rgba(239,68,68,.2);color:#fca5a5;}}
.kpis{{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:10px;margin-bottom:10px;}}
.kpi{{background:#0b1222;border:1px solid #1e293b;border-radius:6px;padding:8px 10px;}} .kl{{font-size:11px;color:#94a3b8;}}
.kv{{font-size:18px;font-weight:700;color:#f8fafc;margin-top:2px;}} .kv span{{font-size:12px;color:#94a3b8;font-weight:400;}}
.errs{{font-size:12px;margin-bottom:10px;display:flex;flex-wrap:wrap;gap:6px;align-items:center;}}
.tag{{padding:2px 7px;border-radius:4px;font-family:monospace;}} .tag.ok{{background:rgba(34,197,94,.12);color:#86efac;}} .tag.bad{{background:rgba(239,68,68,.2);color:#fca5a5;}}
.chart{{margin:10px 0;}} table{{width:100%;border-collapse:collapse;font-size:12px;margin-top:8px;}}
th,td{{border:1px solid #1e293b;padding:6px 8px;text-align:left;}} th{{background:#0b1222;color:#94a3b8;}}
.diag{{margin:10px 0 0 18px;font-size:12.5px;color:#cbd5e1;}}
</style></head><body>
<h1>Jetson 协议层性能测试 DVT 研发报告</h1>
<div class="meta">型号：{model} | 生成时间：{gen_at} | 平台：{plat} | 工具版本：v{ver}</div>
{cmp_html}
{sections}
</body></html>""".format(
        model=html.escape(str(model)),
        gen_at=html.escape(ts_now()),
        plat=html.escape(str((sysinfo or {}).get("board_model") or (sysinfo or {}).get("hostname") or "-")),
        ver=html.escape(get_app_version()),
        cmp_html=cmp_html,
        sections="".join(sections_html),
    )
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(doc)

    return {
        "ok": True,
        "html": html_name,
        "json": json_name,
        "csv": csv_name,
    }


def list_reports() -> List[Dict[str, Any]]:
    files: List[Dict[str, Any]] = []
    if not os.path.isdir(REPORTS_DIR):
        return files
    for fn in sorted(os.listdir(REPORTS_DIR), reverse=True):
        fp = os.path.join(REPORTS_DIR, fn)
        if os.path.isfile(fp):
            st = os.stat(fp)
            files.append({"name": fn, "size": st.st_size, "mtime": st.st_mtime})
    return files[:150]


def delete_report(filename: str) -> bool:
    safe = os.path.basename(filename or "")
    fp = os.path.join(REPORTS_DIR, safe)
    if safe and os.path.isfile(fp):
        os.remove(fp)
        return True
    return False
