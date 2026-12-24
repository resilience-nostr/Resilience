"""Background jobs, run as a second process: `python -m app.worker`.

Every minute it purges old replay-protection ids. Every 6 hours it re-runs the NIP-05 check
on approved organisations, and suspends one whose website fails it twice, six hours or more
apart. Every minute it also expires abandoned disbursements; payments already marked `PAYING`
stay pending until the wallet's outcome is recorded.

Where a separate process costs money (Render's free plan has no background workers), set
RUN_WORKER_IN_API=true and the API runs the same loop in a thread instead. A sleeping free
instance pauses the jobs too; they catch up within a minute of the next request."""

import logging
import threading
import time
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.db.models import Organization
from app.db.session import get_engine
from app.directory.nip05 import Fetcher, check_nip05, make_fetcher
from app.payments.service import expire_disbursements
from app.settings import get_settings

log = logging.getLogger("worker")
NIP05_EVERY_SECONDS = 6 * 3600
# How long a website may keep failing the check before its organisation is suspended. One
# round, so a maintenance page or a placeholder served for an hour never suspends anyone.
NIP05_GRACE_SECONDS = NIP05_EVERY_SECONDS


def purge_seen_auth_events() -> int:
    keep = 2 * get_settings().nip98_window_seconds
    with get_engine().begin() as conn:
        result = conn.execute(
            text("DELETE FROM seen_auth_events WHERE seen_at < now() - make_interval(secs => :s)"),
            {"s": keep},
        )
    return result.rowcount


def recheck_nip05(fetch: Fetcher | None = None, now: datetime | None = None) -> dict[str, int]:
    """Suspends an approved organisation when its website definitely stops vouching for its
    key and still does NIP05_GRACE_SECONDS later, with no passing check in between. The first
    failure only starts the clock. A timeout or a 5xx is logged and not held against it."""
    fetch = fetch or make_fetcher(get_settings())
    # One timestamp for the whole round: rounds start at least NIP05_EVERY_SECONDS apart, so a
    # website that fails two rounds running is always past the grace period on the second.
    now = now or datetime.now(UTC)
    grace = timedelta(seconds=NIP05_GRACE_SECONDS)
    counts = {"verified": 0, "failing": 0, "suspended": 0, "unreachable": 0}
    with Session(get_engine()) as db:
        orgs = db.scalars(
            select(Organization).where(Organization.status == "approved").with_for_update()
        ).all()
        for org in orgs:
            result = check_nip05(org.domain, org.nostr_pubkey, fetch)
            if result.ok:
                org.nip05_verified_at = now
                org.nip05_failing_since = None
                counts["verified"] += 1
            elif not result.definitive:
                # Says nothing either way, so it neither starts nor clears a run of failures.
                counts["unreachable"] += 1
                log.info("could not check %s: %s", org.domain, result.reason)
            elif org.nip05_failing_since is None or now - org.nip05_failing_since < grace:
                org.nip05_failing_since = org.nip05_failing_since or now
                counts["failing"] += 1
                log.warning(
                    "%s fails its website check (%s) since %s; it is suspended if a check "
                    "%d hours or more after that still fails",
                    org.domain,
                    result.reason,
                    org.nip05_failing_since.strftime("%Y-%m-%d %H:%M UTC"),
                    NIP05_GRACE_SECONDS // 3600,
                )
            else:
                org.status = "suspended"
                counts["suspended"] += 1
                log.warning("suspended %s: %s", org.domain, result.reason)
        db.commit()
    return counts


def run(stop: threading.Event | None = None) -> None:
    """Run the jobs once a minute until `stop` is set (forever when there is none)."""
    stop = stop or threading.Event()
    last_nip05 = float("-inf")
    while not stop.is_set():
        try:
            removed = purge_seen_auth_events()
            if removed:
                log.info("purged %d seen auth events", removed)
            expired = expire_disbursements()
            if any(expired.values()):
                log.info("expired disbursements: %s", expired)
        except Exception:
            log.exception("periodic maintenance failed")
        if time.monotonic() - last_nip05 >= NIP05_EVERY_SECONDS:
            try:
                log.info("nip05 recheck: %s", recheck_nip05())
            except Exception:
                log.exception("nip05 recheck failed")
            last_nip05 = time.monotonic()
        stop.wait(60)


def start_in_background() -> tuple[threading.Thread, threading.Event]:
    """Start `run` in a daemon thread; set the returned event to stop it."""
    if not log.handlers and not logging.getLogger().handlers:
        # uvicorn only configures its own loggers, so without a handler here every INFO line of
        # this module is dropped and the host's logs cannot show that the jobs run at all.
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s:     %(name)s: %(message)s"))
        log.addHandler(handler)
        log.setLevel(logging.INFO)
    log.info("background jobs are running inside the API process")
    stop = threading.Event()
    thread = threading.Thread(target=run, args=(stop,), name="resilience-worker", daemon=True)
    thread.start()
    return thread, stop


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    run()


if __name__ == "__main__":
    main()
