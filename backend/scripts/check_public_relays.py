"""Check that hosted Nostr relays deliver the app's private messages, and only to their recipient.

The web app sends every message as a NIP-59 gift wrap (kind 1059) with a NIP-40 `expiration` tag
and a `created_at` up to two days in the past, and reads them back with NIP-42 login. Public relays
differ: some refuse that shape, some serve gift wraps to anyone who asks, and their policies change
without notice. Run this before signing a client config with new relays, and again if chat stops
arriving:

    python scripts/check_public_relays.py                       # the relays in CLIENT_RELAY_URLS
    python scripts/check_public_relays.py wss://a.example wss://b.example

For each relay it publishes one throwaway wrap addressed to a random key (the content is random
bytes the size of a full-length message), then:

- reads it back as the logged-in recipient, the way the app subscribes. This must work.
- asks as a stranger, once with no login and once logged in with an unrelated key, in each of the
  ways in STRANGER_QUERIES. A stranger must receive no gift wrap at all: not this one, and not
  anybody else's. A relay that only guards requests naming a recipient, and hands every gift wrap
  to whoever asks for the whole kind, fails here.

A relay whose privacy could not be tested (it hung up, or never answered) fails too. Exits 1 unless
every relay passes and at least two do, because the web app needs two.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import secrets
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import websockets

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.nostr.events import pubkey_of, sign_event  # noqa: E402
from app.routers.config import _validate_relay_url  # noqa: E402

GIFT_WRAP = 1059
AUTH_KIND = 22242
WRAP_LIFETIME = 7 * 24 * 3600  # what the web app sets (frontend/src/messaging/envelope.ts)
BACKDATE_MAX = 2 * 24 * 3600  # NIP-59 randomises created_at up to two days back
READ_WINDOW = 8 * 24 * 3600  # the app subscribes with since = now - 8 days
# A 2,000-character message (the app's limit) is about 5,600 base64 characters once it has been
# NIP-44 encrypted twice, for the seal and for the wrap.
WRAP_CONTENT_BYTES = 4200
# How long to wait for a relay that challenges on connect, and for a login to be accepted.
CONNECT_AUTH_WAIT = 1.5
LOGIN_WAIT = 3.0
SLOW_READ_SECONDS = 5.0


def stranger_queries(recipient: str, since: int) -> dict[str, dict]:
    """The requests a stranger must get no gift wrap from, keyed by what they ask for."""
    return {
        "the recipient's gift wraps": {"kinds": [GIFT_WRAP], "#p": [recipient], "since": since},
        "everything sent to the recipient": {"#p": [recipient], "since": since},
        "every gift wrap": {"kinds": [GIFT_WRAP], "since": since, "limit": 5},
    }


@dataclass
class RelayResult:
    url: str
    published: bool = False
    publish_error: str = ""
    recipient_read: bool = False
    read_seconds: float = 0.0
    # What a stranger was served, as (who asked, what they asked for).
    leaks: list[tuple[str, str]] = field(default_factory=list)
    # Privacy checks that could not finish; a relay is not trusted on a check it did not answer.
    unverified: list[str] = field(default_factory=list)


class _Session:
    """One websocket connection that answers NIP-42 challenges with `secret`, if given."""

    def __init__(self, ws, url: str, secret: str | None, timeout: float):
        self.ws, self.url, self.secret, self.timeout = ws, url, secret, timeout
        self.pubkey = pubkey_of(secret) if secret else None
        self.auth_ids: set[str] = set()
        self.subscriptions = 0

    async def _next(self, wait: float) -> list:
        message = json.loads(await asyncio.wait_for(self.ws.recv(), wait))
        if message[0] == "AUTH" and len(message) > 1 and self.secret:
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
            except TimeoutError:
                break
            seen.append(message)
            if done(message):
                return seen, message
        return seen, None

    async def settle(self, wait: float) -> None:
        """Let a relay that challenges on connect finish the NIP-42 exchange first."""
        await self.until(lambda m: m[0] == "OK" and m[1] in self.auth_ids, wait)

    async def query(self, filters: dict) -> tuple[list[dict], bool]:
        """The events one request returns, and whether the relay answered it (EOSE or CLOSED).

        Asks again after logging in when the relay says auth-required, as nostr-tools does."""
        for _ in range(2):
            self.subscriptions += 1
            sub = f"check-{self.subscriptions}"
            await self.ws.send(json.dumps(["REQ", sub, filters]))
            seen, end = await self.until(
                lambda m, sub=sub: m[0] in {"EOSE", "CLOSED"} and m[1] == sub
            )
            events = [m[2] for m in seen if m[0] == "EVENT" and m[1] == sub]
            if end is not None and end[0] == "EOSE":
                await self.ws.send(json.dumps(["CLOSE", sub]))
            reason = str(end[2]) if end is not None and len(end) > 2 else ""
            asked_to_log_in = end is not None and end[0] == "CLOSED" and _is_auth_refusal(reason)
            if events or not (asked_to_log_in and self.secret):
                return events, end is not None
            await self.settle(LOGIN_WAIT)
        return [], True


def _recipients(event: dict) -> set[str]:
    return {tag[1] for tag in event.get("tags", []) if len(tag) > 1 and tag[0] == "p"}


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


async def _recipient_reads(
    url: str, recipient_secret: str, event_id: str, timeout: float
) -> tuple[bool, float]:
    """Whether the logged-in recipient gets the event with the app's own request, and how fast."""
    recipient = pubkey_of(recipient_secret)
    async with websockets.connect(url, open_timeout=timeout) as ws:
        session = _Session(ws, url, recipient_secret, timeout)
        await session.settle(CONNECT_AUTH_WAIT)
        since = int(time.time()) - READ_WINDOW
        started = time.monotonic()
        events, _ = await session.query({"kinds": [GIFT_WRAP], "#p": [recipient], "since": since})
        took = time.monotonic() - started
    return any(e.get("id") == event_id for e in events), took


async def _stranger_reads(
    url: str, recipient: str, secret: str | None, timeout: float
) -> tuple[list[str], list[str]]:
    """What a stranger is served: the requests that leaked, and the ones that got no answer."""
    leaked: list[str] = []
    unanswered: list[str] = []
    async with websockets.connect(url, open_timeout=timeout) as ws:
        session = _Session(ws, url, secret, timeout)
        await session.settle(CONNECT_AUTH_WAIT)
        queries = stranger_queries(recipient, int(time.time()) - READ_WINDOW)
        for asked_for, filters in queries.items():
            events, answered = await session.query(filters)
            # Any gift wrap not addressed to the asker is someone else's, whoever it belongs to.
            if any(
                e.get("kind") == GIFT_WRAP and session.pubkey not in _recipients(e) for e in events
            ):
                leaked.append(asked_for)
            elif not answered:
                unanswered.append(asked_for)
    return leaked, unanswered


async def check_relay(url: str, timeout: float = 10.0) -> RelayResult:
    result = RelayResult(url)
    sender, recipient_secret, other_secret = (secrets.token_hex(32) for _ in range(3))
    recipient = pubkey_of(recipient_secret)
    now = int(time.time())
    wrap = sign_event(
        secrets.token_hex(32),  # gift wraps are signed by a one-time key
        GIFT_WRAP,
        [["p", recipient], ["expiration", str(now + WRAP_LIFETIME)]],
        base64.b64encode(secrets.token_bytes(WRAP_CONTENT_BYTES)).decode(),
        created_at=now - secrets.randbelow(BACKDATE_MAX),
    )
    try:
        result.published, result.publish_error = await _publish(url, wrap, sender, timeout)
        if not result.published:
            return result
        await asyncio.sleep(1)
        for delay in (0, 3):  # one retry: a busy relay may index the event a moment later
            await asyncio.sleep(delay)
            result.recipient_read, result.read_seconds = await _recipient_reads(
                url, recipient_secret, wrap["id"], timeout
            )
            if result.recipient_read:
                break
    except (OSError, TimeoutError, websockets.WebSocketException) as exc:
        result.publish_error = result.publish_error or f"connection failed: {exc}"[:200]
        return result
    except (ValueError, LookupError, TypeError) as exc:  # a frame that is not valid Nostr JSON
        result.publish_error = result.publish_error or f"unexpected reply: {exc}"[:200]
        result.recipient_read = False
        return result

    strangers = {"anyone without login": None, "any logged-in key": other_secret}
    outcomes = await asyncio.gather(
        *(_stranger_reads(url, recipient, secret, timeout) for secret in strangers.values()),
        return_exceptions=True,
    )
    for who, outcome in zip(strangers, outcomes, strict=True):
        if isinstance(outcome, BaseException):
            if not isinstance(outcome, Exception):
                raise outcome
            # Fail closed: a dropped connection must never read as "this relay kept it private".
            result.unverified.append(f"asking as {who} failed ({type(outcome).__name__})")
            continue
        leaked, unanswered = outcome
        result.leaks += [(who, asked_for) for asked_for in leaked]
        result.unverified += [f"no answer to {who} asking for {a}" for a in unanswered]
    return result


def problems(result: RelayResult, allow_public_reads: bool = False) -> list[str]:
    found: list[str] = []
    if not result.published:
        found.append(f"refused the message: {result.publish_error or 'unknown reason'}")
    elif not result.recipient_read:
        found.append("accepted the message but did not deliver it to its logged-in recipient")
    if not allow_public_reads and result.published:
        if result.leaks:
            who = result.leaks[0][0]  # without login comes first, and is the wider leak
            asked = ", ".join(asked_for for asker, asked_for in result.leaks if asker == who)
            found.append(f"serves message envelopes to {who} (asked for: {asked})")
        if result.unverified:
            found.append("privacy could not be checked: " + "; ".join(result.unverified))
    return found


def url_problem(url: str, allow_insecure: bool) -> str | None:
    """Why the API would refuse to serve a client config that lists this relay, if it would."""
    try:
        _validate_relay_url(url, production=not allow_insecure)
    except ValueError as exc:
        return str(exc)
    return None


async def run(
    urls: list[str], allow_public_reads: bool, allow_insecure: bool, timeout: float = 10.0
) -> int:
    urls = list(dict.fromkeys(urls))  # the same relay twice is still one relay
    passed = 0
    checked = []
    for url in urls:
        if issue := url_problem(url, allow_insecure):
            print(f"FAIL {url}: {issue}")
        else:
            checked.append(url)
    for result in await asyncio.gather(*(check_relay(u, timeout) for u in checked)):
        issues = problems(result, allow_public_reads)
        if issues:
            print(f"FAIL {result.url}: " + "; ".join(issues))
            continue
        passed += 1
        privacy = (
            "delivers; privacy not checked"
            if allow_public_reads
            else "delivers to the recipient only"
        )
        slow = (
            f" (slow: {result.read_seconds:.0f} s to load history)"
            if result.read_seconds > SLOW_READ_SECONDS
            else ""
        )
        print(f"ok   {result.url}: {privacy}{slow}")
    print(f"{passed} of {len(urls)} relays passed.")
    if passed < 2:
        print("The client config needs at least two relays that pass.")
        return 1
    if passed < len(urls):
        print("Remove or replace the failing relays before signing the client config.")
        return 1
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("relays", nargs="*", help="relay URLs (default: CLIENT_RELAY_URLS)")
    parser.add_argument(
        "--allow-public-reads",
        action="store_true",
        help="skip the privacy checks (such relays reveal who receives messages, and when)",
    )
    parser.add_argument("--allow-insecure", action="store_true", help="allow ws:// (local only)")
    parser.add_argument(
        "--timeout", type=float, default=10.0, help="seconds to wait for each relay answer"
    )
    args = parser.parse_args()
    urls = args.relays
    if not urls:
        from app.settings import get_settings

        urls = get_settings().client_relay_urls
    sys.exit(asyncio.run(run(urls, args.allow_public_reads, args.allow_insecure, args.timeout)))


if __name__ == "__main__":
    main()
