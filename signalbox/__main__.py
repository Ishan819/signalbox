"""Command line: python -m signalbox <command> ..."""
from __future__ import annotations

import argparse
import json
import sys

from .ask import LLMAskDetector
from .evaluate import evaluate, format_table
from .gmail_auth import GmailAuthError
from .imap_sync import ImapAuthError
from .loaders import InvalidDataError, load_json, load_mbox, load_slack_export, save_json
from .models import Identity
from .scorer import MODES, Triager


def _positive_int(value: str) -> int:
    n = int(value)
    if n <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive integer, got {value}")
    return n


def _timestamp(value: str):
    """--now: an ISO 8601 time; without a timezone it's read as local time."""
    from datetime import datetime
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected an ISO 8601 time like 2026-11-14T18:00, got {value}") from exc
    return ts if ts.tzinfo else ts.astimezone()


def _model(args):
    """--model model.json -> LogisticModel, or None to use the hand-set formula."""
    if not getattr(args, "model", None):
        return None
    from .learn import LogisticModel
    return LogisticModel.load(args.model)


def _detector(args):
    return LLMAskDetector(args.llm) if getattr(args, "llm", None) else None


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="signalbox", description="Find the messages that actually need you.")
    sub = p.add_subparsers(dest="cmd", required=True)

    g = sub.add_parser("generate", help="write a labeled synthetic demo inbox")
    g.add_argument("--out", default="demo_inbox.json")
    g.add_argument("--seed", type=int, default=7)

    for name, help_ in [("triage", "print the ranked inbox"), ("eval", "score against labels + ablation"),
                        ("serve", "open the web UI"), ("digest", "short Markdown summary of what needs you"),
                        ("stats", "who floods your inbox and why"),
                        ("tune", "suggest a needs_you threshold from your labels"),
                        ("due", "what's due soon (overdue first), from deadlines in your messages")]:
        s = sub.add_parser(name, help=help_)
        if name == "serve":
            s.add_argument("data", nargs="+", help="Signal JSON file(s), e.g. gmail_cache.json slack.json")
        else:
            s.add_argument("data", help="Signal JSON file")
        s.add_argument("--llm", choices=["anthropic", "gemini"], help="use an LLM for ask detection")
        s.add_argument("--vip", action="append", default=[], help="always surface this sender or @domain")
        s.add_argument("--mute", action="append", default=[], help="always bury this sender or @domain")
        if name in ("triage", "digest", "serve", "due"):
            s.add_argument("--now", type=_timestamp, help="pretend it's this time (ISO 8601), e.g. for the demo inbox")
            s.add_argument("--model", help="score with weights saved by `signalbox train --save`")
        if name == "due":
            s.add_argument("--hours", type=_positive_int, default=48, help="look this many hours ahead")
            s.add_argument("--json", action="store_true", help="machine-readable output")
        if name == "triage":
            s.add_argument("--mode", choices=MODES, default="full")
            s.add_argument("--top", type=int, default=15)
            s.add_argument("--json", action="store_true", help="machine-readable output")
        if name == "serve":
            s.add_argument("--port", type=int, default=8000)
        if name == "eval":
            s.add_argument("--learn", action="store_true",
                           help="also fit weights on your labels (reported with 4-fold cross-validation)")

    tr = sub.add_parser("train", help="fit weights on your labels, report cross-validated metrics, save them")
    tr.add_argument("data", help="Signal JSON file with labels")
    tr.add_argument("--save", metavar="MODEL_JSON", help="write the fitted weights here (use with --model)")
    tr.add_argument("--llm", choices=["anthropic", "gemini"], help="use an LLM for ask detection")
    tr.add_argument("--folds", type=_positive_int, default=4, help="cross-validation folds (default 4)")

    im = sub.add_parser("import-mbox", help="convert an mbox (e.g. Gmail Takeout) to Signal JSON")
    im.add_argument("mbox")
    im.add_argument("--me", required=True, action="append", help="your address (repeatable)")
    im.add_argument("--name", default="Me")
    im.add_argument("--out", default="inbox.json")
    im.add_argument("--limit", type=int)

    isl = sub.add_parser("import-slack", help="convert a Slack export folder to Signal JSON")
    isl.add_argument("folder")
    isl.add_argument("--me", required=True, action="append", help="your Slack user id (repeatable)")
    isl.add_argument("--name", default="Me")
    isl.add_argument("--out", default="slack.json")

    ga = sub.add_parser("gmail-auth", help="authorize Signal to read and label your Gmail (OAuth)")
    ga.add_argument("--client-id", required=True)
    ga.add_argument("--client-secret", required=True)
    ga.add_argument("--token", default="gmail_token.json")
    ga.add_argument("--port", type=int, default=8765)

    gs = sub.add_parser("gmail-sync", help="apply a Needs-You Gmail label to what needs you (live mode)")
    gs.add_argument("--token", default="gmail_token.json")
    gs.add_argument("--cache", default="gmail_cache.json")
    gs.add_argument("--name", default="Me")
    gs.add_argument("--limit", type=_positive_int, default=50, help="max messages to fetch per side (inbox/sent)")
    gs.add_argument("--query", default="newer_than:7d", help="Gmail search filter for what's \"recent\"")
    gs.add_argument("--dry-run", action="store_true", help="score and report, don't touch Gmail labels")
    gs.add_argument("--watch", action="store_true", help="keep syncing every --interval seconds")
    gs.add_argument("--interval", type=_positive_int, default=600, help="seconds between syncs")
    gs.add_argument("--model", help="score with weights saved by `signalbox train --save`")

    ims = sub.add_parser("imap-sync", help="flag what needs you in any IMAP mailbox (Yahoo, iCloud, Fastmail, ...)")
    ims.add_argument("--provider", choices=["gmail", "yahoo", "icloud", "fastmail"],
                     help="fills in --host and the usual Sent folder name")
    ims.add_argument("--host", help="IMAP server, e.g. imap.example.com (needed without --provider)")
    ims.add_argument("--port", type=_positive_int, default=993)
    ims.add_argument("--user", required=True, help="login, usually your email address")
    ims.add_argument("--me", action="append", default=[], help="another address of yours (repeatable)")
    ims.add_argument("--password-env", default="SIGNAL_IMAP_PASSWORD",
                     help="environment variable holding the (app) password (default SIGNAL_IMAP_PASSWORD)")
    ims.add_argument("--keychain", action="store_true",
                     help="read the password from the macOS Keychain (service signalbox-imap, account --user)")
    ims.add_argument("--sent-folder", help="your Sent folder, if it isn't found automatically")
    ims.add_argument("--mark", choices=["flag", "keyword", "none"], default="flag",
                     help="flag: set \\Flagged (default); keyword: set a Needs-You keyword; none: only report")
    ims.add_argument("--cache", default="imap_cache.json")
    ims.add_argument("--name", default="Me")
    ims.add_argument("--limit", type=_positive_int, default=50, help="max messages to fetch per folder")
    ims.add_argument("--days", type=_positive_int, default=7, help="how far back counts as recent")
    ims.add_argument("--dry-run", action="store_true", help="score and report, don't change anything on the server")
    ims.add_argument("--watch", action="store_true", help="keep syncing every --interval seconds")
    ims.add_argument("--interval", type=_positive_int, default=600, help="seconds between syncs")
    ims.add_argument("--model", help="score with weights saved by `signalbox train --save`")

    args = p.parse_args(argv)
    try:
        return _run(args)
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError, InvalidDataError, GmailAuthError,
            ImapAuthError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


def _run(args) -> int:
    if args.cmd == "generate":
        from .synth import generate
        me, msgs = generate(args.seed)
        save_json(args.out, me, msgs)
        print(f"wrote {len(msgs)} messages to {args.out}")
    elif args.cmd == "triage":
        me, msgs = load_json(args.data)
        ranked = Triager(me, msgs, mode=args.mode, ask_detector=_detector(args), now=args.now,
                         vip=set(args.vip), mute=set(args.mute), model=_model(args)).triage()[:args.top]
        if args.json:
            print(json.dumps([t.to_dict() for t in ranked], indent=2))
            return 0
        for t in ranked:
            flag = {"needs_you": "●", "worth_a_look": "○", "low": " "}[t.tier]
            print(f"{flag} {t.score:.2f}  {(t.message.sender_name or t.message.sender)[:22]:<22} "
                  f"{t.message.subject[:32]:<32}  {t.due_label:<11} {t.why[:90]}")
    elif args.cmd == "eval":
        me, msgs = load_json(args.data)
        if not any(m.label is not None for m in msgs):
            print("No labels yet — label some messages in `serve` first.", file=sys.stderr)
            return 1
        res = evaluate(me, msgs, ask_detector=_detector(args))
        if args.learn:
            from .evaluate import evaluate_learned
            from .learn import fit_all
            res["learned (4-fold CV)"] = evaluate_learned(me, msgs, ask_detector=_detector(args))
        print(format_table(res))
        if args.learn:
            model = fit_all(Triager(me, msgs, ask_detector=_detector(args)).triage())
            print("\nLearned weights (fit on all labels):\n" + model.explain())
        full = res["full"]
        for t in full["misses"]:
            print(f"  MISSED      {t.score:.2f} {t.message.sender_name}: {t.message.subject}")
        for t in full["false_alarms"]:
            print(f"  FALSE ALARM {t.score:.2f} {t.message.sender_name}: {t.message.subject}  ({t.why[:70]})")
    elif args.cmd == "digest":
        from .digest import build_digest
        me, msgs = load_json(args.data)
        results = Triager(me, msgs, ask_detector=_detector(args), now=args.now,
                          vip=set(args.vip), mute=set(args.mute), model=_model(args)).triage()
        print(build_digest(results, me.name))
    elif args.cmd == "due":
        from datetime import datetime, timezone
        from .deadline import due_soon
        me, msgs = load_json(args.data)
        now = args.now or datetime.now(timezone.utc)
        results = Triager(me, msgs, ask_detector=_detector(args), now=now,
                          vip=set(args.vip), mute=set(args.mute), model=_model(args)).triage()
        soon = due_soon(results, now, hours=args.hours)
        if args.json:
            print(json.dumps([t.to_dict() for t in soon], indent=2))
            return 0
        if not soon:
            print(f"Nothing due in the next {args.hours}h.")
        for t in soon:
            when = t.due.astimezone().strftime("%a %d %b %H:%M")
            print(f"{t.due_label:<11} {when}  {(t.message.sender_name or t.message.sender)[:22]:<22} "
                  f"{t.message.subject[:40]}")
    elif args.cmd == "train":
        from .evaluate import evaluate_learned
        from .learn import fit_all
        if args.folds < 2:
            print("error: --folds must be at least 2", file=sys.stderr)
            return 1
        me, msgs = load_json(args.data)
        labeled = [m for m in msgs if m.label is not None]
        positives = sum(bool(m.label) for m in labeled)
        if not positives or positives == len(labeled):
            print("Need labels of both kinds (\"needs me\" and \"doesn't\") -- label some in `serve` first.",
                  file=sys.stderr)
            return 1
        detector = _detector(args)
        cv_name = f"learned ({args.folds}-fold CV)"
        res = {"hand-set formula": evaluate(me, msgs, modes=("full",), ask_detector=detector)["full"],
               cv_name: evaluate_learned(me, msgs, ask_detector=detector, k=args.folds)}
        print(format_table(res))
        model = fit_all(Triager(me, msgs, ask_detector=detector).triage())
        print("\nWeights (fit on all labels):\n" + model.explain())
        if args.save:
            cv = {k: round(v, 4) for k, v in res[cv_name].items() if isinstance(v, float)}
            model.save(args.save, labeled=len(labeled), positives=positives, folds=args.folds, cv=cv)
            print(f"\nSaved to {args.save}. Use it with --model {args.save} "
                  f"(triage, digest, due, serve, gmail-sync).")
    elif args.cmd == "tune":
        from .evaluate import best_thresholds
        from .scorer import NEEDS_YOU
        me, msgs = load_json(args.data)
        ranked = [t for t in Triager(me, msgs, ask_detector=_detector(args)).triage() if t.message.label is not None]
        if not any(t.message.label for t in ranked):
            print("Label some messages first (signalbox serve).", file=sys.stderr)
            return 1
        for name, (th, p, r) in best_thresholds([t.score for t in ranked], [bool(t.message.label) for t in ranked]).items():
            print(f"{name:<18} threshold {th:.2f}  precision {p:.2f}  recall {r:.2f}")
        print(f"current            threshold {NEEDS_YOU:.2f}  (signalbox/scorer.py: NEEDS_YOU)")
    elif args.cmd == "stats":
        from .stats import inbox_stats
        me, msgs = load_json(args.data)
        print(inbox_stats(Triager(me, msgs, vip=set(args.vip), mute=set(args.mute)).triage()))
    elif args.cmd == "serve":
        from .server import serve
        serve(args.data, port=args.port, ask_detector=_detector(args), vip=set(args.vip), mute=set(args.mute),
              now=args.now, model=_model(args))
    elif args.cmd == "import-mbox":
        me = Identity(args.name, set(args.me))
        msgs = load_mbox(args.mbox, me, limit=args.limit)
        save_json(args.out, me, msgs)
        print(f"wrote {len(msgs)} messages to {args.out}")
    elif args.cmd == "import-slack":
        me = Identity(args.name, set(args.me))
        msgs = load_slack_export(args.folder, me)
        save_json(args.out, me, msgs)
        print(f"wrote {len(msgs)} messages to {args.out}")
    elif args.cmd == "gmail-auth":
        from . import gmail_auth
        try:
            token = gmail_auth.run_oauth_flow(args.client_id, args.client_secret, port=args.port)
        except OSError as exc:
            print(f"error: couldn't listen on localhost:{args.port} for the OAuth redirect ({exc}). "
                  f"Try --port with another number.", file=sys.stderr)
            return 1
        except (RuntimeError, TimeoutError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        gmail_auth.save_token(args.token, token)
        print(f"Authorized. Token saved to {args.token} -- now run `signalbox gmail-sync --watch`.")
    elif args.cmd == "gmail-sync":
        from . import gmail_auth, gmail_sync
        from .gmail_api import GmailAPIError, GmailClient
        token = gmail_auth.load_token(args.token)
        if token is None:
            print(f"No token at {args.token}. Run `signalbox gmail-auth` first.", file=sys.stderr)
            return 1

        def client_factory():
            nonlocal token
            access_token, token = gmail_auth.valid_access_token(token)
            gmail_auth.save_token(args.token, token)
            return GmailClient(access_token)

        def report(newly_labeled, error):
            if error:
                print(f"sync failed: {error}", file=sys.stderr)
            for m in newly_labeled:
                print(f"needs-you: {(m.sender_name or m.sender)[:30]:<30} {m.subject[:60]}")

        def problem(text):
            print(f"warning: {text}", file=sys.stderr)

        def unlabeled(m):
            print(f"replied:   {(m.sender_name or m.sender)[:30]:<30} {m.subject[:60]}  (label removed)"
                  if not args.dry_run else
                  f"replied:   {(m.sender_name or m.sender)[:30]:<30} {m.subject[:60]}  (would remove label)")

        sync_kwargs = dict(name=args.name, limit=args.limit, query=args.query, dry_run=args.dry_run,
                           on_problem=problem, on_unlabeled=unlabeled, model=_model(args))
        if args.watch:
            gmail_sync.watch(client_factory, args.cache, interval=args.interval, on_sync=report, **sync_kwargs)
        else:
            try:
                report(gmail_sync.sync_once(client_factory(), args.cache, **sync_kwargs), None)
            except GmailAPIError as exc:
                report([], exc)
                return 1
    elif args.cmd == "imap-sync":
        return _imap_sync(args)
    return 0


def _imap_sync(args) -> int:
    from . import imap_sync
    host, preferred_sent = (imap_sync.PROVIDERS[args.provider] if args.provider else (None, []))
    host = args.host or host
    if not host:
        print("error: pass --provider or --host", file=sys.stderr)
        return 1
    if imap_sync.is_microsoft(host):
        print("error: Outlook.com, Hotmail and Microsoft 365 only allow OAuth for IMAP, not passwords, so "
              "imap-sync can't log in to them. See the README (IMAP live mode).", file=sys.stderr)
        return 1
    password = imap_sync.get_password(args.user, env_var=args.password_env, keychain=args.keychain)
    addresses = {a for a in [args.user, *args.me] if "@" in a} or {args.user}

    def mailbox_factory():
        return imap_sync.connect(host, args.user, password, port=args.port)

    def report(newly, error):
        if error:
            print(f"sync failed: {error}", file=sys.stderr)
        for m in newly:
            print(f"needs-you: {(m.sender_name or m.sender)[:30]:<30} {m.subject[:60]}")

    def problem(text):
        print(f"warning: {text}", file=sys.stderr)

    def unmarked(m):
        what = "would unflag" if args.dry_run else "unflagged"
        print(f"replied:   {(m.sender_name or m.sender)[:30]:<30} {m.subject[:60]}  ({what})")

    kw = dict(addresses=addresses, name=args.name, limit=args.limit, days=args.days, sent_folder=args.sent_folder,
              preferred_sent=preferred_sent, mark=args.mark, dry_run=args.dry_run, on_problem=problem,
              on_unlabeled=unmarked, model=_model(args))
    if args.watch:
        imap_sync.watch(mailbox_factory, args.cache, interval=args.interval, on_sync=report, **kw)
        return 0
    try:
        mailbox = mailbox_factory()
        try:
            report(imap_sync.sync_once(mailbox, args.cache, **kw), None)
        finally:
            mailbox.logout()
    except imap_sync.ImapError as exc:
        report([], exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
