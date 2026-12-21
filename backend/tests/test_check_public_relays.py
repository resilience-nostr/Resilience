"""scripts/check_public_relays.py against small in-process relays with known behaviour."""

import asyncio
import json

import pytest
from websockets.asyncio.server import serve

import scripts.check_public_relays as checker
from scripts.check_public_relays import RelayResult, check_relay, problems, run, url_problem


@pytest.fixture(autouse=True)
def fast_waits(monkeypatch):
    """The fakes answer at once; keep the waits sized for real relays out of the test run."""
    monkeypatch.setattr(checker, "CONNECT_AUTH_WAIT", 0.05)
    monkeypatch.setattr(checker, "LOGIN_WAIT", 0.5)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(checker.asyncio, "sleep", lambda _s: real_sleep(0))


class FakeRelay:
    """Just enough NIP-01 and NIP-42 to stand in for a hosted relay.

    gated:    like nip17.com: challenges only once a client subscribes, and serves gift wraps
              only to the logged-in key named in their p tag.
    open:     like most public relays: no login, serves anything to anyone.
    drops:    accepts events and never returns them.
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
                wanted = set(query.get("#p", []))
                if self.mode == "gated":
                    if authed is None:
                        await ws.send(json.dumps(["AUTH", challenge]))
                        await ws.send(json.dumps(["CLOSED", sub, "auth-required: log in first"]))
                        continue
                    if wanted != {authed}:
                        await ws.send(json.dumps(["CLOSED", sub, "blocked: only your own"]))
                        continue
                for event in self.events:
                    if {t[1] for t in event["tags"] if t[0] == "p"} & wanted:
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


def test_gated_relay_passes():
    result = asyncio.run(_with_relays(["gated"], lambda urls: check_relay(urls[0], timeout=3)))
    assert result.published and result.recipient_read
    assert not result.anonymous_read and not result.other_read
    assert problems(result) == []


def test_open_relay_fails_for_exposing_recipients_unless_allowed():
    result = asyncio.run(_with_relays(["open"], lambda urls: check_relay(urls[0], timeout=3)))
    assert result.recipient_read and result.anonymous_read
    assert problems(result) == ["serves message envelopes to anyone without login"]
    assert problems(result, allow_public_reads=True) == []


def test_relay_that_never_returns_messages_fails():
    result = asyncio.run(_with_relays(["drops"], lambda urls: check_relay(urls[0], timeout=2)))
    assert result.published and not result.recipient_read
    assert "did not deliver" in problems(result)[0]


def test_refused_and_unreachable_relays_are_reported():
    refused = RelayResult("wss://r.example", publish_error="blocked: pay first")
    assert problems(refused) == ["refused the message: blocked: pay first"]
    result = asyncio.run(check_relay("ws://127.0.0.1:9", timeout=1))
    assert not result.published and "connection failed" in result.publish_error


@pytest.mark.parametrize(
    ("url", "insecure", "bad"),
    [
        ("wss://nip17.com", False, False),
        ("ws://localhost:7777", False, True),
        ("ws://localhost:7777", True, False),
        ("https://nip17.com", False, True),
    ],
)
def test_only_wss_urls_unless_insecure_is_allowed(url, insecure, bad):
    assert (url_problem(url, insecure) is not None) is bad


def test_run_needs_two_passing_relays(capsys):
    code = asyncio.run(_with_relays(["gated", "open"], lambda urls: run(urls, False, True)))
    assert code == 1
    assert "1 relay(s) passed" in capsys.readouterr().out
    code = asyncio.run(_with_relays(["gated", "gated"], lambda urls: run(urls, False, True)))
    assert code == 0
