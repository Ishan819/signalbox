import imaplib
import json
import subprocess
from datetime import datetime, timezone

import pytest

from signalbox import imap_sync
from signalbox.__main__ import main
from signalbox.imap_sync import (ImapAuthError, ImapConnectionError, ImapMailbox, connect, get_password,
                                 sync_once, watch)
from signalbox.loaders import load_json

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)


def raw_email(sender, to, subject, body, msg_id, date="Wed, 25 Nov 2026 10:00:00 +0000", refs=None):
    lines = [f"From: {sender}", f"To: {to}", f"Subject: {subject}", f"Date: {date}", f"Message-ID: {msg_id}"]
    if refs:
        lines += [f"In-Reply-To: {refs}", f"References: {refs}"]
    return ("\r\n".join(lines) + "\r\n\r\n" + body + "\r\n").encode()


ASK = raw_email("Priya Shah <priya@x.org>", "me@x.com", "Quick favor",
                "Could you review my PR before 5pm today?", "<ask1@x.org>")
NEWS = raw_email("digest@news.example", "me@x.com", "Roundup", "Check out these articles.", "<n1@news>")
REPLY = raw_email("me@x.com", "priya@x.org", "Re: Quick favor", "Done!", "<r1@x.com>",
                  date="Wed, 25 Nov 2026 11:00:00 +0000", refs="<ask1@x.org>")


class FakeIMAP:
    """Just enough of imaplib.IMAP4's interface (return shapes included) to drive ImapMailbox."""

    def __init__(self, folders, list_lines=None, password="app-pw", keywords=True, validity=b"7"):
        self.folders = {name: {uid: [raw, set(flags)] for uid, (raw, flags) in msgs.items()}
                        for name, msgs in folders.items()}
        self.list_lines = list_lines if list_lines is not None else [
            b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasNoChildren \\Sent) "/" "Sent Items"']
        self.password, self.keywords, self.validity = password, keywords, validity
        self.selected = None
        self.readonly = None
        self.responses = {}
        self.log = []
        self.logged_out = False

    def login(self, user, password):
        if password != self.password:
            raise imaplib.IMAP4.error("[AUTHENTICATIONFAILED] Invalid credentials")
        return "OK", [b"Logged in"]

    def list(self):
        return "OK", list(self.list_lines)

    def select(self, mailbox, readonly=False):
        name = mailbox.strip('"')
        if name not in self.folders:
            return "NO", [b"no such folder"]
        self.selected, self.readonly = name, readonly
        self.responses = {"UIDVALIDITY": [self.validity],
                          "PERMANENTFLAGS": [b"(\\Flagged \\Seen \\*)" if self.keywords else b"(\\Flagged \\Seen)"]}
        self.log.append(("SELECT", name, readonly))
        return "OK", [str(len(self.folders[name])).encode()]

    def response(self, code):
        return code, self.responses.pop(code, [None])

    def uid(self, command, *args):
        box = self.folders[self.selected]
        self.log.append((command, *args))
        if command == "SEARCH":
            return "OK", [" ".join(str(u) for u in sorted(box)).encode()]
        if command == "FETCH":
            uid, what = int(args[0]), args[1]
            if what == "(BODY.PEEK[])":
                return "OK", [(f"{uid} (UID {uid} BODY[] {{{len(box[uid][0])}}}".encode(), box[uid][0]), b")"]
            flags = " ".join(sorted(box[uid][1]))
            return "OK", [f"{uid} (UID {uid} FLAGS ({flags}))".encode()]
        if command == "STORE":
            assert not self.readonly, "STORE on a read-only (EXAMINE) folder"
            uid, op, flags = int(args[0]), args[1], args[2].strip("()")
            (box[uid][1].add if op == "+FLAGS" else box[uid][1].discard)(flags)
            return "OK", [b"stored"]
        raise AssertionError(command)

    def logout(self):
        self.logged_out = True
        return "BYE", []


def mailbox(**folders):
    fake = FakeIMAP(folders or {"INBOX": {1: (ASK, ()), 2: (NEWS, ())}, "Sent Items": {}})
    return ImapMailbox(fake), fake


def flags(fake, folder, uid):
    return fake.folders[folder][uid][1]


def test_sync_flags_needs_you_and_caches_everything(tmp_path):
    box, fake = mailbox()
    cache = tmp_path / "cache.json"
    newly = sync_once(box, cache, {"me@x.com"}, now=NOW)
    assert [m.subject for m in newly] == ["Quick favor"]
    assert flags(fake, "INBOX", 1) == {"\\Flagged"} and flags(fake, "INBOX", 2) == set()
    me, msgs = load_json(cache)
    assert me.addresses == {"me@x.com"}
    assert {m.id for m in msgs} == {"INBOX/7/1", "INBOX/7/2"}
    assert json.loads(cache.with_suffix(".labeled.json").read_text()) == ["INBOX/7/1"]


def test_reading_never_marks_mail_as_read(tmp_path):
    box, fake = mailbox()
    sync_once(box, tmp_path / "c.json", {"me@x.com"}, now=NOW, dry_run=True)
    assert all(readonly for op, *rest in fake.log if op == "SELECT" for readonly in rest[1:])
    assert all(args[1] == "(BODY.PEEK[])" for op, *args in fake.log if op == "FETCH")
    assert not any(op == "STORE" for op, *_ in fake.log)
    assert all(not f for msgs in fake.folders.values() for _, f in msgs.values())


def test_second_run_does_not_refetch_or_reflag(tmp_path):
    box, fake = mailbox()
    sync_once(box, tmp_path / "c.json", {"me@x.com"}, now=NOW)
    fake.log.clear()
    assert sync_once(box, tmp_path / "c.json", {"me@x.com"}, now=NOW) == []
    assert not any(op in ("FETCH", "STORE") for op, *_ in fake.log)


def test_flag_comes_off_once_you_reply(tmp_path):
    box, fake = mailbox()
    cache = tmp_path / "c.json"
    sync_once(box, cache, {"me@x.com"}, now=NOW)
    fake.folders["Sent Items"][1] = [REPLY, set()]
    unflagged = []
    sync_once(box, cache, {"me@x.com"}, now=NOW, on_unlabeled=unflagged.append)
    assert [m.subject for m in unflagged] == ["Quick favor"]
    assert flags(fake, "INBOX", 1) == set()
    assert json.loads(cache.with_suffix(".labeled.json").read_text()) == []


def test_a_flag_you_set_yourself_is_never_cleared(tmp_path):
    box, fake = mailbox(INBOX={1: (ASK, ("\\Flagged",))}, **{"Sent Items": {}})
    cache = tmp_path / "c.json"
    assert sync_once(box, cache, {"me@x.com"}, now=NOW) == []
    fake.folders["Sent Items"][1] = [REPLY, set()]
    sync_once(box, cache, {"me@x.com"}, now=NOW)
    assert flags(fake, "INBOX", 1) == {"\\Flagged"}


def test_keyword_mode(tmp_path):
    box, fake = mailbox()
    sync_once(box, tmp_path / "c.json", {"me@x.com"}, now=NOW, mark="keyword")
    assert flags(fake, "INBOX", 1) == {"Needs-You"}


def test_keyword_mode_on_a_server_without_keywords_reports_it(tmp_path):
    box, fake = mailbox()
    fake.keywords = False
    problems = []
    assert sync_once(box, tmp_path / "c.json", {"me@x.com"}, now=NOW, mark="keyword",
                     on_problem=problems.append) == []
    assert "custom keywords" in problems[0] and flags(fake, "INBOX", 1) == set()


def test_mark_none_reports_once_without_touching_the_server(tmp_path):
    box, fake = mailbox()
    assert len(sync_once(box, tmp_path / "c.json", {"me@x.com"}, now=NOW, mark="none")) == 1
    assert sync_once(box, tmp_path / "c.json", {"me@x.com"}, now=NOW, mark="none") == []
    assert not any(op == "STORE" for op, *_ in fake.log)


def test_sent_folder_found_by_name_when_not_tagged(tmp_path):
    box, fake = mailbox(INBOX={1: (ASK, ())}, **{"Sent Messages": {1: (REPLY, ())}})
    fake.list_lines = [b'(\\HasNoChildren) "/" INBOX', b'(\\HasNoChildren) "/" "Sent Messages"']
    sync_once(box, tmp_path / "c.json", {"me@x.com"}, now=NOW, preferred_sent=["Sent Messages"])
    _, msgs = load_json(tmp_path / "c.json")
    assert "Sent Messages/7/1" in {m.id for m in msgs}


def test_missing_sent_folder_is_a_warning_not_a_failure(tmp_path):
    box, fake = mailbox(INBOX={1: (ASK, ())})
    fake.list_lines = [b'(\\HasNoChildren) "/" INBOX']
    problems = []
    assert len(sync_once(box, tmp_path / "c.json", {"me@x.com"}, now=NOW, on_problem=problems.append)) == 1
    assert "Sent folder" in problems[0]


def test_unparseable_message_is_skipped(tmp_path):
    box, fake = mailbox(INBOX={1: (ASK, ()), 2: (b"\xff\xfe garbage", ())}, **{"Sent Items": {}})
    original = imap_sync.message_from_email

    def picky(msg, fallback_id, id=None):
        if id.endswith("/2"):
            raise ValueError("bad headers")
        return original(msg, fallback_id, id=id)

    problems = []
    imap_sync.message_from_email, saved = picky, imap_sync.message_from_email
    try:
        newly = sync_once(box, tmp_path / "c.json", {"me@x.com"}, now=NOW, on_problem=problems.append)
    finally:
        imap_sync.message_from_email = saved
    assert len(newly) == 1 and "UID 2" in problems[0]


def test_connection_drop_fails_the_cycle(tmp_path):
    box, fake = mailbox()

    def dropped(*a, **kw):
        raise imaplib.IMAP4.abort("socket closed")

    fake.uid = dropped
    with pytest.raises(ImapConnectionError):
        sync_once(box, tmp_path / "c.json", {"me@x.com"}, now=NOW)


def test_connect_maps_a_rejected_login_to_auth_error():
    fake = FakeIMAP({"INBOX": {}})
    assert isinstance(connect("imap.x", "me@x.com", "app-pw", imap_factory=lambda *a, **kw: fake), ImapMailbox)
    with pytest.raises(ImapAuthError, match="app-specific password"):
        connect("imap.x", "me@x.com", "wrong", imap_factory=lambda *a, **kw: fake)


def test_connect_maps_network_errors():
    def unreachable(*a, **kw):
        raise OSError("no route to host")
    with pytest.raises(ImapConnectionError):
        connect("imap.x", "me@x.com", "pw", imap_factory=unreachable)


def test_watch_stops_on_auth_error_and_retries_other_failures(tmp_path):
    box, _ = mailbox()
    calls, cycles = [], []

    def factory():
        calls.append(1)
        if len(calls) == 1:
            raise ImapConnectionError("timed out")
        if len(calls) == 3:
            raise ImapAuthError("password changed")
        return box

    with pytest.raises(ImapAuthError):
        watch(factory, tmp_path / "c.json", interval=1, max_iterations=5, sleep=lambda s: None,
              on_sync=lambda newly, err: cycles.append((len(newly), type(err).__name__ if err else None)),
              addresses={"me@x.com"}, now=NOW)
    assert cycles == [(0, "ImapConnectionError"), (1, None), (0, "ImapAuthError")]


# ------------------------------------------------------------ password
def test_password_from_env():
    assert get_password("me@x.com", environ={"SIGNAL_IMAP_PASSWORD": "s3cret"}) == "s3cret"
    assert get_password("me@x.com", env_var="MY_PW", environ={"MY_PW": "x"}) == "x"
    with pytest.raises(ImapAuthError, match="SIGNAL_IMAP_PASSWORD"):
        get_password("me@x.com", environ={})


def test_password_from_keychain():
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="kc-pass\n", stderr="")

    assert get_password("me@x.com", keychain=True, run=run, platform="darwin", environ={}) == "kc-pass"
    assert calls == [["security", "find-generic-password", "-s", "signalbox-imap", "-a", "me@x.com", "-w"]]


def test_keychain_missing_entry_and_non_mac():
    def missing(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 44, stdout="", stderr="not found")
    with pytest.raises(ImapAuthError, match="add-generic-password"):
        get_password("me@x.com", keychain=True, run=missing, platform="darwin")
    with pytest.raises(ImapAuthError, match="macOS"):
        get_password("me@x.com", keychain=True, platform="linux")


# ------------------------------------------------------------ CLI
def test_cli_refuses_microsoft_hosts(capsys):
    assert main(["imap-sync", "--host", "outlook.office365.com", "--user", "me@outlook.com"]) == 1
    assert "OAuth" in capsys.readouterr().err


def test_cli_without_password_is_a_clean_error(monkeypatch, capsys, tmp_path):
    monkeypatch.delenv("SIGNAL_IMAP_PASSWORD", raising=False)
    assert main(["imap-sync", "--provider", "fastmail", "--user", "me@x.com",
                 "--cache", str(tmp_path / "c.json")]) == 1
    assert "no password" in capsys.readouterr().err


def test_cli_one_shot_dry_run(monkeypatch, capsys, tmp_path):
    fake = FakeIMAP({"INBOX": {1: (ASK, ())}, "Sent Items": {}})
    captured = {}

    def fake_connect(host, user, password, port=993):
        captured.update(host=host, user=user, password=password)
        return ImapMailbox(fake)

    monkeypatch.setattr(imap_sync, "connect", fake_connect)
    monkeypatch.setenv("SIGNAL_IMAP_PASSWORD", "app-pw")
    rc = main(["imap-sync", "--provider", "yahoo", "--user", "me@x.com", "--cache", str(tmp_path / "c.json"),
               "--dry-run"])
    assert rc == 0
    assert captured == {"host": "imap.mail.yahoo.com", "user": "me@x.com", "password": "app-pw"}
    out = capsys.readouterr().out
    assert "needs-you" in out and "Quick favor" in out
    assert fake.logged_out and not any(op == "STORE" for op, *_ in fake.log)
    assert "app-pw" not in (tmp_path / "c.json").read_text()


def test_cli_watch_passes_options(monkeypatch, tmp_path):
    captured = {}
    monkeypatch.setattr(imap_sync, "watch", lambda factory, cache, interval=None, on_sync=None, **kw:
                        captured.update(kw, interval=interval))
    monkeypatch.setenv("SIGNAL_IMAP_PASSWORD", "app-pw")
    assert main(["imap-sync", "--host", "imap.example.com", "--user", "me@x.com", "--watch", "--interval", "60",
                 "--mark", "keyword", "--me", "alias@x.com"]) == 0
    assert captured["interval"] == 60 and captured["mark"] == "keyword"
    assert captured["addresses"] == {"me@x.com", "alias@x.com"}
