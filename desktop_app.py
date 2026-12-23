#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Jetson 协议层性能测试台 - 原生桌面窗口客户端 (GTK3 + WebKit2，默认连接 8688 端口)。"""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import urllib.request

URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8688"


def wait_server_ready(url: str, timeout_s: float = 8.0) -> bool:
    health = url.rstrip("/") + "/api/health"
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(health, timeout=1.5) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(0.3)
    return False


def launch_gtk_webkit(url: str) -> bool:
    try:
        import gi  # type: ignore

        gi.require_version("Gtk", "3.0")
        loaded_wk = False
        for ver in ("4.1", "4.0"):
            try:
                gi.require_version("WebKit2", ver)
                loaded_wk = True
                break
            except ValueError:
                continue
        if not loaded_wk:
            return False

        from gi.repository import Gtk, WebKit2, Gdk  # type: ignore

        win = Gtk.Window(title="Jetson 协议层性能测试台")
        win.set_default_size(1400, 880)
        win.set_position(Gtk.WindowPosition.CENTER)

        webview = WebKit2.WebView()
        settings = webview.get_settings()
        settings.set_enable_developer_extras(True)
        settings.set_javascript_can_access_clipboard(True)

        def on_script_dialog(_wv, dialog):
            dtype = dialog.get_dialog_type()
            msg = dialog.get_message()
            if dtype == WebKit2.ScriptDialogType.ALERT:
                md = Gtk.MessageDialog(transient_for=win, flags=0, message_type=Gtk.MessageType.INFO, buttons=Gtk.ButtonsType.OK, text=msg)
                md.run()
                md.destroy()
                return True
            if dtype == WebKit2.ScriptDialogType.CONFIRM:
                md = Gtk.MessageDialog(transient_for=win, flags=0, message_type=Gtk.MessageType.QUESTION, buttons=Gtk.ButtonsType.OK_CANCEL, text=msg)
                resp = md.run()
                md.destroy()
                dialog.confirm_set_confirmed(resp == Gtk.ResponseType.OK)
                return True
            if dtype == WebKit2.ScriptDialogType.PROMPT:
                md = Gtk.Dialog(title="请输入", transient_for=win, flags=0)
                md.add_buttons("取消", Gtk.ResponseType.CANCEL, "确定", Gtk.ResponseType.OK)
                box = md.get_content_area()
                box.set_spacing(8)
                box.set_border_width(12)
                lbl = Gtk.Label(label=msg)
                lbl.set_xalign(0)
                entry = Gtk.Entry()
                entry.set_text(dialog.prompt_get_default_text() or "")
                entry.set_activates_default(True)
                md.set_default_response(Gtk.ResponseType.OK)
                box.add(lbl)
                box.add(entry)
                md.show_all()
                resp = md.run()
                val = entry.get_text()
                md.destroy()
                if resp == Gtk.ResponseType.OK:
                    dialog.prompt_set_text(val)
                return True
            return False

        webview.connect("script-dialog", on_script_dialog)

        def on_create_popup(_wv, nav_action):
            req = nav_action.get_request() if hasattr(nav_action, "get_request") else None
            target_uri = req.get_uri() if req else ""
            pop_win = Gtk.Window(title="DVT 性能报告预览")
            pop_win.set_default_size(1060, 760)
            pop_win.set_transient_for(win)
            pop_win.set_position(Gtk.WindowPosition.CENTER_ON_PARENT)
            pop_wv = WebKit2.WebView.new_with_related_view(webview)
            pop_win.add(pop_wv)
            if target_uri:
                pop_wv.load_uri(target_uri)
            pop_win.show_all()
            return pop_wv

        webview.connect("create", on_create_popup)

        def on_download_started(_ctx, download):
            saved_dest = {"path": ""}

            def on_decide_dest(dl, suggested_name):
                dl_dir = os.path.expanduser("~/Downloads")
                os.makedirs(dl_dir, exist_ok=True)
                dest = os.path.join(dl_dir, os.path.basename(suggested_name or "dvt_report.html"))
                saved_dest["path"] = dest
                if hasattr(dl, "set_allow_overwrite"):
                    dl.set_allow_overwrite(True)
                dl.set_destination(Path(dest).as_uri())
                return True

            def on_dl_finished(_dl):
                if saved_dest["path"]:
                    md = Gtk.MessageDialog(transient_for=win, flags=0, message_type=Gtk.MessageType.INFO, buttons=Gtk.ButtonsType.OK, text="文件已保存到：\n" + saved_dest["path"])
                    md.run()
                    md.destroy()

            download.connect("decide-destination", on_decide_dest)
            download.connect("finished", on_dl_finished)

        webview.get_context().connect("download-started", on_download_started)

        def on_key(_w, ev):
            if ev.keyval == Gdk.KEY_F5:
                webview.reload_bypass_cache()
                return True
            if ev.keyval == Gdk.KEY_F11:
                if win.get_window() and (win.get_window().get_state() & Gdk.WindowState.FULLSCREEN):
                    win.unfullscreen()
                else:
                    win.fullscreen()
                return True
            return False

        win.connect("key-press-event", on_key)
        win.connect("destroy", Gtk.main_quit)
        win.add(webview)
        webview.load_uri(url)
        win.show_all()
        Gtk.main()
        return True
    except Exception as e:
        print("[desktop_app] WebKit2 启动失败，尝试回退浏览器: {}".format(e), file=sys.stderr)
        return False


def launch_browser_fallback(url: str) -> bool:
    for b, args in [
        ("chromium-browser", ["--app=" + url]),
        ("chromium", ["--app=" + url]),
        ("google-chrome", ["--app=" + url]),
        ("firefox", ["--new-window", url]),
        ("firefox-esr", ["--new-window", url]),
    ]:
        if shutil.which(b):
            subprocess.Popen([b] + args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
    if shutil.which("xdg-open"):
        subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    return False


def main():
    wait_server_ready(URL, timeout_s=6.0)
    if launch_gtk_webkit(URL):
        return 0
    if launch_browser_fallback(URL):
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
