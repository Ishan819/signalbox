"""Pieces shared by the live sync modes (gmail_sync, imap_sync).

* a local Signal JSON cache of recent inbox + sent mail (sent mail builds the relationship graph)
* a sidecar listing which messages were already marked, so nothing is ever marked twice
* corrupt-file recovery: an unreadable cache or sidecar is moved aside as *.corrupt-<time>
* run_watch(): repeat a sync forever; one failed cycle is reported and retried next time, but a
  "fatal" error (revoked credentials, wrong password) stops the loop, because retrying can't fix it
"""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path

from .loaders import atomic_write_text, load_json
from .models import Identity, Message


def report(on_problem, text: str) -> None:
    if on_problem:
        on_problem(text)


def set_aside(path: Path, on_problem, why: str) -> None:
    """Move a corrupt state file out of the way (kept for inspection) so the sync can rebuild it."""
    backup = path.with_name(f"{path.name}.corrupt-{datetime.now():%Y%m%d-%H%M%S}")
    path.replace(backup)
    report(on_problem, f"{path} was unreadable ({why}); moved to {backup.name} and starting fresh")


def load_cache(path: Path, name: str, addresses, on_problem=None) -> tuple[Identity, dict[str, Message]]:
    addresses = {addresses} if isinstance(addresses, str) else set(addresses)
    if path.exists():
        try:
            me, msgs = load_json(path)
            me.addresses |= {a.strip().lower() for a in addresses}
            return me, {m.id: m for m in msgs}
        except ValueError as exc:
            set_aside(path, on_problem, str(exc))
    return Identity(name, addresses), {}


def state_path(cache_path: Path) -> Path:
    return cache_path.with_suffix(".labeled.json")


def load_labeled_ids(path: Path, on_problem=None) -> set[str]:
    if not path.exists():
        return set()
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, list) or not all(isinstance(x, str) for x in data):
            raise ValueError("expected a JSON list of message ids")
        return set(data)
    except ValueError as exc:
        set_aside(path, on_problem, str(exc))
        return set()


def save_labeled_ids(path: Path, ids: set[str]) -> None:
    atomic_write_text(path, json.dumps(sorted(ids)))


def run_watch(sync, interval: float = 600, max_iterations: int | None = None, on_sync=None,
              sleep=time.sleep, fatal: tuple[type[BaseException], ...] = ()) -> None:
    """Call `sync()` every `interval` seconds, forever (or `max_iterations` times, for tests).

    `on_sync(newly_marked, error)` runs after every cycle, win or lose. An exception in `fatal`
    is reported and re-raised (the loop stops); any other exception is reported and retried.
    """
    i = 0
    while max_iterations is None or i < max_iterations:
        error = newly = None
        try:
            newly = sync()
        except fatal as exc:
            if on_sync:
                on_sync([], exc)
            raise
        except Exception as exc:
            error = exc
        if on_sync:
            on_sync(newly or [], error)
        i += 1
        if max_iterations is None or i < max_iterations:
            sleep(interval)
