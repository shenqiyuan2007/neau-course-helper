# -*- coding: utf-8 -*-
"""东北农业大学教务系统（URP）客户端。

只封装本项目需要的接口：登录、选课页准备、方案课程查询、提交选课、
已选课程查询、退课、选课公告、学籍信息。

相对上一版的关键改动：
- 统一 _get/_post：集中处理超时、服务器时钟采样
- 登录：token 只取一次，验证码失败只重取图片（省 1 个 RTT）
- 提交：返回 (ok, msg, kind)，区分 验证码/余量/会话/重复，供上层决定是否重试同一候选
- 所有公开方法加可重入锁，避免 UI 查询与抢课线程共用 Session 时串包
- 验证码池修复：模型创建失败不再永久阻塞
"""
import email.utils
import functools
import queue
import random
import re
import socket
import threading
import time
import urllib.parse
from typing import Any, Dict, List, Tuple
from urllib.parse import urlparse, urlunparse

import requests
import urllib3
from requests.adapters import HTTPAdapter

from .config import (BASE_URL, CONNECT_TIMEOUT, DOH_URL, FALLBACK_IP, OCR_POOL_SIZE,
                     READ_TIMEOUT, SUBMIT_TIMEOUT, UA)

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

WEEK_CN = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "日": 7, "天": 7}


class JwError(Exception):
    pass


# ---------------- DNS 兜底 ----------------
# 有些机器（尤其是校园网/热点）根本没配 DNS，getaddrinfo 直接失败。
# 这里做两级兜底：DoH 解析 -> 写死的 IP；连接时把 URL 换成 IP，但保留 Host 头，
# 服务端是按 Host 分站的（不带 Host 会 403），所以 Host 必须原样带上。
_DNS_CACHE: Dict[str, Tuple[str, float]] = {}     # host -> (ip 或 "", 过期时间)
_DNS_LOCK = threading.Lock()
_DNS_INFO: Dict[str, str] = {"host": "", "ip": "", "reason": ""}


def _base_host() -> str:
    return urlparse(BASE_URL).hostname or ""


def _doh_resolve(host: str) -> str:
    """用阿里公共 DNS 的 DoH 接口解析 A 记录。"""
    try:
        r = requests.get(DOH_URL, params={"name": host, "type": "A"},
                         timeout=(3.0, 5.0), verify=False)
        data = r.json()
    except Exception:
        return ""
    for ans in data.get("Answer") or []:
        if ans.get("type") == 1 and ans.get("data"):
            return str(ans["data"])
    return ""


def resolve_host(host: str) -> str:
    """系统 DNS 正常返回 ""；解析失败时返回可直连的 IP。"""
    if not host:
        return ""
    now = time.time()
    with _DNS_LOCK:
        ent = _DNS_CACHE.get(host)
    if ent and ent[1] > now:
        return ent[0]

    try:
        socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        with _DNS_LOCK:
            _DNS_CACHE[host] = ("", now + 30)
        return ""
    except socket.gaierror:
        pass

    ip = _doh_resolve(host)
    reason = "DoH"
    if not ip and host == _base_host() and FALLBACK_IP:
        ip = FALLBACK_IP
        reason = "内置 IP"
    with _DNS_LOCK:
        _DNS_CACHE[host] = (ip, now + (300 if ip else 30))
        _DNS_INFO.update({"host": host, "ip": ip, "reason": reason if ip else "解析失败"})
    return ip


def dns_status() -> Dict[str, str]:
    with _DNS_LOCK:
        return dict(_DNS_INFO)


class _DnsFallbackAdapter(HTTPAdapter):
    """把域名换成 IP 再连，但保留原始 Host 头；响应 URL 复原，保证重定向和 Cookie 正常。"""

    def send(self, request, **kwargs):
        orig_url = request.url
        u = urlparse(orig_url)
        host = u.hostname or ""
        ip = resolve_host(host)
        if not ip:
            return super().send(request, **kwargs)

        port = u.port
        keep = port in (None, 80, 443)
        netloc = ip if keep else f"{ip}:{port}"
        request.url = urlunparse((u.scheme, netloc, u.path, u.params, u.query, u.fragment))
        request.headers["Host"] = host if keep else f"{host}:{port}"
        try:
            resp = super().send(request, **kwargs)
        finally:
            request.url = orig_url
        resp.url = orig_url
        return resp


def _net_err(e: Exception) -> str:
    """把 requests 的底层异常翻译成能看懂的话。"""
    s = str(e)
    low = s.lower()
    if any(k in low for k in ("name or service not known", "failed to resolve",
                              "getaddrinfo", "nodename nor servname", "no address")):
        return "域名解析失败（本机 DNS 不可用）"
    if "connection refused" in low or "actively refused" in low or "10061" in low:
        return "连接被拒绝（服务器端口不可达）"
    if "timed out" in low or "timeout" in low:
        return "连接超时"
    if "ssl" in low or "certificate" in low:
        return "TLS 握手失败"
    if "proxy" in low:
        return "代理配置异常"
    return f"{e.__class__.__name__}: {s[:90]}"


# ---------------- 服务器时钟采样 ----------------
_clock_lock = threading.Lock()
_server_offset = 0.0
_clock_samples = 0


def _note_clock(resp: requests.Response) -> None:
    """用响应头 Date 估算「服务器时间 - 本地时间」。Date 只到秒，补 0.5s 取中位。"""
    global _server_offset, _clock_samples
    raw = resp.headers.get("Date")
    if not raw:
        return
    try:
        ts = email.utils.parsedate_to_datetime(raw).timestamp()
    except Exception:
        return
    sample = ts - time.time() + 0.5
    with _clock_lock:
        if _clock_samples == 0:
            _server_offset = sample
        else:
            _server_offset = 0.85 * _server_offset + 0.15 * sample
        _clock_samples += 1


def server_offset() -> float:
    """服务器时间 - 本地时间（秒）。正数表示本地慢。"""
    with _clock_lock:
        return _server_offset


def server_now() -> float:
    """对齐后的「当前时间」。偏差小于 1.5s 时视为本地时钟可信，
    避免 Date 的秒级精度反而引入抖动。"""
    off = server_offset()
    return time.time() + (off if abs(off) > 1.5 else 0.0)


# ---------------- 验证码识别池 ----------------
class _OcrPool:
    def __init__(self, size: int):
        self._q: "queue.Queue" = queue.Queue()
        self._lock = threading.Lock()
        self._size = max(1, int(size))
        self._created = 0
        self._broken = False

    @staticmethod
    def _make():
        import ddddocr
        return ddddocr.DdddOcr(show_ad=False)

    @property
    def broken(self) -> bool:
        """所有实例都创建失败（通常是 ddddocr / onnxruntime 没装好）。"""
        return self._broken

    def classify(self, img: bytes) -> str:
        ocr = None
        try:
            ocr = self._q.get_nowait()
        except queue.Empty:
            with self._lock:
                if self._created < self._size and not self._broken:
                    self._created += 1
                    try:
                        ocr = self._make()
                    except Exception:
                        # 关键：回退计数，否则池子会被“占满”且永远拿不到实例
                        self._created -= 1
                        self._broken = self._created == 0
                        return ""
                else:
                    ocr = None
            if ocr is None:
                try:
                    ocr = self._q.get(timeout=10)
                except queue.Empty:
                    return ""
        try:
            return (ocr.classification(img) or "").strip()
        except Exception:
            return ""
        finally:
            self._q.put(ocr)


_ocr = _OcrPool(OCR_POOL_SIZE)


def _locked(fn):
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self._op:
            return fn(self, *args, **kwargs)
    return wrapper


def _strip_tags(html: str) -> str:
    html = re.sub(r"(?is)<script.*?</script>", "", html)
    html = re.sub(r"(?is)<style.*?</style>", "", html)
    html = re.sub(r"(?is)<br\s*/?>", "\n", html)
    html = re.sub(r"<[^>]+>", "", html)
    html = html.replace("&nbsp;", " ").replace("&amp;", "&")
    return html


def _parse_week_range(text: str) -> Tuple[int, int]:
    """'2-9周' / '1-16' / '5周' -> (2, 9)"""
    nums = [int(x) for x in re.findall(r"\d+", text or "")]
    if not nums:
        return (0, 0)
    if len(nums) == 1:
        return (nums[0], nums[0])
    return (nums[0], nums[1])


def _parse_weekday(text: str) -> int:
    text = (text or "").strip()
    m = re.search(r"星期([一二三四五六日天])", text)
    if m:
        return WEEK_CN[m.group(1)]
    m = re.search(r"周([一二三四五六日天])", text)
    if m:
        return WEEK_CN[m.group(1)]
    m = re.search(r"\d+", text)
    return int(m.group(0)) if m else 0


def _parse_sections(text: str) -> Tuple[int, int]:
    """'5' / '5-6' / '第5-6节' -> (5, 6)"""
    nums = [int(x) for x in re.findall(r"\d+", text or "")]
    if not nums:
        return (0, 0)
    if len(nums) == 1:
        return (nums[0], nums[0])
    return (nums[0], nums[1])


def slots_conflict(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    """两个时间片是否冲突。"""
    if a.get("weekday") != b.get("weekday") or not a.get("weekday"):
        return False
    if a["sec_end"] < b["sec_start"] or b["sec_end"] < a["sec_start"]:
        return False
    if a["week_start"] > b["week_end"] or b["week_start"] > a["week_end"]:
        return False
    return True


class JwClient:
    """单个学号的会话。线程内使用，不要跨线程共享（内部已加锁）。"""

    def __init__(self, username: str, password: str,
                 timeout: Tuple[float, float] = (CONNECT_TIMEOUT, READ_TIMEOUT)):
        self.username = username
        self.password = password
        self.timeout = timeout
        self.submit_timeout = (CONNECT_TIMEOUT, SUBMIT_TIMEOUT)
        self.s = requests.Session()
        self.s.verify = False
        self.s.headers.update({
            "User-Agent": UA,
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        })
        # 系统 DNS 挂掉时自动走 IP 直连
        self.s.mount("https://", _DnsFallbackAdapter())
        self.s.mount("http://", _DnsFallbackAdapter())
        self.logged = False
        self.last_alive_ok = 0.0
        self.token: str = ""          # 选课页 tokenValue（每次提交后会刷新）
        self.fajhh: str = ""          # 培养方案号
        self.terms: List[Dict[str, str]] = []
        self.submit_captcha: str = ""  # 提交选课验证码图片地址（为空表示不需要）
        self.name: str = ""
        self.class_name: str = ""
        self.no_permission = False   # 学校提示「不在选课名单内」
        self._op = threading.RLock()

    # ---------------- 底层请求 ----------------
    @staticmethod
    def _url(path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path
        return BASE_URL + path

    def _get(self, path: str, **kw) -> requests.Response:
        kw.setdefault("timeout", self.timeout)
        r = self.s.get(self._url(path), **kw)
        _note_clock(r)
        return r

    def _post(self, path: str, **kw) -> requests.Response:
        kw.setdefault("timeout", self.timeout)
        r = self.s.post(self._url(path), **kw)
        _note_clock(r)
        return r

    # ---------------- 登录 ----------------
    @_locked
    def login(self, max_try: int = 12, deadline: float = 0.0) -> Tuple[bool, str]:
        """登录。token 只取一次；验证码识别失败只重取图片。"""
        last = "未知错误"
        tok = ""
        for attempt in range(max_try):
            if deadline and time.time() > deadline:
                return False, "登录超时"
            try:
                if not tok:
                    r = self._get("/login")
                    m = re.search(r'id="tokenValue"[^>]*value="([^"]+)"', r.text)
                    if not m:
                        # 已登录时 /login 会重定向，拿不到表单；先确认会话是否仍有效
                        if self.alive():
                            self.logged = True
                            return True, ""
                        last = "未取到登录 token"
                        time.sleep(0.15 + 0.15 * random.random())
                        continue
                    tok = m.group(1)
                img = self._get("/img/captcha.jpg").content
                code = _ocr.classify(img)
                if len(code) != 4:
                    if _ocr.broken:
                        return False, "验证码识别组件不可用（ddddocr / onnxruntime 未安装或加载失败）"
                    last = "验证码识别失败"
                    time.sleep(0.05)
                    continue          # 只重取图片，不重取 /login
                pwd = urllib.parse.quote(urllib.parse.quote(self.password, safe=""), safe="")
                r2 = self._post(
                    "/j_spring_security_check",
                    data={"lang": "zh", "tokenValue": tok, "j_username": self.username,
                          "j_password": pwd, "j_captcha": code},
                    allow_redirects=True,
                    headers={"Referer": BASE_URL + "/login", "Origin": BASE_URL},
                )
                if "errorCode" not in r2.url:
                    self.logged = True
                    return True, ""
                err = r2.url.split("errorCode=")[-1]
                last = err
                if err != "badCaptcha":
                    return False, err
                # 连续验证码错误时刷新一次 token，避免 token 过期后一直打不进去
                if attempt and attempt % 4 == 3:
                    tok = ""
                time.sleep(0.12 + 0.12 * random.random())
            except requests.RequestException as e:
                last = f"网络错误：{_net_err(e)}"
                time.sleep(0.2)
        return False, last

    @_locked
    def alive(self) -> bool:
        """会话是否仍然有效。"""
        try:
            r = self._get("/student/courseSelect/courseSelect/index", allow_redirects=True)
            ok = "tokenValue" in r.text and "/login" not in r.url
            self.logged = ok
            if ok:
                self.last_alive_ok = time.time()
            return ok
        except requests.RequestException:
            return False

    def relogin(self) -> bool:
        """会话失效后的自愈：重登 + 重新进入选课页。"""
        self.logged = False
        self.token = ""
        ok, _ = self.login(max_try=6, deadline=time.time() + 20)
        if not ok:
            return False
        try:
            self.prepare()
        except JwError:
            return False
        return True

    # ---------------- 学籍信息 ----------------
    @_locked
    def student_info(self) -> Dict[str, str]:
        """取姓名 / 班级，用于日志展示与允许班级校验。"""
        info = {"name": "", "class_name": ""}
        try:
            r = self._get("/student/rollManagement/rollInfo/index")
        except requests.RequestException:
            return info
        for key, field in (("姓名", "name"), ("班级", "class_name")):
            m = re.search(key + r'\s*</div>\s*<div[^>]*>\s*([^<]+?)\s*</div>', r.text)
            if m:
                info[field] = m.group(1).strip()
        self.name = info["name"]
        self.class_name = info["class_name"]
        return info

    # ---------------- 选课页准备 ----------------
    @_locked
    def prepare(self) -> Dict[str, Any]:
        """进入选课页，取 tokenValue / 培养方案号 / 学期列表 / 是否需要提交验证码。"""
        r = self._get("/student/courseSelect/courseSelect/index")
        if "tokenValue" not in r.text:
            # 学校侧拦截：账号不在本轮选课名单里，登录成功也进不去选课页
            if ("不允许选课" in r.text or "限制学生名单" in r.text
                    or "不在选课" in r.text):
                self.no_permission = True
                tip = re.search(r"对不起[，,]?\s*([^<！!]{2,60})", r.text)
                msg = (tip.group(1).strip() if tip else "不在本次选课的允许名单内")
                raise JwError(f"{msg}（学校限制，无法选课）")
            raise JwError("会话失效，请重新登录")
        self.no_permission = False
        m = re.search(r'id="tokenValue"[^>]*value="([^"]+)"', r.text)
        self.token = m.group(1) if m else ""
        m = re.search(r"planCourse/index\?fajhh=(\d+)", r.text)
        self.fajhh = m.group(1) if m else ""
        # 提交验证码区域
        self.submit_captcha = ""
        if 'id="yzm_area"' in r.text:
            blk = r.text[r.text.find('id="yzm_area"'):]
            blk = blk[: blk.find("</div>") + 6] if "</div>" in blk else blk[:800]
            if "display:none" not in blk.replace(" ", ""):
                mi = re.search(r'<img[^>]*src="([^"]+)"', blk)
                if mi:
                    self.submit_captcha = mi.group(1)
        # 学期列表来自方案选课 iframe
        self.terms = []
        if self.fajhh:
            r2 = self._get(f"/student/courseSelect/planCourse/index?fajhh={self.fajhh}")
            m = re.search(r"(?is)<select id='jhxn'>(.*?)</select>", r2.text)
            if m:
                for val, label in re.findall(r'<option value="([\d\-]+)"[^>]*>\s*([^<]+?)\s*</option>',
                                              m.group(1)):
                    self.terms.append({"value": val, "label": label})
        self.last_alive_ok = time.time()
        return {"token": self.token, "fajhh": self.fajhh, "terms": self.terms,
                "submit_captcha": self.submit_captcha}

    # ---------------- 课程查询 ----------------
    @_locked
    def course_list(self, term: str, kcm: str = "", kch: str = "", kxh: str = "") -> Dict[str, Any]:
        """查询方案课程。返回 {kongzhi, courses:[课堂], raw_count}。

        课堂 = (课程号, 课序号) 聚合后的对象，含实时余量、上课时间片、允许班级。
        传入 kch / kcm 可让服务端先过滤，响应体积和解析耗时都会明显下降。
        """
        if not self.fajhh:
            self.prepare()
        data = {
            "fajhh": self.fajhh, "jhxn": term, "kcsxdm": "", "kch": kch, "kcm": kcm,
            "kxh": kxh, "kclbdm": "", "kclbdm2": "", "kzh": "", "xqh": "",
            "xq": "0", "jc": "0", "yy": "false",
        }
        r = self._post(
            "/student/courseSelect/planCourse/courseList",
            data=data,
            headers={
                "Referer": BASE_URL + f"/student/courseSelect/planCourse/index?fajhh={self.fajhh}",
                "X-Requested-With": "XMLHttpRequest",
            },
        )
        if r.status_code >= 500:
            raise JwError(f"服务器错误 {r.status_code}（可能会话失效）")
        try:
            d = r.json()
        except ValueError:
            raise JwError("课程列表返回异常（可能会话失效）")
        kyl_map = d.get("kylMap") or {}
        kongzhi = str(kyl_map.get("kongzhi", ""))
        groups: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for c in d.get("rwfalist") or []:
            kch_ = c.get("courseNum") or ""
            kxh_ = c.get("classNum") or ""
            key = (kch_, kxh_)
            g = groups.get(key)
            if g is None:
                yl_key = f"{c.get('termCode')}_{kch_}_{kxh_}"
                yl_raw = kyl_map.get(yl_key)
                try:
                    yl = int(yl_raw) if yl_raw is not None else int(c.get("bkskyl") or 0)
                except (TypeError, ValueError):
                    yl = 0
                xz = c.get("xkxzsm") or ""
                allow = []
                if "允许班级" in xz:
                    tail = xz.split("允许班级", 1)[1]
                    tail = tail.split("：", 1)[-1] if "：" in tail else tail
                    allow = [x.strip() for x in re.split(r"[\s;；,，]+", tail) if x.strip()]
                g = {
                    "kch": kch_, "kxh": kxh_, "kcm": c.get("kcm") or "",
                    "term": c.get("termCode") or term,
                    "kcsxmc": c.get("kcsxmc") or "", "kclbmc": c.get("kclbmc") or "",
                    "xf": c.get("xf"), "kkxsjc": c.get("kkxsjc") or "",
                    "teacher": (c.get("skjs") or "").strip(),
                    "capacity": c.get("bkskrl") or 0,
                    "quota": yl,
                    "quota_live": yl_raw is not None,
                    "xkmssm": c.get("xkmssm") or "", "xkkzsm": c.get("xkkzsm") or "",
                    "allow_classes": allow,
                    "allow_text": xz.strip(),
                    "xqm": c.get("xqm") or "", "jxlm": c.get("jxlm") or "", "jasm": c.get("jasm") or "",
                    "zcsm": c.get("zcsm") or "",
                    "slots": [],
                }
                groups[key] = g
            ws, we = _parse_week_range(c.get("zcsm") or "")
            ss, se = _parse_sections(str(c.get("courseStartNum") or ""))
            try:
                dur = int(c.get("cxjc") or 0)
            except (TypeError, ValueError):
                dur = 0
            if dur and se < ss + dur - 1:
                se = ss + dur - 1
            g["slots"].append({
                "weekday": int(c.get("weekNum") or 0),
                "sec_start": ss, "sec_end": se, "dur": dur,
                "week_start": ws, "week_end": we, "zcsm": c.get("zcsm") or "",
            })
        return {"kongzhi": kongzhi, "courses": list(groups.values()),
                "raw_count": len(d.get("rwfalist") or [])}

    # ---------------- 提交选课 ----------------
    def _captcha_code(self, url: str) -> str:
        """取验证码图片并识别，最多换 3 张图。识别不出返回空串（不提交）。"""
        for _ in range(3):
            try:
                img = self._get(url, timeout=(CONNECT_TIMEOUT, 5.0)).content
            except requests.RequestException:
                return ""
            code = _ocr.classify(img)
            if len(code) == 4:
                return code
        return ""

    @_locked
    def submit(self, picks: List[Dict[str, str]], term: str) -> Tuple[bool, str, str]:
        """提交一门课。返回 (是否成功, 服务端消息, 错误类型)。

        错误类型：ok / captcha / quota / session / duplicate / other
        """
        if not self.token:
            try:
                self.prepare()
            except JwError as e:
                return False, str(e), "session"
        kc_ids = ",".join(f"{p['kch']}_{p['kxh']}_{term}" for p in picks)
        kc_ms_src = ",".join(f"{p['kcm']}_{p['kxh']}" for p in picks)
        kc_ms = "".join(f"{ord(ch)}," for ch in kc_ms_src)
        code = ""
        if self.submit_captcha:
            code = self._captcha_code(self.submit_captcha)
            if not code:
                # 识别失败就不提交，避免白白消耗一次尝试和候选
                return False, "验证码识别失败（未提交）", "captcha"
        data = {
            "dealType": "2", "fajhh": self.fajhh, "kcIds": kc_ids, "kcms": kc_ms,
            "sj": "0_0", "inputCode": code, "tokenValue": self.token,
        }
        try:
            r = self._post(
                "/student/courseSelect/selectCourse/checkInputCodeAndSubmit",
                data=data, timeout=self.submit_timeout,
                headers={"Referer": BASE_URL + "/student/courseSelect/courseSelect/index",
                         "X-Requested-With": "XMLHttpRequest"},
            )
        except requests.RequestException as e:
            return False, f"网络错误：{_net_err(e)}", "other"
        try:
            d = r.json()
        except ValueError:
            return False, "提交返回异常（可能会话失效）", "session"
        if d.get("token"):
            self.token = d["token"]
        result = str(d.get("result", ""))
        if "/logout" in result:
            # 其他标签页提交过，需要重新拿 token
            try:
                self.prepare()
            except JwError:
                pass
            return False, "会话被占用，已刷新 token", "session"
        if result == "ok":
            return True, result, "ok"
        if "验证码" in result or "校验码" in result or "inputCode" in result:
            return False, result, "captcha"
        if "余量" in result or "人数已满" in result or "已满" in result:
            return False, result, "quota"
        if "已选" in result or "重复" in result:
            return False, result, "duplicate"
        return False, result, "other"

    # ---------------- 已选课程 / 退课 ----------------
    @_locked
    def selected_courses(self) -> Dict[str, Any]:
        """解析退课页的已选课程表。"""
        r = self._get("/student/courseSelect/quitCourse/index?mobile=false")
        html = r.text
        m = re.search(r'id="tokenValue"[^>]*value="([^"]+)"', html)
        token = m.group(1) if m else ""
        courses: List[Dict[str, Any]] = []
        tb = re.search(r"(?is)<tbody>(.*?)</tbody>", html)
        if tb:
            for tr in re.findall(r"(?is)<tr[^>]*>(.*?)</tr>", tb.group(1)):
                cells = [_strip_tags(td).strip() for td in re.findall(r"(?is)<td[^>]*>(.*?)</td>", tr)]
                if len(cells) < 5:
                    continue
                q = re.search(r"quitSel\(\s*'([^']*)'\s*,\s*'([^']*)'\s*,\s*'([^']*)'", tr)
                item = {
                    "fajhh": q.group(1) if q else "", "kch": q.group(2) if q else "",
                    "kxh": q.group(3) if q else "",
                    "plan": cells[1] if len(cells) > 1 else "",
                    "kcm": cells[3] if len(cells) > 3 else "",
                    "xf": cells[4] if len(cells) > 4 else "",
                    "kcsx": cells[5] if len(cells) > 5 else "",
                    "teacher": cells[7] if len(cells) > 7 else "",
                    "status": cells[9] if len(cells) > 9 else "",
                    "weeks": cells[10] if len(cells) > 10 else "",
                    "weekday": cells[11] if len(cells) > 11 else "",
                    "section": cells[12] if len(cells) > 12 else "",
                    "duration": cells[13] if len(cells) > 13 else "",
                    "campus": cells[14] if len(cells) > 14 else "",
                    "room": cells[15] if len(cells) > 15 else "",
                    "building": cells[16] if len(cells) > 16 else "",
                }
                ws, we = _parse_week_range(item["weeks"])
                ss, se = _parse_sections(item["section"])
                try:
                    dur = int(re.findall(r"\d+", item["duration"] or "0")[0])
                except (IndexError, ValueError):
                    dur = 0
                if dur and se < ss + dur - 1:
                    se = ss + dur - 1
                item["slot"] = {"weekday": _parse_weekday(item["weekday"]), "sec_start": ss,
                                "sec_end": se, "week_start": ws, "week_end": we}
                courses.append(item)
        total = re.search(r"总学分：\s*([\d.]+)", html)
        return {"token": token, "courses": courses,
                "total_credit": total.group(1) if total else ""}

    @_locked
    def quit_course(self, fajhh: str, kch: str, kxh: str) -> Tuple[bool, str]:
        info = self.selected_courses()
        token = info.get("token") or self.token
        try:
            r = self._post(
                "/student/courseSelect/delCourse/deleteOne",
                data={"fajhh": fajhh, "kch": kch, "kxh": kxh, "tokenValue": token},
                headers={"Referer": BASE_URL + "/student/courseSelect/quitCourse/index",
                         "X-Requested-With": "XMLHttpRequest"},
            )
        except requests.RequestException as e:
            return False, f"网络错误：{_net_err(e)}"
        txt = r.text.strip()
        if txt.startswith("/"):
            return False, "会话失效或操作被拒绝：" + txt
        ok = ("成功" in txt) or (txt == "")
        return ok, txt or "已提交退课请求"

    # ---------------- 选课公告 ----------------
    @_locked
    def notices(self) -> List[Dict[str, str]]:
        """选课公告列表（仅用于展示，不作为「已开放」判据）。"""
        try:
            r = self._get("/student/courseSelect/courseSelectNotice/index?mobile=false")
        except requests.RequestException:
            return []
        out = []
        for tzid, title in re.findall(r"queryNotice\(\s*'([^']+)'\s*\)[^>]*>([^<]*)<", r.text):
            out.append({"id": tzid, "title": _strip_tags(title).strip()})
        return out

    @_locked
    def notice_detail(self, tzid: str) -> str:
        try:
            r = self._get("/student/courseSelect/courseSelectNotice/selectCourseNoticeDetail"
                          f"?tzId={tzid}&mobile=false")
        except requests.RequestException:
            return ""
        return re.sub(r"\s+", " ", _strip_tags(r.text)).strip()
