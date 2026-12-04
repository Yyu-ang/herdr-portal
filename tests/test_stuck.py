#!/usr/bin/env python3
"""Pi 判空转停滞 + TUI 标志的单元测试。

全部用假 Pi 脚本（stub）：不调真 Pi、不碰真 herdr 会话、不读真实状态目录。
跑法：python3 -m unittest discover -s tests
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "board") not in sys.path:
    sys.path.insert(0, str(ROOT / "board"))

import collect  # noqa: E402
import stuck_ai  # noqa: E402

STUB_SCRIPT = """#!/usr/bin/env python3
import os
import sys

count_path = os.environ.get("STUB_PI_COUNT")
if count_path:
    with open(count_path, "a", encoding="utf-8") as handle:
        handle.write("x")
print(os.environ.get(
    "STUB_PI_OUTPUT",
    '{"stuck": false, "kind": "not_stuck", "reason": ""}',
))
"""


def agent_item(**overrides) -> dict:
    data = {
        "kind": "agent",
        "pane_id": "wD:p1",
        "agent": "pi",
        "agent_label": "PI",
        "status": "idle",
        "status_label": "空闲",
        "quiet_seconds": 0,
        "quiet_since": time.time() - 60,
        "last_active": time.time() - 60,
        "last_output": "",
        "preview": "",
        "activity_title": "做点事",
        "activity_phase": "最近活动",
        "background_running": 0,
        "cwd": "",
    }
    data.update(overrides)
    return data


class StuckTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._env = mock.patch.dict(
            os.environ,
            {
                "HERDR_PORTAL_RUNTIME": str(self.root / "runtime"),
                "STUCK_PI_TIMEOUT": "30",
            },
        )
        self._env.start()
        self.addCleanup(self._env.stop)
        stuck_ai._verdict_cache = None
        # 假 Pi：可执行脚本，按 STUB_PI_OUTPUT 输出，每调一次在计数文件里记一笔。
        self.stub = self.root / "stub_pi.py"
        self.stub.write_text(STUB_SCRIPT, encoding="utf-8")
        self.stub.chmod(0o755)
        self.count_file = self.root / "pi_calls.txt"
        self._pi_env = mock.patch.dict(
            os.environ,
            {"PI_BIN": str(self.stub), "STUB_PI_COUNT": str(self.count_file)},
        )
        self._pi_env.start()
        self.addCleanup(self._pi_env.stop)

    def tearDown(self) -> None:
        self._tmp.cleanup()
        stuck_ai._verdict_cache = None

    def pi_calls(self) -> int:
        return len(self.count_file.read_text(encoding="utf-8")) if self.count_file.exists() else 0

    def with_rule(self, item: dict) -> dict:
        item["stuck_rule"] = collect.rule_suspect(item, time.time())
        return item

    # ---------- 规则筛 ----------

    def test_blocked_long_is_suspect(self) -> None:
        item = agent_item(status="blocked", quiet_seconds=700)
        rule = collect.rule_suspect(item, time.time())
        self.assertIsNotNone(rule)
        self.assertEqual(rule["kind"], "waiting_input")

    def test_blocked_short_is_not_suspect(self) -> None:
        self.assertIsNone(collect.rule_suspect(agent_item(status="blocked", quiet_seconds=60), time.time()))

    def test_working_silent_is_suspect(self) -> None:
        rule = collect.rule_suspect(agent_item(status="working", quiet_seconds=1000), time.time())
        self.assertIsNotNone(rule)
        self.assertEqual(rule["kind"], "idle_unfinished")

    def test_working_active_is_not_suspect(self) -> None:
        self.assertIsNone(collect.rule_suspect(agent_item(status="working", quiet_seconds=30), time.time()))

    def test_idle_with_error_tail_is_suspect(self) -> None:
        rule = collect.rule_suspect(
            agent_item(status="idle", last_output="Build finished\nError: something failed"),
            time.time(),
        )
        self.assertIsNotNone(rule)
        self.assertEqual(rule["kind"], "error")

    def test_idle_with_question_tail_is_suspect(self) -> None:
        rule = collect.rule_suspect(
            agent_item(status="idle", last_output="Do you want to continue? [y/n]"),
            time.time(),
        )
        self.assertIsNotNone(rule)
        self.assertEqual(rule["kind"], "waiting_input")

    def test_idle_clean_tail_is_not_suspect(self) -> None:
        self.assertIsNone(
            collect.rule_suspect(
                agent_item(status="idle", last_output="All done. Tests pass."),
                time.time(),
            )
        )

    def test_background_running_is_not_stuck(self) -> None:
        # 主 agent 已 idle，但子代理还在跑：是“未收尾”，不是空转。
        self.assertIsNone(
            collect.rule_suspect(
                agent_item(status="idle", quiet_seconds=5000, background_running=2),
                time.time(),
            )
        )

    def test_window_pane_is_not_suspect(self) -> None:
        item = agent_item(status="idle", quiet_seconds=5000)
        item["kind"] = "window"
        self.assertIsNone(collect.rule_suspect(item, time.time()))

    # ---------- Pi 命令与输出解析 ----------

    def test_build_pi_command_is_oneshot_and_toolless(self) -> None:
        cmd = stuck_ai.build_pi_command("判一下")
        self.assertEqual(cmd[:5], [str(self.stub), "--print", "--no-session", "--no-tools", "--no-approve"])
        self.assertEqual(cmd[-1], "判一下")

    def test_build_pi_command_with_model(self) -> None:
        with mock.patch.dict(os.environ, {"STUCK_PI_MODEL": "gpt-5.5", "STUCK_PI_PROVIDER": "openai"}):
            cmd = stuck_ai.build_pi_command("判一下")
        self.assertIn("--model", cmd)
        self.assertIn("gpt-5.5", cmd)
        self.assertIn("--provider", cmd)

    def test_parse_pi_output_valid(self) -> None:
        result = stuck_ai.parse_pi_output(
            '{"stuck": true, "kind": "error", "reason": "卡在报错上"}'
        )
        self.assertEqual(result, {"stuck": True, "kind": "error", "reason": "卡在报错上"})

    def test_parse_pi_output_with_surrounding_text(self) -> None:
        # Pi 偶尔在 JSON 前后加解释：能抠出来就算数。
        result = stuck_ai.parse_pi_output('结论如下：\n{"stuck": false, "kind": "not_stuck", "reason": ""}\n完毕')
        self.assertEqual(result["stuck"], False)

    def test_parse_pi_output_invalid_is_discarded(self) -> None:
        self.assertIsNone(stuck_ai.parse_pi_output("我觉得它卡住了，没有 JSON"))
        self.assertIsNone(stuck_ai.parse_pi_output('{"stuck": true, "kind": "whatever", "reason": "x"}'))
        self.assertIsNone(stuck_ai.parse_pi_output('{"stuck": "yes", "kind": "error", "reason": "x"}'))
        self.assertIsNone(stuck_ai.parse_pi_output(""))

    def test_run_pi_judge_missing_binary_degrades_silently(self) -> None:
        with mock.patch.dict(os.environ, {"PI_BIN": "/nonexistent/pi-xyz"}):
            self.assertIsNone(stuck_ai.run_pi_judge(agent_item()))

    def test_run_pi_judge_uses_stub(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"STUB_PI_OUTPUT": '{"stuck": true, "kind": "idle_unfinished", "reason": "停了没做完"}'},
        ):
            result = stuck_ai.run_pi_judge(agent_item())
        self.assertEqual(result["stuck"], True)
        self.assertEqual(result["kind"], "idle_unfinished")
        self.assertEqual(self.pi_calls(), 1)

    # ---------- 指纹 / 缓存 / 节流 ----------

    def test_fingerprint_changes_with_output(self) -> None:
        item = agent_item()
        same = stuck_ai.evidence_fingerprint(item)
        self.assertEqual(same, stuck_ai.evidence_fingerprint(agent_item()))
        changed = agent_item(last_output="新的输出")
        self.assertNotEqual(same, stuck_ai.evidence_fingerprint(changed))

    def test_judge_candidates_skips_fresh_fingerprint(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"STUB_PI_OUTPUT": '{"stuck": true, "kind": "error", "reason": "报错卡住"}'},
        ):
            item = self.with_rule(agent_item(status="blocked", quiet_seconds=700))
            self.assertEqual(stuck_ai.judge_candidates([item], time.time()), 1)
            self.assertEqual(self.pi_calls(), 1)
            # 内容没变：第二轮不再调 Pi。
            self.assertEqual(stuck_ai.judge_candidates([item], time.time()), 0)
            self.assertEqual(self.pi_calls(), 1)
            # 输出变了：重新判。
            item["last_output"] = "新的报错"
            self.assertEqual(stuck_ai.judge_candidates([item], time.time()), 1)
            self.assertEqual(self.pi_calls(), 2)

    def test_judge_candidates_drops_unparseable_output(self) -> None:
        with mock.patch.dict(os.environ, {"STUB_PI_OUTPUT": "就是卡住了"}):
            item = self.with_rule(agent_item(status="blocked", quiet_seconds=700))
            self.assertEqual(stuck_ai.judge_candidates([item], time.time()), 0)
            self.assertFalse(stuck_ai.stuck_path().exists())

    def test_judge_candidates_max_per_cycle(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"STUB_PI_OUTPUT": '{"stuck": false, "kind": "not_stuck", "reason": ""}'},
        ):
            items = [
                self.with_rule(agent_item(pane_id=f"wD:p{n}", status="blocked", quiet_seconds=700))
                for n in range(5)
            ]
            with mock.patch.object(stuck_ai, "STUCK_MAX_PER_CYCLE", 2):
                self.assertEqual(stuck_ai.judge_candidates(items, time.time()), 2)
            self.assertEqual(self.pi_calls(), 2)

    # ---------- 结论合并（TUI 读到的字段） ----------

    def test_merge_verdicts_stuck(self) -> None:
        now = time.time()
        item = self.with_rule(agent_item(status="blocked", quiet_seconds=700))
        stuck_ai.write_verdict(
            "wD:p1",
            {
                "stuck": True,
                "kind": "error",
                "reason": "报错卡住",
                "checked_at": now,
                "fingerprint": stuck_ai.evidence_fingerprint(item),
            },
        )
        stuck_ai.merge_verdicts([item], now)
        self.assertEqual(item["stuck_state"], "stuck")
        self.assertEqual(item["stuck_kind"], "error")
        self.assertEqual(item["stuck_reason"], "报错卡住")

    def test_merge_verdicts_pending_when_no_pi_yet(self) -> None:
        item = self.with_rule(agent_item(status="blocked", quiet_seconds=700))
        stuck_ai.merge_verdicts([item], time.time())
        self.assertEqual(item["stuck_state"], "pending")
        self.assertEqual(item["stuck_reason"], "等确认超 10 分钟")

    def test_merge_verdicts_expired_is_pending(self) -> None:
        now = time.time()
        item = self.with_rule(agent_item(status="blocked", quiet_seconds=700))
        stuck_ai.write_verdict(
            "wD:p1",
            {
                "stuck": True,
                "kind": "error",
                "reason": "旧结论",
                "checked_at": now - 10000,
                "fingerprint": stuck_ai.evidence_fingerprint(item),
            },
        )
        with mock.patch.object(stuck_ai, "STUCK_TTL_SECONDS", 900):
            stuck_ai.merge_verdicts([item], now)
        self.assertEqual(item["stuck_state"], "pending")

    def test_merge_verdicts_not_stuck_is_ok(self) -> None:
        now = time.time()
        item = self.with_rule(agent_item(status="blocked", quiet_seconds=700))
        stuck_ai.write_verdict(
            "wD:p1",
            {
                "stuck": False,
                "kind": "not_stuck",
                "reason": "",
                "checked_at": now,
                "fingerprint": stuck_ai.evidence_fingerprint(item),
            },
        )
        stuck_ai.merge_verdicts([item], now)
        self.assertEqual(item["stuck_state"], "ok")

    # ---------- TUI 标志 ----------

    def test_badge(self) -> None:
        stuck = agent_item()
        stuck["stuck_state"] = "stuck"
        stuck["stuck_reason"] = "报错卡住"
        text, kind = stuck_ai.badge(stuck)
        self.assertEqual(kind, "stuck")
        self.assertTrue(text.startswith("◉ 空转"))
        self.assertIn("报错卡住", text)

        pending = agent_item()
        pending["stuck_state"] = "pending"
        text, kind = stuck_ai.badge(pending)
        self.assertEqual((text, kind), ("◌ 待判", "pending"))

        ok = agent_item()
        ok["stuck_state"] = "ok"
        self.assertEqual(stuck_ai.badge(ok), ("", None))

    def test_judge_thread_writes_verdicts(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"STUB_PI_OUTPUT": '{"stuck": true, "kind": "idle_unfinished", "reason": "空转"}'},
        ):
            item = self.with_rule(agent_item(status="blocked", quiet_seconds=700))
            snapshot = {"ok": True, "items": [item]}
            thread = stuck_ai.start_judge_thread(lambda: snapshot, interval=0.05)
            try:
                deadline = time.time() + 10
                while time.time() < deadline and not stuck_ai.stuck_path().exists():
                    time.sleep(0.1)
                self.assertTrue(stuck_ai.stuck_path().exists())
                records = stuck_ai.read_verdicts()
                self.assertTrue(records["wD:p1"]["stuck"])
            finally:
                thread.stop()


if __name__ == "__main__":
    unittest.main()
