# Copyright (c) 2026 Eric Cooper.
"""The public join endpoints (#347): what the gate lets through, the rules,
the limits, the status cache, and the email alert.

Runs the real app with the gate on and no cookie. The join store is in memory.
"""

from __future__ import annotations

import json
import re
import threading
import time

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from rulebook import join_public
from rulebook import join_requests as jr

FORM = {"name": "Pat Lee", "email": "pat@example.org", "heard_about": "Tuesday pickup"}


class CountingStore(jr.MemoryJoinStore):
    """Counts full reads, and can be told to fail."""

    def __init__(self, *a, **k) -> None:
        super().__init__(*a, **k)
        self.lists = 0
        self.reads = 0
        self.fail = False
        self.delay = 0.0

    def list(self):
        self.lists += 1
        if self.fail:
            raise OSError("bucket unreachable")
        rows = super().list()
        time.sleep(self.delay)
        return rows

    def read_settings(self):
        self.reads += 1
        if self.fail:
            raise OSError("bucket unreachable")
        return super().read_settings()


@pytest.fixture
def store():
    return CountingStore()


@pytest.fixture
def client(monkeypatch, store):
    import api.main as main
    from rulebook.config import settings

    monkeypatch.setattr(settings, "demo_mode", True)
    monkeypatch.setattr(settings, "guardrails_enabled", False)
    monkeypatch.setattr(settings, "state_backend_kind", "local")
    monkeypatch.setattr(settings, "gcs_state_bucket", None)
    monkeypatch.setattr(settings, "invite_tokens_seed", {"tok_admin": "chief"})
    monkeypatch.setattr(settings, "initial_roles", {"tok_admin": "admin"})
    monkeypatch.setattr(settings, "smtp_user", None)
    monkeypatch.setattr(settings, "smtp_password", None)
    monkeypatch.setattr(main, "_join_store", lambda: store)
    monkeypatch.setattr(main, "available_domains", lambda: ["goaltimate"])
    monkeypatch.setattr(main, "log_audit", lambda **kw: None)
    _reset()
    yield TestClient(main.app, follow_redirects=False)
    _reset()


def _reset() -> None:
    join_public.submit_limiter.reset()
    join_public.status_limiter.reset()
    join_public.status_cache.clear()


def _set(store, mode: str, cap: int = 2) -> None:
    store.write_settings(jr.JoinSettings(mode=mode, pending_cap=cap).to_raw())


def _saved(store) -> list[dict]:
    return [r for r, _ in jr.MemoryJoinStore.list(store)]


def _xff(i: int) -> dict[str, str]:
    return {"X-Forwarded-For": f"203.0.113.{i}"}


# ── the gate ────────────────────────────────────────────────────────────────


def test_join_endpoints_are_public(client, store):
    _set(store, "open")
    assert client.get("/join/status").json() == {"open": True}
    assert client.post("/join", json=FORM).status_code == 202


@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", "/ask"),
        ("GET", "/meta"),
        ("GET", "/me"),
        ("GET", "/advanced/join-requests"),
        ("GET", "/advanced/join-settings"),
        ("GET", "/openapi.json"),
        ("GET", "/"),
        ("GET", "/join/"),
        ("GET", "/join/other"),
        ("GET", "/join/status/"),
        ("GET", "/joinx"),
        ("GET", "//join"),
        ("GET", "/join/%2e%2e/meta"),
    ],
)
def test_everything_else_stays_gated(client, store, method, path):
    _set(store, "open")
    assert client.request(method, path).status_code == 401


def test_an_unknown_cookie_still_reaches_the_form(client, store):
    _set(store, "open")
    client.cookies.set("guest_session", "tok_revoked")
    assert client.get("/join/status").json() == {"open": True}
    assert client.get("/meta").status_code == 401


# ── the welcome page ────────────────────────────────────────────────────────


def test_welcome_page_starts_as_invite_only(client, store):
    _set(store, "open")  # the script shows the form, so the page itself never changes
    resp = client.get("/")
    assert resp.status_code == 401
    assert '<p id="intro">This site is currently invite-only.</p>' in resp.text
    assert '<form id="join" hidden>' in resp.text
    assert '<div id="join-sent" tabindex="-1" hidden>' in resp.text


def test_form_fields_match_the_server_limits():
    page = join_public.WELCOME_HTML
    limits = {
        name: int(size)
        for name, size in re.findall(r'<(?:input|textarea) name="(\w+)"[^>]*maxlength="(\d+)"', page)
    }
    assert limits == {
        "name": jr.NAME_MAX,
        "email": jr.EMAIL_MAX,
        "heard_about": jr.HEARD_ABOUT_MAX,
    }


# ── submitting ──────────────────────────────────────────────────────────────


def test_submission_is_saved_as_a_pending_web_request(client, store):
    _set(store, "open")
    resp = client.post("/join", json=FORM)
    assert resp.json() == {"received": True}  # nothing else, and no id
    (r,) = _saved(store)
    assert {k: r[k] for k in FORM} == FORM
    assert (r["status"], r["source"], r["referred_by"]) == ("pending", "web", None)
    assert r["invite_token"] is None
    assert r["id"] not in resp.text


def test_client_cannot_set_source_or_status(client, store):
    _set(store, "open")
    extra = {
        "source": "referral",
        "referred_by": "chief",
        "status": "approved",
        "id": "jr_mine",
        "granted_role": "superuser",
    }
    assert client.post("/join", json={**FORM, **extra}).status_code == 202
    (r,) = _saved(store)
    assert (r["source"], r["referred_by"], r["status"]) == ("web", None, "pending")
    assert r["id"] != "jr_mine" and r["granted_role"] is None


def test_claiming_to_be_a_referral_does_not_open_referral_only(client, store):
    _set(store, "referral-only")
    assert client.post("/join", json={**FORM, "source": "referral"}).status_code == 403
    assert _saved(store) == []


@pytest.mark.parametrize("mode", [None, "closed", "referral-only"])
def test_closed_modes_refuse(client, store, mode):
    if mode:
        _set(store, mode)  # None = no settings saved yet
    assert client.get("/join/status").json() == {"open": False}
    assert client.post("/join", json=FORM).status_code == 403
    assert _saved(store) == []
    assert store.lists == 0  # closed whatever the count, so nothing is counted


def test_cap_closes_the_form_and_a_decision_reopens_it(client, store):
    _set(store, "open", cap=1)
    assert client.get("/join/status").json() == {"open": True}
    assert client.post("/join", json=FORM).status_code == 202
    assert client.get("/join/status").json() == {"open": False}  # not the cached answer
    assert client.post("/join", json=FORM).status_code == 403
    (r,) = _saved(store)

    client.cookies.set("guest_session", "tok_admin")
    assert client.post(f"/advanced/join-requests/{r['id']}/decline").status_code == 200
    client.cookies.clear()
    assert client.get("/join/status").json() == {"open": True}


def test_changing_the_switch_shows_at_once(client, store):
    assert client.get("/join/status").json() == {"open": False}
    client.cookies.set("guest_session", "tok_admin")
    body = {"mode": "open", "pending_cap": 2, "default_role": "beginner", "default_domains": ["goaltimate"]}
    assert client.put("/advanced/join-settings", json=body).status_code == 200
    client.cookies.clear()
    assert client.get("/join/status").json() == {"open": True}


def test_submissions_at_once_cannot_pass_the_cap(client, store):
    import api.main as main

    _set(store, "open", cap=1)
    store.delay = 0.05  # long enough for the others to count before this one saves
    all_ready = threading.Barrier(4)
    codes: list[int] = []

    def submit() -> None:
        all_ready.wait()
        try:
            main._save_join_request(main.JoinSubmission(**FORM))
            codes.append(202)
        except HTTPException as exc:
            codes.append(exc.status_code)

    threads = [threading.Thread(target=submit) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(codes) == [202, 403, 403, 403]
    assert len(_saved(store)) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"name": ""},
        {"name": "   "},
        {"name": "x" * (jr.NAME_MAX + 1)},
        {"email": "not-an-email"},
        {"email": "x" * jr.EMAIL_MAX + "@example.org"},
        {"heard_about": ""},
        {"heard_about": "x" * (jr.HEARD_ABOUT_MAX + 1)},
        {"name": None},
        {"name": ["a"]},
    ],
)
def test_invalid_fields_are_refused(client, store, change):
    _set(store, "open")
    resp = client.post("/join", json={**FORM, **change})
    assert resp.status_code == 422
    assert isinstance(resp.json()["detail"], str)  # the form shows this as is
    assert _saved(store) == []


@pytest.mark.parametrize("body", [b"", b"not json", b"[]", b'{"name": "Pat"}'])
def test_malformed_bodies_are_refused(client, store, body):
    _set(store, "open")
    assert client.post("/join", content=body).status_code == 422
    assert _saved(store) == []


def test_longest_valid_fields_fit_the_body_limit(client, store):
    _set(store, "open")
    form = {
        "name": "🥏" * jr.NAME_MAX,
        "email": "p" * (jr.EMAIL_MAX - len("@example.org")) + "@example.org",
        "heard_about": "🥏" * jr.HEARD_ABOUT_MAX,
    }
    # httpx writes UTF-8; json.dumps escapes each emoji as 12 bytes. Both must fit.
    assert client.post("/join", json=form).status_code == 202
    assert client.post("/join", content=json.dumps(form).encode()).status_code == 202


def test_large_body_is_refused(client, store):
    _set(store, "open")
    big = {**FORM, "heard_about": "x" * (join_public.MAX_BODY_BYTES + 1)}
    assert client.post("/join", json=big).status_code == 413

    def chunks():  # no Content-Length
        for _ in range(join_public.MAX_BODY_BYTES // 1024 + 2):
            yield b"x" * 1024

    assert client.post("/join", content=chunks()).status_code == 413
    assert _saved(store) == []


def test_storage_failure_is_a_plain_503_and_status_is_closed(client, store):
    _set(store, "open")
    store.fail = True
    resp = client.post("/join", json=FORM)
    assert resp.status_code == 503
    assert "bucket" not in resp.text
    assert client.get("/join/status").json() == {"open": False}


def test_no_state_bucket_means_closed(client, monkeypatch):
    import api.main as main

    def none():
        raise HTTPException(status_code=400, detail="requires gcs")

    monkeypatch.setattr(main, "_join_store", none)
    assert client.get("/join/status").json() == {"open": False}
    assert client.post("/join", json=FORM).status_code == 403


# ── limits (guardrails are off in every test here) ──────────────────────────


def test_submit_limit_per_address(client, store):
    _set(store, "open", cap=50)
    for _ in range(join_public.SUBMIT_PER_IP):
        assert client.post("/join", json=FORM, headers=_xff(1)).status_code == 202
    resp = client.post("/join", json=FORM, headers=_xff(1))
    assert resp.status_code == 429
    assert 1 <= int(resp.headers["Retry-After"]) <= 61
    assert client.post("/join", json=FORM, headers=_xff(2)).status_code == 202


def test_changing_the_address_does_not_get_around_the_total(client, store):
    _set(store, "open", cap=100)
    codes = [
        client.post("/join", json=FORM, headers=_xff(i)).status_code
        for i in range(join_public.SUBMIT_TOTAL + 5)
    ]
    assert codes == [202] * join_public.SUBMIT_TOTAL + [429] * 5
    assert len(_saved(store)) == join_public.SUBMIT_TOTAL


def test_invalid_submissions_count_toward_the_limit(client, store):
    _set(store, "open")
    for _ in range(join_public.SUBMIT_PER_IP):
        assert client.post("/join", content=b"nope").status_code == 422
    assert client.post("/join", json=FORM).status_code == 429


def test_limited_submission_reads_neither_storage_nor_body(client, store):
    _set(store, "open")
    for _ in range(join_public.SUBMIT_PER_IP):
        client.post("/join", content=b"nope")
    store.reads = store.lists = 0
    big = b"x" * (join_public.MAX_BODY_BYTES * 2)
    assert client.post("/join", content=big).status_code == 429  # not 413
    assert (store.reads, store.lists) == (0, 0)


def test_status_limit_is_separate_from_submitting(client, store):
    _set(store, "open")
    for _ in range(join_public.STATUS_PER_IP):
        assert client.get("/join/status").status_code == 200
    assert client.get("/join/status").status_code == 429
    assert client.post("/join", json=FORM).status_code == 202


def test_join_traffic_does_not_use_the_ask_limit(client, store):
    from rulebook import app_state

    app_state.ip_rate_limiter.reset()
    _set(store, "open")
    client.get("/join/status")
    client.post("/join", json=FORM)
    assert app_state.ip_rate_limiter._windows == {}


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_limiter_starts_over_each_minute_and_forgets_addresses():
    clock = Clock()
    lim = join_public.MinuteLimiter(per_ip=1, clock=clock)
    for i in range(500):
        lim.check(f"addr-{i}")
    with pytest.raises(HTTPException):
        lim.check("addr-0")
    clock.now += join_public.WINDOW_SECONDS
    lim.check("addr-0")
    assert len(lim._counts) == 1


def test_limiter_tracks_a_bounded_number_of_addresses():
    lim = join_public.MinuteLimiter(per_ip=1, max_keys=10, clock=Clock())
    for i in range(1000):
        lim.check(f"addr-{i}")
    assert len(lim._counts) == 10
    with pytest.raises(HTTPException):
        lim.check("addr-3")  # already tracked: still limited


def test_refused_calls_do_not_use_up_the_total():
    lim = join_public.MinuteLimiter(per_ip=1, total=2, clock=Clock())
    lim.check("a")
    for _ in range(5):
        with pytest.raises(HTTPException):
            lim.check("a")
    lim.check("b")


# ── the status cache ────────────────────────────────────────────────────────


def test_status_is_cached(client, store):
    _set(store, "open")
    for _ in range(10):
        assert client.get("/join/status").json() == {"open": True}
    assert store.lists == 1


def test_cache_expires():
    clock, loads = Clock(), []
    cache = join_public.StatusCache(ttl=15, clock=clock)

    def load() -> bool:
        loads.append(1)
        return True

    cache.get(load)
    clock.now += 14
    cache.get(load)
    assert len(loads) == 1
    clock.now += 2
    cache.get(load)
    assert len(loads) == 2


def test_a_failed_load_is_closed_and_cached():
    cache, calls = join_public.StatusCache(clock=Clock()), []

    def boom() -> bool:
        calls.append(1)
        raise OSError("down")

    assert cache.get(boom) is False
    assert cache.get(boom) is False
    assert len(calls) == 1


def test_an_answer_loaded_before_a_change_is_not_kept():
    cache = join_public.StatusCache(clock=Clock())

    def load_then_change() -> bool:
        cache.clear()
        return True

    cache.get(load_then_change)
    assert cache.get(lambda: False) is False


def test_others_get_the_old_answer_while_one_reloads():
    clock = Clock()
    cache = join_public.StatusCache(ttl=15, clock=clock)
    cache.get(lambda: True)
    clock.now += 20
    during: list[bool] = []

    def slow() -> bool:
        t = threading.Thread(target=lambda: during.append(cache.get(lambda: False)))
        t.start()
        t.join(timeout=5)
        return False

    assert cache.get(slow) is False
    assert during == [True]


# ── the email alert ─────────────────────────────────────────────────────────


def test_saved_request_sends_the_alert_with_the_new_count(client, store, monkeypatch):
    import api.main as main

    sent: list = []
    monkeypatch.setattr(main, "notify_join_request", lambda record, pending: sent.append((record, pending)))
    _set(store, "open", cap=2)
    client.post("/join", json=FORM)
    client.post("/join", json=FORM)
    client.post("/join", json=FORM)  # refused at the cap: no alert
    assert [p for _, p in sent] == [1, 2]
    assert sent[0][0]["name"] == FORM["name"]


def test_failed_email_does_not_fail_the_request(client, store, monkeypatch):
    from rulebook import notify
    from rulebook.config import settings

    timeouts: list = []

    def boom(host, port, timeout):
        timeouts.append(timeout)
        raise OSError("mail is down")

    monkeypatch.setattr(settings, "smtp_user", "sender@example.org")
    monkeypatch.setattr(settings, "smtp_password", "app-password")
    monkeypatch.setattr(notify.smtplib, "SMTP", boom)
    _set(store, "open")
    assert client.post("/join", json=FORM).status_code == 202
    assert len(_saved(store)) == 1
    assert timeouts == [notify.ALERT_TIMEOUT_SECONDS]
