# Copyright (c) 2026 Eric Cooper.
"""POST /ask over the per-IP rate limit returns 429, not 500.

Runs the real limiter dependency with a zero-per-minute limit, so the first
request is already over. ``ask`` is stubbed to fail if it is reached, so
nothing here can make a paid API call."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from llm_cost_governor.fastapi_ext import make_enforce_ip_rate_limit
from llm_cost_governor.ratelimit import IPRateLimiter


@pytest.fixture
def client(monkeypatch):
    import api.main as main
    from rulebook import app_state
    from rulebook.config import settings

    def no_ask(**_kwargs):
        pytest.fail("a rate-limited request must not reach ask()")

    monkeypatch.setattr(settings, "demo_mode", False)
    monkeypatch.setattr(main, "ask", no_ask)
    monkeypatch.setattr(
        app_state,
        "_enforce_ip_rate_limit_impl",
        make_enforce_ip_rate_limit(IPRateLimiter(), cap_rpm=0, enabled=True),
    )
    # Report an unhandled exception as the 500 a real caller would get.
    return TestClient(main.app, raise_server_exceptions=False)


def test_ask_over_rate_limit_is_429(client):
    resp = client.post("/ask", json={"question": "What is a pick?"})

    assert resp.status_code == 429
    retry_after = int(resp.headers["Retry-After"])
    assert 1 <= retry_after <= 61
    body = resp.json()
    assert set(body) == {"detail"}
    assert "Too many requests" in body["detail"]
    assert f"{retry_after}s" in body["detail"]
