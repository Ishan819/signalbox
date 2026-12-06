from datetime import datetime, timedelta, timezone

from signalbox.ask import HeuristicAskDetector, LLMAskDetector
from signalbox.automation import AutomationAnalyzer
from signalbox.evaluate import evaluate
from signalbox.models import Identity, Message
from signalbox.relationship import RelationshipGraph
from signalbox.scorer import Triager
from signalbox.synth import generate

ME = Identity("Ishan Mishra", {"me@x.com"})
T0 = datetime(2026, 11, 1, tzinfo=timezone.utc)


def msg(i, sender, body="", **kw):
    kw.setdefault("recipients", ["me@x.com"])
    kw.setdefault("timestamp", T0 + timedelta(hours=i))
    return Message(id=f"m{i}", channel="email", sender=sender, body=body, **kw)


def test_headers_and_bot_flags_mark_automation():
    msgs = [msg(1, "news@site.com", "hi", headers={"List-Unsubscribe": "<x>"}),
            msg(2, "ci@x.io", "build", headers={"Auto-Submitted": "auto-generated"}),
            msg(3, "u_bot", "standup?", is_bot=True),
            msg(4, "friend@x.org", "dinner tonight?")]
    a = AutomationAnalyzer(ME, msgs)
    scores = [a.analyze(m).score for m in msgs]
    assert all(s > 0.85 for s in scores[:3])
    assert scores[3] < 0.1


def test_templated_ai_outreach_is_detected_without_headers():
    body = ("Hi Ishan, I'm with {co}. I noticed your work on Go services and thought you might be interested. "
            "{co} helps engineers ship faster. Would you have 15 minutes this week for a quick call?")
    cos = ["Nimbus", "Quanta", "Forge", "Lumen"]
    msgs = [msg(i, f"ava@{c.lower()}.io", body.format(co=c)) for i, c in enumerate(cos)]
    a = AutomationAnalyzer(ME, msgs)
    for m in msgs:
        r = a.analyze(m)
        assert r.score > 0.6, r
        assert any("template" in why for why in r.reasons)


def test_relationship_comes_from_your_own_sent_mail():
    msgs = [msg(i, "me@x.com", "ok", recipients=["priya@x.org"]) for i in range(5)]
    msgs += [msg(10, "priya@x.org", "hey"), msg(11, "stranger@y.org", "hey"),
             msg(12, "boss@x.org", "hey")]
    g = RelationshipGraph(ME, msgs)
    assert g.analyze(msgs[5]).score > 0.6
    assert g.analyze(msgs[6]).score == 0
    assert 0 < g.analyze(msgs[7]).score < 0.5     # same org as a contact


def test_ask_detection():
    d = HeuristicAskDetector()
    ask = d.detect(msg(1, "a@b.com", "Could you send me the slides by Friday?"), ME)
    fyi = d.detect(msg(2, "a@b.com", "Thanks, the slides look great."), ME)
    cc = d.detect(msg(3, "a@b.com", "Could you send me the slides?", recipients=["z@b.com"], cc=["me@x.com"]), ME)
    assert ask.score > 0.7 and ask.deadline
    assert fyi.score == 0
    assert cc.score < ask.score


def test_full_mode_puts_human_asks_first():
    msgs = [msg(i, "me@x.com", "ok", recipients=["priya@x.org"]) for i in range(4)]
    msgs += [msg(20, "noreply@bank.com", "Please confirm your details by Friday.", label=False),
             msg(21, "priya@x.org", "lol nice", label=False),
             msg(22, "priya@x.org", "Can you review my PR before 5pm?", label=True)]
    ranked = Triager(ME, msgs).triage()
    assert ranked[0].message.id == "m22"
    assert ranked[0].tier == "needs_you"
    assert ranked[-1].message.sender == "noreply@bank.com"


def test_llm_detector_blends_and_survives_failures(tmp_path):
    good = LLMAskDetector("anthropic", tmp_path / "c.json",
                          llm=lambda p, prov: '{"needs_me": false, "confidence": 0.9, "ask": null}')
    m = msg(1, "rex@talent.io", "Could you hop on a call tomorrow?")
    assert good.detect(m, ME).score < HeuristicAskDetector().detect(m, ME).score

    def boom(p, prov):
        raise TimeoutError
    bad = LLMAskDetector("anthropic", tmp_path / "d.json", llm=boom)
    r = bad.detect(m, ME)
    assert r.score > 0 and "LLM unavailable" in r.reasons[-1]


def test_synthetic_benchmark_ablation_story():
    me, msgs = generate()
    res = evaluate(me, msgs)
    assert res["full"]["avg_precision"] > res["headers+relationship"]["avg_precision"]
    assert res["full"]["avg_precision"] > res["headers"]["avg_precision"]
    assert res["full"]["flag_recall"] == 1.0


def test_vip_and_mute_overrides():
    msgs = [msg(1, "boss@corp.com", "fyi, deck attached"), msg(2, "friend@x.org", "Can you call me tonight?")]
    ranked = {t.message.id: t for t in Triager(ME, msgs, vip={"@corp.com"}, mute={"friend@x.org"}).triage()}
    assert ranked["m1"].tier == "needs_you" and "VIP sender" in ranked["m1"].why
    assert ranked["m2"].tier == "low"


def test_agent_acting_for_a_known_contact_is_linked_back():
    msgs = [msg(i, "me@x.com", "ok", recipients=["priya@x.org"]) for i in range(5)]
    msgs += [msg(9, "priya@x.org", "hey", sender_name="Priya Shah"),
             msg(10, "bot@agents.io", "Hi, I'm Priya Shah's AI assistant. Can you join the call at 4pm?",
                 sender_name="Assistant"),
             msg(11, "ava@sales.io", "Hi, I'm an AI assistant at Nimbus. Can you join a call at 4pm?")]
    ranked = {t.message.id: t for t in Triager(ME, msgs).triage()}
    assert ranked["m10"].relationship.delegate == "Priya Shah"
    assert ranked["m10"].score > 2 * ranked["m11"].score


def test_cli_json_output(tmp_path, capsys):
    import json
    from signalbox.__main__ import main
    data = tmp_path / "inbox.json"
    assert main(["generate", "--out", str(data)]) == 0
    capsys.readouterr()
    assert main(["triage", str(data), "--json", "--top", "3"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert len(out) == 3 and out[0]["tier"] == "needs_you" and "signals" in out[0]


def test_digest_lists_only_what_needs_you():
    from signalbox.digest import build_digest
    me, msgs = generate()
    text = build_digest(Triager(me, msgs).triage(), me.name)
    assert text.startswith("# Hi Ishan,") and "Thanksgiving plans" in text and "Filtered out" in text
    assert "Nimbus" not in text


def test_stats_ranks_noisiest_senders_first():
    from signalbox.stats import inbox_stats
    me, msgs = generate()
    text = inbox_stats(Triager(me, msgs).triage())
    first_sender_line = text.split("unsubscribe / mute candidates):\n")[1].splitlines()[0]
    assert "notifications@github.example.com" in first_sender_line


def test_learned_weights_hold_up_under_cross_validation():
    from signalbox.evaluate import evaluate_learned
    me, msgs = generate()
    res = evaluate_learned(me, msgs)
    assert res["avg_precision"] > 0.8 and res["flag_recall"] >= 0.75


def test_best_thresholds():
    from signalbox.evaluate import best_thresholds
    res = best_thresholds([0.9, 0.8, 0.7, 0.6, 0.2], [True, False, True, False, False])
    assert res["catch_everything"] == (0.7, 2 / 3, 1.0)
    assert res["best_f1"][2] == 1.0


# ------------------------------------------------------------ replied threads
ASK_BODY = "Hey, can you review the launch doc and send me your comments by Friday?"


def _friend_history():
    return [msg(i, "me@x.com", "ok", recipients=["priya@x.org"]) for i in range(5)]


def test_message_you_replied_to_leaves_needs_you():
    ask = msg(10, "priya@x.org", ASK_BODY, sender_name="Priya", thread_id="t1")
    reply = msg(11, "me@x.com", "Sure, done.", recipients=["priya@x.org"], thread_id="t1")
    before = Triager(ME, _friend_history() + [ask]).score_one(ask)
    after = Triager(ME, _friend_history() + [ask, reply]).score_one(ask)
    assert before.tier == "needs_you" and not before.replied
    assert after.tier == "low" and after.replied
    assert after.why.startswith("you already replied")
    assert after.score < before.score
    assert after.to_dict()["replied"] is True


def test_a_reply_before_the_message_or_in_another_thread_does_not_count():
    ask = msg(10, "priya@x.org", ASK_BODY, thread_id="t1")
    earlier = msg(9, "me@x.com", "Here's the doc.", recipients=["priya@x.org"], thread_id="t1")
    elsewhere = msg(11, "me@x.com", "Unrelated.", recipients=["priya@x.org"], thread_id="t2")
    t = Triager(ME, _friend_history() + [earlier, ask, elsewhere]).score_one(ask)
    assert t.tier == "needs_you" and not t.replied


def test_follow_up_after_your_reply_still_needs_you():
    first = msg(10, "priya@x.org", ASK_BODY, thread_id="t1")
    reply = msg(11, "me@x.com", "Which doc?", recipients=["priya@x.org"], thread_id="t1")
    follow = msg(12, "priya@x.org", "The launch one. Can you send comments by Friday?", thread_id="t1")
    tri = Triager(ME, _friend_history() + [first, reply, follow])
    assert tri.score_one(first).replied
    assert tri.score_one(follow).tier == "needs_you"


def test_vip_message_is_still_dropped_once_you_replied():
    ask = msg(10, "boss@corp.com", "Can you send the numbers?", thread_id="t1")
    reply = msg(11, "me@x.com", "Sent.", recipients=["boss@corp.com"], thread_id="t1")
    assert Triager(ME, [ask], vip={"boss@corp.com"}).score_one(ask).tier == "needs_you"
    assert Triager(ME, [ask, reply], vip={"boss@corp.com"}).score_one(ask).tier == "low"


def test_slack_thread_reply_counts_but_not_across_channels():
    me = Identity("Ishan", {"u_me"})
    ask = Message(id="dev-1.0", channel="slack", sender="u_alex", recipients=[], mentions=["u_me"],
                  body="<@u_me> can you merge my PR before standup?", thread_id="1.0",
                  timestamp=T0)
    reply = Message(id="dev-2.0", channel="slack", sender="u_me", body="merged", thread_id="1.0",
                    timestamp=T0 + timedelta(minutes=5))
    same_id_email = Message(id="e1", channel="email", sender="u_me", body="x", thread_id="1.0",
                            timestamp=T0 + timedelta(minutes=5))
    assert Triager(me, [ask, reply]).score_one(ask).replied
    assert not Triager(me, [ask, same_id_email]).score_one(ask).replied
