#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Jetson 协议层性能测试台 - 跨 Python (3.6~3.14) AST 兼容性、统计内核、5G AT 解析与 DVT 报告单测。"""

import ast
import os
import sys
import unittest

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from app import baseline_report, profiles, stats  # noqa: E402
from app.benchmarks import modem5g_bench, serial_bench  # noqa: E402


def _iter_py_files():
    skip = {"dist", "__pycache__", "offline_packages", "tests", ".git"}
    for root, dirs, files in os.walk(ROOT_DIR):
        dirs[:] = [d for d in dirs if d not in skip]
        for fn in sorted(files):
            if fn.endswith(".py"):
                yield os.path.join(root, fn)


class TestBenchCompatAndCore(unittest.TestCase):
    def test_py36_to_py314_ast_compat(self):
        builtin_generics = {"list", "dict", "set", "tuple", "frozenset", "type"}
        issues = []
        for fpath in _iter_py_files():
            rel = os.path.relpath(fpath, ROOT_DIR)
            with open(fpath, "r", encoding="utf-8") as f:
                src = f.read()
            tree = ast.parse(src, filename=rel)
            for node in ast.walk(tree):
                if hasattr(ast, "NamedExpr") and isinstance(node, ast.NamedExpr):
                    issues.append("{}:{}: 海象运算符 :=".format(rel, node.lineno))
                if isinstance(node, ast.Call):
                    fname = node.func.attr if isinstance(node.func, ast.Attribute) else (node.func.id if isinstance(node.func, ast.Name) else "")
                    if fname in ("Popen", "run", "check_output", "check_call"):
                        for kw in node.keywords:
                            if kw.arg in ("text", "capture_output"):
                                issues.append("{}:{}: subprocess {}={}".format(rel, node.lineno, fname, kw.arg))
                if isinstance(node, (ast.AnnAssign, ast.arg, ast.FunctionDef)):
                    ann = getattr(node, "annotation", None) or getattr(node, "returns", None)
                    if ann is not None:
                        for sub in ast.walk(ann):
                            if isinstance(sub, ast.Subscript) and isinstance(sub.value, ast.Name) and sub.value.id in builtin_generics:
                                issues.append("{}:{}: PEP 585 泛型 {}".format(rel, sub.lineno, sub.value.id))
            # 检查 typing 泛型在注解中使用时是否显式导入（防止 Py3.14 掩盖 Py3.6~3.13 NameError）
            imported_names = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module == "typing":
                    for a in node.names:
                        imported_names.add(a.asname or a.name)
            typing_syms = {"Any", "Dict", "List", "Optional", "Tuple", "Set", "Callable"}
            for node in ast.walk(tree):
                if isinstance(node, (ast.AnnAssign, ast.arg, ast.FunctionDef)):
                    ann = getattr(node, "annotation", None) or getattr(node, "returns", None)
                    if ann is not None:
                        for sub in ast.walk(ann):
                            if isinstance(sub, ast.Name) and sub.id in typing_syms and sub.id not in imported_names:
                                issues.append("{}:{}: 注解使用 {} 但未从 typing 导入".format(rel, sub.lineno, sub.id))
        self.assertEqual(issues, [], "兼容性隐患:\n" + "\n".join(issues))

    def test_stats_percentiles_crc_and_ber(self):
        s = stats.summarize_samples([1.0, 2.0, 3.0, 4.0, 5.0, 10.0], unit="ms")
        self.assertEqual(s["count"], 6)
        self.assertEqual(s["min"], 1.0)
        self.assertEqual(s["max"], 10.0)
        self.assertGreaterEqual(s["p99"], s["p50"])
        self.assertGreater(s["jitter"], 0.0)
        self.assertTrue(len(s["histogram"]) >= 4)

        # PRBS + CRC16 + 误码比特计数
        pkt = serial_bench._build_framed_payload(7, 64)
        ok, berr, crc_ok = serial_bench._verify_frame(pkt, pkt)
        self.assertTrue(ok)
        self.assertEqual(berr, 0)
        self.assertTrue(crc_ok)

        bad = bytearray(pkt)
        bad[10] ^= 0x05  # 翻转 2 个比特
        ok2, berr2, crc_ok2 = serial_bench._verify_frame(pkt, bytes(bad))
        self.assertFalse(ok2)
        self.assertEqual(berr2, 2)
        self.assertFalse(crc_ok2)

        # 基线升降判断
        up = stats.compare_metric_delta(100.0, 120.0, higher_is_better=True)
        self.assertEqual(up["status"], "improved")
        down = stats.compare_metric_delta(100.0, 75.0, higher_is_better=True)
        self.assertEqual(down["status"], "degraded_severe")

    def test_5g_at_servingcell_and_temp_parsers(self):
        sa_raw = '+QENG: "servingcell","NOCONN","NR5G-SA","TDD",460,00,1234567,128,633984,78,12,0,-82,-11,24,1\r\nOK'
        c_sa = modem5g_bench.parse_servingcell_response(sa_raw)
        self.assertEqual(c_sa["rat"], "5G NR-SA")
        self.assertEqual(c_sa["band"], "N78")
        self.assertEqual(c_sa["rsrp_dbm"], -82.0)
        self.assertEqual(c_sa["rsrq_db"], -11.0)
        self.assertEqual(c_sa["sinr_db"], 24.0)

        nsa_raw = '+QENG: "NR5G-NSA",460,00,321,-88,18,-10,627264,78\r\nOK'
        c_nsa = modem5g_bench.parse_servingcell_response(nsa_raw)
        self.assertEqual(c_nsa["rat"], "5G NR-NSA")
        self.assertEqual(c_nsa["band"], "N78")
        self.assertEqual(c_nsa["rsrp_dbm"], -88.0)

        t_raw = '+QTEMP:"modem-ambient-usr","41"\r\n+QTEMP:"pa-therm0","56"\r\nOK'
        self.assertEqual(modem5g_bench.parse_qtemp_response(t_raw), 56.0)

    def test_shared_profiles_and_dvt_report_lifecycle(self):
        plist = profiles.list_profiles()
        self.assertGreaterEqual(len(plist), 7)

        mock_res = {
            "can": {
                "module": "can",
                "title": "CAN / CANFD 协议性能测试",
                "passed": True,
                "grade": "A",
                "summary": "0丢帧 85% | P99=0.4ms",
                "duration_s": 5.2,
                "kpis": [{"key": "can_max_load_pct", "label": "0丢帧最高负载", "value": 85.0, "unit": "%", "higher_is_better": True}],
                "errors": {"tec": 0, "rec": 0, "err_frames": 0},
                "series": {"y_label": "fps", "points": [{"x": "10%", "y": 400}, {"x": "85%", "y": 3400}]},
                "matrix": {"columns": ["负载", "帧率"], "rows": [["85%", "3400"]]},
                "diagnostics": ["总线健康"],
            }
        }
        bid = "_UT_BASE_A10"
        rep = None
        try:
            saved = baseline_report.save_baseline(bid, "N210-A1.0", mock_res, "单测基线")
            self.assertTrue(saved["ok"])
            mock_curr = {"can": dict(mock_res["can"], kpis=[{"key": "can_max_load_pct", "label": "0丢帧最高负载", "value": 95.0, "unit": "%", "higher_is_better": True}])}
            cmp_r = baseline_report.compare_with_baseline(bid, mock_curr)
            self.assertEqual(cmp_r["summary"]["improved"], 1)

            rep = baseline_report.generate_dvt_report("N210-A1.2", {"board_model": "Jetson Orin"}, mock_curr, cmp_r)
            self.assertTrue(rep["ok"])
            self.assertTrue(rep["html"].endswith(".html"))
            self.assertTrue(rep["csv"].endswith(".csv"))
        finally:
            baseline_report.delete_baseline(bid)
            if rep:
                for k in ("html", "json", "csv"):
                    baseline_report.delete_report(rep[k])


if __name__ == "__main__":
    unittest.main()
