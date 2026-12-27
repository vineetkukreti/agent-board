import fcntl
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hooks import flush_daemon as daemon


class FlushTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.buffer = Path(directory) / "queue.jsonl"
        self.enterContext(patch.object(daemon, "BUFFER_FILE", self.buffer))
        self.request = self.enterContext(patch.object(daemon.urllib.request, "urlopen"))
        self.first = b'{"tool":"Read"}\n'
        self.buffer.write_bytes(self.first)

    def test_hook_can_append_during_delivery_and_second_consumer_skips(self):
        script = Path(daemon.__file__).with_name("track_tools.sh").read_text()
        script = script.replace("/tmp/agent-board-tool-buffer.jsonl", str(self.buffer))

        def deliver(request, timeout):
            daemon.flush_once("test")
            subprocess.run(
                ["bash", "-c", script], check=True, timeout=5,
                input=json.dumps({"tool_name": "Edit", "tool_input": {"new_string": "x"}}),
                text=True,
            )
            return io.BytesIO(b'{"logged":1}')

        self.request.side_effect = deliver
        daemon.flush_once("test")
        self.request.assert_called_once()
        self.assertEqual(json.loads(self.buffer.read_bytes())["tool"], "Edit")
        self.request.side_effect = None
        self.request.return_value = io.BytesIO(b'{"logged":1}')
        daemon.flush_once("test")
        self.assertEqual(self.buffer.read_bytes(), b"")

    def test_partial_ack_and_timeout_keep_entire_queue(self):
        original = self.first * 2
        self.buffer.write_bytes(original)
        self.request.side_effect = [io.BytesIO(b'{"logged":1}'), TimeoutError()]
        for _ in range(2):
            daemon.flush_once("test")
            self.assertEqual(self.buffer.read_bytes(), original)

    def test_external_replacement_is_not_truncated(self):
        def deliver(request, timeout):
            self.buffer.write_bytes(b'{"tool":"Write"}\n')
            return io.BytesIO(b'{"logged":1}')

        self.request.side_effect = deliver
        daemon.flush_once("test")
        self.assertEqual(self.buffer.read_bytes(), b'{"tool":"Write"}\n')

    def test_replacement_holds_writer_lock_and_failure_keeps_original(self):
        def fail_replace(source, destination):
            with open(str(self.buffer) + ".lock", "a") as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            raise OSError("disk full")

        self.request.return_value = io.BytesIO(b'{"logged":1}')
        with patch.object(daemon.os, "replace", side_effect=fail_replace):
            with self.assertRaisesRegex(OSError, "disk full"):
                daemon.flush_once("test")
        self.assertEqual(self.buffer.read_bytes(), self.first)
