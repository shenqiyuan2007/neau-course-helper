#!/bin/bash
# 选课抢课面板 · macOS 启动器
# 用法：双击本文件；或在终端执行  bash run.command
# 首次运行会自动创建 .venv 虚拟环境并安装依赖，之后直接启动。

cd "$(dirname "$0")" || exit 1

BOLD=$'\033[1m'; DIM=$'\033[2m'; RED=$'\033[31m'
YEL=$'\033[33m'; GRN=$'\033[32m'; RST=$'\033[0m'

say() { printf "%s\n" "$*"; }
pause_exit() { printf "\n按回车键退出…"; read -r _; exit "${1:-1}"; }
die() { printf "%s%s%s\n" "$RED" "$*" "$RST"; pause_exit 1; }

clear 2>/dev/null
say "${BOLD}选课抢课面板${RST} ${DIM}(macOS)${RST}"
say ""

# ---------- 1. 找 Python 3.9+ ----------
# 优先 3.12 / 3.11：ddddocr 依赖的 onnxruntime 在这两个版本上轮子最全
PY=""
for c in python3.12 python3.11 python3.13 python3.10 python3.9 python3 \
         /opt/homebrew/bin/python3.12 /opt/homebrew/bin/python3.11 \
         /usr/local/bin/python3.12 /usr/local/bin/python3.11; do
  if command -v "$c" >/dev/null 2>&1; then
    if "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3,9) else 1)' 2>/dev/null; then
      PY="$c"
      break
    fi
  fi
done

if [ -z "$PY" ]; then
  say "${RED}没有找到 Python 3.9 或更高版本。${RST}"
  say ""
  say "任选一种方式安装："
  say "  1) 官网安装包： https://www.python.org/downloads/macos/"
  say "  2) Homebrew：   brew install python"
  say ""
  pause_exit 1
fi

say "Python：$("$PY" -V 2>&1)  ($PY)"

# ---------- 2. 虚拟环境 ----------
if [ ! -d ".venv" ]; then
  say "首次运行：创建虚拟环境 .venv …"
  if ! "$PY" -m venv .venv; then
    say "${RED}创建虚拟环境失败。${RST}"
    say "若提示缺少 venv，请先安装 Xcode 命令行工具："
    say "  xcode-select --install"
    pause_exit 1
  fi
fi

# shellcheck disable=SC1091
source .venv/bin/activate || die "激活虚拟环境失败，请删除 .venv 后重试"

# ---------- 3. 依赖 ----------
if [ ! -f ".venv/.deps_ok" ]; then
  say ""
  say "安装依赖（首次约 1~3 分钟，请保持网络畅通）…"
  python -m pip install --upgrade pip -q

  if ! python -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple; then
    say "${YEL}镜像源安装失败，改用官方源重试…${RST}"
    if ! python -m pip install -r requirements.txt; then
      say ""
      say "${RED}依赖安装失败。${RST}"
      say "如果是 ddddocr / onnxruntime 报错，按顺序试："
      say "  1) python -m pip install onnxruntime"
      say "  2) 换 Python 3.12 重建环境："
      say "     rm -rf .venv && brew install python@3.12 && ./run.command"
      say "  3) 把上面的完整报错发给我"
      pause_exit 1
    fi
  fi

  python -c "import requests, openpyxl, xlrd, cryptography" 2>/dev/null || {
    say "${RED}核心依赖导入失败，请把上面的报错发给我。${RST}"
    pause_exit 1
  }
  touch .venv/.deps_ok
  say "${GRN}依赖就绪。${RST}"
fi

# ---------- 4. 启动 ----------
PORT="${PORT:-8765}"
say ""
say "启动中… 浏览器会自动打开 http://127.0.0.1:${PORT}"
say "${DIM}端口被占用时会自动往后找一个；关闭本窗口即停止服务${RST}"
say ""

python start.py --open --port "$PORT"
rc=$?

say ""
say "服务已退出（code=$rc）。按回车关闭窗口…"
read -r _
