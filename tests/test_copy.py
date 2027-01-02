"""Tests for copy-trading guards. No network."""
import importlib.util
import os
import time

import pytest

_engine = os.path.join(os.path.dirname(__file__), "..", "engine", "copy.py")
_spec = importlib.util.spec_from_file_location("poly_copy", _engine)
_poly_copy = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_poly_copy)
token_side = _poly_copy.token_side


def _market(yes_tok="1", no_tok="2"):
    return {"clobTokenIds": f'["{yes_tok}", "{no_tok}"]'}


def test_token_side_yes():
    assert token_side(_market(), "1") == "Yes"


def test_token_side_no():
    assert token_side(_market(), "2") == "No"


def test_token_side_unknown_token_is_none():
    # 2026-10-14: a foreign token defaulted to "No" and was filled with the
    # wrong market's metadata. Unknown tokens must fail closed.
    assert token_side(_market(), "999") is None


def test_token_side_empty_tokens_is_none():
    assert token_side({"clobTokenIds": "[]"}, "1") is None
    assert token_side({}, "1") is None


# --- 30-day resolution cap on copy entries (Terry, 2026-10-23) ---

def _mkt(days=None, end=None):
    if end is None:
        end = time.strftime("%Y-%m-%dT%H:%M:%SZ",
                            time.gmtime(time.time() + days * 86400))
    return {"clobTokenIds": '["1", "2"]', "closed": False,
            "question": "Test market", "id": "999", "endDate": end}


_W = {"address": "0x" + "a" * 40, "name": "TestWallet"}
_ACT = {"token_id": "1", "condition_id": "0xcond", "price": 0.50,
        "timestamp": int(time.time())}


@pytest.fixture
def _patched(monkeypatch):
    calls = []
    monkeypatch.setattr(_poly_copy, "clob_best_ask", lambda tid: 0.5)
    monkeypatch.setattr(_poly_copy, "book_depth_ok", lambda *a, **k: True)

    def fake_buy(s, **kw):
        calls.append(kw)
        return {"token_id": kw["token_id"]}, None

    monkeypatch.setattr(_poly_copy, "buy", fake_buy)
    return calls


def test_copy_skips_market_resolving_over_30d(monkeypatch, _patched):
    monkeypatch.setattr(_poly_copy, "market_for", lambda cond: _mkt(45))
    ok, payload = _poly_copy.try_copy_buy({"positions": {}}, dict(_W), _ACT)
    assert not ok
    assert payload["signal"]["skip_reason"] == "long_resolution"
    assert _patched == []  # no fill attempted


def test_copy_allows_market_within_30d(monkeypatch, _patched):
    monkeypatch.setattr(_poly_copy, "market_for", lambda cond: _mkt(10))
    ok, payload = _poly_copy.try_copy_buy({"positions": {}}, dict(_W), _ACT)
    assert ok
    assert len(_patched) == 1


def test_copy_unparseable_enddate_fails_open(monkeypatch, _patched):
    # Oct-14 lesson: a garbage/missing endDate must never block the book;
    # the 21-day time stop is the backstop on capital tie-up.
    monkeypatch.setattr(_poly_copy, "market_for",
                        lambda cond: _mkt(end=""))
    ok, payload = _poly_copy.try_copy_buy({"positions": {}}, dict(_W), _ACT)
    assert ok
    assert len(_patched) == 1


# --- floor salvage stop (Terry, 2026-11-14) ---

def _pos(question, last_price, book="copy"):
    return {"question": question, "book": book, "last_price": last_price,
            "side": "Yes", "shares": 10.0, "avg_price": 0.5, "cost": 5.0}


def test_floor_stop_fires_below_015(monkeypatch):
    sold = []

    def fake_sell(s, tid, reason=None):
        sold.append(tid)
        return 0.0, None

    monkeypatch.setattr(_poly_copy, "sell", fake_sell)
    s = {"positions": {"t1": _pos("Dead crypto level", 0.065),
                       "t2": _pos("Alive", 0.50),
                       "t3": _pos("At the line", 0.15),
                       "t4": _pos("Disc dead", 0.05, book="disc")}}
    evs = _poly_copy.enforce_floor_stop(s)
    assert sold == ["t1"]  # only the sub-0.15 COPY position
    assert len(evs) == 1 and evs[0]["event"] == "floor_stop"


def test_floor_stop_skips_missing_mark(monkeypatch):
    sold = []

    def fake_sell(s, tid, reason=None):
        sold.append(tid)
        return 0.0, None

    monkeypatch.setattr(_poly_copy, "sell", fake_sell)
    p = _pos("No mark yet", 0.50)
    del p["last_price"]
    s = {"positions": {"t1": p}}
    assert _poly_copy.enforce_floor_stop(s) == []
    assert sold == []


# --- auto-drop hold on manual reinstatement (Terry, 2026-11-15) ---
# PEYZ was auto-dropped at 10 trades / -$12.55; Terry reinstated it so the
# Tue Nov 17 recheck evaluates it on full data. The drop rule must not
# re-fire on the very next loop run, but must re-arm once the hold expires.

def _wallets_with_hold(tmp_path, monkeypatch, hold_until):
    import json
    rows = []
    for i in range(10):
        rows.append({"type": "fill", "wallet": "0xPEYZ", "token_id": f"t{i}"})
    rows.append({"type": "settle", "wallet": "0xPEYZ", "realized": -12.55})
    d = tmp_path / "state"
    d.mkdir()
    (d / "ledger.jsonl").write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n")
    monkeypatch.setattr(_poly_copy, "ROOT", str(tmp_path))
    w = {"address": "0xPEYZ", "status": "active"}
    if hold_until is not None:
        w["drop_hold_until"] = hold_until
    return {"wallets": [w]}


def test_drop_hold_keeps_reinstated_wallet_active(tmp_path, monkeypatch):
    wstate = _wallets_with_hold(tmp_path, monkeypatch,
                                int(time.time()) + 86400)
    _poly_copy.recompute_wallet_stats({}, wstate)
    w = wstate["wallets"][0]
    assert w["status"] == "active"
    assert w["copied_trades"] == 10
    assert w["copied_pnl"] == -12.55


def test_drop_fires_once_hold_expires(tmp_path, monkeypatch):
    wstate = _wallets_with_hold(tmp_path, monkeypatch,
                                int(time.time()) - 60)
    _poly_copy.recompute_wallet_stats({}, wstate)
    assert wstate["wallets"][0]["status"] == "dropped"


def test_drop_fires_with_no_hold(tmp_path, monkeypatch):
    wstate = _wallets_with_hold(tmp_path, monkeypatch, None)
    _poly_copy.recompute_wallet_stats({}, wstate)
    assert wstate["wallets"][0]["status"] == "dropped"


def _state_with_open(wallet_addr, n):
    return {"positions": {
        f"tok{i}": {"book": "copy", "wallet": wallet_addr, "cost": 5.13,
                    "question": "held", "side": "Yes"}
        for i in range(n)}}


def test_wallet_cap_blocks_at_max_open(monkeypatch, _patched):
    # 2027-01-01 (Terry): hyperactive wallet must not pin the copy cap.
    monkeypatch.setattr(_poly_copy, "market_for", lambda cond: _mkt(10))
    w = dict(_W, max_open=2)
    ok, payload = _poly_copy.try_copy_buy(
        _state_with_open(_W["address"], 2), w, _ACT)
    assert not ok
    assert payload["signal"]["skip_reason"] == "wallet_cap"
    assert _patched == []  # no fill attempted


def test_wallet_cap_allows_under_max_open(monkeypatch, _patched):
    monkeypatch.setattr(_poly_copy, "market_for", lambda cond: _mkt(10))
    w = dict(_W, max_open=2)
    ok, payload = _poly_copy.try_copy_buy(
        _state_with_open(_W["address"], 1), w, _ACT)
    assert ok
    assert len(_patched) == 1


def test_no_max_open_means_no_wallet_cap(monkeypatch, _patched):
    monkeypatch.setattr(_poly_copy, "market_for", lambda cond: _mkt(10))
    ok, payload = _poly_copy.try_copy_buy(
        _state_with_open(_W["address"], 9), dict(_W), _ACT)
    assert ok
