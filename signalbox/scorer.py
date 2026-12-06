"""Combine the three signals into one priority score with a human-readable explanation."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone, tzinfo

from .ask import AskResult, HeuristicAskDetector
from .automation import AutomationAnalyzer, AutomationResult
from .deadline import due_label, parse_deadline
from .models import Identity, Message
from .relationship import RelationshipGraph, RelationshipResult

MODES = ("headers", "headers+relationship", "full")
NEEDS_YOU, WORTH_A_LOOK = 0.5, 0.22
# A message you already replied to (later, in the same thread) is handled: its score is scaled by this
# factor, which keeps every replied message below WORTH_A_LOOK (max 0.2 < 0.22) while preserving order.
REPLIED_FACTOR = 0.2
REPLIED = "you already replied"


@dataclass
class Triage:
    message: Message
    score: float
    tier: str                               # needs_you | worth_a_look | low
    why: str                                # one-line explanation shown in the UI
    automation: AutomationResult
    relationship: RelationshipResult
    ask: AskResult
    signals: dict = field(default_factory=dict)
    replied: bool = False                   # you replied in this thread after it arrived
    due: datetime | None = None             # parsed deadline, if the ask had one
    urgent: bool = False                    # "asap" / "urgent" with no date
    due_label: str = ""                     # "due in 3h", "overdue", "urgent" or ""

    def to_dict(self) -> dict:
        return {
            "message": self.message.to_dict(), "score": round(self.score, 4), "tier": self.tier,
            "why": self.why, "replied": self.replied,
            "due": self.due.isoformat() if self.due else None, "urgent": self.urgent, "due_label": self.due_label,
            "signals": {
                "automation": {"score": round(self.automation.score, 3), "reasons": self.automation.reasons},
                "relationship": {"score": round(self.relationship.score, 3), "reasons": self.relationship.reasons},
                "ask": {"score": round(self.ask.score, 3), "reasons": self.ask.reasons,
                        "deadline": self.ask.deadline, "summary": self.ask.summary},
            },
        }


def combine(mode: str, automation: float, relationship: float, ask: float) -> float:
    human = (1 - automation) ** 1.5         # a strong automation signal should dominate
    if mode == "headers":
        return human
    if mode == "headers+relationship":
        return human * (0.3 + 0.7 * relationship)
    if mode == "full":
        return human * (0.12 + 0.53 * ask + 0.35 * relationship)
    raise ValueError(f"mode must be one of {MODES}")


def explain(m: Message, a: AutomationResult, r: RelationshipResult, k: AskResult, tier: str) -> str:
    who = m.sender_name or m.sender
    if tier == "low" and a.score >= 0.5:
        return f"Automated — {a.reasons[0]}" if a.reasons else "Automated"
    bits = [f"{who} ({r.reasons[0]})"]
    bits += k.reasons[:3]
    if tier == "low" and not k.reasons:
        bits.append("no ask for you")
    return " · ".join(bits)


class Triager:
    def __init__(self, me: Identity, messages: list[Message], mode: str = "full",
                 ask_detector=None, now: datetime | None = None,
                 vip: set[str] | None = None, mute: set[str] | None = None, tz: tzinfo | None = None,
                 model=None):
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        self.me, self.messages, self.mode = me, messages, mode
        self.now = now or datetime.now(timezone.utc)    # for "due in 3h" / "overdue"
        self.tz = tz                                    # deadlines are read in this zone (None = local)
        self.model = model                              # learn.LogisticModel: replaces the formula in "full"
        # Manual overrides: an address, a Slack id, or a whole domain written as "@example.com".
        self.vip = {v.lower() for v in vip or ()}
        self.mute = {v.lower() for v in mute or ()}
        self.automation = AutomationAnalyzer(me, messages)
        self.graph = RelationshipGraph(me, messages, now=now)
        self.ask = ask_detector or HeuristicAskDetector()
        # Latest time you posted in each thread. Keyed by channel too: a Slack thread_ts and an
        # email thread id live in different namespaces.
        self.my_last_post: dict[tuple[str, str], datetime] = {}
        for m in messages:
            if m.thread_id and me.is_me(m.sender):
                key = (m.channel, m.thread_id)
                if key not in self.my_last_post or m.timestamp > self.my_last_post[key]:
                    self.my_last_post[key] = m.timestamp

    def replied_after(self, m: Message) -> bool:
        """True if you posted in m's thread after m arrived (so the ball is no longer in your court)."""
        if not m.thread_id:
            return False
        mine = self.my_last_post.get((m.channel, m.thread_id))
        return mine is not None and mine > m.timestamp

    def inbound(self) -> list[Message]:
        return [m for m in self.messages if not self.me.is_me(m.sender)]

    def score_one(self, m: Message) -> Triage:
        a = self.automation.analyze(m)
        r = self.graph.analyze(m)
        if r.delegate and self.mode != "headers":
            # An agent writing *for* someone you know is not the same as a cold AI agent.
            a.score *= 0.3
            a.reasons.append(f"automated, but acting for {r.delegate}")
        # Only spend LLM calls on messages that are not already obviously machine-sent.
        if self.mode == "full" and (a.score < 0.7 or self.ask.name == "heuristic"):
            k = self.ask.detect(m, self.me)
        elif self.mode == "full":
            k = HeuristicAskDetector().detect(m, self.me)
        else:
            k = AskResult(0.0)
        if self.model is not None and self.mode == "full":
            from .learn import feature_vector
            s = self.model.predict(feature_vector(a.score, r.score, k.score))
        else:
            s = combine(self.mode, a.score, r.score, k.score)
        if self._matches(m.sender, self.mute):
            s *= 0.1
            r.reasons.insert(0, "muted sender")
        elif self._matches(m.sender, self.vip):
            s = max(s, NEEDS_YOU + 0.5 * (1 - NEEDS_YOU) * k.score)
            r.reasons.insert(0, "VIP sender")
        replied = self.replied_after(m)
        if replied:                         # applied last: even a VIP message is handled once you answer
            s = min(s * REPLIED_FACTOR, WORTH_A_LOOK * 0.99)
        tier = "needs_you" if s >= NEEDS_YOU else "worth_a_look" if s >= WORTH_A_LOOK else "low"
        why = explain(m, a, r, k, tier)
        if replied:
            why = f"{REPLIED} · {why}"
        due, urgent = None, False
        if k.deadline:                      # only parse dates when the ask detector saw a deadline
            dl = parse_deadline(m.text, m.timestamp, self.tz)
            if dl.due is None:              # e.g. the LLM's own wording ("Friday afternoon")
                fallback = parse_deadline(k.deadline, m.timestamp, self.tz)
                dl.due, dl.urgent = fallback.due, dl.urgent or fallback.urgent
            due, urgent = dl.due, dl.urgent
        return Triage(m, s, tier, why, a, r, k, replied=replied, due=due, urgent=urgent,
                      due_label=due_label(due, self.now, urgent))

    @staticmethod
    def _matches(sender: str, rules: set[str]) -> bool:
        return sender in rules or ("@" in sender and "@" + sender.rsplit("@", 1)[1] in rules)

    def triage(self) -> list[Triage]:
        """Ranked results: needs_you by urgency (dated, soonest/overdue first; then urgent; then the
        rest by score), followed by everything else by score."""
        results = [self.score_one(m) for m in self.inbound()]
        results.sort(key=urgency_key)
        return results


def urgency_key(t: Triage) -> tuple:
    if t.tier != "needs_you":
        return (1, 0, 0.0, -t.score, -t.message.timestamp.timestamp())
    if t.due is not None:
        return (0, 0, t.due.timestamp(), -t.score, -t.message.timestamp.timestamp())
    return (0, 1 if t.urgent else 2, 0.0, -t.score, -t.message.timestamp.timestamp())
