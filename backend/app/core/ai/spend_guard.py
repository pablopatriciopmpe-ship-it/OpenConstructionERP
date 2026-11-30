# Evolux Obras - teto de gasto com IA paga (piloto).
"""Hard USD cap on paid AI providers, enforced at the HTTP transport.

Why the transport and not ``call_ai``: the application reaches paid providers
from several independent places (``ai_client`` x4 providers, ``erp_chat``'s own
Anthropic/OpenAI calls, ``phonelog`` transcription, ...). Guarding each caller
leaves every future caller uncapped. Every one of them goes through
``httpx.AsyncClient.send`` / ``httpx.Client.send``, so wrapping those two methods
once covers all of them, present and future.

How the cap holds under concurrency (several modules, parallel requests,
several worker processes):

1. Before a request to a paid host leaves the process, its WORST-CASE cost
   (estimated input tokens x input price + ``max_tokens`` x output price) is
   *reserved* in a ledger file, under an exclusive ``flock``. If
   ``spent + open reservations + worst case > cap`` the request is refused
   (``AISpendCapExceeded``) and nothing is sent.
2. After the response, the reservation is replaced by the real cost computed
   from the provider's ``usage`` block (price table below).
3. Failures: an HTTP status >= 400 or a connection that never opened is not
   billed, so the reservation is released. Anything ambiguous (timeout after the
   request was sent, streaming, unreadable usage) keeps the worst case charged.
4. Reservations left by a crashed process are charged as spent after 20 min.

The guard is OFF unless ``OE_AI_SPEND_CAP_USD`` is set. An invalid value, an
unreadable ledger or any internal error FAILS CLOSED (paid calls are refused).
No prompts, keys or user data are written to the ledger.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import re
import tempfile
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)

ENV_CAP = "OE_AI_SPEND_CAP_USD"
ENV_LEDGER = "OE_AI_SPEND_LEDGER"
#: Optional per-user share of the global cap (US$), so one account cannot drain the pilot budget.
ENV_USER_CAP = "OE_AI_SPEND_USER_CAP_USD"

#: Hosts whose requests cost money. Matched by exact host or as a parent domain.
PAID_HOSTS: tuple[str, ...] = (
    "api.anthropic.com",
    "api.openai.com",
    "generativelanguage.googleapis.com",
    "openrouter.ai",
    "api.mistral.ai",
    "api.groq.com",
    "api.deepseek.com",
    "api.moonshot.ai",
    "api.moonshot.cn",
    "api.together.xyz",
    "api.fireworks.ai",
    "api.perplexity.ai",
    "api.cohere.com",
    "api.cohere.ai",
    "api.ai21.com",
    "api.x.ai",
    "open.bigmodel.cn",
    "gigachat.devices.sberbank.ru",
    "llm.api.cloud.yandex.net",
    "aip.baidubce.com",
)

#: USD per 1M tokens (input, output). Public list prices; unknown models are
#: priced at the most expensive tier so an unknown id can never under-count.
PRICES_PER_M: dict[str, tuple[Decimal, Decimal]] = {
    "claude-sonnet": (Decimal("3"), Decimal("15")),
    "claude-opus": (Decimal("15"), Decimal("75")),
    "claude-haiku": (Decimal("1"), Decimal("5")),
    "gpt-4.1-mini": (Decimal("0.4"), Decimal("1.6")),
    "gpt-4.1": (Decimal("2"), Decimal("8")),
    "gpt-4o-mini": (Decimal("0.15"), Decimal("0.6")),
    "gpt-4o": (Decimal("2.5"), Decimal("10")),
    "gemini-2.5-flash": (Decimal("0.3"), Decimal("2.5")),
    "gemini-2.5-pro": (Decimal("2.5"), Decimal("15")),
}
UNKNOWN_PRICE: tuple[Decimal, Decimal] = (Decimal("15"), Decimal("75"))

#: Flat reservation for calls that are not token-priced (audio transcription).
FLAT_NON_TOKEN_USD = Decimal("0.10")
#: Tokens assumed for one image block (providers downscale; real cost is ~1-2k).
IMAGE_TOKENS = 8000
#: Chars per token used for text (pt-BR / code average ~3.5-4; 3 is conservative).
CHARS_PER_TOKEN = 3
#: Output tokens assumed when the request names no limit.
DEFAULT_MAX_OUT = 8192
SAFETY_MARGIN = Decimal("1.05")
STALE_RESERVATION_S = 20 * 60
RECENT_KEEP = 100


#: Who is spending in the current request (set by ``resolve_provider_and_key``); "-" when unknown.
_CURRENT_USER: ContextVar[str] = ContextVar("oe_ai_spend_user", default="-")


def bind_user(user_id: Any) -> None:
    """Remember which account the next paid calls of this request belong to."""
    _CURRENT_USER.set(str(user_id) if user_id else "-")


def configured_user_cap() -> Decimal | None:
    raw = os.environ.get(ENV_USER_CAP)
    if raw is None or not raw.strip():
        return None
    try:
        cap = Decimal(raw.strip())
    except InvalidOperation:
        return Decimal("0")  # invalid -> fail closed
    return cap if cap > 0 else Decimal("0")


class AISpendCapExceeded(ValueError):
    """Raised (before any byte leaves) when a paid call would pass the cap."""


# ── configuration ────────────────────────────────────────────────────────────


def configured_cap() -> Decimal | None:
    """The cap in USD, ``None`` when the guard is off. Invalid value -> 0 (fail closed)."""
    raw = os.environ.get(ENV_CAP)
    if raw is None or not raw.strip():
        return None
    try:
        cap = Decimal(raw.strip())
    except InvalidOperation:
        return Decimal("0")
    return cap if cap > 0 else Decimal("0")


def ledger_path() -> Path:
    explicit = os.environ.get(ENV_LEDGER)
    if explicit:
        return Path(explicit)
    base = os.environ.get("OE_DATA_DIR")
    return Path(base) / "ai-spend-ledger.json" if base else Path(tempfile.gettempdir()) / "oe-ai-spend-ledger.json"


def is_paid_host(host: str | None) -> bool:
    h = (host or "").lower().rstrip(".")
    return any(h == p or h.endswith("." + p) for p in PAID_HOSTS)


# ── pricing / estimation ─────────────────────────────────────────────────────


def price_for(model: str | None) -> tuple[Decimal, Decimal]:
    name = (model or "").lower()
    best = ""
    for key in PRICES_PER_M:
        if key in name and len(key) > len(best):
            best = key
    return PRICES_PER_M[best] if best else UNKNOWN_PRICE


def _walk_tokens(node: Any) -> int:
    """Upper-bound input tokens of a JSON request body (images counted flat)."""
    if isinstance(node, str):
        ascii_chars = sum(1 for ch in node if ord(ch) < 128)
        # Non-ASCII (accents are cheap, CJK/emoji are not): one token per char is the safe upper bound.
        return ascii_chars // CHARS_PER_TOKEN + (len(node) - ascii_chars) + 1
    if isinstance(node, list):
        return sum(_walk_tokens(x) for x in node)
    if isinstance(node, dict):
        kind = node.get("type")
        if kind == "image" or "image_url" in node or kind == "image_url":
            return IMAGE_TOKENS
        if "inline_data" in node or "inlineData" in node:
            data = node.get("inline_data") or node.get("inlineData") or {}
            mime = str(data.get("mime_type") or data.get("mimeType") or "")
            if mime.startswith("image/"):
                return IMAGE_TOKENS
            return len(str(data.get("data", ""))) // 4 + 1  # PDF/audio: ~4 base64 chars per token
        if kind == "document":
            src = node.get("source") or {}
            return len(str(src.get("data", ""))) // 4 + 1
        return sum(_walk_tokens(v) for v in node.values())
    return 0


@dataclass(frozen=True)
class Estimate:
    provider_host: str
    model: str
    worst_usd: Decimal
    flat: bool = False


def estimate_request(request: httpx.Request) -> Estimate:
    """Worst-case cost of one outgoing request. Never raises."""
    host = request.url.host or ""
    path = request.url.path or ""
    if "/audio/" in path:  # transcription / TTS: not token-priced
        return Estimate(host, "audio", FLAT_NON_TOKEN_USD, flat=True)
    try:
        body = json.loads(request.content)
    except Exception:  # streamed / multipart / not JSON
        return Estimate(host, "unknown", FLAT_NON_TOKEN_USD, flat=True)
    if not isinstance(body, dict):
        return Estimate(host, "unknown", FLAT_NON_TOKEN_USD, flat=True)
    model = str(body.get("model") or "")
    if not model:  # Gemini: model lives in the path (.../models/<id>:generateContent)
        m = re.search(r"/models/([^/:]+)", path)
        model = m.group(1) if m else ""
    gen = body.get("generationConfig") if isinstance(body.get("generationConfig"), dict) else {}
    max_out = (
        body.get("max_tokens")
        or body.get("max_completion_tokens")
        or body.get("max_output_tokens")
        or gen.get("maxOutputTokens")
        or DEFAULT_MAX_OUT
    )
    try:
        max_out = max(int(max_out), 1)
    except (TypeError, ValueError):
        max_out = DEFAULT_MAX_OUT
    tokens_in = _walk_tokens(body)
    p_in, p_out = price_for(model)
    worst = (Decimal(tokens_in) * p_in + Decimal(max_out) * p_out) / Decimal(1_000_000) * SAFETY_MARGIN
    return Estimate(host, model, worst)


def actual_cost(model: str, response: httpx.Response) -> tuple[Decimal, int, int] | None:
    """Real cost from the provider's usage block, or ``None`` if unreadable."""
    try:
        data = response.json()
        if not isinstance(data, dict):
            return None
        usage = data.get("usage")
        meta = data.get("usageMetadata")
        if isinstance(usage, dict):
            t_in = int(usage.get("input_tokens", usage.get("prompt_tokens", 0)) or 0)
            t_out = int(usage.get("output_tokens", usage.get("completion_tokens", 0)) or 0)
            cache_w = int(usage.get("cache_creation_input_tokens", 0) or 0)
            cache_r = int(usage.get("cache_read_input_tokens", 0) or 0)
        elif isinstance(meta, dict):
            t_in = int(meta.get("promptTokenCount", 0) or 0)
            t_out = int(meta.get("candidatesTokenCount", 0) or 0) + int(meta.get("thoughtsTokenCount", 0) or 0)
            cache_w = cache_r = 0
        else:
            return None
    except Exception:
        return None
    p_in, p_out = price_for(model)
    cost = (
        Decimal(t_in) * p_in
        + Decimal(cache_w) * p_in * Decimal("1.25")
        + Decimal(cache_r) * p_in * Decimal("0.1")
        + Decimal(t_out) * p_out
    ) / Decimal(1_000_000)
    return cost, t_in + cache_w + cache_r, t_out


# ── ledger (file + flock) ────────────────────────────────────────────────────


def _empty() -> dict[str, Any]:
    return {"spent_usd": "0", "reservations": {}, "calls": 0, "blocked": 0, "recent": [], "users": {}}


@contextmanager
def _locked_ledger():
    """Exclusive, cross-process access to the ledger; saves on clean exit."""
    path = ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(str(path) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            data = json.loads(path.read_text()) if path.exists() else _empty()
        except json.JSONDecodeError as exc:  # corrupted ledger: fail closed, do not reset
            raise AISpendCapExceeded("AI spend ledger is unreadable; paid AI calls are blocked.") from exc
        for key, value in _empty().items():
            data.setdefault(key, value)
        # Orphaned reservations (crashed process) count as spent.
        now = time.time()
        for rid, res in list(data["reservations"].items()):
            if now - float(res.get("ts", 0)) > STALE_RESERVATION_S:
                data["spent_usd"] = str(Decimal(data["spent_usd"]) + Decimal(res["usd"]))
                u = res.get("user", "-")
                data["users"][u] = str(Decimal(data["users"].get(u, "0")) + Decimal(res["usd"]))
                del data["reservations"][rid]
        yield data
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, path)
    finally:
        os.close(lock_fd)  # releases the flock


def _reserved(data: dict[str, Any], user: str | None = None) -> Decimal:
    return sum(
        (Decimal(r["usd"]) for r in data["reservations"].values() if user is None or r.get("user", "-") == user),
        Decimal("0"),
    )


def reserve(est: Estimate) -> str:
    cap = configured_cap()
    if cap is None:
        return ""
    try:
        with _locked_ledger() as data:
            spent, reserved = Decimal(data["spent_usd"]), _reserved(data)
            user = _CURRENT_USER.get()
            user_cap = configured_user_cap()
            user_used = Decimal(data["users"].get(user, "0")) + _reserved(data, user)
            if spent + reserved + est.worst_usd > cap:
                data["blocked"] += 1
                refusal = AISpendCapExceeded(
                    f"AI spend cap reached (US$ {spent + reserved:.4f} used or reserved of US$ {cap:.2f}); "
                    "this call was not sent."
                )
            elif user_cap is not None and user_used + est.worst_usd > user_cap:
                data["blocked"] += 1
                refusal = AISpendCapExceeded(
                    f"Your AI allowance for the pilot is used up (US$ {user_cap:.2f} per account); this call was not sent."
                )
            else:
                rid = uuid.uuid4().hex
                data["reservations"][rid] = {
                    "usd": str(est.worst_usd),
                    "ts": time.time(),
                    "model": est.model,
                    "user": user,
                }
                refusal = None
    except AISpendCapExceeded:
        raise
    except Exception as exc:  # unreadable/unwritable ledger: fail closed
        logger.exception("ai spend ledger unavailable")
        raise AISpendCapExceeded("AI spend ledger unavailable; paid AI calls are blocked.") from exc
    if refusal is not None:
        raise refusal  # raised outside the with-block so the blocked counter is saved
    return rid


def settle(rid: str, est: Estimate, *, charge: Decimal | None, t_in: int = 0, t_out: int = 0, note: str = "") -> None:  # noqa: PLR0913
    """Replace the reservation by the real cost (``charge``); ``None`` = release (not billed)."""
    if not rid:
        return
    try:
        with _locked_ledger() as data:
            reservation = data["reservations"].pop(rid, None) or {}
            if charge is not None:
                user = reservation.get("user", "-")
                data["spent_usd"] = str(Decimal(data["spent_usd"]) + charge)
                data["users"][user] = str(Decimal(data["users"].get(user, "0")) + charge)
                data["calls"] += 1
                data["recent"].append(
                    {
                        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        "host": est.provider_host,
                        "model": est.model,
                        "user": user[:8],
                        "tokens_in": t_in,
                        "tokens_out": t_out,
                        "usd": f"{charge:.6f}",
                        "note": note,
                    }
                )
                data["recent"] = data["recent"][-RECENT_KEEP:]
    except Exception:  # settlement must never hide the provider's answer, but keep the worst case
        logger.exception("ai spend ledger: settle failed; reservation stays charged until it goes stale")


def snapshot() -> dict[str, Any]:
    """Public status for QA / the settings screen (no prompts, no keys)."""
    cap = configured_cap()
    if cap is None:
        return {"enabled": False}
    with _locked_ledger() as data:
        spent, reserved = Decimal(data["spent_usd"]), _reserved(data)
        return {
            "enabled": True,
            "cap_usd": f"{cap:.2f}",
            "spent_usd": f"{spent:.6f}",
            "reserved_usd": f"{reserved:.6f}",
            "remaining_usd": f"{max(cap - spent - reserved, Decimal('0')):.6f}",
            "calls": data["calls"],
            "blocked": data["blocked"],
            "user_cap_usd": None if configured_user_cap() is None else f"{configured_user_cap():.2f}",
            # Short id prefix only (no emails/names); top spenders first.
            "per_user": [
                {"user": u[:8], "spent_usd": f"{Decimal(v):.6f}"}
                for u, v in sorted(data["users"].items(), key=lambda kv: Decimal(kv[1]), reverse=True)[:20]
            ],
            "recent": data["recent"][-20:],
        }


# ── httpx wiring ─────────────────────────────────────────────────────────────

_INSTALLED = False


def _settle_response(rid: str, est: Estimate, response: httpx.Response, *, streamed: bool) -> None:
    if response.status_code >= 400:
        settle(rid, est, charge=None)  # rejected requests are not billed
        return
    if streamed:
        settle(rid, est, charge=est.worst_usd, note="streamed: worst case charged")
        return
    real = None if est.flat else actual_cost(est.model, response)
    if real is None:
        settle(rid, est, charge=est.worst_usd, note="usage unreadable: worst case charged")
    else:
        settle(rid, est, charge=real[0], t_in=real[1], t_out=real[2])


def install_spend_guard() -> bool:
    """Wrap httpx so every request to a paid host is reserved/settled. Idempotent."""
    global _INSTALLED
    if _INSTALLED or configured_cap() is None:
        return False
    orig_async = httpx.AsyncClient.send
    orig_sync = httpx.Client.send

    async def guarded_async(self, request, *args, **kwargs):  # type: ignore[no-untyped-def]
        if not is_paid_host(request.url.host):
            return await orig_async(self, request, *args, **kwargs)
        est = estimate_request(request)
        rid = await asyncio.to_thread(reserve, est)
        try:
            response = await orig_async(self, request, *args, **kwargs)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            await asyncio.to_thread(settle, rid, est, charge=None)  # never reached the provider
            raise
        except BaseException:
            await asyncio.to_thread(settle, rid, est, charge=est.worst_usd, note="ambiguous failure: worst case charged")
            raise
        await asyncio.to_thread(_settle_response, rid, est, response, streamed=bool(kwargs.get("stream")))
        return response

    def guarded_sync(self, request, *args, **kwargs):  # type: ignore[no-untyped-def]
        if not is_paid_host(request.url.host):
            return orig_sync(self, request, *args, **kwargs)
        est = estimate_request(request)
        rid = reserve(est)
        try:
            response = orig_sync(self, request, *args, **kwargs)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            settle(rid, est, charge=None)
            raise
        except BaseException:
            settle(rid, est, charge=est.worst_usd, note="ambiguous failure: worst case charged")
            raise
        _settle_response(rid, est, response, streamed=bool(kwargs.get("stream")))
        return response

    httpx.AsyncClient.send = guarded_async  # type: ignore[method-assign]
    httpx.Client.send = guarded_sync  # type: ignore[method-assign]
    _INSTALLED = True
    logger.warning("AI spend guard ACTIVE: cap US$ %s, ledger %s", configured_cap(), ledger_path())
    return True


def _uninstall_for_tests(orig_async: Any, orig_sync: Any) -> None:  # pragma: no cover - test helper
    global _INSTALLED
    httpx.AsyncClient.send = orig_async  # type: ignore[method-assign]
    httpx.Client.send = orig_sync  # type: ignore[method-assign]
    _INSTALLED = False


__all__ = [
    "AISpendCapExceeded",
    "configured_cap",
    "estimate_request",
    "install_spend_guard",
    "is_paid_host",
    "price_for",
    "snapshot",
]
