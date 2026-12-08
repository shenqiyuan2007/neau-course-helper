# -*- coding: utf-8 -*-
"""全局配置。"""
import pathlib

BASE_URL = "https://zhjwxs.neau.edu.cn"

ROOT = pathlib.Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)

DB_PATH = DATA_DIR / "qiangke.db"
KEY_PATH = DATA_DIR / "secret.key"

STATIC_DIR = pathlib.Path(__file__).resolve().parent / "static"

# 默认学期代码（2026-2027学年春），可在面板里改
DEFAULT_TERM = "2026-2027-2-1"

HOST = "127.0.0.1"
PORT = 8765

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# 网络超时（连接, 读取）。抢课场景下宁可快速失败，也不要被单个请求拖住。
CONNECT_TIMEOUT = 3.5
READ_TIMEOUT = 8.0
SUBMIT_TIMEOUT = 6.0

# 系统 DNS 解析失败时的兜底：先用 DoH（阿里公共 DNS）解析，
# 再不行就用这里写死的 IP 直连（请求仍带正确的 Host 头）。
DOH_URL = "https://223.5.5.5/resolve"
FALLBACK_IP = "202.118.166.209"

# 验证码识别实例池大小（OCR 较吃 CPU，池子别太大）
OCR_POOL_SIZE = 4

# 默认参数
DEFAULTS = {
    "term": DEFAULT_TERM,
    "concurrency": 10,          # 并发账号数
    "start_at": "",             # 定时开抢时间 "YYYY-MM-DD HH:MM:SS"
    "auto_probe": True,         # 自动探测是否开放
    "probe_interval": 5,        # 探测间隔（秒）
    "quota_interval": 8,        # 余量看板自动刷新间隔（秒，0=不自动）
    "prelogin_lead": 60,        # 定时前多少秒完成预登录 + 预热
    "rounds": 0,                # 抢课轮数（0 = 不限，按 run_window 跑）
    "run_window": 180,          # 单次抢课时间窗（秒），窗口内持续重试
    "round_interval": 0.5,      # 一轮结束后的最短间隔（秒）
    "max_candidates": 5,        # 每个志愿最多尝试几个课堂
    "max_rps": 20,              # 查询类请求全局限速（次/秒，0 = 不限）
    "jitter": 0.3,              # 账号起手随机抖动上限（秒），避免雷群
    "warm_ttl": 25,             # 预热缓存有效期（秒）
    "auto_rearm": True,         # 全部失败后自动重新武装，恢复探测
    "skip_no_quota": True,      # 只跳过「确认实时余量为 0」的课堂
    "check_conflict": True,     # 上课时间冲突检测
    "check_class": True,        # 允许班级校验
    "verify_after": True,       # 抢完自动核对选课结果
    "stop_on_success": True,    # 抢到就停止该账号后续志愿
    "use_class_map": True,      # 使用「班级→指定课序号」对照表做硬约束
}
