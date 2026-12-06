import json
import time
from datetime import datetime, timedelta, timezone

import pytest

from signalbox.__main__ import main
from signalbox.deadline import due_label, due_soon, parse_deadline
from signalbox.digest import build_digest
from signalbox.loaders import save_json
from signalbox.models import Identity, Message
from signalbox.scorer import Triager

UTC = timezone.utc
SAT_3PM = datetime(2026, 11, 14, 15, 0, tzinfo=UTC)        # a Saturday
WED_9AM = datetime(2026, 11, 11, 9, 0, tzinfo=UTC)          # a Wednesday


def due(text, sent=WED_9AM):
    return parse_deadline(text, sent, UTC).due


@pytest.mark.parametrize("text, expected", [
    ("Need it by 6pm today", datetime(2026, 11, 11, 18, 0)),
    ("today at 6pm", datetime(2026, 11, 11, 18, 0)),
    ("please reply by EOD", datetime(2026, 11, 11, 17, 0)),
    ("end of day works", datetime(2026, 11, 11, 17, 0)),
    ("can you send it tomorrow?", datetime(2026, 11, 12, 17, 0)),
    ("by Friday", datetime(2026, 11, 13, 17, 0)),
    ("by Wednesday", datetime(2026, 11, 11, 17, 0)),        # sent on a Wednesday: that same day
    ("by next Wednesday", datetime(2026, 11, 18, 17, 0)),
    ("Friday 10am", datetime(2026, 11, 13, 10, 0)),
    ("10:30am on Monday", datetime(2026, 11, 16, 10, 30)),
    ("by end of week", datetime(2026, 11, 13, 17, 0)),
    ("sometime next week", datetime(2026, 11, 16, 9, 0)),
    ("before noon", datetime(2026, 11, 11, 12, 0)),
    ("submitting tonight", datetime(2026, 11, 11, 23, 59)),
    ("by midnight", datetime(2026, 11, 11, 23, 59)),
    ("by 8am", datetime(2026, 11, 12, 8, 0)),                # already past when sent: tomorrow
    ("at 14:00", datetime(2026, 11, 11, 14, 0)),
])
def test_phrases_resolve_relative_to_when_the_message_was_sent(text, expected):
    assert due(text) == expected.replace(tzinfo=UTC)


def test_earliest_deadline_wins():
    assert due("are we still submitting tonight? need it merged by 11pm") == datetime(2026, 11, 11, 23, 0, tzinfo=UTC)


def test_eod_sent_after_five_means_end_of_that_day():
    late = datetime(2026, 11, 11, 20, 0, tzinfo=UTC)
    assert due("by EOD", late) == datetime(2026, 11, 11, 23, 59, tzinfo=UTC)


def test_times_are_read_in_the_given_timezone():
    pst = timezone(timedelta(hours=-8))
    d = parse_deadline("by 6pm today", datetime(2026, 11, 11, 20, 0, tzinfo=UTC), pst).due   # noon in PST
    assert d == datetime(2026, 11, 11, 18, 0, tzinfo=pst)


@pytest.mark.parametrize("text", ["no rush", "see you next weekend", "by 25pm", ""])
def test_no_date(text):
    assert due(text) is None


def test_asap_is_urgent_without_a_date():
    d = parse_deadline("need this asap", WED_9AM, UTC)
    assert d.due is None and d.urgent


def test_due_label():
    now = WED_9AM
    assert due_label(now - timedelta(minutes=1), now) == "overdue"
    assert due_label(now + timedelta(minutes=45), now) == "due in 45m"
    assert due_label(now + timedelta(hours=3, minutes=10), now) == "due in 3h"
    assert due_label(now + timedelta(days=4), now) == "due in 4d"
    assert due_label(None, now, urgent=True) == "urgent"
    assert due_label(None, now) == ""


# ------------------------------------------------------------ triage + outputs
ME = Identity("Ishan Mishra", {"me@x.com"})


def _inbox():
    history = [Message(id=f"h{i}", channel="email", sender="me@x.com", recipients=[who], body="ok",
                       timestamp=WED_9AM - timedelta(days=2, hours=i))
               for i, who in enumerate(["a@x.org", "b@x.org", "c@x.org", "d@x.org"] * 3)]
    asks = [
        Message(id="later", channel="email", sender="a@x.org", sender_name="Ann", recipients=["me@x.com"],
                subject="Slides", body="Can you send me the slides by tomorrow?", timestamp=WED_9AM),
        Message(id="soon", channel="email", sender="b@x.org", sender_name="Bo", recipients=["me@x.com"],
                subject="Fix", body="Could you push the fix by 6pm today?", timestamp=WED_9AM),
        Message(id="nodate", channel="email", sender="c@x.org", sender_name="Cy", recipients=["me@x.com"],
                subject="Lunch", body="Could you tell me where you want to have lunch?", timestamp=WED_9AM),
        Message(id="urgent", channel="email", sender="d@x.org", sender_name="Di", recipients=["me@x.com"],
                subject="Prod", body="Can you look at prod asap?", timestamp=WED_9AM),
    ]
    return history + asks


def test_needs_you_is_ranked_by_urgency():
    results = Triager(ME, _inbox(), now=WED_9AM, tz=UTC).triage()
    needs = [t.message.id for t in results if t.tier == "needs_you"]
    assert needs == ["soon", "later", "urgent", "nodate"]
    soon = results[0]
    assert soon.due_label == "due in 9h"
    assert soon.to_dict()["due"] == "2026-11-11T18:00:00+00:00"


def test_digest_shows_due_labels():
    results = Triager(ME, _inbox(), now=WED_9AM + timedelta(hours=10), tz=UTC).triage()
    text = build_digest(results, "Ishan Mishra")
    assert "**overdue**" in text and "**due in 22h**" in text


def test_due_soon_skips_far_off_stale_and_replied():
    inbox = _inbox() + [
        Message(id="far", channel="email", sender="a@x.org", recipients=["me@x.com"],
                body="Can you send it by next week?", timestamp=WED_9AM),
        Message(id="old", channel="email", sender="b@x.org", recipients=["me@x.com"],
                body="Could you review this by Friday?", timestamp=WED_9AM - timedelta(days=30)),
        Message(id="answered", channel="email", sender="c@x.org", recipients=["me@x.com"], thread_id="t9",
                body="Could you approve this by 4pm today?", timestamp=WED_9AM),
        Message(id="myreply", channel="email", sender="me@x.com", recipients=["c@x.org"], thread_id="t9",
                body="Approved.", timestamp=WED_9AM + timedelta(minutes=5)),
    ]
    now = WED_9AM + timedelta(hours=1)
    results = Triager(ME, inbox, now=now, tz=UTC).triage()
    assert [t.message.id for t in due_soon(results, now, hours=48)] == ["soon", "later"]


@pytest.fixture
def utc_local_time(monkeypatch):
    """The CLI reads deadlines in local time; pin it so the test doesn't depend on the machine."""
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_due_command(tmp_path, capsys, utc_local_time):
    path = tmp_path / "inbox.json"
    save_json(path, ME, _inbox())
    assert main(["due", str(path), "--now", "2026-11-11T10:00:00+00:00", "--json"]) == 0
    items = json.loads(capsys.readouterr().out)
    assert [i["message"]["id"] for i in items] == ["soon", "later"]
    assert items[0]["due_label"] == "due in 8h"

    assert main(["due", str(path), "--now", "2026-12-25T10:00:00+00:00"]) == 0
    assert "Nothing due in the next 48h" in capsys.readouterr().out


def test_llm_deadline_is_parsed_when_the_text_has_no_date(tmp_path):
    from signalbox.ask import LLMAskDetector
    reply = '{"needs_me": true, "confidence": 0.9, "ask": "send the deck", "deadline": "Friday 3pm"}'
    llm = LLMAskDetector("anthropic", cache_path=tmp_path / "c.json", llm=lambda prompt, provider: reply)
    m = Message(id="x", channel="email", sender="a@x.org", recipients=["me@x.com"],
                body="Could you send the deck before the board meeting?", timestamp=WED_9AM)
    t = Triager(ME, [m], ask_detector=llm, now=WED_9AM, tz=UTC).score_one(m)
    assert t.due == datetime(2026, 11, 13, 15, 0, tzinfo=UTC)
