"""Nothing in the repository looks like a credential, and the scan would notice if it did."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

import secret_scan  # noqa: E402

# Built at run time so this file passes the scan it tests.
FAKE_KEY = "aB3" * 14 + "x"


def test_repository_has_no_credentials():
    assert secret_scan.scan_repo() == []


@pytest.mark.parametrize("line", [
    f'HOOK_API_KEY = "{FAKE_KEY}"',
    f'HOOK_API_KEY="{FAKE_KEY}"',
    f'  "AGENT_BOARD_API_KEY": "{FAKE_KEY}",',
    f"SESSION_SECRET={FAKE_KEY}",
    f'curl -H "Authorization: Bearer {FAKE_KEY}"',
    "x = 'sk-" + "ant-" + "a1" * 15 + "'",
    "gh" + "p_" + "a1B2" * 9,
    "AK" + "IA" + "ABCD1234" * 2,
    "-----BEGIN OPENSSH " + "PRIVATE KEY-----",
])
def test_flags_credentials(line):
    assert [n for n, _ in secret_scan.scan_text("a.py", f"ok\n{line}\n")] == [2]


@pytest.mark.parametrize("line", [
    "api_key = os.environ.get('AGENT_BOARD_API_KEY')",
    "SESSION_SECRET=change-me-to-a-random-secret",
    "raw_key = generate_api_key()",
    '"integrity": "sha512-' + FAKE_KEY + '"',
    f'KEY = "{FAKE_KEY}"  # secret-scan: allow',
])
def test_ignores_ordinary_lines(line):
    assert secret_scan.scan_text("a.py", line) == []


def test_agent_keys_file_may_only_hold_placeholders():
    def scan(keys):
        return secret_scan.scan_text(secret_scan.KEYS_FILE, json.dumps(keys, indent=2))

    assert scan({"arjun": "replace-with-local-agent-api-key"}) == []
    assert scan({"arjun": "replace-with-local-agent-api-key", "rahul": "short"})


def test_staged_scan_reads_the_index_not_the_working_copy(tmp_path):
    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init")
    leaky = tmp_path / "config.py"
    leaky.write_text(f'API_KEY = "{FAKE_KEY}"\n')
    git("add", "config.py")
    leaky.write_text("API_KEY = None\n")

    findings = secret_scan.scan_repo(tmp_path, staged=True)
    assert len(findings) == 1 and findings[0].startswith("config.py:1:")
    assert FAKE_KEY not in findings[0]
    assert secret_scan.scan_repo(tmp_path) == []
