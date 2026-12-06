import json

import pytest

from signalbox.__main__ import main
from signalbox.learn import FEATURES, LogisticModel, features
from signalbox.loaders import InvalidDataError, save_json
from signalbox.scorer import Triager
from signalbox.server import make_server
from signalbox.synth import generate

# bias only: every message gets the same probability, whatever its signals
ALWAYS_LOW = LogisticModel([-5.0] + [0.0] * (len(FEATURES) - 1))
ALWAYS_HIGH = LogisticModel([5.0] + [0.0] * (len(FEATURES) - 1))


@pytest.fixture
def demo(tmp_path):
    path = tmp_path / "inbox.json"
    me, msgs = generate()
    save_json(path, me, msgs)
    return path


def test_save_and_load_round_trip(tmp_path):
    model = LogisticModel([0.5, -1.25, 2.0, 0.0, 1.0, -0.5, 3.0])
    model.save(tmp_path / "m.json", labeled=10, cv={"avg_precision": 0.9})
    data = json.loads((tmp_path / "m.json").read_text())
    assert data["features"] == FEATURES and data["labeled"] == 10 and data["cv"]["avg_precision"] == 0.9
    assert LogisticModel.load(tmp_path / "m.json").w == model.w


@pytest.mark.parametrize("payload, needle", [
    ("not json", "not valid JSON"),
    (json.dumps({"weights": [1.0] * 7}), "not a signalbox model"),
    (json.dumps({"format": "signalbox-model", "version": 99, "features": FEATURES, "weights": [0] * 7}), "version"),
    (json.dumps({"format": "signalbox-model", "version": 1, "features": ["bias"], "weights": [0]}), "different features"),
    (json.dumps({"format": "signalbox-model", "version": 1, "features": FEATURES, "weights": [0] * 6}), "7 finite"),
    (json.dumps({"format": "signalbox-model", "version": 1, "features": FEATURES, "weights": ["x"] * 7}), "7 finite"),
])
def test_load_rejects_bad_files(tmp_path, payload, needle):
    path = tmp_path / "m.json"
    path.write_text(payload)
    with pytest.raises(InvalidDataError, match=needle):
        LogisticModel.load(path)


def test_triager_scores_with_the_model():
    me, msgs = generate()
    hand = Triager(me, msgs).triage()
    learned = Triager(me, msgs, model=ALWAYS_LOW).triage()
    assert all(t.tier == "low" for t in learned if not t.replied)
    assert any(t.tier == "needs_you" for t in hand)
    fitted = LogisticModel([-3.0, 1.0, 1.0, 1.0, 2.0, 1.0, 1.0])
    for t in Triager(me, msgs, model=fitted).triage()[:5]:
        assert t.score == pytest.approx(fitted.predict(features(t)))


def test_model_only_replaces_the_full_formula():
    me, msgs = generate()
    plain = {t.message.id: t.score for t in Triager(me, msgs, mode="headers").triage()}
    with_model = {t.message.id: t.score for t in Triager(me, msgs, mode="headers", model=ALWAYS_HIGH).triage()}
    assert plain == with_model


def test_train_reports_cv_metrics_and_saves(demo, tmp_path, capsys):
    model_path = tmp_path / "model.json"
    assert main(["train", str(demo), "--save", str(model_path)]) == 0
    out = capsys.readouterr().out
    assert "hand-set formula" in out and "learned (4-fold CV)" in out and "avg_precision" in out
    data = json.loads(model_path.read_text())
    assert data["labeled"] > data["positives"] > 0 and data["folds"] == 4
    assert set(data["cv"]) >= {"avg_precision", "flag_precision", "flag_recall"}

    assert main(["triage", str(demo), "--model", str(model_path), "--json", "--top", "3"]) == 0
    top = json.loads(capsys.readouterr().out)
    model = LogisticModel.load(model_path)
    assert all(0 < t["score"] < 1 for t in top)
    assert model.w == data["weights"]


def test_train_needs_both_kinds_of_label(tmp_path, capsys):
    me, msgs = generate()
    for m in msgs:
        m.label = None
    msgs[-1].label = True
    path = tmp_path / "inbox.json"
    save_json(path, me, msgs)
    assert main(["train", str(path)]) == 1
    assert "both kinds" in capsys.readouterr().err


@pytest.mark.parametrize("cmd", ["triage", "digest", "due"])
def test_commands_accept_model(demo, tmp_path, cmd, capsys):
    ALWAYS_LOW.save(tmp_path / "low.json")
    assert main([cmd, str(demo), "--model", str(tmp_path / "low.json")]) == 0
    out = capsys.readouterr().out
    if cmd == "digest":
        assert "0 messages need you" in out


def test_bad_model_path_is_a_clean_error(demo, tmp_path, capsys):
    assert main(["triage", str(demo), "--model", str(tmp_path / "missing.json")]) == 1
    assert "error:" in capsys.readouterr().err


def test_server_uses_the_model(demo):
    import threading
    import urllib.request
    srv = make_server(demo, port=0, model=ALWAYS_LOW)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{srv.server_address[1]}/api/needs-you") as resp:
            assert json.loads(resp.read())["items"] == []
    finally:
        srv.shutdown()
        srv.server_close()


def test_gmail_sync_uses_the_model(tmp_path):
    from tests.test_gmail_sync import ASK, FakeGmailClient
    from signalbox.gmail_sync import sync_once
    client = FakeGmailClient(["ask1"], [], {"ask1": ASK})
    assert sync_once(client, tmp_path / "c.json", limit=10, model=ALWAYS_LOW) == []
    assert [m.id for m in sync_once(client, tmp_path / "c2.json", limit=10)] == ["ask1"]


def test_gmail_sync_cli_passes_model(tmp_path, monkeypatch):
    import time
    from signalbox import gmail_auth, gmail_sync
    token = tmp_path / "token.json"
    gmail_auth.save_token(token, gmail_auth.Token("AT", "RT", time.time() + 3600, "cid", "secret"))
    ALWAYS_LOW.save(tmp_path / "low.json")
    captured = {}
    monkeypatch.setattr(gmail_sync, "sync_once", lambda client, cache, **kw: captured.update(kw) or [])
    assert main(["gmail-sync", "--token", str(token), "--cache", str(tmp_path / "c.json"),
                 "--model", str(tmp_path / "low.json")]) == 0
    assert captured["model"].w == ALWAYS_LOW.w
