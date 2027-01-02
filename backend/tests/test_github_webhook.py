"""GitHub webhook intake: ticket matching, retries, CI blockers and bad input.

All payloads are synthetic and nothing here talks to GitHub.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

URL = "/api/v1/webhooks/github"
REPO = "acme/widgets"


@pytest.fixture(autouse=True)
def no_prefix_setting(monkeypatch):
    monkeypatch.delenv("GITHUB_TICKET_PREFIXES", raising=False)


@pytest.fixture
def send(client):
    def _send(event, payload, delivery=None):
        headers = {"X-GitHub-Event": event}
        if delivery:
            headers["X-GitHub-Delivery"] = delivery
        return client.post(URL, json=payload, headers=headers)

    return _send


def push(message, branch="main", committer="dev"):
    return {
        "ref": f"refs/heads/{branch}",
        "repository": {"full_name": REPO},
        "commits": [{
            "id": "a" * 40, "message": message, "url": "https://example.test/c",
            "author": {"name": "Dev"}, "committer": {"username": committer},
        }],
    }


def pull(action="closed", title="Work", body=None, branch="topic", merged=True):
    return {
        "action": action,
        "repository": {"full_name": REPO},
        "pull_request": {
            "number": 900, "title": title, "body": body, "merged": merged,
            "html_url": "https://example.test/pull/900", "head": {"ref": branch},
        },
    }


def check(ticket, conclusion, name="tests", sha="sha-1", suite=1, minute=0):
    return {
        "action": "completed",
        "repository": {"full_name": REPO},
        "check_run": {
            "name": name, "conclusion": conclusion, "head_sha": sha,
            "html_url": f"https://example.test/runs/{suite}-{minute}",
            "started_at": f"2027-01-01T10:{minute:02d}:00Z",
            "check_suite": {"id": suite, "head_branch": f"feature/AB-{ticket}-x"},
        },
    }


def comments(board, ticket):
    return [r["body"] for r in board.rows("SELECT body FROM comments WHERE ticket_id = ?", ticket)]


def blockers(board, ticket, status="active"):
    return board.rows("SELECT * FROM blockers WHERE ticket_id = ? AND status = ?", ticket, status)


def metadata(board, ticket):
    return json.loads(board.ticket(ticket)["metadata"])


# --- which tickets a text refers to ---------------------------------------


@pytest.mark.parametrize("text", ["#42", "AB-42", "IDLI-042", "(#42)", "see AB-42.", "fix_AB-42_x"])
def test_ticket_references_link(send, board, text):
    board.add_ticket(id=42)
    assert send("push", push(text)).json()["tickets_matched"] == [42]


@pytest.mark.parametrize("text", [
    "Use SHA-42", "UTF-42", "GPT-42", "CVE-42-1234", "GH-42", "PR-42",
    "other/repo#42", "&#42;", "#42abc", "XAB-42Z",
])
def test_lookalikes_do_not_link(send, board, text):
    board.add_ticket(id=42)
    assert send("push", push(text)).json()["tickets_matched"] == []


def test_configured_prefixes_replace_the_built_in_guess(send, board, monkeypatch):
    board.add_ticket(id=42)
    monkeypatch.setenv("GITHUB_TICKET_PREFIXES", "ab, sha")
    assert send("push", push("IDLI-42")).json()["tickets_matched"] == []
    assert send("push", push("AB-42")).json()["tickets_matched"] == [42]
    assert send("push", push("SHA-42")).json()["tickets_matched"] == [42]
    assert send("push", push("#42")).json()["tickets_matched"] == [42]


@pytest.mark.parametrize("message", [
    "feat: new thing (#42)\n\nDetails", "Merge pull request #42 from acme/topic\n\nDetails",
])
def test_pr_number_added_by_github_is_not_a_ticket(send, board, message):
    board.add_ticket(id=42)
    assert send("push", push(message, committer="web-flow")).json()["tickets_matched"] == []


def test_ticket_in_a_squash_commit_still_links(send, board):
    board.add_ticket(id=7)
    result = send("push", push("fix: AB-7 thing (#42)", committer="web-flow")).json()
    assert result["tickets_matched"] == [7]


def test_reference_too_large_for_the_database_is_ignored(send, board):
    response = send("push", push("#" + "9" * 30))
    assert response.status_code == 200
    assert response.json()["tickets_matched"] == []


# --- merging a pull request -----------------------------------------------


@pytest.mark.parametrize("fields", [
    {"title": "AB-42 add login"}, {"branch": "feature/AB-42-login"},
    {"body": "Closes #42"}, {"body": "This fixes: AB-42"}, {"body": "RESOLVED #42"},
])
def test_merge_closes_the_ticket_it_was_for(send, board, fields):
    board.add_ticket(id=42, status="review")
    send("pull_request", pull(**fields))
    assert board.ticket(42)["status"] == "done"


@pytest.mark.parametrize("body", ["Related to #42", "Follow-up from AB-42", "prefixes #42"])
def test_merge_leaves_a_ticket_that_is_only_mentioned(send, board, body):
    board.add_ticket(id=42, status="in_progress")
    result = send("pull_request", pull(body=body)).json()
    assert result["tickets_matched"] == [42]
    assert board.ticket(42)["status"] == "in_progress"
    assert metadata(board, 42)["pr_status"] == "merged"
    assert "only mentioned" in comments(board, 42)[0]


def test_hidden_template_text_is_ignored(send, board):
    board.add_ticket(id=42, status="in_progress")
    result = send("pull_request", pull(body="<!-- e.g. Closes #42 -->")).json()
    assert result["tickets_matched"] == []
    assert board.ticket(42)["status"] == "in_progress"


# --- retries ---------------------------------------------------------------


def test_redelivery_is_applied_once(send, board):
    board.add_ticket(id=42)
    assert "duplicate" not in send("push", push("#42"), "d-1").json()
    again = send("push", push("#42"), "d-1")
    assert again.status_code == 200
    assert again.json()["duplicate"] is True
    assert len(comments(board, 42)) == 1
    send("push", push("#42"), "d-2")
    assert len(comments(board, 42)) == 2


def test_simultaneous_copies_are_applied_once(send, board):
    board.add_ticket(id=42)
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: send("push", push("#42"), "d-1"), range(8)))
    assert [r.status_code for r in results] == [200] * 8
    assert sum("duplicate" not in r.json() for r in results) == 1
    assert len(comments(board, 42)) == 1


def test_redelivered_merge_does_not_reclose_a_reopened_ticket(send, board):
    board.add_ticket(id=42, status="review")
    send("pull_request", pull(title="AB-42"), "d-1")
    board.conn.execute("UPDATE tickets SET status = 'in_progress' WHERE id = 42")
    send("pull_request", pull(title="AB-42"), "d-1")
    assert board.ticket(42)["status"] == "in_progress"


def test_failed_delivery_can_be_retried(send, board, monkeypatch):
    from app.routes import github

    board.add_ticket(id=42)

    async def boom(*args, **kwargs):
        raise RuntimeError("synthetic failure")

    with monkeypatch.context() as m:
        m.setattr(github, "log_activity", boom)
        assert send("push", push("#42"), "d-1").status_code == 500
    assert comments(board, 42) == []

    assert send("push", push("#42"), "d-1").json()["tickets_matched"] == [42]
    assert len(comments(board, 42)) == 1


def test_old_delivery_ids_are_forgotten(send, board):
    send("push", push("x"), "old")
    board.conn.execute("UPDATE github_deliveries SET received_at = datetime('now', '-31 days')")
    send("push", push("x"), "new")
    assert [r["delivery_id"] for r in board.rows("SELECT * FROM github_deliveries")] == ["new"]


# --- CI blockers -------------------------------------------------------------


def test_passing_check_resolves_its_own_blocker(send, board):
    t = board.add_ticket()
    human = board.conn.execute(
        "INSERT INTO blockers (ticket_id, reason) VALUES (?, 'Waiting for design')", (t,)
    ).lastrowid
    send("check_run", check(t, "failure"))
    assert len(blockers(board, t)) == 2
    assert metadata(board, t)["ci_status"] == "failure"

    send("check_run", check(t, "success", sha="sha-2", suite=2, minute=5))
    assert [b["id"] for b in blockers(board, t)] == [human]
    assert blockers(board, t, "resolved")[0]["resolved_at"]
    assert metadata(board, t)["ci_status"] == "success"


@pytest.mark.parametrize("conclusion", ["failure", "timed_out"])
def test_repeated_failure_keeps_one_blocker_with_the_latest_link(send, board, conclusion):
    t = board.add_ticket()
    for n in range(3):
        send("check_run", check(t, conclusion, sha=f"sha-{n}", suite=n + 1, minute=n))
    active = blockers(board, t)
    assert len(active) == 1
    assert "runs/3-2" in active[0]["reason"]


def test_failure_after_a_person_resolved_the_blocker_opens_a_new_one(send, board):
    t = board.add_ticket()
    send("check_run", check(t, "failure"))
    board.conn.execute("UPDATE blockers SET status = 'resolved'")
    send("check_run", check(t, "failure", sha="sha-2", suite=2, minute=1))
    assert len(blockers(board, t)) == 1


def test_another_check_passing_does_not_hide_a_failure(send, board):
    t = board.add_ticket()
    send("check_run", check(t, "failure", name="tests"))
    send("check_run", check(t, "success", name="lint", minute=1))
    assert len(blockers(board, t)) == 1
    assert metadata(board, t)["ci_status"] == "failure"
    assert metadata(board, t)["ci_check_name"] == "tests"


def test_same_job_name_in_another_workflow_does_not_clear_the_failure(send, board):
    t = board.add_ticket()
    send("check_run", check(t, "failure", suite=1))
    send("check_run", check(t, "success", suite=2, minute=1))  # same commit
    assert len(blockers(board, t)) == 1
    send("check_run", check(t, "success", suite=1, minute=2))  # re-run of the failed one
    assert blockers(board, t) == []


def test_blocker_shared_by_two_workflows_needs_both_to_pass(send, board):
    t = board.add_ticket()
    send("check_run", check(t, "failure", suite=1))
    send("check_run", check(t, "failure", suite=2))
    assert len(blockers(board, t)) == 1
    send("check_run", check(t, "success", suite=1, minute=1))
    assert len(blockers(board, t)) == 1
    send("check_run", check(t, "success", suite=2, minute=1))
    assert blockers(board, t) == []


def test_late_result_from_an_older_run_is_ignored(send, board):
    t = board.add_ticket()
    send("check_run", check(t, "success", sha="sha-2", suite=2, minute=5))
    result = send("check_run", check(t, "failure", sha="sha-1", suite=1, minute=0)).json()
    assert result["tickets_matched"] == [t]
    assert blockers(board, t) == []
    assert metadata(board, t)["ci_status"] == "success"


def test_same_check_in_another_repository_is_separate(send, board):
    t = board.add_ticket()
    send("check_run", check(t, "failure"))
    other = check(t, "success", sha="sha-9", suite=9, minute=9)
    other["repository"]["full_name"] = "acme/other"
    send("check_run", other)
    assert len(blockers(board, t)) == 1


@pytest.mark.parametrize("conclusion", ["neutral", "skipped", "cancelled"])
def test_inconclusive_check_changes_nothing(send, board, conclusion):
    t = board.add_ticket()
    send("check_run", check(t, "failure"))
    send("check_run", check(t, conclusion, minute=1))
    assert len(blockers(board, t)) == 1


# --- bad input -----------------------------------------------------------------


@pytest.mark.parametrize("body", [b"", b"{not json", b"payload=%7B%7D", b"[]", b"\xff\xfe"])
def test_malformed_body_is_a_client_error(client, body):
    response = client.post(URL, content=body, headers={"X-GitHub-Event": "push"})
    assert response.status_code == 400
    assert "application/json" in response.json()["detail"]


def test_null_fields_are_tolerated(send, board):
    payload = push("x")
    payload["commits"][0].update(author=None, committer=None, message=None)
    assert send("push", payload).status_code == 200
    run = check(1, "failure")
    run["check_run"]["check_suite"] = None
    assert send("check_run", run).status_code == 200
    pr = pull()
    pr["pull_request"]["head"] = None
    assert send("pull_request", pr).status_code == 200


def test_signature_is_checked_before_anything_is_recorded(client, board, monkeypatch):
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "test-secret")
    board.add_ticket(id=42)
    body = json.dumps(push("#42")).encode()
    good = "sha256=" + hmac.new(b"test-secret", body, hashlib.sha256).hexdigest()
    headers = {"X-GitHub-Event": "push", "X-GitHub-Delivery": "d-1"}

    assert client.post(URL, content=body, headers=headers).status_code == 401
    for bad in (b"sha256=00", "sha256=é".encode()):
        r = client.post(URL, content=body, headers={**headers, "X-Hub-Signature-256": bad})
        assert r.status_code == 401
    # A rejected request must not use up the delivery id.
    r = client.post(URL, content=body, headers={**headers, "X-Hub-Signature-256": good})
    assert r.json()["tickets_matched"] == [42]
