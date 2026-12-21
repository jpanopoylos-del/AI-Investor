"""Run with:  pytest -q
Each test builds a throw-away copy of the project and simulates trading days
with the FakeProvider (no internet needed)."""
import json
import shutil
from datetime import date
from pathlib import Path

import pytest

from engine.core import Engine, fee_eur, to_eur
from engine.prices import FakeProvider, FX_SYMBOL

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def proj(tmp_path):
    shutil.copytree(ROOT / "config", tmp_path / "config")
    # tests use a fixed €1,000 / 5-position / €50-min-trade setup, independent of the live config
    rules = tmp_path / "config" / "rules.yaml"
    import re
    txt = re.sub(r"(?m)^starting_cash_eur:.*$", "starting_cash_eur: 1000", rules.read_text())
    txt = re.sub(r"(?m)^min_trade_eur:.*$", "min_trade_eur: 50", txt)
    txt = re.sub(r"(?m)^cash_parking_symbol:.*$", "cash_parking_symbol: null", txt)   # opt-in per test
    rules.write_text(re.sub(r"(?m)^max_positions:.*$", "max_positions: 5", txt))
    (tmp_path / "proposals" / "inbox").mkdir(parents=True)
    return tmp_path


def _keep(e):
    return e.rules["min_cash_pct"] + e.rules["cash_parking_buffer_pct"]


def propose(root, day, proposals, created="T05:30:00Z"):
    doc = {"created_at": day + created, "market_view": "test", "proposals": proposals}
    (root / "proposals" / "inbox" / f"{day}.json").write_text(json.dumps(doc))


def run(root, day, provider=None):
    e = Engine(root, provider or FakeProvider(), date.fromisoformat(day))
    msg = e.run()
    return e, msg


def summary(root):
    return json.loads((root / "data" / "summary.json").read_text())


def test_first_run_starts_with_1000_and_benchmark(proj):
    e, _ = run(proj, "2026-11-02")
    s = summary(proj)
    assert s["equity_eur"] == 1000
    assert s["start_date"] == "2026-11-02"
    assert e.state.benchmark_qty > 0


def test_buy_fills_at_open_with_fees_and_size_cap(proj):
    propose(proj, "2026-11-03", [{"action": "BUY", "symbol": "AAPL", "size_pct": 0.5, "thesis": "t"}])
    run(proj, "2026-11-02")
    e, _ = run(proj, "2026-11-03")
    assert "AAPL" in e.state.positions
    pos = e.state.positions["AAPL"]
    bar = e.bars["AAPL"].loc[date(2026, 11, 3)]
    assert pos.entry_price == pytest.approx(float(bar["Open"]))
    invested = pos.cost_eur - fee_eur(pos.cost_eur, "USD", e.rules)
    assert invested <= 0.20 * 1000 + 0.01           # capped at 20%
    assert e.decisions[0]["status"] == "FILLED"


def test_cash_and_equity_add_up(proj):
    propose(proj, "2026-11-03", [{"action": "BUY", "symbol": "MSFT", "size_pct": 0.2},
                                 {"action": "BUY", "symbol": "SAP.DE", "size_pct": 0.2}])
    run(proj, "2026-11-02")
    e, _ = run(proj, "2026-11-03")
    s = summary(proj)
    pos_val = sum(to_eur(p.qty * p.last_price, p.currency, e.fx) for p in e.state.positions.values())
    assert s["equity_eur"] == pytest.approx(e.state.cash_eur + pos_val, abs=0.02)
    # money spent = positions cost; nothing created out of thin air
    spent = sum(p.cost_eur for p in e.state.positions.values())
    assert e.state.cash_eur == pytest.approx(1000 - spent, abs=0.01)


def test_late_proposal_waits_for_next_open(proj):
    run(proj, "2026-11-02")
    propose(proj, "2026-11-03", [{"action": "BUY", "symbol": "NVDA"}], created="T15:00:00Z")  # after US open
    e, _ = run(proj, "2026-11-03")
    assert "NVDA" not in e.state.positions
    assert (proj / "proposals" / "inbox" / "2026-11-03.json").exists()
    e, _ = run(proj, "2026-11-04")
    assert "NVDA" in e.state.positions
    assert e.state.positions["NVDA"].entry_date == "2026-11-04"


def test_rejections(proj):
    run(proj, "2026-11-02")
    propose(proj, "2026-11-03", [
        {"action": "BUY", "symbol": "VOD.L"},            # unsupported currency
        {"action": "SELL", "symbol": "TSLA"},            # not held
        {"action": "HOLD", "symbol": "AAPL"},            # bad action
    ])
    e, _ = run(proj, "2026-11-03")
    statuses = {d["symbol"]: d["status"] for d in e.decisions}
    assert set(statuses.values()) == {"REJECTED"}


def test_illiquid_rejected(proj):
    run(proj, "2026-11-02")
    (proj / "config" / "rules.yaml").write_text(
        (proj / "config" / "rules.yaml").read_text().replace("min_avg_daily_value: 5000000", "min_avg_daily_value: 1000000000000000"))
    propose(proj, "2026-11-03", [{"action": "BUY", "symbol": "AAPL"}])
    e, _ = run(proj, "2026-11-03")
    assert e.decisions[0]["status"] == "REJECTED" and "illiquid" in e.decisions[0]["reason"]


class CrashAfter(FakeProvider):
    """Normal prices, then AMD drops 15% from a given day on."""
    def __init__(self, day):
        super().__init__(); self.day = day
    def history(self, symbols, start, end):
        out = super().history(symbols, start, end)
        if "AMD" in out:
            df = out["AMD"].copy()
            df.loc[df.index >= self.day, ["Open", "High", "Low", "Close"]] *= 0.85
            out["AMD"] = df
        return out


def test_stop_loss_triggers(proj):
    prov = CrashAfter(date(2026, 11, 5))
    run(proj, "2026-11-02", prov)
    propose(proj, "2026-11-03", [{"action": "BUY", "symbol": "AMD", "stop_loss_pct": 0.05}])
    e, _ = run(proj, "2026-11-03", prov)
    assert "AMD" in e.state.positions
    stop = e.state.positions["AMD"].stop_price
    run(proj, "2026-11-04", prov)
    e, _ = run(proj, "2026-11-05", prov)
    assert "AMD" not in e.state.positions
    trades = (proj / "data" / "trades.csv").read_text()
    assert "stop-loss" in trades
    sell = [l for l in trades.splitlines() if ",SELL," in l and "AMD" in l][0]
    assert float(sell.split(",")[4]) <= stop + 1e-6      # never sold above the stop on a gap down


def test_weekend_is_skipped_and_rerun_is_noop(proj):
    _, msg = run(proj, "2026-11-07")                 # Saturday
    assert "skipped" in msg
    run(proj, "2026-11-09")
    _, msg = run(proj, "2026-11-09")
    assert "already ran" in msg


def test_expired_proposal(proj):
    propose(proj, "2026-11-02", [{"action": "BUY", "symbol": "AAPL"}])
    _, _ = run(proj, "2026-11-01")                    # Sunday: skipped, inbox kept
    e, _ = run(proj, "2026-11-09")
    assert e.decisions[0]["reason"].startswith("expired")


def test_discovery_adds_liquid_outside_names_and_expires(proj):
    run(proj, "2026-11-02")
    doc = {"created_at": "2026-11-03T05:30:00Z", "market_view": "t",
           "proposals": [{"action": "BUY", "symbol": "NEWCO"}],
           "watchlist": ["AAPL", "WATCHME.DE", "VOD.L"]}
    (proj / "proposals" / "inbox" / "2026-11-03.json").write_text(json.dumps(doc))
    e, _ = run(proj, "2026-11-03")
    disc = json.loads((proj / "data" / "discovered.json").read_text())
    assert set(disc) == {"NEWCO", "WATCHME.DE"}         # AAPL is in universe, VOD.L unsupported
    assert any("VOD.L" in n for n in summary(proj)["discovery_notes"])

    from engine.screen import screen_symbols
    src = screen_symbols(proj)
    assert src["WATCHME.DE"] == "discovered" and src["AAPL"] == "universe"
    assert src.get("NEWCO") in ("discovered",)          # held names stay screened too

    # 61+ days later without mentions: dropped unless held
    e, _ = run(proj, "2027-01-06")
    disc = json.loads((proj / "data" / "discovered.json").read_text())
    assert "WATCHME.DE" not in disc
    assert "NEWCO" in disc                               # was still held at the open → kept


def test_delayed_cron_processes_last_closed_session():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from engine.run import last_completed_session
    ny = ZoneInfo("America/New_York")
    # cron delayed to 06:00 UTC Tue (01:00 NY) -> Monday's session
    assert last_completed_session(datetime(2026, 11, 24, 1, 0, tzinfo=ny)) == date(2026, 11, 23)
    # normal 22:15 UTC run (17:15 NY) -> same day
    assert last_completed_session(datetime(2026, 11, 23, 17, 15, tzinfo=ny)) == date(2026, 11, 23)
    # Monday morning -> previous Friday
    assert last_completed_session(datetime(2026, 11, 23, 2, 0, tzinfo=ny)) == date(2026, 11, 20)


def test_missed_days_are_caught_up(proj):
    from engine.run import days_to_process
    run(proj, "2026-11-02")
    assert days_to_process(proj, date(2026, 11, 9)) == [date(2026, 11, d) for d in (3, 4, 5, 6, 9)]
    assert days_to_process(proj, date(2026, 11, 2)) == []


# ─────────────── live mode (hourly fills at the open + quotes) ───────────────
def live(root, now_iso, provider=None):
    from datetime import datetime
    now = datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
    prov = provider or FakeProvider(quote_day=now.date())
    e = Engine(root, prov, now.date())
    return e, e.live(now)


def test_live_fills_each_market_after_its_open_and_nightly_does_not_double_buy(proj):
    run(proj, "2026-11-02")
    propose(proj, "2026-11-03", [{"action": "BUY", "symbol": "SAP.DE", "size_pct": 0.15},
                                 {"action": "BUY", "symbol": "MSFT", "size_pct": 0.15}])
    e, msg = live(proj, "2026-11-03T07:30:00Z")              # 08:30 Berlin: nothing open yet
    assert not e.state.positions and "0 decisions" in msg
    e, msg = live(proj, "2026-11-03T08:20:00Z")              # Xetra open, NY not
    assert set(e.state.positions) == {"SAP.DE"}
    assert e.state.positions["SAP.DE"].entry_price == pytest.approx(float(e.bars["SAP.DE"].loc[date(2026, 11, 3)]["Open"]))
    assert (proj / "proposals" / "inbox" / "2026-11-03.json").exists()     # MSFT still waiting
    assert summary(proj)["as_of"] == "2026-11-02"                          # books not closed yet
    e, msg = live(proj, "2026-11-03T15:00:00Z")              # NY open
    assert set(e.state.positions) == {"SAP.DE", "MSFT"}
    assert not (proj / "proposals" / "inbox" / "2026-11-03.json").exists()
    e, _ = run(proj, "2026-11-03")                           # nightly: close the day
    assert set(e.state.positions) == {"SAP.DE", "MSFT"}
    buys = [l for l in (proj / "data" / "trades.csv").read_text().splitlines() if ",BUY," in l]
    assert len(buys) == 2
    s = summary(proj)
    assert s["as_of"] == "2026-11-03" and len(s["todays_decisions"]) == 2


def test_live_respects_daily_buy_cap_across_runs(proj):
    run(proj, "2026-11-02")
    propose(proj, "2026-11-03", [{"action": "BUY", "symbol": "SAP.DE", "size_pct": 0.1},
                                 {"action": "BUY", "symbol": "ASML.AS", "size_pct": 0.1}])
    live(proj, "2026-11-03T08:20:00Z")
    propose(proj, "2026-11-02", [{"action": "BUY", "symbol": "AAPL", "size_pct": 0.1}])  # older file, US
    e, _ = live(proj, "2026-11-03T15:00:00Z")
    assert "AAPL" not in e.state.positions
    assert any("max new buys" in d["reason"] for d in e.decisions)


def test_live_waits_when_a_past_session_is_unprocessed(proj):
    run(proj, "2026-11-02")
    propose(proj, "2026-11-04", [{"action": "BUY", "symbol": "SAP.DE"}])
    e, msg = live(proj, "2026-11-04T09:00:00Z")              # 11-03 never processed
    assert "not processed" in msg and not e.state.positions


def test_missing_daily_bar_is_rebuilt_from_intraday(proj):
    lag = FakeProvider(lagging={"VWCE.DE", FX_SYMBOL})
    run(proj, "2026-11-02", lag)
    e, msg = run(proj, "2026-11-03", lag)                    # daily series lacks 11-03
    assert "skipped" not in msg and e.state.last_run_date == "2026-11-03"


def test_quotes_file(proj):
    from datetime import datetime, timezone
    from engine.live import write_quotes
    run(proj, "2026-11-02")
    propose(proj, "2026-11-03", [{"action": "BUY", "symbol": "SAP.DE", "size_pct": 0.15},
                                 {"action": "BUY", "symbol": "MSFT", "stop_loss_pct": 0.05}])
    live(proj, "2026-11-03T08:20:00Z")
    now = datetime(2026, 11, 3, 9, 0, tzinfo=timezone.utc)
    q = write_quotes(proj, FakeProvider(quote_day=now.date()), now)
    assert [p["symbol"] for p in q["positions"]] == ["SAP.DE"]
    assert [p["symbol"] for p in q["pending_buys"]] == ["MSFT"]
    pos = q["positions"][0]
    assert pos["to_stop_pct"] < 0 < pos["to_target_pct"]
    assert q["pending_buys"][0]["stop_if_filled_now"] == pytest.approx(q["pending_buys"][0]["price"] * 0.95, rel=1e-3)
    assert q["updated_athens"] == "2026-11-03 11:00"
    assert q["live_equity_eur"] == pytest.approx(q["cash_eur"] + pos["value_eur"], abs=0.02)


# ---------- cash parking ----------
def enable_parking(root):
    import re
    rules = root / "config" / "rules.yaml"
    txt = re.sub(r"(?m)^cash_parking_symbol:.*$", "cash_parking_symbol: VWCE.DE", rules.read_text())
    rules.write_text(re.sub(r"(?m)^cash_parking_from:.*$", "cash_parking_from: 2026-11-01", txt))


def test_parking_sweeps_spare_cash_and_skips_slots_and_stops(proj):
    enable_parking(proj)
    run(proj, "2026-11-02")
    e, _ = run(proj, "2026-11-03")
    p = e.state.positions["VWCE.DE"]
    eq = summary(proj)["equity_eur"]
    assert e.state.cash_eur == pytest.approx(_keep(e) * eq, rel=0.05)   # min cash + buffer
    assert summary(proj)["open_slots"] == e.rules["max_positions"]       # no slot used
    assert summary(proj)["free_cash_for_new_buys_eur"] > 0.8 * eq        # parked money counts as free
    p.stop_price = 1e9                                                   # would trigger for a normal position
    e.gap_exits(); e.intraday_exits()
    assert "VWCE.DE" in e.state.positions
    buys = [l for l in (proj / "data" / "trades.csv").read_text().splitlines() if "cash parking" in l]
    assert len(buys) == 1


def test_parking_is_sold_to_fund_a_buy_and_cash_adds_up(proj):
    enable_parking(proj)
    run(proj, "2026-11-02")
    run(proj, "2026-11-03")
    propose(proj, "2026-11-04", [{"action": "BUY", "symbol": "SAP.DE", "size_pct": 0.2},
                                 {"action": "BUY", "symbol": "MSFT", "size_pct": 0.2}])
    e, _ = run(proj, "2026-11-04")
    assert {"SAP.DE", "MSFT"} <= set(e.state.positions)
    assert all(d["status"] == "FILLED" for d in e.decisions)
    assert e.state.cash_eur >= e.rules["min_cash_pct"] * summary(proj)["equity_eur"] - 1
    sells = [l for l in (proj / "data" / "trades.csv").read_text().splitlines() if ",SELL," in l]
    assert sells and all("cash parking" in l for l in sells)
    s = summary(proj)
    pos_val = sum(to_eur(p.qty * p.last_price, p.currency, e.fx) for p in e.state.positions.values())
    assert s["equity_eur"] == pytest.approx(e.state.cash_eur + pos_val, abs=0.02)


def test_ai_cannot_trade_the_parking_etf(proj):
    enable_parking(proj)
    run(proj, "2026-11-02")
    propose(proj, "2026-11-03", [{"action": "BUY", "symbol": "VWCE.DE", "size_pct": 0.2},
                                 {"action": "SELL", "symbol": "VWCE.DE"}])
    e, _ = run(proj, "2026-11-03")
    assert all("managed automatically" in d["reason"] for d in e.decisions)


def test_parking_not_before_switch_on_date(proj):
    enable_parking(proj)
    import re
    rules = proj / "config" / "rules.yaml"
    rules.write_text(re.sub(r"(?m)^cash_parking_from:.*$", "cash_parking_from: 2026-11-30", rules.read_text()))
    run(proj, "2026-11-02")
    e, _ = run(proj, "2026-11-03")
    assert "VWCE.DE" not in e.state.positions


def test_live_parks_after_eu_open_and_reserves_waiting_us_buys(proj):
    enable_parking(proj)
    propose(proj, "2026-11-03", [{"action": "BUY", "symbol": "MSFT", "size_pct": 0.2}])
    run(proj, "2026-11-02")                                  # nightly already sees tomorrow's proposal
    e, _ = live(proj, "2026-11-03T08:20:00Z")                # Xetra open, NY not
    eq = e.state.cash_eur + e.park_value()
    assert e.state.cash_eur == pytest.approx((_keep(e) + 0.20) * eq, rel=0.05)   # min cash + buffer + 20% for MSFT
    e, _ = live(proj, "2026-11-03T15:00:00Z")
    assert "MSFT" in e.state.positions
    assert not [l for l in (proj / "data" / "trades.csv").read_text().splitlines() if ",SELL," in l]


def test_picks_stats_ignore_cash_and_parking(proj):
    from engine.dashboard import picks_stats
    enable_parking(proj)
    propose(proj, "2026-11-03", [{"action": "BUY", "symbol": "SAP.DE", "size_pct": 0.2}])
    run(proj, "2026-11-02")
    e, _ = run(proj, "2026-11-03")
    st = picks_stats(proj)
    pos = e.state.positions["SAP.DE"]
    assert st["picks"] == 1 and st["invested_eur"] == pytest.approx(pos.cost_eur, abs=0.02)
    val = pos.qty * pos.last_price
    assert st["pnl_eur"] == pytest.approx(val - pos.cost_eur, abs=0.02)


class JumpAfter(FakeProvider):
    """Normal prices, then AMD jumps by `factor` from a given day on (only the High on that day if high_only)."""
    def __init__(self, day, factor=1.25, high_only=False):
        super().__init__(); self.day, self.factor, self.high_only = day, factor, high_only
    def history(self, symbols, start, end):
        out = super().history(symbols, start, end)
        if "AMD" in out:
            df = out["AMD"].copy()
            if self.high_only:
                df.loc[df.index == self.day, "High"] *= self.factor
            else:
                df.loc[df.index >= self.day, ["Open", "High", "Low", "Close"]] *= self.factor
            out["AMD"] = df
        return out


def _set_rule(root, key, value):
    import re
    p = root / "config" / "rules.yaml"
    p.write_text(re.sub(rf"(?m)^{key}:.*$", f"{key}: {value}", p.read_text()))


def test_trailing_stop_ratchets_up_never_down(proj):
    prov = JumpAfter(date(2026, 11, 5), factor=1.08)        # +8%: below the +20% target
    run(proj, "2026-11-02", prov)
    propose(proj, "2026-11-03", [{"action": "BUY", "symbol": "AMD", "stop_loss_pct": 0.10, "take_profit_pct": 0.40}])
    e, _ = run(proj, "2026-11-03", prov)
    p = e.state.positions["AMD"]
    assert p.trail_pct == pytest.approx(0.10)
    stops = [p.stop_price]
    for d in ("2026-11-04", "2026-11-05", "2026-11-06", "2026-11-09"):
        e, _ = run(proj, d, prov)
        p = e.state.positions["AMD"]
        close = float(e.bars["AMD"].loc[date.fromisoformat(d)]["Close"])
        assert p.stop_price >= close * 0.9 - 1e-6
        stops.append(p.stop_price)
    assert stops == sorted(stops)                     # never lowered
    assert stops[-1] > stops[0]                       # the jump raised it


def test_winner_is_kept_at_target_with_locked_stop(proj):
    prov = JumpAfter(date(2026, 11, 5), factor=1.30)  # gaps above the +20% target
    run(proj, "2026-11-02", prov)
    propose(proj, "2026-11-03", [{"action": "BUY", "symbol": "AMD", "stop_loss_pct": 0.08, "take_profit_pct": 0.20}])
    e, _ = run(proj, "2026-11-03", prov)
    entry, old_target = e.state.positions["AMD"].entry_price, e.state.positions["AMD"].target_price
    run(proj, "2026-11-04", prov)
    e, _ = run(proj, "2026-11-05", prov)
    p = e.state.positions["AMD"]                      # still held
    assert p.target_price > old_target
    assert p.trail_pct == pytest.approx(0.04)
    assert p.stop_price > entry                       # profit locked in
    assert "take-profit" not in (proj / "data" / "trades.csv").read_text()


def test_take_profit_sells_when_let_winners_run_is_off(proj):
    _set_rule(proj, "let_winners_run", "false")
    prov = JumpAfter(date(2026, 11, 5), factor=1.30)
    run(proj, "2026-11-02", prov)
    propose(proj, "2026-11-03", [{"action": "BUY", "symbol": "AMD", "stop_loss_pct": 0.08, "take_profit_pct": 0.20}])
    run(proj, "2026-11-03", prov)
    run(proj, "2026-11-04", prov)
    e, _ = run(proj, "2026-11-05", prov)
    assert "AMD" not in e.state.positions
    assert "take-profit (gapped up at open)" in (proj / "data" / "trades.csv").read_text()


def test_old_positions_get_trail_from_entry_and_stop(tmp_path):
    from engine.core import State
    d = {"cash_eur": 0, "positions": {"X": {"symbol": "X", "currency": "EUR", "qty": 1, "entry_price": 100,
         "entry_date": "2026-11-02", "cost_eur": 100, "stop_price": 93, "target_price": 115}}}
    (tmp_path / "p.json").write_text(json.dumps(d))
    st = State.load(tmp_path / "p.json", 0)
    assert st.positions["X"].trail_pct == pytest.approx(0.07)


class DipDay(FakeProvider):
    """Normal prices, but on `day` AMD's intraday Low (and optionally its Close) drops 20%."""
    def __init__(self, day, close_too=False):
        super().__init__(); self.day = day; self.close_too = close_too
    def history(self, symbols, start, end):
        out = super().history(symbols, start, end)
        if "AMD" in out:
            df = out["AMD"].copy()
            cols = ["Low", "Close"] if self.close_too else ["Low"]
            df.loc[df.index == self.day, cols] *= 0.80
            out["AMD"] = df
        return out


def test_stop_on_close_ignores_intraday_dip(proj):
    prov = DipDay(date(2026, 11, 5))
    run(proj, "2026-11-02", prov)
    propose(proj, "2026-11-03", [{"action": "BUY", "symbol": "AMD", "stop_loss_pct": 0.05}])
    run(proj, "2026-11-03", prov); run(proj, "2026-11-04", prov)
    e, _ = run(proj, "2026-11-05", prov)
    p = e.state.positions["AMD"]                       # Low went far below the stop, the close didn't
    assert not p.exit_pending


def test_stop_on_close_sells_at_next_open_and_reparks(proj):
    rules = proj / "config" / "rules.yaml"
    import re
    txt = re.sub(r"(?m)^cash_parking_symbol:.*$", "cash_parking_symbol: VWCE.DE", rules.read_text())
    txt = re.sub(r"(?m)^cash_parking_min_eur:.*$", "cash_parking_min_eur: 20", txt)   # €1,000 test book
    rules.write_text(re.sub(r"(?m)^cash_parking_from:.*$", "cash_parking_from: 2026-11-01", txt))
    prov = DipDay(date(2026, 11, 5), close_too=True)
    run(proj, "2026-11-02", prov)
    propose(proj, "2026-11-03", [{"action": "BUY", "symbol": "AMD", "stop_loss_pct": 0.05}])
    run(proj, "2026-11-03", prov); run(proj, "2026-11-04", prov)
    e, _ = run(proj, "2026-11-05", prov)
    assert e.state.positions["AMD"].exit_pending          # flagged at the close, not sold yet
    assert "closed below stop" in summary(proj)["positions"][[x["symbol"] for x in summary(proj)["positions"]].index("AMD")]["exit_pending"]
    e, _ = run(proj, "2026-11-06", prov)
    assert "AMD" not in e.state.positions
    rows = (proj / "data" / "trades.csv").read_text().splitlines()
    sell = [l for l in rows if ",AMD,SELL," in l][0]
    assert sell.startswith("2026-11-06") and "next open" in sell
    assert any(l.startswith("2026-11-06") and "cash parking" in l and ",BUY," in l for l in rows)


def test_intraday_stop_still_available_when_switched_off(proj):
    rules = proj / "config" / "rules.yaml"
    rules.write_text(rules.read_text().replace("stop_on_close: true", "stop_on_close: false"))
    prov = DipDay(date(2026, 11, 5))
    run(proj, "2026-11-02", prov)
    propose(proj, "2026-11-03", [{"action": "BUY", "symbol": "AMD", "stop_loss_pct": 0.05}])
    run(proj, "2026-11-03", prov); run(proj, "2026-11-04", prov)
    e, _ = run(proj, "2026-11-05", prov)
    assert "AMD" not in e.state.positions
