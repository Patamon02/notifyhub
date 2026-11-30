import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

from notifyhub import sanitize


class CleanTests(unittest.TestCase):
    def test_replaces_lone_surrogates_so_utf8_encoding_succeeds(self):
        value = sanitize.clean({"title": "bad \udc80 char", "rows": ["a\udcaa", ("b\udcaf",)]})
        json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.assertEqual(value["title"], "bad ? char")
        self.assertEqual(value["rows"], ["a?", ("b?",)])

    def test_keeps_ordinary_text_and_other_types(self):
        payload = {"text": "会话列表 ✅", "count": 3, "ok": True, "empty": None}
        self.assertEqual(sanitize.clean(payload), payload)


class _Stream:
    def __init__(self, tty=False, reconfigurable=True):
        self.tty = tty
        self.reconfigurable = reconfigurable
        self.calls = []

    def isatty(self):
        return self.tty

    def reconfigure(self, **kwargs):
        if not self.reconfigurable:
            raise ValueError("stream is detached")
        self.calls.append(kwargs)


class StdioEncodingTests(unittest.TestCase):
    def _patched(self, stdin, stdout, stderr):
        stack = ExitStack()
        stack.enter_context(mock.patch.object(sys, "stdin", stdin))
        stack.enter_context(mock.patch.object(sys, "stdout", stdout))
        stack.enter_context(mock.patch.object(sys, "stderr", stderr))
        return stack

    def test_piped_streams_switch_to_utf8(self):
        stdin, stdout, stderr = _Stream(), _Stream(), _Stream()
        with self._patched(stdin, stdout, stderr):
            sanitize.ensure_utf8_stdio()
        expected = [{"encoding": "utf-8", "errors": "replace"}]
        self.assertEqual((stdin.calls, stdout.calls, stderr.calls), (expected, expected, expected))

    def test_interactive_console_is_kept(self):
        console = _Stream(tty=True)
        with self._patched(console, console, console):
            sanitize.ensure_utf8_stdio()
        self.assertEqual(console.calls, [])

    def test_stream_without_reconfigure_is_skipped(self):
        piped = _Stream(reconfigurable=False)
        with self._patched(piped, piped, piped):
            sanitize.ensure_utf8_stdio()
        self.assertEqual(piped.calls, [])


class StdinRegressionTests(unittest.TestCase):
    """UTF-8 payload bytes must be read as UTF-8, not the Windows locale codec."""

    def test_hook_payload_is_read_as_utf8(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temp:
            config_path = Path(temp) / "config.json"
            config_path.write_text(json.dumps({
                "state_path": str(Path(temp) / "state.json"),
                "log_path": str(Path(temp) / "notifyhub.log"),
                "channels": {"feishu": {"enabled": False}, "feishu_app": {"enabled": False},
                             "imessage": {"enabled": False}},
            }), encoding="utf-8")
            payload = {
                "hook_event_name": "Stop",
                "session_id": "session-test",
                "cwd": str(Path(temp) / "项目"),
                "last_assistant_message": "你好，世界。这是中文测试。",
                "model": "deepseek-v4",
            }
            process = subprocess.run(
                [sys.executable, str(root / "scripts" / "notifyhub.py"),
                 "--config", str(config_path), "preview", "dsh"],
                input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                capture_output=True,
                env={**os.environ, "PYTHONPATH": str(root / "scripts"), "PYTHONIOENCODING": "gbk:surrogateescape"},
                timeout=60,
            )
        self.assertEqual(process.returncode, 0, process.stderr.decode("utf-8", "replace"))
        self.assertIn("你好，世界。这是中文测试。", process.stdout.decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
