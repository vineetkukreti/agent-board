"""The server is only reachable from this machine unless someone chooses otherwise."""

import pytest

import run


@pytest.mark.parametrize("env, expected", [
    ({}, "127.0.0.1"),
    ({"BIND_HOST": ""}, "127.0.0.1"),
    ({"BIND_HOST": "0.0.0.0"}, "0.0.0.0"),
    ({"RENDER": "true"}, "0.0.0.0"),
    ({"RENDER": "true", "BIND_HOST": "127.0.0.1"}, "127.0.0.1"),
])
def test_bind_host(monkeypatch, env, expected):
    for name in ("BIND_HOST", "RENDER"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert run.bind_host() == expected
