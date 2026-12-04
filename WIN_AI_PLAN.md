# herdr-portal-win: Windows TUI + AI 停滞检测改造计划

上游：`loofare/herdr-portal` v1.3.0，MIT，2026-11-18 更新，7★。
本仓库：`Yyu-ang/herdr-portal`（fork），分支 `win-tui`。

## 范围（2026-12-04 用户定）：只做 TUI，不要 Web

- 只做终端看板（`board/tui.py` + `board/collect.py` + `board/logutil.py`）。
- **不动**：`board/server.py`、`board/daemon.py`、`board/web/`、`scripts/open-web.sh`。
  Web 大屏及 `open-web` action 仍只在 macOS/Linux 上提供（manifest 里已用
  `platforms = ["macos", "linux"]` 显式限定），Windows 上不提供、不修、不测。
- 目标仍是两件事：1. Windows 可用（用户主力机 Windows + herdr TUI 0.9.3）；
  2. AI 判“停在半路”：不只看 idle/working/blocked，要读屏判断任务是否未完成。

## 上游已有的底子（不用重写）

- `board/collect.py`：`collect()` 聚合全部 workspace/tab/pane，状态 `blocked/working/idle/done/unknown`，
  已有 `background_running()`（主 agent 已 idle/done 但子代理还在跑）、`track_pane_activity()`（每秒采样
  pane 变化，记“静默多久”）、`cleanup_scan()`（按静默阈值筛可释放 pane）。
- `board/tui.py`：curses 看板，三列 waiting/running/ready，点卡片跳转、回车进会话。
- 数据主路走 herdr CLI（`HERDR_BIN_PATH` 环境变量指向正在运行的 herdr 二进制），
  Windows 上同样是这条路（底层是命名管道而不是 Unix socket，CLI 调用方式不变）。

## Windows TUI 方案（`win-tui` 分支已实现，见下节审计表）

- **curses**：Windows 标准库没有 curses。`board/tui.py` 改为有条件导入
  （`try: import curses / except ImportError: curses = None`），未装时启动即报错退出，
  提示 `py -m pip install windows-curses`；已装则行为与 macOS/Linux 一致。
  鼠标、256 色、按键处理本身已有 `try/except curses.error` 兜底，`windows-curses` 提供同名 API。
  前置条件（用户真机上装一次）：Python 3.9+（PATH 里是 `python`，不是 `python3`）+
  `py -m pip install windows-curses`。
- **启动**：新增 `scripts/open-board.ps1`（对应 `scripts/open-board.sh`），经
  `HERDR_BIN_PATH` 调 `herdr plugin pane open --entrypoint board-win`。
  manifest 规则：每个 action/pane 的 id 在插件内必须唯一，不能用同一个 id 写两套
  平台命令，所以 Windows 用独立 id：action `open-board-win`、pane `board-win`
 （pane 命令是 `["python", "board/tui.py"]`，Windows 的 Python 可执行文件就叫 `python`）。
  顶层 `platforms` 已加 `"windows"`；`open-board`/`board`/`open-web` 用条目级
  `platforms = ["macos", "linux"]` 限定，互不干扰。
- **按键绑定**：上游 `Ctrl+B A` 绑的是 `herdr-portal.open-board`。Windows 上要改绑
  `herdr-portal.open-board-win`（`~/.config/herdr/config.toml` 里 `[[keys.command]]`
  的 `command` 改成这个），否则按 `Ctrl+B A` 还是走 bash 版。
- **路径**：`logutil.runtime_dir()` Windows 下走 `%LOCALAPPDATA%\herdr-portal`；
  `collect._state_dir()`（静默计时/颜色/版本缓存）Windows 下走
  `%LOCALAPPDATA%\herdr-portal\cache`；都可用 `HERDR_PORTAL_RUNTIME` /
  `HERDR_PORTAL_STATE_DIR` 环境变量覆盖。`~/.local/state`、`~/.cache` 在 Windows 上不存在。
- **进程/终端检测**：`_process_table()`（`ps`）和 `bring_herdr_to_front()`
  （`open -a` / `osascript`）都是 macOS 专属，Windows 上直接短路返回空/False，
  不再尝试拉起不存在的命令；跳转会话本身走 herdr CLI，不受影响（只是跳过去后
  不再帮你把终端窗口带到前台，Windows 上 Herdr 终端本身已在前台）。
- **进程名**：`_foreground_summary()` 统一反斜杠、去 `.exe` 后缀、大小写不敏感比对，
  并把 `cmd` / `powershell` / `pwsh` 加进静止 shell 名单，否则 idle 的 PowerShell
  pane 认不出是静止 shell；`_is_portal_pane()`、`relative_home()` 同样做了分隔符归一。

## TUI 在 Windows 上的堵点审计（实查代码）

| 堵点 | 位置 | 处理 |
|---|---|---|
| `import curses` 无条件导入 | `board/tui.py:13` | 有条件导入 + 未装时报错提示安装 `windows-curses` |
| pane 命令 `python3` 在 Windows PATH 里一般不存在 | `herdr-plugin.toml` `[[panes]]` | Windows 用独立 pane `board-win`，命令 `["python", "board/tui.py"]` |
| action 用 `bash` 脚本 | `herdr-plugin.toml` `[[actions]]` | Windows 用独立 action `open-board-win`，命令走 `powershell -NoProfile -ExecutionPolicy Bypass -File scripts/open-board.ps1` |
| `platforms` 未声明 windows | `herdr-plugin.toml` | 顶层加 `"windows"`，其余条目显式限定 macOS/Linux |
| `signal.signal(SIGINT)` | `board/tui.py` `__main__` | Windows 只支持 SIGINT/SIGTERM/SIGBREAK，调用包 `try/except`，失败也不影响看板 |
| runtime 路径 `~/.local/state/herdr-portal` | `board/logutil.py` | Windows 走 `%LOCALAPPDATA%\herdr-portal` |
| cache 路径 `~/.cache/herdr-portal` | `board/collect.py` `_state_dir()` | Windows 走 `%LOCALAPPDATA%\herdr-portal\cache` |
| `ps -axo` 找终端 App | `board/collect.py` `_process_table()` | Windows 直接返回空表 |
| `open -a` / `osascript` 带终端到前台 | `board/collect.py` `bring_herdr_to_front()` | Windows 直接返回 False（静默降级） |
| 进程名 `C:\...\powershell.exe` 认不出 | `board/collect.py` `_foreground_summary()` | 统一分隔符、去 `.exe`、大小写不敏感，shell 名单加 cmd/powershell/pwsh |
| `~` 相对路径比对用 `/` | `board/collect.py` `relative_home()` | 先统一分隔符再比对 |
| 看板自身识别标记用 `/` | `board/collect.py` `_is_portal_pane()` | 命令行先统一分隔符再匹配 |
| 鼠标（`mousemask`） | `board/tui.py` `_enable_mouse()` | 已有 `try/except curses.error` 兜底，不支持时静默退回纯键盘 |
| `ESCDELAY` 环境变量 | `board/tui.py` `__main__` | ncurses/PDCurses 都认，无需改 |
| 数据主路 `HERDR_BIN_PATH` | `board/collect.py` `run_herdr()` | 不用改，herdr 注入的路径在 Windows 上同样可用 |

## AI 判“停在半路”设计（规则先行，AI 只判可疑项；TUI 内展示）

新状态 `stuck`，不替换原有五态，只在 TUI 里叠加一列/一标：

- 规则筛（零模型成本）：`blocked` 超阈值；`working` 但 pane 静默超阈值；`idle/done` 但尾部输出含
  提问/报错/未完成标记；主 agent idle/done 但 `background_running()` 显示子代理还在跑——后者不算 stuck，
  算“未收尾”，单独标。
- AI 判（只对筛出的可疑会话）：读 `pane read` 尾部 + `read_session_extra()` 的会话摘要，
  判三类：等你输入 / 出错卡住 / 任务未完但 agent 已停。输出一句话原因 + 建议动作（回消息/重跑/忽略），
  只读不自动发消息。
- 展示：TUI 加 `stuck` 列置顶（或在 waiting 列前），项目按 workspace 分组。

## 施工顺序（TUI-only）

1. ✅ Windows TUI 最小可用路径（本分支 `win-tui`）：curses 条件导入、ps1 启动、manifest 平台、
   路径回退、macOS 专属调用短路。——本机只做了 `py_compile` + 单元测试，见下节。
2. 再做 `stuck` 规则层 + `collect()` 透出 `stuck` 字段和原因，TUI 展示。
3. 再接 AI 判读（本地模型/用户指定的 agent，只读可疑会话尾部）。
4. 不做 Web 大屏、不做 daemon Windows 化（已出范围）。

## 验证

- 本机（Linux）已跑：`python3 -m py_compile board/*.py`、`python3 -m unittest discover -s tests`。
- **未在 Windows 上跑过，以下全部待用户 Windows 真机验证（herdr TUI 0.9.3）：**
  1. `py -m pip install windows-curses` 后，`herdr plugin link` 本仓库，`herdr server reload-config`，
     `Ctrl+B A`（已改绑 `herdr-portal.open-board-win`）能打开看板。
  2. 看板三列正常刷新；`Enter` 跳转、`Q` 退出、`N`/`s`/`E`/`X`/`M`/`U` 可用；鼠标点选可用或静默退回键盘。
  3. 颜色正常（Windows Terminal 下 256 色）；中文/宽字符列对齐正常。
  4. `%LOCALAPPDATA%\herdr-portal`、`%LOCALAPPDATA%\herdr-portal\cache` 正常生成文件。
  5. idle 的 PowerShell/cmd pane 在释放闲置里被识别为静止 shell；看板自身 pane 不被回收。
  6. `herdr plugin install Yyu-ang/herdr-portal`（GitHub 安装）路径是否跑通，或只用 `link`。

## 不做的事

- 不改 herdr 本体，不碰 agent 会话内容以外的文件；不自动向 agent 发消息、不自动关 pane。
- 不把上游的 macOS/Linux 路径改坏：平台分支用 `sys.platform == "win32"` / `os.name == "nt"` 隔离，
  macOS/Linux 走原代码；`board/server.py`、`board/daemon.py`、`board/web/` 一律不动。
