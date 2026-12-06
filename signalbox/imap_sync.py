"""IMAP live mode: the same cache -> score -> mark loop as gmail_sync, for any IMAP provider.

Uses only the standard library's imaplib. The password comes from an environment variable or the
macOS Keychain at run time and is never written to a file. Most providers want an app-specific
password (Yahoo, iCloud, Fastmail, Gmail with 2-step verification), not your normal one.

Outlook.com / Hotmail / Microsoft 365 are not supported: Microsoft turned off password logins for
IMAP (basic auth) and only accepts OAuth there.

What it touches on the server:
  * reading never marks mail as read (folders are opened read-only, bodies fetched with BODY.PEEK)
  * "needs you" is shown with the standard \\Flagged flag (a flag or star in every mail app), or
    with a `Needs-You` keyword (--mark keyword) on servers that allow custom keywords
  * once you reply in the thread, the flag comes off again, but only on messages Signal flagged;
    a message you'd already flagged yourself is left alone

Message ids in the cache are "<folder>/<UIDVALIDITY>/<UID>", the stable IMAP address of a message.
"""
from __future__ import annotations

import email
import imaplib
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from email import policy
from pathlib import Path

from .loaders import message_from_email, save_json
from .models import Message
from .scorer import Triager
from .syncing import load_cache, load_labeled_ids, report, run_watch, save_labeled_ids, state_path

# provider -> (IMAP host, Sent folder names to try if the server doesn't tag one with \Sent)
PROVIDERS = {
    "gmail": ("imap.gmail.com", ["[Gmail]/Sent Mail"]),
    "yahoo": ("imap.mail.yahoo.com", ["Sent"]),
    "icloud": ("imap.mail.me.com", ["Sent Messages", "Sent"]),
    "fastmail": ("imap.fastmail.com", ["Sent"]),
}
COMMON_SENT = ["Sent", "Sent Items", "Sent Messages", "Sent Mail", "INBOX.Sent"]
MICROSOFT_HOSTS = ("outlook.office365.com", "imap-mail.outlook.com", "outlook.com", "office365.com", "hotmail.com")
KEYWORD = "Needs-You"
MARKS = ("flag", "keyword", "none")
KEYCHAIN_SERVICE = "signalbox-imap"
_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


class ImapAuthError(Exception):
    """Login rejected, or no password available. Retrying won't help, so watch() stops."""


class ImapError(Exception):
    """The server answered a command with an error."""


class ImapConnectionError(ImapError):
    """The server couldn't be reached, or the connection dropped. Fails the whole sync (retried next cycle)."""


# ------------------------------------------------------------------ password
def get_password(user: str, env_var: str = "SIGNAL_IMAP_PASSWORD", keychain: bool = False,
                 service: str = KEYCHAIN_SERVICE, environ=os.environ, run=subprocess.run,
                 platform: str = sys.platform) -> str:
    """From the macOS Keychain (`keychain=True`) or the `env_var` environment variable."""
    if keychain:
        if platform != "darwin":
            raise ImapAuthError("--keychain needs macOS; use the environment variable instead")
        try:
            out = run(["security", "find-generic-password", "-s", service, "-a", user, "-w"],
                      capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ImapAuthError(f"couldn't run the macOS `security` tool ({exc})") from exc
        if out.returncode != 0 or not out.stdout.strip():
            raise ImapAuthError(
                f"no Keychain password for service {service!r}, account {user!r}. Add it with:\n"
                f"  security add-generic-password -s {service} -a {user} -w")
        return out.stdout.rstrip("\n")
    password = environ.get(env_var)
    if not password:
        raise ImapAuthError(f"no password: set ${env_var} (an app password from your provider) "
                            f"or store one in the macOS Keychain and pass --keychain")
    return password


def is_microsoft(host: str) -> bool:
    host = host.lower()
    return any(host == h or host.endswith("." + h) for h in MICROSOFT_HOSTS)


# ------------------------------------------------------------------ IMAP client
def _quote(folder: str) -> str:
    return '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _imap_date(d: datetime) -> str:
    return f"{d.day:02d}-{_MONTHS[d.month - 1]}-{d.year}"        # SEARCH SINCE wants English months


_LIST_LINE = re.compile(rb'\((?P<flags>[^)]*)\)\s+(?:"(?:[^"\\]|\\.)*"|NIL)\s+(?P<name>.+)$')


def _parse_list_line(line: bytes) -> tuple[set[str], str] | None:
    m = _LIST_LINE.match(line.strip())
    if not m:
        return None
    name = m.group("name").decode("utf-8", "replace").strip()
    if name.startswith('"') and name.endswith('"'):
        name = re.sub(r'\\(.)', r'\1', name[1:-1])
    return {f.lower() for f in m.group("flags").decode().split()}, name


class ImapMailbox:
    """A thin, testable wrapper over an imaplib connection (anything with imaplib's interface)."""

    def __init__(self, conn):
        self.conn = conn
        self.selected: tuple[str, bool] | None = None

    def _ok(self, result, what: str):
        typ, data = result
        if typ != "OK":
            raise ImapError(f"{what} failed: {data!r}")
        return data

    def _call(self, what: str, fn, *args, **kw):
        try:
            return self._ok(fn(*args, **kw), what)
        except imaplib.IMAP4.abort as exc:          # connection dropped
            raise ImapConnectionError(f"{what}: connection lost ({exc})") from exc
        except imaplib.IMAP4.error as exc:
            raise ImapError(f"{what}: {exc}") from exc
        except OSError as exc:
            raise ImapConnectionError(f"{what}: {exc}") from exc

    def select(self, folder: str, readonly: bool = True) -> str:
        """Open `folder` (read-only = EXAMINE, which never changes \\Seen). Returns its UIDVALIDITY."""
        self._call(f"opening {folder}", self.conn.select, _quote(folder), readonly=readonly)
        self.selected = (folder, readonly)
        _, data = self.conn.response("UIDVALIDITY")
        return (data[0] or b"0").decode() if data and data[0] else "0"

    def find_sent_folder(self, preferred: list[str]) -> str | None:
        """The folder tagged \\Sent (RFC 6154), else the first known Sent name that exists."""
        names = []
        for line in self._call("listing folders", self.conn.list) or []:
            if isinstance(line, bytes):
                parsed = _parse_list_line(line)
                if parsed:
                    flags, name = parsed
                    if "\\sent" in flags:
                        return name
                    names.append(name)
        lowered = {n.lower(): n for n in names}
        for candidate in preferred + COMMON_SENT:
            if candidate.lower() in lowered:
                return lowered[candidate.lower()]
        return None

    def recent_uids(self, folder: str, since: datetime, limit: int) -> tuple[str, list[str]]:
        validity = self.select(folder, readonly=True)
        data = self._call(f"searching {folder}", self.conn.uid, "SEARCH", "SINCE", _imap_date(since))
        uids = (data[0] or b"").split() if data else []
        uids = sorted(uids, key=int)[-limit:]
        return validity, [u.decode() for u in uids]

    def fetch(self, uid: str) -> bytes:
        """The raw message, without setting \\Seen."""
        data = self._call(f"fetching UID {uid}", self.conn.uid, "FETCH", uid, "(BODY.PEEK[])")
        for part in data or []:
            if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], bytes):
                return part[1]
        raise ImapError(f"fetching UID {uid}: no message body in the response")

    def flags(self, uid: str) -> set[str]:
        data = self._call(f"reading flags of UID {uid}", self.conn.uid, "FETCH", uid, "(FLAGS)")
        for part in data or []:
            raw = part[0] if isinstance(part, tuple) else part
            if isinstance(raw, bytes):
                m = re.search(rb"FLAGS \(([^)]*)\)", raw)
                if m:
                    return {f.lower() for f in m.group(1).decode().split()}
        return set()

    def supports_keywords(self) -> bool:
        """Can this folder store custom keywords? (PERMANENTFLAGS contains \\*; needs a read-write select.)"""
        _, data = self.conn.response("PERMANENTFLAGS")
        return any(b"\\*" in d for d in data or [] if isinstance(d, bytes))

    def store(self, uid: str, flag: str, add: bool) -> None:
        op = "+FLAGS" if add else "-FLAGS"
        self._call(f"{'setting' if add else 'clearing'} {flag} on UID {uid}",
                   self.conn.uid, "STORE", uid, op, f"({flag})")

    def logout(self) -> None:
        try:
            self.conn.logout()
        except Exception:
            pass


def connect(host: str, user: str, password: str, port: int = 993, imap_factory=imaplib.IMAP4_SSL,
            timeout: float = 60) -> ImapMailbox:
    try:
        conn = imap_factory(host, port, timeout=timeout)
    except OSError as exc:
        raise ImapConnectionError(f"couldn't connect to {host}:{port} ({exc})") from exc
    try:
        typ, data = conn.login(user, password)
    except imaplib.IMAP4.error as exc:
        hint = (" Microsoft accounts (Outlook.com, Hotmail, Microsoft 365) no longer accept passwords over"
                " IMAP, so imap-sync can't log in to them." if is_microsoft(host) else
                " Most providers need an app-specific password here, not your normal one.")
        raise ImapAuthError(f"{host} rejected the login for {user}: {exc}.{hint}") from exc
    except OSError as exc:
        raise ImapConnectionError(f"lost the connection to {host} while logging in ({exc})") from exc
    if typ != "OK":
        raise ImapAuthError(f"{host} rejected the login for {user}: {data!r}")
    return ImapMailbox(conn)


# ------------------------------------------------------------------ sync
def _uid(msg_id: str) -> tuple[str, str, str] | None:
    folder, _, rest = msg_id.rpartition("/")
    folder, _, validity = folder.rpartition("/")
    return (folder, validity, rest) if folder and validity and rest else None


def sync_once(mailbox: ImapMailbox, cache_path: str | Path, addresses, name: str = "Me", limit: int = 50,
              days: int = 7, sent_folder: str | None = None, preferred_sent: list[str] | None = None,
              mark: str = "flag", dry_run: bool = False, on_problem=None, on_unlabeled=None,
              model=None, now: datetime | None = None) -> list[Message]:
    """One pass over INBOX + Sent. Returns the inbox messages newly marked as needing you."""
    if mark not in MARKS:
        raise ValueError(f"mark must be one of {MARKS}")
    cache_path = Path(cache_path)
    side = state_path(cache_path)
    me, by_id = load_cache(cache_path, name, addresses, on_problem)
    marked = load_labeled_ids(side, on_problem)
    since = (now or datetime.now(timezone.utc)) - timedelta(days=days)

    sent = sent_folder or mailbox.find_sent_folder(preferred_sent or [])
    if sent is None:
        report(on_problem, "couldn't find your Sent folder (pass --sent-folder); without sent mail Signal "
                           "can't see who you write to")
    inbox_validity = None
    fetched_inbox: set[str] = set()
    for folder, is_inbox in (("INBOX", True), (sent, False)):
        if folder is None:
            continue
        validity, uids = mailbox.recent_uids(folder, since, limit)
        if is_inbox:
            inbox_validity = validity
        for uid in uids:
            msg_id = f"{folder}/{validity}/{uid}"
            if msg_id not in by_id:
                try:
                    raw = mailbox.fetch(uid)
                    parsed = email.message_from_bytes(raw, policy=policy.compat32)
                    by_id[msg_id] = message_from_email(parsed, fallback_id=msg_id, id=msg_id)
                except ImapConnectionError:
                    raise
                except Exception as exc:          # one unparseable message never stops the sync
                    report(on_problem, f"skipped {folder} UID {uid}: {exc}")
                    continue
            if is_inbox:
                fetched_inbox.add(msg_id)

    save_json(cache_path, me, list(by_id.values()))
    ranked = {t.message.id: t for t in Triager(me, list(by_id.values()), model=model).triage()}

    flag = "\\Flagged" if mark == "flag" else KEYWORD
    writable = False

    def open_inbox_for_writing() -> bool:
        nonlocal writable
        if not writable:
            mailbox.select("INBOX", readonly=False)
            if mark == "keyword" and not mailbox.supports_keywords():
                raise ImapError("this server doesn't allow custom keywords; use --mark flag")
            writable = True
        return True

    newly: list[Message] = []
    for msg_id in sorted(fetched_inbox - marked):
        t = ranked.get(msg_id)
        if t is None or t.tier != "needs_you":
            continue
        if not dry_run and mark != "none":
            uid = msg_id.rsplit("/", 1)[1]
            try:
                open_inbox_for_writing()
                if flag.lower() in mailbox.flags(uid):
                    continue          # already flagged (by you): not ours to set, so never ours to clear
                mailbox.store(uid, flag, add=True)
            except ImapConnectionError:
                raise
            except ImapError as exc:
                report(on_problem, f"couldn't mark {msg_id} ({t.message.subject!r}): {exc}")
                continue
            marked.add(msg_id)
            save_labeled_ids(side, marked)
        elif not dry_run:
            marked.add(msg_id)        # --mark none: remember it so it's reported once
            save_labeled_ids(side, marked)
        newly.append(t.message)

    for msg_id in sorted(marked):
        t = ranked.get(msg_id)
        if t is None or not t.replied:
            continue
        if not dry_run:
            parts = _uid(msg_id)
            if mark != "none" and parts and parts[0] == "INBOX" and parts[1] == inbox_validity:
                try:
                    open_inbox_for_writing()
                    mailbox.store(parts[2], flag, add=False)
                except ImapConnectionError:
                    raise
                except ImapError as exc:
                    report(on_problem, f"couldn't unmark {msg_id} ({t.message.subject!r}): {exc}")
                    continue
            marked.discard(msg_id)
            save_labeled_ids(side, marked)
        if on_unlabeled:
            on_unlabeled(t.message)
    return newly


def watch(mailbox_factory, cache_path: str | Path, interval: float = 600, max_iterations: int | None = None,
          on_sync=None, sleep=time.sleep, **sync_kwargs) -> None:
    """sync_once every `interval` seconds with a fresh connection each cycle. Stops on ImapAuthError."""
    def one():
        mailbox = mailbox_factory()
        try:
            return sync_once(mailbox, cache_path, **sync_kwargs)
        finally:
            mailbox.logout()
    run_watch(one, interval=interval, max_iterations=max_iterations, on_sync=on_sync, sleep=sleep,
              fatal=(ImapAuthError,))
