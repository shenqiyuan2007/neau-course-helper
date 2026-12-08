# -*- coding: utf-8 -*-
"""HTTP + SSE 服务（仅用标准库，零额外依赖）。"""
import base64
import io
import json
import mimetypes
import os
import queue
import re
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict
from urllib.parse import urlparse, parse_qs, quote

from . import store
from .config import BASE_URL, HOST, PORT, STATIC_DIR
from .engine import Engine
from .jw import dns_status, resolve_host

engine = Engine()
# 学号：字母开头 + 数字（不同院系/研究生号段可能不同，放宽一些）
USERNAME_RE = re.compile(r"^[A-Za-z]\d{5,}$")
MAX_BODY = 20 * 1024 * 1024      # 20MB，防止超大 base64 把内存打满


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "QiangKe/1.0"

    # ---------- 基础 ----------
    def log_message(self, fmt, *args):  # 静音访问日志
        pass

    def _send_json(self, obj: Any, status: int = 200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            # 客户端提前断开（刷新页面 / SSE 关闭），不要让它冒泡成二次异常
            pass

    def _send_bytes(self, body: bytes, ctype: str, filename: str = ""):
        try:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            if filename:
                # Safari 对非 ASCII 文件名更严格：同时给 ASCII 回退和 RFC 5987
                ascii_name = "qiangke-result" + (".csv" if filename.endswith(".csv") else ".xlsx")
                quoted = quote(filename, safe="")
                self.send_header(
                    "Content-Disposition",
                    f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quoted}",
                )
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _body(self) -> Dict[str, Any]:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        if n > MAX_BODY:
            raise ValueError("请求体过大")
        raw = self.rfile.read(n)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    # ---------- 路由 ----------
    def do_GET(self):
        p = urlparse(self.path)
        path, qs = p.path, parse_qs(p.query)
        try:
            if path in ("/", "/index.html"):
                return self._static("index.html")
            if path.startswith("/static/"):
                return self._static(path[len("/static/"):])
            if path == "/api/state":
                return self._send_json(engine.snapshot())
            if path == "/api/health":
                snap = engine.snapshot()
                return self._send_json({
                    "ok": True, "phase": snap["phase"], "running": snap["running"],
                    "accounts": len(snap["accounts"]), "clock_skew": snap["clock_skew"],
                    "server_time": snap["server_time"], "dns": dns_status(),
                })
            if path == "/api/events":
                return self._sse()
            if path == "/api/courses":
                kw = (qs.get("q") or [""])[0]
                term = (qs.get("term") or [""])[0]
                return self._send_json(engine.search_courses(kw, term))
            if path == "/api/terms":
                return self._send_json({"terms": engine.terms()})
            if path == "/api/quotas":
                u = (qs.get("username") or [""])[0]
                return self._send_json(engine.quotas_for(u))
            if path == "/api/classmap":
                return self._send_json(engine.class_map_summary())
            if path == "/api/logs":
                limit = int((qs.get("limit") or ["400"])[0])
                return self._send_json({"logs": store.get_logs(limit)})
            if path == "/api/results":
                return self._send_json({"results": store.list_results()})
            if path == "/api/selected":
                u = (qs.get("username") or [""])[0]
                return self._send_json(engine.selected_of(u))
            if path == "/api/export.csv":
                return self._export_csv()
            if path == "/api/export.xlsx":
                return self._export_xlsx()
            return self._send_json({"ok": False, "msg": "not found"}, 404)
        except Exception as e:
            traceback.print_exc()
            return self._send_json({"ok": False, "msg": str(e)}, 500)

    def do_POST(self):
        p = urlparse(self.path)
        path = p.path
        b = self._body()
        try:
            if path == "/api/accounts/add":
                return self._acc_add(b)
            if path == "/api/accounts/import":
                return self._acc_import(b)
            if path == "/api/accounts/toggle":
                store.set_enabled(b["username"], bool(b.get("enabled", True)))
                engine.reload_accounts()
                return self._send_json({"ok": True})
            if path == "/api/accounts/delete":
                store.delete_account(b["username"])
                engine.reload_accounts()
                return self._send_json({"ok": True})
            if path == "/api/accounts/clear":
                store.clear_accounts()
                engine.reload_accounts()
                return self._send_json({"ok": True})
            if path == "/api/accounts/login":
                if b.get("username"):
                    st = engine.accounts.get(b["username"])
                    if not st:
                        return self._send_json({"ok": False, "msg": "账号不存在"})
                    ok, err = engine.login_account(st, force=bool(b.get("force")))
                    return self._send_json({"ok": ok, "msg": err})
                return self._send_json({"ok": True, **engine.login_all(bool(b.get("force")))})
            if path == "/api/wishes/add":
                wid = store.add_wish(b["username"], b.get("kcm", ""), b.get("kch", ""),
                                     b.get("kxh", ""), b.get("term", ""), b.get("label", ""))
                return self._send_json({"ok": True, "id": wid,
                                        "wishes": store.list_wishes(b["username"])})
            if path == "/api/wishes/delete":
                store.delete_wish(int(b["id"]))
                return self._send_json({"ok": True, "wishes": store.list_wishes(b.get("username", ""))})
            if path == "/api/wishes/move":
                store.move_wish(int(b["id"]), int(b.get("dir", 1)))
                return self._send_json({"ok": True, "wishes": store.list_wishes(b.get("username", ""))})
            if path == "/api/wishes/clear":
                store.clear_wishes(b.get("username", ""))
                return self._send_json({"ok": True, "wishes": store.list_wishes(b.get("username", ""))})
            if path == "/api/wishes/import_excel":
                raw = base64.b64decode(b["file_b64"])
                return self._send_json(engine.import_wishes_from_excel(
                    b["username"], raw, b.get("filename", ""), b.get("term", "")))
            if path == "/api/cfg":
                cfg = engine.update_cfg(b)
                return self._send_json({"ok": True, "cfg": cfg})
            if path == "/api/run/start":
                return self._send_json(engine.start_run("手动启动"))
            if path == "/api/run/stop":
                return self._send_json(engine.stop_run())
            if path == "/api/run/rearm":
                return self._send_json(engine.rearm())
            if path == "/api/preheat":
                return self._send_json({"ok": True, **engine.preheat("手动预热")})
            if path == "/api/probe":
                return self._send_json({"ok": True, "probe": engine.probe_once()})
            if path == "/api/logs/clear":
                store.clear_logs()
                return self._send_json({"ok": True})
            if path == "/api/results/clear":
                store.clear_results()
                return self._send_json({"ok": True})
            if path == "/api/quit":
                return self._send_json(engine.quit_of(b["username"], b.get("fajhh", ""),
                                                     b["kch"], b["kxh"]))
            if path == "/api/classmap/upload":
                raw = base64.b64decode(b["file_b64"])
                return self._send_json(engine.load_class_map(raw, b.get("filename", "")))
            if path == "/api/classmap/clear":
                engine.clear_class_map()
                return self._send_json({"ok": True})
            return self._send_json({"ok": False, "msg": "not found"}, 404)
        except Exception as e:
            traceback.print_exc()
            return self._send_json({"ok": False, "msg": str(e)}, 500)

    # ---------- 账号导入 ----------
    def _acc_add(self, b: Dict[str, Any]):
        u = (b.get("username") or "").strip().upper()
        pw = b.get("password") or ""
        if not USERNAME_RE.match(u):
            return self._send_json({"ok": False, "msg": "学号格式应为 A + 数字，例如 A12345678"})
        if not pw:
            return self._send_json({"ok": False, "msg": "密码不能为空"})
        created = store.upsert_account(u, pw, b.get("note", ""))
        engine.reload_accounts()
        return self._send_json({"ok": True, "created": created})

    def _acc_import(self, b: Dict[str, Any]):
        added, updated, skipped = 0, 0, []
        pairs = []
        text = (b.get("text") or "").strip()
        if text:
            for line in text.splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = [x for x in re.split(r"[,\t;；]+|\s{2,}|\s", line) if x]
                if len(parts) >= 2:
                    pairs.append((parts[0], parts[1]))
        if b.get("file_b64"):
            raw = base64.b64decode(b["file_b64"])
            name = (b.get("filename") or "").lower()
            try:
                if name.endswith(".xlsx"):
                    from openpyxl import load_workbook
                    wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
                    ws = wb.active
                    for row in ws.iter_rows(values_only=True):
                        cells = [str(c).strip() for c in row if c is not None and str(c).strip()]
                        if len(cells) >= 2:
                            pairs.append((cells[0], cells[1]))
                else:
                    txt = raw.decode("utf-8-sig", "ignore")
                    for line in txt.splitlines():
                        parts = [x.strip() for x in re.split(r"[,\t;；]", line) if x.strip()]
                        if len(parts) >= 2:
                            pairs.append((parts[0], parts[1]))
            except Exception as e:
                return self._send_json({"ok": False, "msg": f"解析文件失败：{e}"})
        for u, pw in pairs:
            u = u.strip().upper()
            if not USERNAME_RE.match(u) or not pw:
                skipped.append(u or "(空)")
                continue
            if store.upsert_account(u, pw):
                added += 1
            else:
                updated += 1
        engine.reload_accounts()
        return self._send_json({"ok": True, "added": added, "updated": updated, "skipped": skipped})

    # ---------- 导出 ----------
    def _export_csv(self):
        rows = store.list_results()
        head = ["时间", "学号", "姓名", "志愿", "课程号", "课序号", "课程名", "状态", "详情", "耗时(秒)"]
        out = [",".join(head)]
        for r in rows:
            vals = [r.get(k, "") for k in ("ts", "username", "name", "wish", "kch", "kxh", "kcm",
                                           "status", "detail", "elapsed")]
            out.append(",".join('"' + str(v).replace('"', '""') + '"' for v in vals))
        body = ("\ufeff" + "\n".join(out)).encode("utf-8")
        return self._send_bytes(body, "text/csv; charset=utf-8", "抢课结果.csv")

    def _export_xlsx(self):
        from openpyxl import Workbook
        from openpyxl.styles import Font
        wb = Workbook()
        ws = wb.active
        ws.title = "抢课结果"
        head = ["时间", "学号", "姓名", "志愿", "课程号", "课序号", "课程名", "状态", "详情", "耗时(秒)"]
        ws.append(head)
        for c in ws[1]:
            c.font = Font(bold=True)
        for r in store.list_results():
            ws.append([r.get(k, "") for k in ("ts", "username", "name", "wish", "kch", "kxh", "kcm",
                                              "status", "detail", "elapsed")])
        ws2 = wb.create_sheet("账号")
        ws2.append(["学号", "姓名", "班级", "启用"])
        for a in store.list_accounts():
            ws2.append([a["username"], a.get("name", ""), a.get("class_name", ""),
                        "是" if a.get("enabled") else "否"])
        ws3 = wb.create_sheet("志愿")
        ws3.append(["学号", "顺序", "课程名", "课程号", "课序号", "学期"])
        by_user: Dict[str, List[Dict[str, Any]]] = {}
        for w in store.list_wishes():
            by_user.setdefault(w.get("username") or "", []).append(w)
        for u, ws_ in by_user.items():
            for i, w in enumerate(ws_, 1):
                ws3.append([u, i, w.get("kcm", ""), w.get("kch", ""), w.get("kxh", ""),
                            w.get("term", "")])
        for s in wb.worksheets:
            for col in s.columns:
                width = max((len(str(c.value or "")) for c in col), default=10)
                s.column_dimensions[col[0].column_letter].width = min(max(width + 2, 10), 46)
        buf = io.BytesIO()
        wb.save(buf)
        return self._send_bytes(buf.getvalue(),
                                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                "抢课结果.xlsx")

    # ---------- 静态资源 ----------
    def _static(self, rel: str):
        rel = os.path.normpath(rel).replace("\\", "/")
        if rel.startswith("..") or rel.startswith("/"):
            return self._send_json({"ok": False}, 403)
        fp = STATIC_DIR / rel
        if not fp.exists() or not fp.is_file():
            return self._send_json({"ok": False, "msg": "not found"}, 404)
        ctype = mimetypes.guess_type(str(fp))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        return self._send_bytes(fp.read_bytes(), ctype)

    # ---------- SSE ----------
    def _sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        q = engine.subscribe()
        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                try:
                    kind, payload = q.get(timeout=12)
                    data = json.dumps(payload, ensure_ascii=False)
                    self.wfile.write(f"event: {kind}\ndata: {data}\n\n".encode("utf-8"))
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            engine.unsubscribe(q)
            # SSE 是一条长连接，结束后必须关掉，否则基类还会在同一 socket 上读下一个请求
            self.close_connection = True


def serve(open_browser: bool = False, port: "int | None" = None):
    host = urlparse(BASE_URL).hostname or ""
    ip = resolve_host(host)
    if ip:
        print(f"提示：本机 DNS 无法解析 {host}，已自动改用 IP 直连 {ip}（Host 头保持不变）")
    else:
        print(f"DNS 正常：{host} 解析通过")

    engine.start_scheduler()
    srv = None
    last_err: Any = None
    base_port = int(port or PORT)
    for p in range(base_port, base_port + 20):
        try:
            srv = ThreadingHTTPServer((HOST, p), Handler)
            break
        except OSError as e:
            last_err = e
    if srv is None:
        print(f"端口 {base_port}~{base_port + 19} 都被占用，无法启动：{last_err}")
        return
    srv.daemon_threads = True
    url = f"http://{HOST}:{srv.server_address[1]}"
    print(f"抢课面板已启动： {url}")
    print("按 Ctrl+C 退出")
    if open_browser:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n正在退出…")
        engine.stop_scheduler()
        engine.stop_run()
        srv.shutdown()
