"""Pruebas de las mejoras (sin red): pytest -q"""
import asyncio
import sqlite3

import pytest

import backtest
import optimize
from config import Config
from main import Bot
from state_db import State
from strategy import Bar, cost_in_r
from test_bot import TF, FakeBroker, FakeMarket, FakeTg, config, make_bars

import time


def signal_then(extra):
    """Serie con señal SHORT en la última vela de make_bars (entrada ≈100.86, stop 101.86) y velas después."""
    bars = make_bars(10_000 * TF)
    t = bars[-1].t
    for k, (o, h, l, c) in enumerate(extra, 1):
        bars.append(Bar(t + k * TF, o, h, l, c, 100.0, -1.0))
    return bars


def test_cost_in_r():
    assert cost_in_r(0.5, 0.05, 0.02) == pytest.approx(0.28)
    assert cost_in_r(0.0, 0.05, 0.02) == float("inf")


def test_backtest_take_profit_fills_at_target():
    bars = signal_then([(100.8, 100.9, 99.5, 99.7)])
    r = backtest.simulate(bars, config(breakeven_r=0.0, tp_r=1.0), "3m", False)
    assert len(r) == 1 and 0.80 < r[0] < 0.90            # 1R menos costes (~0.14R)


def test_backtest_time_stop_exits_at_close():
    flat = [(100.8, 100.9, 100.7, 100.8)] * 5
    r = backtest.simulate(signal_then(flat), config(breakeven_r=0.0, max_hold_bars=3), "3m", False)
    assert len(r) == 1 and -0.2 < r[0] < 0.0


def test_backtest_cost_filter_rejects_tight_stops():
    bars = signal_then([(100.8, 100.9, 99.5, 99.7)])
    assert backtest.simulate(bars, config(breakeven_r=0.0, tp_r=1.0, cost_max_r=0.05), "3m", False) == []
    assert len(backtest.simulate(bars, config(breakeven_r=0.0, tp_r=1.0, cost_max_r=0.25), "3m", False)) == 1


def test_backtest_detail_and_cached_features_match():
    from strategy import features
    bars = signal_then([(100.8, 100.9, 99.5, 99.7)])
    cfg = config(breakeven_r=0.0, tp_r=1.0)
    feats = [features(bars, i, cfg.params) for i in range(len(bars))]
    plain = backtest.simulate(bars, cfg, "3m", False)
    assert backtest.simulate(bars, cfg, "3m", False, feats=feats) == plain
    detail = backtest.simulate(bars, cfg, "3m", False, feats=feats, detail=True)
    assert [r for _, r in detail] == plain and detail[0][0] == bars[79].t


def _open_bot(tmp_path, **kw):
    bars = make_bars(int(time.time() * 1000) // TF * TF - TF)
    entry = bars[-1].c
    broker, state = FakeBroker(), State(str(tmp_path))
    bot = Bot(config(**kw), FakeMarket(entry), broker, FakeTg(), state)
    return bot, bars, entry, state


def test_live_cost_filter(tmp_path):
    bot, bars, _, _ = _open_bot(tmp_path, cost_max_r=0.05)
    assert asyncio.run(bot.evaluate("ETH-USDT", bars)) is None
    bot, bars, _, _ = _open_bot(tmp_path / "b", cost_max_r=0.25)
    assert asyncio.run(bot.evaluate("ETH-USDT", bars)) is not None


def test_live_take_profit_closes_with_positive_r(tmp_path):
    bot, bars, entry, state = _open_bot(tmp_path, tp_r=2.0, breakeven_r=1.0)

    async def run():
        c = await bot.evaluate("ETH-USDT", bars)
        await bot.open("ETH-USDT", "SHORT", c[4], c[3], c[5])
        pos = state.open["ETH-USDT"]
        assert pos["tp"] == pytest.approx(entry - 2 * pos["risk"], abs=1e-3)
        tp = pos["tp"]
        nxt = Bar(bars[-1].t + TF, entry, entry, tp - 0.1, tp - 0.05, 100.0, -5.0)
        await bot.evaluate("ETH-USDT", bars + [nxt])

    asyncio.run(run())
    assert not state.open and state.closed[-1]["reason"] == "TP" and 1.5 < state.closed[-1]["r"] < 2.0


def test_live_time_stop(tmp_path):
    bot, bars, entry, state = _open_bot(tmp_path, max_hold_bars=2)

    async def run():
        c = await bot.evaluate("ETH-USDT", bars)
        await bot.open("ETH-USDT", "SHORT", c[4], c[3], c[5])
        n1 = Bar(bars[-1].t + TF, entry, entry + 0.1, entry - 0.1, entry, 100.0, -5.0)
        n2 = Bar(bars[-1].t + 2 * TF, entry, entry + 0.1, entry - 0.1, entry, 100.0, -5.0)
        await bot.evaluate("ETH-USDT", bars + [n1])
        assert "ETH-USDT" in state.open
        await bot.evaluate("ETH-USDT", bars + [n1, n2])

    asyncio.run(run())
    assert not state.open and state.closed[-1]["reason"] == "TIEMPO"


def test_locked_database_is_not_treated_as_corrupt(tmp_path, monkeypatch):
    State(str(tmp_path)).conn.close()                      # crea bot.db

    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(sqlite3, "connect", locked)
    with pytest.raises(sqlite3.OperationalError):
        State(str(tmp_path))
    assert (tmp_path / "bot.db").exists() and not list(tmp_path.glob("bot.db.corrupt*"))


def test_config_validation_rejects_tp_below_breakeven():
    c = config(tp_r=0.5, breakeven_r=1.0, tg_token="x", tg_chat="1")
    with pytest.raises(SystemExit):
        c.validate()


def test_optimizer_runs_and_reports(monkeypatch):
    bars = [b for k in range(40) for b in make_bars((k * 80 + 79) * TF)]
    monkeypatch.setattr(backtest, "download", lambda *a: bars)
    text = optimize.run(Config(), ["ETHUSDT"], 1, "3m", workers=1)
    assert "TU CONFIG" in text and "Configuraciones probadas: 96" in text
