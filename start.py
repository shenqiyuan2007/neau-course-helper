# -*- coding: utf-8 -*-
"""东北农业大学 · 选课抢课面板

用法：
    python start.py                 # 默认 127.0.0.1:8765
    python start.py --open          # 启动后自动打开浏览器（macOS 启动器用）
    python start.py --port 9000     # 指定起始端口，占用则自动顺延
"""
import argparse

from qk.server import serve

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="选课抢课面板")
    ap.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    ap.add_argument("--port", type=int, default=0, help="起始端口（默认 8765）")
    args = ap.parse_args()
    serve(open_browser=args.open, port=args.port or None)
