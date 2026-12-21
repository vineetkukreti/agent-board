"""API tests: every path that changes ticket status must honour the state machine."""
from tests.conftest import db_row


# --- lifecycle endpoints ----------------------------------------------------

def test_happy_path_todo_to_done(client, make_ticket):
    t = make_ticket()
    for action, expected in [("start", "in_progress"), ("review", "review"), ("done", "done")]:
        r = client.post(f"/api/v1/tickets/{t['id']}/{action}")
        assert r.status_code == 200, r.text
        assert r.json()["status"] == expected


def test_done_sets_real_closed_at_timestamp(client, make_ticket):
    """Regression: closed_at was stored as the literal string "datetime('now')"."""
    t = make_ticket()
    client.post(f"/api/v1/tickets/{t['id']}/start")
    client.post(f"/api/v1/tickets/{t['id']}/done")
    closed = db_row(t["id"])["closed_at"]
    assert closed and closed[:2] == "20" and "datetime" not in closed


def test_cannot_complete_from_todo(client, make_ticket):
    t = make_ticket()
    r = client.post(f"/api/v1/tickets/{t['id']}/done")
    assert r.status_code == 422
    assert db_row(t["id"])["status"] == "todo"


def test_done_twice_rejected(client, make_ticket):
    t = make_ticket()
    client.post(f"/api/v1/tickets/{t['id']}/start")
    assert client.post(f"/api/v1/tickets/{t['id']}/done").status_code == 200
    assert client.post(f"/api/v1/tickets/{t['id']}/done").status_code == 422


def test_block_and_unblock(client, make_ticket):
    t = make_ticket()
    client.post(f"/api/v1/tickets/{t['id']}/start")
    r = client.post(f"/api/v1/tickets/{t['id']}/block", json={"reason": "waiting on API"})
    assert r.status_code == 200, r.text
    assert client.post(f"/api/v1/tickets/{t['id']}/done").status_code == 422
    assert client.post(f"/api/v1/tickets/{t['id']}/unblock").json()["status"] == "in_progress"


def test_missing_ticket_404(client):
    assert client.post("/api/v1/tickets/999999/start").status_code == 404


def test_requires_auth(client, make_ticket):
    t = make_ticket()
    r = client.post(f"/api/v1/tickets/{t['id']}/start", headers={"Authorization": ""})
    assert r.status_code == 401


# --- PUT bypass (previously unchecked) ----------------------------------------

def test_put_cannot_skip_to_done(client, make_ticket):
    t = make_ticket()
    r = client.put(f"/api/v1/tickets/{t['id']}", json={"status": "done"})
    assert r.status_code == 422
    assert db_row(t["id"])["status"] == "todo"


def test_put_cannot_reopen_done(client, make_ticket):
    t = make_ticket()
    client.post(f"/api/v1/tickets/{t['id']}/start")
    client.post(f"/api/v1/tickets/{t['id']}/done")
    r = client.put(f"/api/v1/tickets/{t['id']}", json={"status": "todo"})
    assert r.status_code == 422
    assert db_row(t["id"])["status"] == "done"


def test_put_legal_transition_and_same_status(client, make_ticket):
    t = make_ticket()
    assert client.put(f"/api/v1/tickets/{t['id']}", json={"status": "in_progress"}).status_code == 200
    r = client.put(f"/api/v1/tickets/{t['id']}", json={"status": "in_progress", "title": "renamed"})
    assert r.status_code == 200
    row = db_row(t["id"])
    assert (row["status"], row["title"]) == ("in_progress", "renamed")


def test_put_invalid_status(client, make_ticket):
    t = make_ticket()
    assert client.put(f"/api/v1/tickets/{t['id']}", json={"status": "shipped"}).status_code == 422


# --- bulk bypass (previously unchecked) ---------------------------------------

def test_bulk_is_all_or_nothing(client, make_ticket):
    ok = make_ticket()
    client.post(f"/api/v1/tickets/{ok['id']}/start")
    bad = make_ticket()  # todo -> done is illegal
    r = client.post("/api/v1/tickets/bulk/status",
                    json={"ticket_ids": [ok["id"], bad["id"]], "status": "done"})
    assert r.status_code == 422
    assert f"#{bad['id']}" in r.json()["detail"]
    assert db_row(ok["id"])["status"] == "in_progress"
    assert db_row(bad["id"])["status"] == "todo"


def test_bulk_legal_sets_closed_at(client, make_ticket):
    a, b = make_ticket(), make_ticket()
    for t in (a, b):
        client.post(f"/api/v1/tickets/{t['id']}/start")
    r = client.post("/api/v1/tickets/bulk/status",
                    json={"ticket_ids": [a["id"], b["id"], a["id"]], "status": "done"})
    assert r.status_code == 200, r.text
    assert r.json()["updated"] == 2
    for t in (a, b):
        row = db_row(t["id"])
        assert row["status"] == "done" and row["closed_at"]


def test_bulk_missing_ticket_rejected(client, make_ticket):
    t = make_ticket()
    r = client.post("/api/v1/tickets/bulk/status",
                    json={"ticket_ids": [t["id"], 999999], "status": "cancelled"})
    assert r.status_code == 422
    assert db_row(t["id"])["status"] == "todo"
