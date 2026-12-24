"""Every API call the frontend makes must reach a backend route."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

API_DIR = Path(__file__).parents[2] / "frontend" / "src" / "api"
CALL = re.compile(r"axiosInstance\.(get|post|put|delete)\(\s*[`']([^`']+)")


def frontend_calls():
    calls = set()
    for file in API_DIR.glob("*.js"):
        for method, url in CALL.findall(file.read_text()):
            url = re.sub(r"\$\{[^}]+\}", "1", url)
            if method == "get" and not url.endswith("/"):
                url += "/"  # axiosInstance.js does this to every GET
            calls.add((method, url))
    return sorted(calls)


def test_calls_are_found():
    assert len(frontend_calls()) > 50


@pytest.mark.parametrize("method, url", frontend_calls())
def test_call_reaches_a_route(client, method, url):
    response = client.request(method, f"/api/v1{url}", follow_redirects=False)
    assert response.status_code != 405, f"wrong method: {response.text}"
    # A missing record has its own message; these bodies mean no route matched.
    assert response.text not in ("Not Found", '{"detail":"Not Found"}')


@pytest.mark.parametrize("path", ["/tickets", "/tickets/", "/tracking/overview", "/tracking/overview/"])
def test_both_slash_forms_work_without_a_redirect(client, board, path):
    assert client.get(f"/api/v1{path}", follow_redirects=False).status_code == 200


def test_health_check_still_works(client):
    assert client.get("/api/health").json()["status"] == "ok"
