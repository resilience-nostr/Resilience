"""scripts/check_public_relays.py against small in-process relays with known behaviour."""

import asyncio
import json

import pytest
from websockets.asyncio.server import serve

import scripts.check_public_relays as checker
from scripts.check_public_relays import RelayResult, check_relay, problems, run, url_problem

ANONYMOUS = "anyone without login"
LOGGED_IN = "any logged-in key"


@pytest.fixture(autouse=True)
def fast_waits(monkeypatch):
    """The fakes answer at once; keep the waits sized for real relays out of the test run."""
    monkeypatch.setattr(checker, "CONNECT_AUTH_WAIT", 0.05)
    monkeypatch.setattr(checker, "LOGIN_WAIT", 0.5)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(checker.asyncio, "sleep", lambda _s: real_sleep(0))


class FakeRelay:
    """Just enough NIP-01 and NIP-42 to stand in for a hosted relay.

    gated:          asks for a login once a client subscribes, and serves a gift wrap only to
                    the logged-in key named in its p tag, however the request is phrased.
    guards-p-only:  the same, but only for requests that name a recipient. A logged-in key
                    asking for every gift wrap gets them all (nip17.com, December 2026).
    open:           like most public relays: no login, serves anything to anyone.
    drops:          accepts events and never returns them.
    silent:         gated, but ignores a request it will not serve instead of closing it.
    hangs-up:       gated, but drops the connection of a logged-in key asking for others' wraps.
    """

    def __init__(self, mode: str):
        self.mode = mode
        self.events: list[dict] = []

    async def handler(self, ws):
        authed: str | None = None
        challenge = "c-" + str(id(ws))
        async for raw in ws:
            message = json.loads(raw)
            if message[0] == "EVENT":
                event = message[1]
                if self.mode != "drops":
                    self.events.append(event)
                await ws.send(json.dumps(["OK", event["id"], True, ""]))
            elif message[0] == "AUTH":
                event = message[1]
                tags = dict((t[0], t[1]) for t in event["tags"])
                ok = event["kind"] == 22242 and tags.get("challenge") == challenge
                authed = event["pubkey"] if ok else authed
                await ws.send(json.dumps(["OK", event["id"], ok, "" if ok else "bad auth"]))
            elif message[0] == "REQ":
                sub, query = message[1], message[2]
                named = set(query.get("#p", []))
                if self.mode != "open" and self.mode != "drops":
                    if authed is None:
                        await ws.send(json.dumps(["AUTH", challenge]))
                        await ws.send(json.dumps(["CLOSED", sub, "auth-required: log in first"]))
                        continue
                    guarded = bool(named) or self.mode != "guards-p-only"
                    if guarded and named != {authed}:
                        if self.mode == "hangs-up":
                            await ws.close()
                            return
                        if self.mode != "silent":
                            await ws.send(json.dumps(["CLOSED", sub, "blocked: only your own"]))
                        continue
                for event in self.events:
                    recipients = {t[1] for t in event["tags"] if t[0] == "p"}
                    if "kinds" in query and event["kind"] not in query["kinds"]:
                        continue
                    if named and not recipients & named:
                        continue
                    await ws.send(json.dumps(["EVENT", sub, event]))
                await ws.send(json.dumps(["EOSE", sub]))


async def _with_relays(modes, body):
    relays = [FakeRelay(mode) for mode in modes]
    servers = [await serve(relay.handler, "127.0.0.1", 0) for relay in relays]
    try:
        urls = [f"ws://127.0.0.1:{s.sockets[0].getsockname()[1]}" for s in servers]
        return await body(urls)
    finally:
        for server in servers:
            server.close()
            await server.wait_closed()


def _check(mode: str, timeout: float = 3) -> RelayResult:
    return asyncio.run(_with_relays([mode], lambda urls: check_relay(urls[0], timeout=timeout)))


def test_gated_relay_passes():
    result = _check("gated")
    assert result.published and result.recipient_read
    assert result.leaks == [] and result.unverified == []
    assert problems(result) == []


def test_open_relay_fails_for_exposing_recipients_unless_allowed():
    result = _check("open")
    assert result.recipient_read
    assert {who for who, _ in result.leaks} == {ANONYMOUS, LOGGED_IN}
    assert problems(result) == [
        f"serves message envelopes to {ANONYMOUS} (asked for: the recipient's gift wraps, "
        "everything sent to the recipient, every gift wrap)"
    ]
    assert problems(result, allow_public_reads=True) == []


def test_relay_that_only_guards_requests_naming_a_recipient_fails():
    # The relay refuses "gift wraps for <someone else>" but hands a logged-in stranger every
    # gift wrap when they ask for the whole kind. The first version of this script passed it.
    result = _check("guards-p-only")
    assert result.recipient_read
    assert result.leaks == [(LOGGED_IN, "every gift wrap")]
    assert problems(result) == [
        f"serves message envelopes to {LOGGED_IN} (asked for: every gift wrap)"
    ]


def test_relay_that_never_returns_messages_fails():
    result = _check("drops", timeout=2)
    assert result.published and not result.recipient_read
    assert "did not deliver" in problems(result)[0]


def test_relay_that_does_not_answer_a_stranger_is_not_trusted():
    result = _check("silent", timeout=0.3)
    assert result.recipient_read and result.leaks == []
    assert len(result.unverified) == 3 and all(LOGGED_IN in note for note in result.unverified)
    assert problems(result)[0].startswith("privacy could not be checked: no answer to")
    assert problems(result, allow_public_reads=True) == []


def test_dropped_stranger_connection_is_a_failure_not_a_pass():
    result = _check("hangs-up")
    assert result.recipient_read and result.leaks == []
    assert result.unverified == [f"asking as {LOGGED_IN} failed (ConnectionClosedOK)"]
    assert problems(result) != []


def test_refused_and_unreachable_relays_are_reported():
    refused = RelayResult("wss://r.example", publish_error="blocked: pay first")
    assert problems(refused) == ["refused the message: blocked: pay first"]
    result = asyncio.run(check_relay("ws://127.0.0.1:9", timeout=1))
    assert not result.published and "connection failed" in result.publish_error
    assert len(problems(result)) == 1


@pytest.mark.parametrize(
    ("url", "insecure", "bad"),
    [
        ("wss://relay.example", False, False),
        ("ws://localhost:7777", False, True),
        ("ws://localhost:7777", True, False),
        ("https://relay.example", False, True),
        ("wss://user:secret@relay.example", False, True),
        ("wss://relay.example/?token=1", False, True),
    ],
)
def test_only_wss_urls_unless_insecure_is_allowed(url, insecure, bad):
    assert (url_problem(url, insecure) is not None) is bad


def _run(modes, repeat_first: bool = False) -> int:
    async def body(urls):
        return await run(urls + urls[:1] if repeat_first else urls, False, True, timeout=3)

    return asyncio.run(_with_relays(modes, body))


def test_run_passes_only_when_every_relay_passes_and_two_do(capsys):
    assert _run(["gated", "gated"]) == 0
    assert "2 of 2 relays passed." in capsys.readouterr().out

    assert _run(["gated", "open"]) == 1
    assert "needs at least two relays" in capsys.readouterr().out

    # Two good relays do not excuse a third that would be signed into the config with them.
    assert _run(["gated", "gated", "open"]) == 1
    out = capsys.readouterr().out
    assert "2 of 3 relays passed." in out and "Remove or replace the failing relays" in out


def test_run_counts_a_relay_listed_twice_once(capsys):
    assert _run(["gated"], repeat_first=True) == 1
    assert "1 of 1 relays passed." in capsys.readouterr().out


def test_slow_history_is_reported(monkeypatch, capsys):
    monkeypatch.setattr(checker, "SLOW_READ_SECONDS", 0.0)
    assert _run(["gated", "gated"]) == 0
    assert "(slow:" in capsys.readouterr().out
