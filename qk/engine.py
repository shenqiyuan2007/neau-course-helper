# -*- coding: utf-8 -*-
"""抢课调度引擎：预登录、预热待发、自动探测、定时开抢、多账号并发、志愿队列。

相对上一版的关键改动（见 AUDIT.md）：
- 预热：预登录阶段就把课程列表 / 已选课程 / token 放进缓存，T0 直接提交（1 个 RTT）
- 时间窗重试：不再固定 3 轮就放弃，窗口内持续重试 + 指数退避
- 会话自愈：查询/提交失败自动重登并重试一次
- 余量可信度：只有「确认实时余量为 0」才跳过课堂
- 探测判定：只认 kongzhi / 实时余量，公告不再作为开放信号
- 已选即成功、验证码错误重试同一候选、全局查询限速、起手抖动
"""
import concurrent.futures as cf
import queue
import random
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from . import store
from .jw import JwClient, JwError, server_now, server_offset, slots_conflict
from .xlsmap import match_slots, parse_time_slots


class _RateLimiter:
    """全局查询限速（只作用于查询类请求，提交不排队）。"""

    def __init__(self, rps: float):
        self.rps = max(0.0, float(rps or 0))
        self._next = 0.0
        self._lock = threading.Lock()

    def wait(self):
        if self.rps <= 0:
            return
        with self._lock:
            now = time.time()
            delay = max(0.0, self._next - now)
            self._next = max(now, self._next) + 1.0 / self.rps
        if delay > 0:
            time.sleep(delay)


# 运行期账号状态
class AccountState:
    def __init__(self, username: str, name: str = "", class_name: str = "", enabled: bool = True):
        self.username = username
        self.name = name
        self.class_name = class_name
        self.enabled = enabled
        self.client: Optional[JwClient] = None
        self.status = "idle"        # idle/logging/logged/running/success/failed/off
        self.wish_idx = -1
        self.wish_label = ""
        self.quota = None
        self.attempts = 0
        self.message = ""
        self.elapsed = 0.0
        self.started = 0.0
        self.first_ms = 0           # 从开抢到首次提交的毫秒数
        self.note_ts = 0.0          # 等待原因的上报节流
        self.log_ts = 0.0
        self.lock = threading.Lock()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "username": self.username, "name": self.name, "class_name": self.class_name,
            "enabled": self.enabled, "status": self.status, "wish_idx": self.wish_idx,
            "wish_label": self.wish_label, "quota": self.quota, "attempts": self.attempts,
            "message": self.message, "elapsed": round(self.elapsed, 2),
            "first_ms": self.first_ms,
        }


class Engine:
    def __init__(self):
        self.cfg: Dict[str, Any] = store.get_settings()
        self.accounts: Dict[str, AccountState] = {}
        self.accounts_lock = threading.RLock()
        self.subscribers: List["queue.Queue"] = []
        self.sub_lock = threading.Lock()
        self.running = False
        self.stop_flag = threading.Event()
        self.phase = "idle"           # idle/prelogin/probing/armed/running
        self.probe_info: Dict[str, Any] = {"open": False, "kongzhi": "", "notice": 0,
                                           "quota": None, "ts": "", "msg": "未探测"}
        self.trigger_reason = ""
        self._threads: List[threading.Thread] = []
        self._sched_stop = threading.Event()
        self._sched_thread: Optional[threading.Thread] = None
        self._fired = False
        self._last_run_end = 0.0
        self._warm: Dict[str, Dict[str, Any]] = {}
        self._warm_lock = threading.Lock()
        self._warm5 = False
        self.class_map: Dict[str, Dict[str, Any]] = store.get_class_map()
        self._cm_summary: Optional[Dict[str, Any]] = None
        self._rl = _RateLimiter(self.cfg.get("max_rps", 20))
        self.reload_accounts()

    # ---------------- 事件推送 ----------------
    def subscribe(self) -> "queue.Queue":
        q: "queue.Queue" = queue.Queue(maxsize=2000)
        with self.sub_lock:
            self.subscribers.append(q)
        return q

    def unsubscribe(self, q: "queue.Queue"):
        with self.sub_lock:
            if q in self.subscribers:
                self.subscribers.remove(q)

    def emit(self, kind: str, payload: Any):
        with self.sub_lock:
            subs = list(self.subscribers)
        for q in subs:
            try:
                q.put_nowait((kind, payload))
            except queue.Full:
                pass

    def log(self, level: str, username: str, msg: str):
        store.add_log(level, username, msg)
        self.emit("log", {"ts": time.strftime("%H:%M:%S"), "level": level,
                          "username": username, "msg": msg})

    # ---------------- 账号 ----------------
    def reload_accounts(self):
        rows = store.list_accounts()
        with self.accounts_lock:
            seen = set()
            for r in rows:
                u = r["username"]
                seen.add(u)
                st = self.accounts.get(u)
                if st is None:
                    st = AccountState(u, r.get("name") or "", r.get("class_name") or "",
                                      bool(r.get("enabled", 1)))
                    self.accounts[u] = st
                else:
                    st.name = r.get("name") or st.name
                    st.class_name = r.get("class_name") or st.class_name
                    st.enabled = bool(r.get("enabled", 1))
            for u in list(self.accounts.keys()):
                if u not in seen:
                    self.accounts.pop(u, None)

    def enabled_accounts(self) -> List[AccountState]:
        with self.accounts_lock:
            return [a for a in self.accounts.values() if a.enabled]

    def client_for(self, st: AccountState) -> JwClient:
        if st.client is None:
            st.client = JwClient(st.username, store.get_password(st.username))
        return st.client

    def login_account(self, st: AccountState, force: bool = False,
                      skip_alive: bool = False) -> Tuple[bool, str]:
        with st.lock:
            cli = self.client_for(st)
            if cli.logged and not force:
                # 30 秒内验证过就直接用；T0 抢课时跳过 alive，省一个 RTT
                if skip_alive or (time.time() - cli.last_alive_ok) < 30:
                    st.status = "logged"
                    return True, "已登录"
                if cli.alive():
                    st.status = "logged"
                    return True, "已登录"
            st.status = "logging"
            self.emit("account", st.to_dict())
            ok, err = cli.login()
            if not ok:
                st.status = "failed"
                st.message = f"登录失败: {err}"
                self.log("error", st.username, f"登录失败：{err}")
                self.emit("account", st.to_dict())
                return False, err
            info = cli.student_info()
            if info.get("name") or info.get("class_name"):
                st.name = info.get("name") or st.name
                st.class_name = info.get("class_name") or st.class_name
                store.update_meta(st.username, st.name, st.class_name)
            try:
                cli.prepare()
            except JwError as e:
                if cli.no_permission:
                    st.status = "denied"
                    st.message = str(e)
                    self.log("warn", st.username, f"无法选课：{e}")
                else:
                    st.status = "failed"
                    st.message = str(e)
                    self.log("error", st.username, f"进入选课页失败：{e}")
                self.emit("account", st.to_dict())
                return False, str(e)
            st.status = "logged"
            st.message = "已登录"
            self.log("info", st.username, f"登录成功 {st.name} {st.class_name}")
            self.emit("account", st.to_dict())
            return True, ""

    # ---------------- 预热（预登录 + 列表 + 已选 + token） ----------------
    def _warm_set(self, username: str, data: Dict[str, Any]):
        with self._warm_lock:
            self._warm[username] = data

    def _warm_get(self, username: str, ttl: float = 25.0) -> Optional[Dict[str, Any]]:
        with self._warm_lock:
            w = self._warm.get(username)
        if not w:
            return None
        if time.time() - w.get("ts", 0) > ttl:
            return None
        return w

    def _fetch_selected(self, cli: JwClient) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        try:
            self._rl.wait()
            sel = cli.selected_courses()
            return sel["courses"], [c["slot"] for c in sel["courses"] if c.get("slot")]
        except Exception as e:
            self.log("warn", cli.username, f"读取已选课程失败：{e}")
            return [], []

    def preheat(self, label: str = "预热") -> Dict[str, Any]:
        """登录 + 进入选课页 + 拉课程列表 + 拉已选课程，结果缓存，供 T0 直接提交。"""
        accs = self.enabled_accounts()

        def _one(st: AccountState) -> bool:
            ok, _err = self.login_account(st, skip_alive=False)
            if not ok:
                return False
            cli = st.client
            try:
                self._rl.wait()
                courses = cli.course_list(self.cfg["term"])["courses"]
                sel_courses, slots = self._fetch_selected(cli)
            except Exception as e:
                self.log("warn", st.username, f"预热失败：{e}")
                return False
            self._warm_set(st.username, {
                "ts": time.time(), "courses": courses, "selected": sel_courses,
                "existing": slots, "token": cli.token,
            })
            return True

        workers = max(1, min(int(self.cfg["concurrency"]), len(accs) or 1))
        okn = 0
        if accs:
            with cf.ThreadPoolExecutor(max_workers=workers) as ex:
                okn = sum(1 for r in ex.map(_one, accs) if r)
        self.log("info", "", f"{label}完成：{okn}/{len(accs)} 个账号就绪")
        return {"ok": okn, "total": len(accs)}

    def login_all(self, force: bool = False) -> Dict[str, Any]:
        accs = self.enabled_accounts()
        if force:
            for st in accs:
                if st.client is not None:
                    st.client.logged = False
        return self.preheat("预登录")

    # ---------------- 课程搜索（面板下拉用） ----------------
    def probe_client(self) -> Optional[JwClient]:
        for st in self.enabled_accounts():
            cli = st.client
            if cli is not None and cli.logged:
                return cli
        return None

    def terms(self) -> List[Dict[str, str]]:
        cli = self.probe_client()
        return list(cli.terms) if cli else []

    def search_courses(self, keyword: str, term: str = "") -> Dict[str, Any]:
        cli = self.probe_client()
        if cli is None:
            return {"ok": False, "msg": "请先至少登录一个账号，再搜索课程", "courses": []}
        term = term or self.cfg["term"]
        kw = (keyword or "").strip()
        now = time.time()
        cache = getattr(self, "_course_cache", None)
        if cache and cache.get("term") == term and now - cache["ts"] < 5:
            res = cache["res"]
        else:
            try:
                self._rl.wait()
                res = cli.course_list(term)
            except JwError as e:
                return {"ok": False, "msg": str(e), "courses": []}
            self._course_cache = {"term": term, "ts": now, "res": res}
        courses = res["courses"]
        if kw:
            low = kw.lower()
            courses = [c for c in courses
                       if low in c["kcm"].lower() or low in c["kch"].lower() or low in c["kxh"].lower()]
        my_class = cli.class_name or ""
        for c in courses:
            c["class_ok"] = self._class_allowed_soft(my_class, c)
        return {"ok": True, "kongzhi": res["kongzhi"], "term": term, "courses": courses,
                "my_class": my_class, "my_name": cli.name,
                "account": cli.username}

    # ---------------- 探测 ----------------
    def probe_once(self) -> Dict[str, Any]:
        info = dict(self.probe_info)
        info["ts"] = time.strftime("%H:%M:%S")
        clients = [st.client for st in self.enabled_accounts()
                   if st.client is not None and st.client.logged]
        if not clients:
            info.update({"open": False, "msg": "没有已登录账号，无法探测"})
            self.probe_info = info
            self.emit("probe", info)
            return info

        # 用第一个志愿作为探测目标，只查这一门课，响应体小得多
        probe_wish: Optional[Dict[str, Any]] = None
        for st in self.enabled_accounts():
            ws = store.list_wishes(st.username)
            if ws:
                probe_wish = ws[0]
                break

        res = None
        err: Any = None
        for cli in clients:
            try:
                self._rl.wait()
                res = cli.course_list(self.cfg["term"],
                                      kch=(probe_wish or {}).get("kch") or "")
                break
            except JwError as e:
                err = e
                try:
                    cli.relogin()
                except Exception:
                    pass
        if res is None:
            info.update({"open": False, "msg": f"探测失败：{err}"})
            self.probe_info = info
            self.emit("probe", info)
            return info

        quota = None
        quota_live = False
        if probe_wish:
            for c in res["courses"]:
                hit = (probe_wish.get("kch") and self._kxh_match(probe_wish["kch"], c["kch"])) or \
                      (not probe_wish.get("kch") and probe_wish.get("kcm")
                       and probe_wish["kcm"] in c["kcm"])
                if hit:
                    quota = c["quota"]
                    quota_live = bool(c.get("quota_live"))
                    break

        # 关键：公告数量不代表开放，只认 kongzhi 和「可信的实时余量」
        open_flag = res["kongzhi"] == "1" or bool(quota_live and quota and quota > 0)
        info.update({
            "kongzhi": res["kongzhi"], "quota": quota, "quota_live": quota_live,
            "open": bool(open_flag), "course_count": len(res["courses"]),
            "msg": "已开放" if open_flag else "未开放",
        })
        self.probe_info = info
        self.emit("probe", info)
        return info

    # ---------------- 匹配 ----------------
    @staticmethod
    def _kxh_match(want: str, have: str) -> bool:
        want = (want or "").strip()
        have = (have or "").strip()
        if not want:
            return True
        if want == have:
            return True
        try:
            return int(want) == int(have)
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _class_allowed_soft(class_name: str, c: Dict[str, Any]) -> bool:
        """面板展示用的宽松判断：解析不可靠时不误报「班级不符」。"""
        if not class_name:
            return True
        text = c.get("allow_text") or ""
        if not text:
            return True
        allow = [x for x in (c.get("allow_classes") or []) if len(x) >= 4]
        if allow:
            return any(class_name == x or class_name in x or x in class_name for x in allow)
        return class_name in text

    def _class_allowed(self, st: AccountState, c: Dict[str, Any]) -> bool:
        return self._class_allowed_soft(st.class_name, c)

    @staticmethod
    def _already_satisfied(wishes: List[Dict[str, Any]],
                           sel_courses: List[Dict[str, Any]]) -> Optional[Tuple[int, Dict, Dict]]:
        for i, w in enumerate(wishes):
            kch = (w.get("kch") or "").strip()
            kxh = (w.get("kxh") or "").strip()
            kcm = (w.get("kcm") or "").strip()
            if not kch and not kcm:
                continue
            for c in sel_courses:
                if kch and str(c.get("kch") or "").strip() != kch:
                    continue
                if kxh and str(c.get("kxh") or "").strip() != kxh:
                    continue
                if not kch and kcm and kcm not in (c.get("kcm") or ""):
                    continue
                return i, w, c
        return None

    def _match_candidates(self, wish: Dict[str, Any], courses: List[Dict[str, Any]],
                          st: AccountState, existing_slots: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """按志愿匹配课堂，返回可提交候选（已过滤余量/班级/时间冲突）。"""
        kch = (wish.get("kch") or "").strip()
        kxh = (wish.get("kxh") or "").strip()
        kcm = (wish.get("kcm") or "").strip()
        cands = []
        for c in courses:
            if kch and str(c["kch"]).strip() != kch:
                continue
            if kxh and not any(self._kxh_match(kxh, x) for x in str(c["kxh"]).split(",")):
                continue
            if not kch and kcm and kcm not in c["kcm"]:
                continue
            cands.append(c)
        if not cands:
            return []
        # 班级 → 指定课序号 / 上课时间（附件1 对照表，硬约束）
        cmap = self.class_map.get(st.class_name) if st.class_name else None
        if cmap and self.cfg.get("use_class_map", True):
            kxh_need = str(cmap.get("kxh") or "").strip()
            expect = parse_time_slots(cmap.get("time") or "")
            filtered = []
            for c in cands:
                if kxh_need and not self._kxh_match(kxh_need, c["kxh"]):
                    continue
                if expect and not match_slots(expect, c["slots"]):
                    continue
                filtered.append(c)
            if not filtered and cands:
                self.log("warn", st.username,
                         f"班级 {st.class_name} 指定课序号 {kxh_need}（{cmap.get('time')}）无匹配课堂，"
                         f"已按对照表过滤掉 {len(cands)} 个候选")
            cands = filtered
            if not cands:
                return []
        # 班级校验
        if self.cfg["check_class"] and st.class_name:
            cands = [c for c in cands if self._class_allowed(st, c)]
        # 时间冲突
        if self.cfg["check_conflict"] and existing_slots:
            cands = [c for c in cands
                     if not any(slots_conflict(s, e) for s in c["slots"] for e in existing_slots)]
        # 余量：只跳过「确认实时余量为 0」的课堂；余量不可信时照常尝试
        if self.cfg["skip_no_quota"]:
            cands = [c for c in cands if (not c.get("quota_live")) or c["quota"] > 0]
        # 排序：指定课序号优先，其次余量多的优先
        cands.sort(key=lambda c: (0 if kxh and self._kxh_match(kxh, c["kxh"]) else 1,
                                  -c["quota"], c["kxh"]))
        return cands

    def _no_cand_reason(self, wish: Dict[str, Any], courses: List[Dict[str, Any]],
                        st: AccountState, existing_slots: List[Dict[str, Any]],
                        kongzhi: str) -> str:
        """候选为空时给出可读原因，用于日志和看板，避免「看起来没反应」。"""
        kch = (wish.get("kch") or "").strip()
        kxh = (wish.get("kxh") or "").strip()
        kcm = (wish.get("kcm") or "").strip()

        def basic(c):
            if kch and str(c["kch"]).strip() != kch:
                return False
            if kxh and not any(self._kxh_match(kxh, x) for x in str(c["kxh"]).split(",")):
                return False
            if not kch and kcm and kcm not in c["kcm"]:
                return False
            return True

        pool = [c for c in courses if basic(c)]
        if not pool:
            return "课程不在培养方案里"

        cmap = self.class_map.get(st.class_name) if st.class_name else None
        if cmap and self.cfg.get("use_class_map", True):
            kxh_need = str(cmap.get("kxh") or "").strip()
            expect = parse_time_slots(cmap.get("time") or "")
            pool2 = [c for c in pool
                     if (not kxh_need or self._kxh_match(kxh_need, c["kxh"]))
                     and (not expect or match_slots(expect, c["slots"]))]
            if not pool2:
                return f"本班指定课序号 {kxh_need}（{cmap.get('time') or '时间未注明'}）对不上"
            pool = pool2

        if self.cfg["check_class"] and st.class_name:
            pool2 = [c for c in pool if self._class_allowed(st, c)]
            if not pool2:
                return f"课堂不允许班级 {st.class_name}"
            pool = pool2

        if self.cfg["check_conflict"] and existing_slots:
            pool2 = [c for c in pool
                     if not any(slots_conflict(s, e) for s in c["slots"] for e in existing_slots)]
            if not pool2:
                return "与已选课程时间冲突"
            pool = pool2

        if self.cfg["skip_no_quota"]:
            pool2 = [c for c in pool if (not c.get("quota_live")) or c["quota"] > 0]
            if not pool2:
                return "余量 0，等待放课" if kongzhi != "1" else "余量 0，等别人退课"
            pool = pool2
        return "无可用课堂"

    def _note_waiting(self, st: AccountState, reason: str, kongzhi: str):
        now = time.time()
        head = "选课未开放" if kongzhi != "1" else "等待中"
        st.message = f"{head}：{reason}"
        if now - st.note_ts >= 5:          # 看板最多 5 秒刷一次
            st.note_ts = now
            self.emit("account", st.to_dict())
        if now - st.log_ts >= 30:          # 日志最多 30 秒一条，第一次立即打
            st.log_ts = now
            self.log("info", st.username, f"{head}：{reason}")

    # ---------------- 抢课 ----------------
    def _sleep(self, sec: float, deadline: float = 0.0):
        if sec <= 0:
            return
        if deadline:
            sec = min(sec, max(0.0, deadline - time.time()))
        if sec > 0:
            self.stop_flag.wait(sec)

    def _mark_success(self, st: AccountState, t0: float, rnd: int, i: int,
                      w: Dict[str, Any], c: Dict[str, Any], msg: str):
        cli = st.client
        label = f"{c['kcm']}({c['kch']}/{c['kxh']})"
        prefix = f"第{rnd}轮 " if rnd > 0 else ""
        st.status = "success"
        st.message = f"抢到 {label}"
        st.elapsed = time.time() - t0
        self.log("success", st.username,
                 f"{prefix}志愿{i+1} 提交成功：{label}（首包 {st.first_ms}ms，总耗时 {st.elapsed:.1f}s）")
        store.add_result(st.username, st.name, st.wish_label, c["kch"], c["kxh"],
                         c["kcm"], "成功", msg, st.elapsed)
        if self.cfg.get("verify_after") and cli is not None:
            self._verify(st, cli)
        self.emit("account", st.to_dict())
        self.emit("result", {"username": st.username, "status": "成功",
                             "kcm": c["kcm"], "kch": c["kch"], "kxh": c["kxh"]})

    def _worker(self, st: AccountState) -> None:
        t0 = time.time()
        st.started = t0
        st.attempts = 0
        st.elapsed = 0.0
        st.first_ms = 0
        try:
            ok, err = self.login_account(st, skip_alive=True)
            if not ok:
                if st.status != "denied":
                    st.status = "failed"
                    st.message = f"登录失败: {err}"
                return
            cli = st.client
            assert cli is not None
            wishes = store.list_wishes(st.username)
            if not wishes:
                st.status = "failed"
                st.message = "未配置志愿"
                self.log("warn", st.username, "该账号没有配置志愿，跳过")
                return
            st.status = "running"
            self.emit("account", st.to_dict())

            jitter = float(self.cfg.get("jitter") or 0)

            # 预热数据：命中则 T0 直接提交（抖动只加在轮询上，不加在首包上）
            warm = self._warm_get(st.username, float(self.cfg.get("warm_ttl") or 25))
            if warm:
                courses = warm.get("courses") or []
                sel_courses = warm.get("selected") or []
                existing = warm.get("existing") or []
                if warm.get("token"):
                    cli.token = warm["token"]
                self.log("info", st.username, f"预热命中：{len(courses)} 个课堂，直接进入提交")
            else:
                courses = []
                sel_courses, existing = self._fetch_selected(cli)

            # 已经选上了就直接算成功，不重复提交
            hit = self._already_satisfied(wishes, sel_courses)
            if hit:
                i, w, c = hit
                st.wish_idx = i
                st.wish_label = w.get("label") or w.get("kcm") or w.get("kch")
                st.first_ms = int((time.time() - t0) * 1000)
                self._mark_success(st, t0, 0, i, w, {
                    "kcm": c.get("kcm") or w.get("kcm") or "",
                    "kch": c.get("kch") or w.get("kch") or "",
                    "kxh": c.get("kxh") or w.get("kxh") or "",
                }, "已在课表中")
                return

            window = float(self.cfg.get("run_window") or 0)
            rounds_cfg = int(self.cfg.get("rounds") or 0)
            if window <= 0 and rounds_cfg <= 0:
                window = 600          # 两个都填 0 时兜底 10 分钟，避免无限循环
            deadline = (t0 + window) if window > 0 else 0.0
            max_cand = max(1, int(self.cfg.get("max_candidates") or 5))
            backoff = 0.4
            rnd = 0
            use_cache = True
            kongzhi = ""

            while not self.stop_flag.is_set():
                if rounds_cfg and rnd >= rounds_cfg:
                    break
                if deadline and time.time() >= deadline:
                    break
                rnd += 1

                if use_cache and courses:
                    cur = courses
                    kongzhi = str(self.probe_info.get("kongzhi") or "")
                    use_cache = False
                else:
                    self._rl.wait()
                    try:
                        res = cli.course_list(self.cfg["term"])
                        cur = res["courses"]
                        kongzhi = res.get("kongzhi") or ""
                    except JwError as e:
                        self.log("warn", st.username, f"第{rnd}轮查询课程失败：{e}，尝试重登")
                        if not cli.relogin():
                            self.log("error", st.username, "重登失败，稍后重试")
                        self._sleep(backoff, deadline)
                        backoff = min(backoff * 1.6, 3.0)
                        continue

                submitted = 0
                for i, w in enumerate(wishes):
                    if self.stop_flag.is_set():
                        break
                    st.wish_idx = i
                    st.wish_label = w.get("label") or w.get("kcm") or w.get("kch")
                    self.emit("account", st.to_dict())
                    cands = self._match_candidates(w, cur, st, existing)
                    if not cands:
                        reason = self._no_cand_reason(w, cur, st, existing, kongzhi)
                        self._note_waiting(st, reason, kongzhi)
                        continue
                    for c in cands[:max_cand]:
                        if self.stop_flag.is_set():
                            break
                        st.attempts += 1
                        st.quota = c["quota"]
                        if not st.first_ms:
                            st.first_ms = max(1, int((time.time() - t0) * 1000))
                        self.emit("account", st.to_dict())
                        label = f"{c['kcm']}({c['kch']}/{c['kxh']})"
                        pick = [{"kch": c["kch"], "kxh": c["kxh"], "kcm": c["kcm"]}]
                        ok2, msg, kind = cli.submit(pick, self.cfg["term"])
                        if ok2:
                            self._mark_success(st, t0, rnd, i, w, c, msg)
                            return
                        # 验证码识别/校验失败：重试同一候选，不浪费候选名额
                        if kind == "captcha":
                            st.attempts += 1
                            ok3, msg3, kind3 = cli.submit(pick, self.cfg["term"])
                            if ok3:
                                self._mark_success(st, t0, rnd, i, w, c, msg3)
                                return
                            msg, kind = msg3 or msg, kind3
                            # 验证码连续失败时稍等，别把服务器打成验证码轰炸
                            self._sleep(0.2 + random.uniform(0, 0.15), deadline)
                        # 服务端说「已选/重复」：核对一下，真的在课表里就算成功
                        if kind == "duplicate":
                            sc, sl = self._fetch_selected(cli)
                            if self._already_satisfied([w], sc):
                                self._mark_success(st, t0, rnd, i, w, c, msg)
                                return
                            existing = sl or existing
                        self.log("warn", st.username, f"志愿{i+1} {label} 提交失败：{msg}")
                        st.message = f"志愿{i+1} 提交失败：{msg}"[:80]
                        submitted += 1
                        # 余量/会话类失败后刷新列表，再试下一个候选
                        if kind in ("quota", "session"):
                            self._rl.wait()
                            try:
                                cur = cli.course_list(self.cfg["term"])["courses"]
                            except JwError:
                                pass
                if submitted == 0:
                    backoff = min(backoff * 1.6, 3.0)
                    self._sleep(backoff + random.uniform(0, jitter), deadline)
                else:
                    backoff = 0.4
                    self._sleep(max(0.05, float(self.cfg.get("round_interval") or 0.5))
                                + random.uniform(0, jitter), deadline)

            if self.stop_flag.is_set():
                st.status = "idle"
                st.message = "已手动停止"
                st.elapsed = time.time() - t0
                self.log("warn", st.username, "已手动停止")
                return
            st.status = "failed"
            if not st.message or st.message in ("已登录", "已登录 "):
                st.message = "全部志愿均未成功"
            st.elapsed = time.time() - t0
            store.add_result(st.username, st.name, "", "", "", "", "失败", st.message, st.elapsed)
            self.log("error", st.username, f"未抢到任何课程（{st.message}）")
        except Exception as e:
            st.status = "failed"
            st.message = f"异常: {e}"
            self.log("error", st.username, f"运行异常：{e}")
        finally:
            if st.status not in ("success", "failed", "idle"):
                st.status = "failed"
            st.elapsed = time.time() - t0
            self.emit("account", st.to_dict())

    def _verify(self, st: AccountState, cli: JwClient):
        try:
            sel = cli.selected_courses()
            names = [f"{c['kcm']}({c['kch']}/{c['kxh']})" for c in sel["courses"]]
            self.log("info", st.username, f"核对选课结果：共 {len(names)} 门，总学分 {sel['total_credit']}"
                                          f" → {'、'.join(names) if names else '无'}")
            self.emit("selected", {"username": st.username, "courses": sel["courses"],
                                   "total_credit": sel["total_credit"]})
        except Exception as e:
            self.log("warn", st.username, f"核对选课结果失败：{e}")

    def start_run(self, reason: str = "手动启动"):
        if self.running:
            return {"ok": False, "msg": "已经在运行"}
        accs = self.enabled_accounts()
        if not accs:
            return {"ok": False, "msg": "没有启用的账号"}
        ready = [a for a in accs if store.list_wishes(a.username)]
        if not ready:
            return {"ok": False, "msg": "请先给账号配置志愿"}
        if len(ready) < len(accs):
            self.log("warn", "", f"{len(accs) - len(ready)} 个账号未配置志愿，本次跳过")
        for a in ready:
            a.status = "idle"
            a.message = ""
            a.attempts = 0
            a.wish_idx = -1
            a.wish_label = ""
            a.quota = None
            a.elapsed = 0.0
            a.first_ms = 0
        self.running = True
        self.stop_flag.clear()
        self.trigger_reason = reason
        self.phase = "running"
        self._fired = True
        window = int(self.cfg.get("run_window") or 0)
        self.log("info", "", f"开始抢课（{reason}），账号 {len(ready)} 个，并发 {self.cfg['concurrency']}，"
                             f"时间窗 {window or '不限'}s")
        self.emit("phase", {"phase": self.phase, "reason": reason})

        def _run():
            succ = 0
            try:
                with cf.ThreadPoolExecutor(max_workers=max(1, int(self.cfg["concurrency"]))) as ex:
                    list(ex.map(self._worker, ready))
            finally:
                self.running = False
                self.phase = "idle"
                self._last_run_end = time.time()
                succ = sum(1 for a in ready if a.status == "success")
                self.log("info", "", f"本次抢课结束：成功 {succ}/{len(ready)}")
                self.emit("phase", {"phase": "idle", "reason": "结束"})
                self.emit("done", {"success": succ, "total": len(ready)})
                if succ == 0 and not self.stop_flag.is_set() and self.cfg.get("auto_rearm", True):
                    self._fired = False
                    self._warm5 = False
                    self.log("info", "", "全部未成功，已重新武装：30 秒后恢复自动探测/定时")

        t = threading.Thread(target=_run, daemon=True, name="run")
        t.start()
        self._threads.append(t)
        return {"ok": True}

    def stop_run(self):
        if not self.running:
            return {"ok": False, "msg": "当前没有在运行"}
        self.stop_flag.set()
        # 用户显式停止：交回控制权，自动探测可以重新生效
        self._fired = False
        self._warm5 = False
        self.log("warn", "", "已请求停止抢课（自动探测将重新生效）")
        return {"ok": True}

    def rearm(self):
        """手动重新武装：清掉一次性标记，恢复定时与自动探测。"""
        self._fired = False
        self._warm5 = False
        self.phase = "idle"
        self.log("info", "", "已重新武装，定时与自动探测恢复")
        self.emit("phase", {"phase": "idle", "reason": "重新武装"})
        return {"ok": True}

    # ---------------- 后台调度：定时 + 探测 ----------------
    def start_scheduler(self):
        if self._sched_thread and self._sched_thread.is_alive():
            return
        self._sched_stop.clear()
        self._fired = False
        self._warm5 = False
        self._sched_thread = threading.Thread(target=self._sched_loop, daemon=True, name="sched")
        self._sched_thread.start()

    def stop_scheduler(self):
        self._sched_stop.set()

    def _sched_loop(self):
        last_probe = 0.0
        while not self._sched_stop.is_set():
            sleep_s = 0.5
            try:
                self.cfg = store.get_settings()
                now = server_now()
                start_at = (self.cfg.get("start_at") or "").strip()
                target = None
                if start_at:
                    try:
                        target = time.mktime(time.strptime(start_at, "%Y-%m-%d %H:%M:%S"))
                    except ValueError:
                        target = None

                # 定时
                if target and not self._fired and not self.running:
                    remain = target - now
                    lead = float(self.cfg.get("prelogin_lead") or 60)
                    # 只认「即将到来」或「刚过 5 分钟」的时间点，避免设置了过去时间立即误触发
                    if -300 < remain <= lead and self.phase != "armed":
                        self.phase = "armed"
                        self._warm5 = False
                        self.log("info", "", f"距开抢 {remain:.0f}s，开始预登录与预热")
                        self.emit("phase", {"phase": "armed", "reason": "预登录"})
                        threading.Thread(target=self.preheat, args=("定时预热",),
                                         daemon=True).start()
                    if -300 < remain <= 0:
                        self.start_run("定时开抢")
                    elif 0 < remain <= 3:
                        sleep_s = 0.02
                    elif 0 < remain <= 30:
                        sleep_s = 0.1

                # 临门预热：T-5s 再刷一次，保证缓存和 token 是最新的
                if target and self.phase == "armed" and not self._warm5 and not self.running:
                    remain = target - server_now()
                    if 0 < remain <= 5:
                        self._warm5 = True
                        threading.Thread(target=self.preheat, args=("临门预热",),
                                         daemon=True).start()

                # 探测
                if self.cfg.get("auto_probe") and not self.running and not self._fired:
                    if now - last_probe >= max(2, int(self.cfg["probe_interval"])):
                        if now - self._last_run_end >= 30:
                            last_probe = now
                            info = self.probe_once()
                            if info.get("open"):
                                self.log("info", "", f"探测到选课已开放（{info.get('msg')}），自动开抢")
                                self.start_run("自动探测到开放")
            except Exception as e:
                self.log("error", "", f"调度异常：{e}")
                sleep_s = 0.5
            self._sched_stop.wait(sleep_s)

    # ---------------- 余量看板 ----------------
    def quotas_for(self, username: str = "") -> Dict[str, Any]:
        """一次课程查询，返回该账号每个志愿的实时余量。"""
        st = self.accounts.get(username) if username else None
        if st is None:
            for a in self.enabled_accounts():
                if store.list_wishes(a.username):
                    st = a
                    break
        if st is None:
            return {"ok": False, "msg": "请先选择账号", "items": []}
        cli = self.probe_client()
        if cli is None:
            return {"ok": False, "msg": "请先登录一个账号", "items": []}

        wishes = store.list_wishes(st.username)
        if not wishes:
            return {"ok": True, "items": [], "ts": time.strftime("%H:%M:%S"), "kongzhi": ""}

        try:
            self._rl.wait()
            res = cli.course_list(self.cfg["term"])
        except JwError as e:
            return {"ok": False, "msg": str(e), "items": []}

        items = []
        for w in wishes:
            kch = (w.get("kch") or "").strip()
            kxh = (w.get("kxh") or "").strip()
            kcm = (w.get("kcm") or "").strip()
            hit = None
            for c in res["courses"]:
                if kch and str(c["kch"]).strip() != kch:
                    continue
                if kxh and not self._kxh_match(kxh, c["kxh"]):
                    continue
                if not kch and kcm and kcm not in c["kcm"]:
                    continue
                hit = c
                break
            items.append({
                "kcm": (hit or {}).get("kcm") or kcm,
                "kch": (hit or {}).get("kch") or kch,
                "kxh": (hit or {}).get("kxh") or kxh,
                "quota": (hit or {}).get("quota"),
                "capacity": (hit or {}).get("capacity"),
                "quota_live": (hit or {}).get("quota_live", False),
            })
        return {"ok": True, "items": items, "kongzhi": res["kongzhi"],
                "ts": time.strftime("%H:%M:%S"), "class_name": st.class_name}

    # ---------------- 从附件1 一键导入志愿 ----------------
    def import_wishes_from_excel(self, username: str, raw: bytes, filename: str = "",
                                 term: str = "") -> Dict[str, Any]:
        """解析「班级→指定课序号」对照表，给该账号按本班课序号生成整队志愿。"""
        from .xlsmap import parse_class_map
        st = self.accounts.get(username)
        if st is None:
            return {"ok": False, "msg": "账号不存在"}
        try:
            res = parse_class_map(raw, filename)
        except Exception as e:
            return {"ok": False, "msg": f"解析失败：{e}"}

        classes = res["classes"]
        cmap = classes.get(st.class_name) if st.class_name else None
        if cmap is None:
            hits = [k for k in classes
                    if st.class_name and (st.class_name in k or k in st.class_name)]
            if len(hits) == 1:
                cmap = classes[hits[0]]
        if cmap is None:
            return {"ok": False,
                    "msg": f"对照表里找不到班级「{st.class_name or '未知'}」。"
                           f"请先点一次「登录」同步班级，或确认上传的是本年级的对照表"}

        kxh = str(cmap.get("kxh") or "").strip()
        courses = res.get("courses") or []
        if not courses:
            return {"ok": False, "msg": "表格里没有解析到课程号，请确认是附件1 那种格式"}

        existing = {w.get("kch") for w in store.list_wishes(username)}
        added = 0
        for c in courses:
            kch = (c.get("kch") or "").strip()
            if not kch or kch in existing:
                continue
            kcm = (c.get("kcm") or "").strip()
            store.add_wish(username, kcm, kch, kxh, term or self.cfg["term"],
                           f"{kcm}({kch}/{kxh})")
            existing.add(kch)
            added += 1

        self.log("info", username,
                 f"从 Excel 导入志愿：班级 {st.class_name} → 课序号 {kxh}，新增 {added} 条")
        return {"ok": True, "added": added, "kxh": kxh, "class_name": st.class_name,
                "time": cmap.get("time") or "", "total": len(courses),
                "wishes": store.list_wishes(username)}

    # ---------------- 其他 ----------------
    def snapshot(self) -> Dict[str, Any]:
        with self.accounts_lock:
            accs = [a.to_dict() for a in self.accounts.values()]
        wishes: Dict[str, List[Dict[str, Any]]] = {}
        for w in store.list_wishes():
            wishes.setdefault(w.get("username") or "", []).append(w)
        for a in accs:
            a["wish_count"] = len(wishes.get(a["username"], []))
        return {
            "cfg": self.cfg, "accounts": accs, "phase": self.phase, "running": self.running,
            "probe": self.probe_info, "wishes": wishes,
            "classmap": self.class_map_summary(),
            "server_time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "clock_skew": round(server_offset(), 2),
        }

    def update_cfg(self, patch: Dict[str, Any]):
        store.set_settings(patch)
        self.cfg = store.get_settings()
        self._rl = _RateLimiter(self.cfg.get("max_rps", 20))
        self._cm_summary = None
        self.emit("cfg", self.cfg)
        return self.cfg

    # ---------------- 班级对照表 ----------------
    def load_class_map(self, raw: bytes, filename: str = "") -> Dict[str, Any]:
        from .xlsmap import parse_class_map
        res = parse_class_map(raw, filename)
        items = list(res["classes"].values())
        store.replace_class_map([{k: v for k, v in i.items() if k != "slots"} for i in items])
        self.class_map = store.get_class_map()
        self._cm_summary = None
        groups: Dict[str, int] = {}
        for i in items:
            groups[i["kxh"]] = groups.get(i["kxh"], 0) + 1
        self.log("info", "", f"已导入班级对照表：{len(items)} 个班级，课序号 {sorted(groups)}，"
                             f"课程 {len(res['courses'])} 门")
        self.emit("classmap", self.class_map_summary())
        return {"ok": True, "classes": len(items), "groups": groups,
                "courses": res["courses"], "terms": res["terms"]}

    def clear_class_map(self):
        store.clear_class_map()
        self.class_map = {}
        self._cm_summary = None
        self.emit("classmap", self.class_map_summary())

    def class_map_summary(self) -> Dict[str, Any]:
        if self._cm_summary is not None:
            return self._cm_summary
        groups: Dict[str, Dict[str, Any]] = {}
        for name, v in self.class_map.items():
            g = groups.setdefault(v["kxh"], {"kxh": v["kxh"], "time": v.get("time", ""), "count": 0})
            g["count"] += 1
        self._cm_summary = {"total": len(self.class_map),
                            "groups": [groups[k] for k in sorted(groups)]}
        return self._cm_summary

    def selected_of(self, username: str) -> Dict[str, Any]:
        st = self.accounts.get(username)
        if st is None:
            return {"ok": False, "msg": "账号不存在"}
        ok, err = self.login_account(st)
        if not ok:
            return {"ok": False, "msg": f"登录失败：{err}"}
        try:
            sel = st.client.selected_courses()
        except Exception as e:
            return {"ok": False, "msg": f"查询失败：{e}"}
        return {"ok": True, **sel}

    def quit_of(self, username: str, fajhh: str, kch: str, kxh: str) -> Dict[str, Any]:
        st = self.accounts.get(username)
        if st is None:
            return {"ok": False, "msg": "账号不存在"}
        ok, err = self.login_account(st)
        if not ok:
            return {"ok": False, "msg": f"登录失败：{err}"}
        try:
            ok2, msg = st.client.quit_course(fajhh, kch, kxh)
        except Exception as e:
            return {"ok": False, "msg": f"退课失败：{e}"}
        self.log("warn" if not ok2 else "info", username, f"退课 {kch}/{kxh}：{msg}")
        return {"ok": ok2, "msg": msg}
