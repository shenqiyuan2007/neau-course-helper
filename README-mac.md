# macOS 使用说明

Windows 上双击 `run.bat`，macOS 上双击 **`run.command`**。功能完全一样，数据也通用。

---

## 一、第一次运行（3 步）

1. 把整个项目文件夹放到任意位置（比如「文稿」或桌面）
2. 打开「终端」，进到项目目录，给启动器加执行权限（**只需一次**）：

   ```bash
   cd ~/Downloads/抢课        # 换成你的实际路径
   chmod +x run.command
   ```

3. 双击 `run.command`

首次会自动做三件事：建 `.venv` 虚拟环境 → 装依赖（约 1~3 分钟）→ 启动并打开浏览器。

> 如果双击没反应、而是用文本编辑器打开了，就是漏了第 2 步的 `chmod`。
> 也可以在终端里直接跑：`bash run.command`，不需要执行权限。

---

## 二、需要先有 Python 3.9+

macOS 自 12.3 起不再自带 Python。检查一下：

```bash
python3 -V
```

没有的话任选一种装：

| 方式 | 命令 / 地址 |
|---|---|
| 官网安装包（最简单） | https://www.python.org/downloads/macos/ |
| Homebrew | `brew install python@3.12` |

**推荐 3.11 或 3.12**。启动器会按 3.12 → 3.11 → 3.13 → 3.10 → 3.9 的顺序自动挑一个。

---

## 三、为什么用 `.venv` 而不是直接 `pip install`

Homebrew 的 Python 启用了 PEP 668，直接 `pip install` 会报：

```
error: externally-managed-environment
```

启动器用虚拟环境隔离，既绕开这个限制，也不会污染系统 Python。`.venv` 只在项目目录里，删掉重跑即可重建。

---

## 四、Apple Silicon（M 系列）注意

验证码识别依赖 `ddddocr` → `onnxruntime`，在 arm64 上需要较新的版本。如果安装报错：

```bash
source .venv/bin/activate
python -m pip install --upgrade onnxruntime
python -m pip install -r requirements.txt
```

仍失败就换 Python 3.12 重建：

```bash
rm -rf .venv
brew install python@3.12
./run.command
```

如果 `ddddocr` 装不上但程序能启动，登录时会明确提示：

> 验证码识别组件不可用（ddddocr / onnxruntime 未安装或加载失败）

不会静默失败。

---

## 五、数据在哪、怎么迁移

所有数据都在项目下的 `data/` 目录：

| 文件 | 内容 |
|---|---|
| `data/qiangke.db` | 账号、志愿、配置、日志、结果 |
| `data/secret.key` | 密码加密密钥 |

**Windows ↔ macOS 直接整个文件夹拷过去就能用**，数据库和密钥都是跨平台的。

> 注意：`secret.key` 和 `qiangke.db` 要一起拷，只拷 db 会导致密码解不开。

---

## 六、端口

默认 `127.0.0.1:8765`，被占用会自动往后找（8766、8767…），实际端口看终端第一行输出。

想指定端口：

```bash
PORT=9000 ./run.command
```

---

## 七、常见问题

**「无法打开，因为无法验证开发者」**

右键点 `run.command` → 选「打开」→ 再点「打开」。只需一次。

**「Operation not permitted」**

系统设置 → 隐私与安全性 → 完全磁盘访问权限，把「终端」加进去。

**端口能开但页面打不开**

确认终端里打印的是 `抢课面板已启动： http://127.0.0.1:8765`，用这个地址访问。别用 `https://`。

**证书警告**

学校站点是自签名证书，程序内部已关闭校验（`verify=False`），浏览器里如果直接访问会有警告，属于正常现象。

**关掉终端窗口会怎样**

服务会停止。想后台常驻可以用：

```bash
nohup ./run.command > qiangke.log 2>&1 &
```

（一般没必要，抢课的时候本来就要盯着。）

---

## 八、和 Windows 版的差异

| | Windows | macOS |
|---|---|---|
| 启动 | 双击 `run.bat` | 双击 `run.command`（需 chmod） |
| 依赖隔离 | 装到系统 Python | 自动用 `.venv` |
| 浏览器 | 手动打开 | 自动打开 |
| 数据目录 | `data/` | `data/`（相同） |
| 功能 | 完全一致 | 完全一致 |

界面字体栈里已经优先 `-apple-system` / `PingFang SC`，在 Mac 上会直接用系统字体，不用改样式。
