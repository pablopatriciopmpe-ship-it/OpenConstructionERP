"""Hard USD cap on paid AI calls (Evolux pilot): reservation, settlement, concurrency, fail-closed.

No network: every request goes through ``httpx.MockTransport``; the guard wraps ``send`` so it sees the
same URL/body a real call would carry.
"""

from __future__ import annotations

import asyncio
import json
import multiprocessing as mp
from decimal import Decimal

import httpx
import pytest

from app.core.ai import spend_guard as sg

ANTHROPIC = "https://api.anthropic.com/v1/messages"


def _ok(t_in: int = 1000, t_out: int = 500):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"content": [{"type": "text", "text": "ok"}], "usage": {"input_tokens": t_in, "output_tokens": t_out}},
        )

    return handler


def _body(model="claude-sonnet-4-6", max_tokens=1000, prompt="x" * 300):
    return {"model": model, "max_tokens": max_tokens, "messages": [{"role": "user", "content": prompt}]}


@pytest.fixture()
def guard(tmp_path, monkeypatch):
    orig_async, orig_sync = httpx.AsyncClient.send, httpx.Client.send
    monkeypatch.setenv(sg.ENV_LEDGER, str(tmp_path / "ledger.json"))
    monkeypatch.setenv(sg.ENV_CAP, "5")
    sg._INSTALLED = False
    assert sg.install_spend_guard() is True
    yield tmp_path / "ledger.json"
    sg._uninstall_for_tests(orig_async, orig_sync)


def _post(handler, url=ANTHROPIC, body=None):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await c.post(url, json=body or _body())

    return asyncio.run(run())


def test_guard_is_off_without_a_cap(monkeypatch, tmp_path):
    monkeypatch.delenv(sg.ENV_CAP, raising=False)
    monkeypatch.setenv(sg.ENV_LEDGER, str(tmp_path / "l.json"))
    sg._INSTALLED = False
    assert sg.install_spend_guard() is False
    assert not (tmp_path / "l.json").exists()


def test_real_cost_comes_from_usage_not_from_the_reservation(guard):
    assert _post(_ok(1000, 500)).status_code == 200
    snap = sg.snapshot()
    # Sonnet: 1000 x $3/M + 500 x $15/M = $0.0105, nothing left reserved
    assert Decimal(snap["spent_usd"]) == Decimal("0.010500")
    assert Decimal(snap["reserved_usd"]) == 0
    assert snap["calls"] == 1 and snap["recent"][0]["tokens_out"] == 500


def test_call_that_would_pass_the_cap_is_refused_and_never_sent(guard, monkeypatch):
    monkeypatch.setenv(sg.ENV_CAP, "0.01")  # worst case of the call below is ~ $0.016
    sent = []

    def handler(request):
        sent.append(1)
        return _ok()(request)

    with pytest.raises(sg.AISpendCapExceeded):
        _post(handler, body=_body(max_tokens=1000))
    assert sent == []
    assert sg.snapshot()["blocked"] == 1


def test_non_paid_hosts_are_not_counted(guard):
    r = _post(lambda req: httpx.Response(200, json={"ok": 1}), url="http://127.0.0.1:11434/api/chat")
    assert r.status_code == 200
    assert sg.snapshot()["calls"] == 0


def test_provider_error_is_not_billed_but_a_timeout_after_sending_is(guard):
    assert _post(lambda req: httpx.Response(429, json={"error": "rate"})).status_code == 429
    assert Decimal(sg.snapshot()["spent_usd"]) == 0 and Decimal(sg.snapshot()["reserved_usd"]) == 0

    def boom(req):
        raise httpx.ReadTimeout("slow", request=req)

    with pytest.raises(httpx.ReadTimeout):
        _post(boom)
    assert Decimal(sg.snapshot()["spent_usd"]) > 0  # ambiguous: worst case stays charged

    def refused(req):
        raise httpx.ConnectError("down", request=req)

    before = sg.snapshot()["spent_usd"]
    with pytest.raises(httpx.ConnectError):
        _post(refused)
    assert sg.snapshot()["spent_usd"] == before  # never reached the provider: released


def test_images_count_flat_and_unknown_models_use_the_top_price():
    big_b64 = "A" * 4_000_000
    img = {"model": "claude-sonnet-4-6", "max_tokens": 10, "messages": [{"role": "user", "content": [
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": big_b64}}]}]}
    est = sg.estimate_request(httpx.Request("POST", ANTHROPIC, json=img))
    assert est.worst_usd < Decimal("0.05")  # 8k flat tokens, not 1.3M
    assert sg.price_for("some-new-model") == sg.UNKNOWN_PRICE
    assert sg.price_for("claude-sonnet-4-6") == (Decimal("3"), Decimal("15"))
    assert sg.price_for("gemini-2.5-flash-lite")[0] == Decimal("0.3")


def test_invalid_cap_and_corrupted_ledger_fail_closed(guard, monkeypatch):
    guard.write_text("{not json")
    with pytest.raises(sg.AISpendCapExceeded):
        _post(_ok())
    guard.unlink()
    monkeypatch.setenv(sg.ENV_CAP, "abc")
    assert sg.configured_cap() == 0
    with pytest.raises(sg.AISpendCapExceeded):
        _post(_ok())


def test_concurrent_calls_never_pass_the_cap(guard, monkeypatch):
    monkeypatch.setenv(sg.ENV_CAP, "0.20")
    sent = []

    def handler(request):
        sent.append(1)
        return _ok(100, 2000)(request)  # real cost $0.0303 per call (usage never exceeds what was sent)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await asyncio.gather(
                *[c.post(ANTHROPIC, json=_body(max_tokens=2000)) for _ in range(60)], return_exceptions=True
            )

    results = asyncio.run(run())
    ok = [r for r in results if isinstance(r, httpx.Response)]
    refused = [r for r in results if isinstance(r, sg.AISpendCapExceeded)]
    snap = sg.snapshot()
    assert len(ok) == len(sent) and len(ok) + len(refused) == 60 and refused
    assert Decimal(snap["spent_usd"]) + Decimal(snap["reserved_usd"]) <= Decimal("0.20")


def _worker(args):
    ledger, n = args
    import os

    os.environ[sg.ENV_LEDGER] = ledger
    os.environ[sg.ENV_CAP] = "0.30"
    sg._INSTALLED = False
    sg.install_spend_guard()
    done = refused = 0
    with httpx.Client(transport=httpx.MockTransport(_ok(100, 2000))) as c:
        for _ in range(n):
            try:
                c.post(ANTHROPIC, json=_body(max_tokens=2000))
                done += 1
            except sg.AISpendCapExceeded:
                refused += 1
    return done, refused


def test_several_processes_share_one_cap(tmp_path, monkeypatch):
    ledger = str(tmp_path / "shared.json")
    with mp.get_context("spawn").Pool(4) as pool:
        out = pool.map(_worker, [(ledger, 20)] * 4)
    done, refused = sum(o[0] for o in out), sum(o[1] for o in out)
    assert done + refused == 80 and refused > 0
    data = json.loads(open(ledger).read())
    assert Decimal(data["spent_usd"]) <= Decimal("0.30")
    assert data["calls"] == done and not data["reservations"]


def test_call_ai_goes_through_the_guard_end_to_end(guard, monkeypatch):
    """The real ``call_ai`` entry point (not just a bare httpx call) is counted and capped."""
    from app.modules.ai.ai_client import call_ai

    real_init = httpx.AsyncClient.__init__
    seen = []

    def handler(request):
        seen.append(json.loads(request.content)["model"])
        return _ok(800, 300)(request)

    def init(self, *a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        real_init(self, *a, **kw)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", init)
    text, tokens = asyncio.run(call_ai("anthropic", "sk-test", "system", "prompt", max_tokens=400, model="claude-sonnet"))
    assert text == "ok" and tokens == 1100 and seen == ["claude-sonnet-4-6"]
    snap = sg.snapshot()
    assert Decimal(snap["spent_usd"]) == Decimal("0.006900")  # 800 x 3/M + 300 x 15/M

    monkeypatch.setenv(sg.ENV_CAP, "0.0001")
    with pytest.raises(ValueError, match="spend cap reached"):  # routers already forward ValueError text
        asyncio.run(call_ai("anthropic", "sk-test", "system", "prompt", max_tokens=400))
    assert len(seen) == 1  # the refused call never reached the transport


# ── workspace key file + per-user share (client rollout) ─────────────────────


def test_key_file_is_read_at_runtime_and_refused_when_unsafe(tmp_path, monkeypatch):
    from app.modules.ai import ai_client as ac

    f = tmp_path / "k"
    f.write_text("sk-ant-test-0123456789\n")
    f.chmod(0o600)
    monkeypatch.setenv("OE_ANTHROPIC_API_KEY_FILE", str(f))
    for name in ("ANTHROPIC_API_KEY",):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))  # no ~/.openestimate/config.json
    assert ac._key_from_env_and_config("anthropic") == ("anthropic", "sk-ant-test-0123456789")
    assert ac.server_key_available("anthropic") is True
    f.write_text("sk-ant-rotated-9999999999")  # rotation is picked up without restart
    assert ac._key_from_env_and_config("anthropic")[1] == "sk-ant-rotated-9999999999"
    f.chmod(0o640)  # readable by group -> refused
    assert ac._key_from_env_and_config("anthropic") is None
    f.chmod(0o600)
    f.write_text("two words")  # malformed
    assert ac._key_from_env_and_config("anthropic") is None
    f.write_text("")  # empty
    assert ac._key_from_env_and_config("anthropic") is None
    monkeypatch.setenv("OE_ANTHROPIC_API_KEY_FILE", str(tmp_path / "missing"))
    assert ac.server_key_available("anthropic") is False


def test_workspace_key_makes_settings_ready_without_exposing_it(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from app.modules.ai.ai_client import resolve_provider_key_model

    f = tmp_path / "k"
    f.write_text("sk-ant-test-0123456789")
    f.chmod(0o600)
    monkeypatch.setenv("OE_ANTHROPIC_API_KEY_FILE", str(f))
    monkeypatch.setenv("HOME", str(tmp_path))
    user_without_key = SimpleNamespace(preferred_model="claude-sonnet", metadata_={}, user_id="u-1")
    provider, key, model = resolve_provider_key_model(user_without_key)
    assert (provider, model) == ("anthropic", "claude-sonnet") and key.startswith("sk-ant-")


def test_per_user_share_stops_one_account_from_draining_the_pilot(guard, monkeypatch):
    monkeypatch.setenv(sg.ENV_CAP, "4.99")
    monkeypatch.setenv(sg.ENV_USER_CAP, "0.05")  # ~2 calls of ~US$0.0303 real / 0.0316 worst case
    sent = []

    def handler(request):
        sent.append(1)
        return _ok(100, 2000)(request)

    async def run(user):
        sg.bind_user(user)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            try:
                await c.post(ANTHROPIC, json=_body(max_tokens=2000))
                return "ok"
            except sg.AISpendCapExceeded as exc:
                return str(exc)

    a = [asyncio.run(run("user-a")) for _ in range(4)]
    b = asyncio.run(run("user-b"))
    assert a.count("ok") == 1 and all("allowance" in x for x in a[1:])  # 2nd would pass 0.05 with its worst case
    assert b == "ok"  # another account is unaffected
    snap = sg.snapshot()
    assert snap["user_cap_usd"] == "0.05" and {u["user"] for u in snap["per_user"]} == {"user-a", "user-b"}
    assert "@" not in json.dumps(snap)


def test_workspace_key_forces_sonnet_even_if_the_account_prefers_opus(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from app.modules.ai.ai_client import resolve_provider_key_model

    f = tmp_path / "k"
    f.write_text("sk-ant-test-0123456789")
    f.chmod(0o600)
    monkeypatch.setenv("OE_ANTHROPIC_API_KEY_FILE", str(f))
    monkeypatch.setenv("HOME", str(tmp_path))
    greedy = SimpleNamespace(
        preferred_model="claude-opus", metadata_={"model_overrides": {"anthropic": "claude-opus-4-8"}}, user_id="u-9"
    )
    assert resolve_provider_key_model(greedy)[2] == "claude-sonnet"
    assert resolve_provider_key_model(greedy, "claude-opus")[2] == "claude-sonnet"


def test_key_file_symlink_is_refused(tmp_path, monkeypatch):
    from app.modules.ai import ai_client as ac

    real = tmp_path / "real"
    real.write_text("sk-ant-test-0123456789")
    real.chmod(0o600)
    link = tmp_path / "link"
    link.symlink_to(real)
    monkeypatch.setenv("OE_ANTHROPIC_API_KEY_FILE", str(link))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert ac._key_from_file("anthropic") is None


def test_orphan_reservation_becomes_spent_after_20_minutes(guard, monkeypatch):
    est = sg.estimate_request(httpx.Request("POST", ANTHROPIC, json=_body()))
    sg.reserve(est)  # a process that dies before settling
    assert Decimal(sg.snapshot()["reserved_usd"]) > 0
    real_time = sg.time.time
    monkeypatch.setattr(sg.time, "time", lambda: real_time() + sg.STALE_RESERVATION_S + 5)
    snap = sg.snapshot()
    assert Decimal(snap["reserved_usd"]) == 0 and Decimal(snap["spent_usd"]) > 0


def test_invalid_user_cap_fails_closed_and_200_without_usage_charges_worst_case(guard, monkeypatch):
    monkeypatch.setenv(sg.ENV_USER_CAP, "abc")
    assert sg.configured_user_cap() == 0
    with pytest.raises(sg.AISpendCapExceeded):
        _post(_ok())
    monkeypatch.delenv(sg.ENV_USER_CAP)
    r = _post(lambda req: httpx.Response(200, json={"content": [{"type": "text", "text": "x"}]}))  # no usage block
    assert r.status_code == 200
    assert Decimal(sg.snapshot()["spent_usd"]) > Decimal("0.01")  # unreadable usage -> worst case stays charged
