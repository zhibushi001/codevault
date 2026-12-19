# -*- coding: utf-8 -*-
"""
CodeVault 桌面版启动器
双击「启动桌面版.bat」后弹出独立原生窗口（WebView2 内核，无浏览器地址栏）。
后端服务在后台线程运行，关闭窗口即退出程序。
token 仍从环境变量读取，不落盘、不进界面。
"""

import os
import sys
import socket
import threading
import traceback
from http.server import HTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

# 打包后模块被解包到临时目录，需把该目录加入搜索路径
if getattr(sys, "frozen", False):
    sys.path.insert(0, getattr(sys, "_MEIPASS", BASE_DIR))

import paths
LOG_FILE = paths.LOG_FILE


def log_error(msg):
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(msg + "\n")
    except Exception:
        pass


def port_open(port):
    """检测后端服务是否已在运行"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(0.3)
    try:
        return sock.connect_ex(("127.0.0.1", port)) == 0
    finally:
        sock.close()


def ensure_config():
    """首次运行时预置已验证的账号（复用 server 的公共逻辑，字段与网页版一致）"""
    import server as srv
    srv.ensure_seed_account()
    return srv


def main():
    try:
        srv = ensure_config()
        port = srv.PORT

        httpd = None
        if not port_open(port):
            httpd = HTTPServer(("127.0.0.1", port), srv.Handler)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()

        url = "http://127.0.0.1:%d/" % port

        import webview
        window = webview.create_window(
            "CodeVault · 多平台代码仓库管理",
            url,
            width=1180,
            height=760,
            min_size=(900, 600),
            background_color="#F5F6F8",
            confirm_close=False,
        )
        webview.start()

        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:
                pass
    except Exception:
        log_error("=== 启动失败 ===")
        log_error(traceback.format_exc())


if __name__ == "__main__":
    main()
