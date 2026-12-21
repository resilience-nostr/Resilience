"""Check that hosted Nostr relays deliver the app's private messages, and only to their recipient.

The web app sends every message as a NIP-59 gift wrap (kind 1059) with a NIP-40 `expiration` tag
and a `created_at` up to two days in the past, and reads them back with NIP-42 login. Public relays
differ: some refuse that shape, some serve gift wraps to anyone who asks, and their policies change
without notice. Run this before signing a client config with new relays, and again if chat stops
arriving:

    python scripts/check_public_relays.py                       # the relays in CLIENT_RELAY_URLS
    python scripts/check_public_relays.py wss://a.example wss://b.example

For each relay it publishes one throwaway wrap addressed to a random key (the content is random
bytes, not a message), then reads it back three ways: as the logged-in recipient (must work), with
no login and as another logged-in key (must not work). Exits 1 if fewer than two relays pass.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import websockets

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.nostr.events import pubkey_of, sign_event  # noqa: E402

GIFT_WRAP = 1059
AUTH_KIND = 22242
WRAP_LIFETIME = 7 * 24 * 3600  # what the web app sets (frontend/src/messaging/envelope.ts)
BACKDATE_MAX = 2 * 24 * 3600  # NIP-59 randomises created_at up to two days back
READ_WINDOW = 8 * 24 * 3600  # the app subscribes with since = now - 8 days
# How long to wait for a relay that challenges on connect, and for a login to be accepted.
CONNECT_AUTH_WAIT = 1.5
LOGIN_WAIT = 3.0


@dataclass
class RelayResult:
    url: str
    published: bool = False
    publish_error: str = ""
    recipient_read: bool = False
    anonymous_read: bool = False
    other_read: bool = False
    notes: list[str] = field(default_factory=list)


class _Session:
    """One websocket connection that answers NIP-42 challenges with `secret`, if given."""

    def __init__(self, ws, url: str, secret: str | None, timeout: float):
        self.ws, self.url, self.secret, self.timeout = ws, url, secret, timeout
        self.challenge: str | None = None
        self.auth_ids: set[str] = set()

    async def _next(self, wait: float) -> list:
        message = json.loads(await asyncio.wait_for(self.ws.recv(), wait))
        if message[0] == "AUTH" and len(message) > 1:
            self.challenge = message[1]
            if self.secret:
                auth = sign_event(
                    self.secret, AUTH_KIND, [["relay", self.url], ["challenge", message[1]]], ""
                )
                self.auth_ids.add(auth["id"])
                await self.ws.send(json.dumps(["AUTH", auth]))
        return message

    async def until(self, done, wait: float | None = None) -> tuple[list[list], list | None]:
        loop = asyncio.get_running_loop()
        end = loop.time() + (self.timeout if wait is None else wait)
        seen: list[list] = []
        while (left := end - loop.time()) > 0:
            try:
                message = await self._next(left)
            except (TimeoutError, websockets.ConnectionClosed):
                break
            seen.append(message)
            if done(message):
                return seen, message
        return seen, None

    async def settle(self, wait: float) -> None:
        """Let a relay that challenges on connect finish the NIP-42 exchange first."""
        await self.until(lambda m: m[0] == "OK" and m[1] in self.auth_ids, wait)


def _is_auth_refusal(text: str) -> bool:
    return text.lower().startswith(("auth-required", "error: auth-required"))


async def _publish(url: str, event: dict, sender: str, timeout: float) -> tuple[bool, str]:
    async with websockets.connect(url, open_timeout=timeout) as ws:
        session = _Session(ws, url, sender, timeout)
        await session.settle(CONNECT_AUTH_WAIT)
        reason = "no OK"
        for _ in range(2):  # a second try after logging in, if the relay asked for it
            await ws.send(json.dumps(["EVENT", event]))
            _, ok = await session.until(lambda m: m[0] == "OK" and m[1] == event["id"])
            if ok is None:
                return False, "the relay did not answer"
            if ok[2]:
                return True, ""
            reason = str(ok[3]) if len(ok) > 3 else ""
            if not _is_auth_refusal(reason):
                break
            await session.settle(LOGIN_WAIT)
        return False, reason


async def _read(
    url: str, recipient: str, event_id: str, secret: str | None, timeout: float
) -> bool:
    """True when this connection receives the event while asking for the recipient's wraps."""
    async with websockets.connect(url, open_timeout=timeout) as ws:
        session = _Session(ws, url, secret, timeout)
        await session.settle(CONNECT_AUTH_WAIT)
        for attempt in range(2):  # again after logging in, as nostr-tools does on auth-required
            sub = f"check-{attempt}"
            since = int(time.time()) - READ_WINDOW
            query = {"kinds": [GIFT_WRAP], "#p": [recipient], "since": since}
            await ws.send(json.dumps(["REQ", sub, query]))
            seen, end = await session.until(
                lambda m, sub=sub: m[0] in {"EOSE", "CLOSED"} and m[1] == sub
            )
            if any(m[0] == "EVENT" and m[2].get("id") == event_id for m in seen):
                return True
            reason = str(end[2]) if end is not None and len(end) > 2 else ""
            refused = end is not None and end[0] == "CLOSED" and _is_auth_refusal(reason)
            if not (refused and secret):
                return False
            await session.settle(LOGIN_WAIT)
        return False


async def check_relay(url: str, timeout: float = 8.0) -> RelayResult:
    result = RelayResult(url)
    sender, recipient_secret, other_secret = (secrets.token_hex(32) for _ in range(3))
    recipient = pubkey_of(recipient_secret)
    now = int(time.time())
    wrap = sign_event(
        secrets.token_hex(32),  # gift wraps are signed by a one-time key
        GIFT_WRAP,
        [["p", recipient], ["expiration", str(now + WRAP_LIFETIME)]],
        secrets.token_urlsafe(300),
        created_at=now - secrets.randbelow(BACKDATE_MAX),
    )
    try:
        result.published, result.publish_error = await _publish(url, wrap, sender, timeout)
        if not result.published:
            return result
        await asyncio.sleep(1)
        for delay in (0, 3):  # one retry: a busy relay may index the event a moment later
            await asyncio.sleep(delay)
            result.recipient_read = await _read(
                url, recipient, wrap["id"], recipient_secret, timeout
            )
            if result.recipient_read:
                break
        result.anonymous_read = await _read(url, recipient, wrap["id"], None, timeout)
        result.other_read = await _read(url, recipient, wrap["id"], other_secret, timeout)
    except (OSError, TimeoutError, websockets.WebSocketException) as exc:
        result.publish_error = result.publish_error or f"connection failed: {exc}"[:200]
    except (ValueError, LookupError, TypeError) as exc:  # a frame that is not valid Nostr JSON
        result.publish_error = result.publish_error or f"unexpected reply: {exc}"[:200]
        result.recipient_read = False
    return result


def problems(result: RelayResult, allow_public_reads: bool = False) -> list[str]:
    found: list[str] = []
    if not result.published:
        found.append(f"refused the message: {result.publish_error or 'unknown reason'}")
    elif not result.recipient_read:
        found.append("accepted the message but did not deliver it to its logged-in recipient")
    if not allow_public_reads:
        if result.anonymous_read:
            found.append("serves message envelopes to anyone without login")
        elif result.other_read:
            found.append("serves message envelopes to logged-in users other than the recipient")
    return found


def url_problem(url: str, allow_insecure: bool) -> str | None:
    parts = urlsplit(url)
    if parts.scheme not in ({"wss", "ws"} if allow_insecure else {"wss"}) or not parts.hostname:
        return "must be a wss:// URL (the web app refuses anything else over https)"
    return None


async def run(urls: list[str], allow_public_reads: bool, allow_insecure: bool) -> int:
    passed = 0
    checked = []
    for url in urls:
        if issue := url_problem(url, allow_insecure):
            print(f"FAIL {url}: {issue}")
        else:
            checked.append(url)
    for result in await asyncio.gather(*(check_relay(u) for u in checked)):
        issues = problems(result, allow_public_reads)
        if issues:
            print(f"FAIL {result.url}: " + "; ".join(issues))
        else:
            passed += 1
            print(f"ok   {result.url}: delivers to the recipient only")
    if passed < 2:
        print(f"{passed} relay(s) passed; the client config needs at least two.")
        return 1
    print(f"{passed} of {len(urls)} relays passed.")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("relays", nargs="*", help="relay URLs (default: CLIENT_RELAY_URLS)")
    parser.add_argument(
        "--allow-public-reads",
        action="store_true",
        help="pass relays that serve envelopes to anyone (they reveal who receives messages)",
    )
    parser.add_argument("--allow-insecure", action="store_true", help="allow ws:// (local only)")
    args = parser.parse_args()
    urls = args.relays
    if not urls:
        from app.settings import get_settings

        urls = get_settings().client_relay_urls
    sys.exit(asyncio.run(run(urls, args.allow_public_reads, args.allow_insecure)))


if __name__ == "__main__":
    main()
