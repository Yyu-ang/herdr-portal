#!/usr/bin/env python3
"""Pi 判读层：判断哪个 agent 会话“空转停在半路”，结论只读进 TUI。

数据流（只读，绝不向 agent 发消息、不关 pane）::

    collect() 规则筛（零模型成本）
        → 可疑项 → Pi --print 一次性判读（后台线程，每 30s 最多 2 个）
        → 结论写 stuck.json（磁盘是 TUI / web 两个进程的唯一收敛点，
          与 colors.json 同一套做法）
        → collect() 每轮读 stuck.json，把结论合并进 item
        → tui.py 按 item.stuck_state 打红标

Pi 调用方式（实查 earendil-works/pi 官方文档
``packages/coding-agent/docs/cli.md``，2026-12-04，本机无 Pi，以文档为准）::

    pi --print --no-session --no-tools --no-approve "<提示词>"
    # -p/--print：跑一次提示词，把最终回答写到 stdout 后退出
    # --no-session：内存会话，不落盘（判读不污染用户的 Pi 会话）
    # --no-tools：全部内置工具禁用，Pi 只能读提示词里的文本，不能动机器
    # --no-approve：忽略项目信任配置，不加载项目本地资源
    # --model/--provider/--thinking：可选，走环境变量

stdin 必须接 DEVNULL：Pi 在 print 模式下会把管道 stdin 并进提示词，
stdin 敞开会一直等输入、看起来像挂住。找不到 Pi（FileNotFoundError、
超时、非零退出、输出解析失败）时一律静默降级：返回 None，规则筛结果
照常展示，看板不报错、不阻塞。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from logutil import note, runtime_dir  # noqa: E402 - 同目录模块

# Pi 判读结论的 kind：只允许这三个值，其余一律丢弃。
STUCK_KINDS = {
    "waiting_input": "等你输入",
    "error": "出错卡住",
    "idle_unfinished": "空转未完",
}

# 结论有效期：超过这个时间没复核，就当没判过（规则筛会重新把它排进判读队）。
STUCK_TTL_SECONDS = float(os.environ.get("STUCK_PI_TTL_SECONDS") or 900)
# 后台判读线程的扫描间隔；每轮最多判几个可疑项（Pi 一次调用几十秒很正常）。
STUCK_INTERVAL_SECONDS = float(os.environ.get("STUCK_PI_INTERVAL_SECONDS") or 30)
STUCK_MAX_PER_CYCLE = int(os.environ.get("STUCK_PI_MAX_PER_CYCLE") or 2)

_JUDGE_PROMPT = """你是代码 agent 会话的巡检员。只根据下面给出的会话快照判断：这个 agent 是不是已经停下来了、但任务还没做完（空转停在半路）。

会话快照：
{evidence}

只输出一个 JSON 对象，不要输出其他任何文字，不要用代码块包裹：
{{"stuck": true, "kind": "waiting_input", "reason": "一句话原因"}}
- stuck：true = 已停但任务未完；false = 正在正常干活、已正常完成、或只是在等用户（等用户本身不算空转，除非等了很久且任务明显没做完）。
- kind 只能是这三个值之一：waiting_input（停在等输入/确认）、error（停在报错上）、idle_unfinished（没报错也没提问，但任务明显没做完就停了）。
- reason：一句话，不超过 40 字，直接说卡在哪里。
"""


def pi_enabled() -> bool:
    return (os.environ.get("STUCK_PI_ENABLED") or "1").strip() not in {"", "0"}


def pi_bin() -> str:
    return (os.environ.get("PI_BIN") or "pi").strip() or "pi"


def pi_timeout() -> float:
    try:
        return float(os.environ.get("STUCK_PI_TIMEOUT") or 120)
    except ValueError:
        return 120.0


def build_pi_command(prompt: str) -> list[str] | None:
    """拼出一次 Pi 判读的完整命令行；Pi 被禁用时返回 None。"""
    if not pi_enabled():
        return None
    cmd = [
        pi_bin(),
        "--print",
        "--no-session",
        "--no-tools",
        "--no-approve",
    ]
    provider = (os.environ.get("STUCK_PI_PROVIDER") or "").strip()
    model = (os.environ.get("STUCK_PI_MODEL") or "").strip()
    if provider:
        cmd += ["--provider", provider]
    if model:
        cmd += ["--model", model]
    thinking = (os.environ.get("STUCK_PI_THINKING") or "").strip()
    if thinking:
        cmd += ["--thinking", thinking]
    cmd.append(prompt)
    return cmd


def build_evidence(item: dict[str, Any]) -> str:
    """给 Pi 的输入：只用看板已有的快照字段，不另读屏幕、不读全会话文件。"""
    quiet = int(item.get("quiet_seconds") or 0)
    lines = [
        f"agent：{item.get('agent_label') or item.get('agent') or '?'}",
        f"herdr 状态：{item.get('status') or '?'}（{item.get('status_label') or ''}）",
        f"静默：{quiet // 60} 分 {quiet % 60} 秒（终端内容无变化的时间）",
        f"当前阶段：{item.get('activity_phase') or ''}",
        f"执行标题：{item.get('activity_title') or ''}",
        f"规则筛触发原因：{(item.get('stuck_rule') or {}).get('reason') or '无'}",
        "最近输出（尾部，最多 2000 字）：",
        str(item.get("last_output") or item.get("preview") or "(无)")[:2000],
    ]
    return "\n".join(lines)


def evidence_fingerprint(item: dict[str, Any]) -> str:
    """内容指纹：同一 pane 内容没变就不重复调 Pi；输出变了才重新判。"""
    payload = "|".join(
        [
            str(item.get("pane_id") or ""),
            str(item.get("status") or ""),
            str(item.get("activity_title") or ""),
            str(item.get("last_output") or ""),
        ]
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)


def parse_pi_output(text: str) -> dict[str, Any] | None:
    """解析 Pi 的回答：只接受一个 JSON 对象，格式不对就丢弃（保留规则筛结果）。

    Pi 偶尔会在 JSON 前后加一句解释，所以先抠第一个 {...} 再解析；
    stuck 不是布尔值、kind 不在白名单、reason 不是字符串，一律作废。
    """
    if not text:
        return None
    match = _JSON_RE.search(text)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("stuck"), bool):
        return None
    kind = str(data.get("kind") or "")
    if data["stuck"]:
        if kind not in STUCK_KINDS:
            return None
    elif kind and kind not in STUCK_KINDS and kind != "not_stuck":
        return None
    reason = str(data.get("reason") or "").strip()[:120]
    return {
        "stuck": bool(data["stuck"]),
        "kind": kind if kind in STUCK_KINDS else None,
        "reason": reason,
    }


def run_pi_judge(item: dict[str, Any]) -> dict[str, Any] | None:
    """对一个可疑会话调一次 Pi；任何失败都返回 None（静默降级）。"""
    cmd = build_pi_command(_JUDGE_PROMPT.format(evidence=build_evidence(item)))
    if cmd is None:
        return None
    cwd = str(item.get("cwd") or "")
    try:
        completed = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,  # Pi 会把管道 stdin 并进提示词，敞开会假死
            capture_output=True,
            text=True,
            timeout=pi_timeout(),
            cwd=cwd if cwd and Path(cwd).is_dir() else None,
        )
    except FileNotFoundError:
        note("Pi 判读跳过：找不到 pi（PI_BIN 未配置或未安装）")
        return None
    except (OSError, subprocess.SubprocessError) as exc:
        note("Pi 判读失败", exc)
        return None
    if completed.returncode != 0:
        note(f"Pi 判读失败：exit {completed.returncode}：{(completed.stderr or '').strip()[:200]}")
        return None
    return parse_pi_output(completed.stdout or "")


# ---------- 结论存储（stuck.json，与 colors.json 同一套磁盘收敛做法） ----------

_verdict_cache: tuple[float, dict[str, dict[str, Any]]] | None = None
_verdict_lock = threading.RLock()


def stuck_path() -> Path:
    """Windows：%LOCALAPPDATA%/herdr-portal/stuck.json；
    macOS/Linux：~/.local/state/herdr-portal/stuck.json（即 runtime_dir）。"""
    return runtime_dir() / "stuck.json"


def read_verdicts() -> dict[str, dict[str, Any]]:
    """读 stuck.json；按 mtime 缓存，1Hz 的 collect() 不用每轮都读盘。"""
    global _verdict_cache
    path = stuck_path()
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return {}
    with _verdict_lock:
        if _verdict_cache is not None and _verdict_cache[0] == mtime:
            return _verdict_cache[1]
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            note(f"读取 Pi 判读缓存失败 {path}", exc)
            return {}
        records = (
            {str(k): v for k, v in raw.items() if isinstance(v, dict)}
            if isinstance(raw, dict)
            else {}
        )
        _verdict_cache = (mtime, records)
        return records


def write_verdict(pane_id: str, verdict: dict[str, Any]) -> None:
    """写一条结论：原子替换（先写 tmp 再 os.replace），TUI 读到一半也不会坏。"""
    path = stuck_path()
    with _verdict_lock:
        records = read_verdicts()
        records[str(pane_id)] = verdict
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
            _verdict_cache = (path.stat().st_mtime, records)
        except OSError as exc:
            note(f"写 Pi 判读缓存失败 {path}", exc)


def merge_verdicts(items: list[dict[str, Any]], now: float) -> None:
    """把 stuck.json 的结论合并进 item（collect() 每轮调用，只读不调 Pi）。

    每个 agent item 最终得到：
    - stuck_state: "stuck"（Pi 判空转）/ "pending"（规则筛出、Pi 还没判或判过期了）
      / "ok"（没问题，或 Pi 判了没 stuck）
    - stuck_kind / stuck_reason / stuck_since：展示用；pending 时 reason 来自规则筛。
    """
    verdicts = read_verdicts()
    for item in items:
        item["stuck_pi"] = None
        if item.get("kind") != "agent":
            item["stuck_state"] = "ok"
            item["stuck_kind"] = None
            item["stuck_reason"] = ""
            item["stuck_since"] = None
            continue
        rule = item.get("stuck_rule") or {}
        pane_id = str(item.get("pane_id") or "")
        verdict = verdicts.get(pane_id) if pane_id else None
        fresh = bool(
            verdict
            and isinstance(verdict.get("checked_at"), (int, float))
            and now - float(verdict["checked_at"]) < STUCK_TTL_SECONDS
            and verdict.get("fingerprint") == evidence_fingerprint(item)
        )
        if fresh and verdict.get("stuck"):
            item["stuck_state"] = "stuck"
            item["stuck_kind"] = verdict.get("kind")
            item["stuck_reason"] = str(verdict.get("reason") or "")
            item["stuck_since"] = verdict.get("checked_at")
            item["stuck_pi"] = verdict
        elif fresh:
            # Pi 新鲜结论就是“没 stuck”：ok，不是待判。
            item["stuck_state"] = "ok"
            item["stuck_kind"] = None
            item["stuck_reason"] = ""
            item["stuck_since"] = None
            item["stuck_pi"] = verdict
        elif rule:
            # 规则筛出了、Pi 还没判（或结论过期/内容变了）：标“待判”，绝不冒充 Pi 结论。
            item["stuck_state"] = "pending"
            item["stuck_kind"] = rule.get("kind")
            item["stuck_reason"] = str(rule.get("reason") or "")
            item["stuck_since"] = rule.get("since")
        else:
            item["stuck_state"] = "ok"
            item["stuck_kind"] = None
            item["stuck_reason"] = ""
            item["stuck_since"] = None


def judge_candidates(items: list[dict[str, Any]], now: float) -> int:
    """判一轮可疑项：只判规则筛出的、且没有新鲜同指纹结论的；返回实际调用 Pi 的次数。

    队内按规则触发时间排序（先触发的先判），每轮最多 STUCK_MAX_PER_CYCLE 个，
    其余的等下一轮——Pi 一次调用经常几十秒，不能让判读队拖垮看板。
    """
    verdicts = read_verdicts()
    todo: list[dict[str, Any]] = []
    for item in items:
        if item.get("kind") != "agent" or not item.get("stuck_rule"):
            continue
        pane_id = str(item.get("pane_id") or "")
        verdict = verdicts.get(pane_id) if pane_id else None
        if (
            verdict
            and isinstance(verdict.get("checked_at"), (int, float))
            and now - float(verdict["checked_at"]) < STUCK_TTL_SECONDS
            and verdict.get("fingerprint") == evidence_fingerprint(item)
        ):
            continue
        todo.append(item)
    todo.sort(key=lambda it: float((it.get("stuck_rule") or {}).get("since") or now))
    called = 0
    for item in todo[:STUCK_MAX_PER_CYCLE]:
        result = run_pi_judge(item)
        if result is None:
            continue  # Pi 不可用 / 解析失败：这次跳过，规则筛结果照常展示
        called += 1
        write_verdict(
            str(item.get("pane_id") or ""),
            {
                **result,
                "checked_at": now,
                "fingerprint": evidence_fingerprint(item),
                "rule_kind": (item.get("stuck_rule") or {}).get("kind"),
            },
        )
    return called


def badge(item: dict[str, Any]) -> tuple[str, str | None]:
    """TUI 卡片用的标志（纯函数，测试不用 curses）。

    返回 (文案, 样式键)：("◉ 空转 · 原因", "stuck") / ("◌ 待判", "pending") / ("", None)。
    """
    state = item.get("stuck_state")
    if state == "stuck":
        reason = str(item.get("stuck_reason") or "").strip()
        return (f"◉ 空转 · {reason}" if reason else "◉ 空转", "stuck")
    if state == "pending":
        return ("◌ 待判", "pending")
    return ("", None)


# ---------- 后台判读线程（只在 TUI 里启动，collect() 本身绝不调 Pi） ----------


class StuckJudgeThread:
    """每 STUCK_INTERVAL_SECONDS 扫一次最新快照，对可疑项调 Pi。

    判读跑在独立守护线程里：collect() 是 1Hz 的快照热路径，Pi 一次调用
    几十秒，放进去会把整屏卡住。线程只读快照、只写 stuck.json。
    """

    def __init__(
        self,
        get_snapshot: Callable[[], dict[str, Any] | None],
        interval: float = STUCK_INTERVAL_SECONDS,
    ) -> None:
        self._get_snapshot = get_snapshot
        self._interval = interval
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="portal-stuck-pi", daemon=True)

    def start(self) -> "StuckJudgeThread":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                snapshot = self._get_snapshot()
                if snapshot and snapshot.get("ok"):
                    judge_candidates(list(snapshot.get("items") or []), time.time())
            except Exception as exc:  # noqa: BLE001 - 判读线程死掉不能拖垮看板
                note("Pi 判读线程出错", exc)
            self._stop.wait(self._interval)


def start_judge_thread(
    get_snapshot: Callable[[], dict[str, Any] | None],
    interval: float = STUCK_INTERVAL_SECONDS,
) -> StuckJudgeThread:
    """在 TUI main() 里启动；Pi 不可用时线程照常空转（judge_candidates 直接返回 0）。"""
    return StuckJudgeThread(get_snapshot, interval).start()
