"""Pruebas sin red: pip install pytest && pytest -q"""
import asyncio
import dataclasses
import json
import time

import backtest
from config import TF_MS, Config
from main import Bot
from math_edge import extra_filters, size_factor
from state_db import State
from strategy import Bar

TF = TF_MS["3m"]


def make_bars(end_t, n=80):
    """Subida suave y una última vela que rompe a la baja con delta vendedor (señal SHORT)."""
    bars = []
    for i in range(n - 1):
        p = 100 + i * 0.02
        bars.append(Bar(end_t - (n - 1 - i) * TF, p, p + 0.3, p - 0.3, p + 0.02, 100.0, 5.0))
    prev = bars[-1]
    bars.append(Bar(end_t, prev.c, prev.c + 0.2, prev.l - 0.5, prev.l - 0.4, 300.0, -200.0))
    return bars


class FakeMarket:
    def __init__(self, price):
        self.price, self.coverage = price, []
        self.contracts = {"ETH-USDT": {"pricePrecision": 4, "quantityPrecision": 4}}

    async def last_prices(self):
        return {"ETH-USDT": self.price}

    async def spread_pct(self, sym):
        return 0.01

    async def klines(self, sym, tf, limit):
        return []

    def uses_binance(self, sym):
        return False


class FakeTg:
    def __init__(self):
        self.sent = []

    async def send(self, text):
        self.sent.append(text)


class FakeBroker:
    def __init__(self):
        self.calls = []

    async def open(self, sym, side, qty, stop):
        self.calls.append(("open", qty, stop))
        return "ok"

    async def move_stop(self, sym, side, stop):
        self.calls.append(("move", stop))

    async def close(self, sym, side):
        self.calls.append(("close",))
        return True


def config(**kw):
    base = dict(tf="3m", direction="short", trend_filter=False, mtf_min=0, auto_trade=True,
                stop_min_pct=0.1, stop_max_pct=5.0)
    return dataclasses.replace(Config(), **{**base, **kw})


def test_signal_order_trailing_stop_and_restart(tmp_path):
    bars = make_bars(int(time.time() * 1000) // TF * TF - TF)
    entry = bars[-1].c
    market, tg, broker = FakeMarket(entry), FakeTg(), FakeBroker()
    state = State(str(tmp_path))
    bot = Bot(config(trailing_r=1.0), market, broker, tg, state)

    async def run():
        cand = await bot.evaluate("ETH-USDT", bars)
        assert cand and cand[2] == "SHORT"
        await bot.open("ETH-USDT", "SHORT", cand[4], cand[3], cand[5])
        first = state.open["ETH-USDT"]["stop"]
        risk = state.open["ETH-USDT"]["risk"]
        low = entry - 4 * risk                                  # gran movimiento a favor
        nxt = Bar(bars[-1].t + TF, entry, entry, low, low, 100.0, -5.0)
        await bot.evaluate("ETH-USDT", bars + [nxt])
        assert state.open["ETH-USDT"]["stop"] < first
        assert broker.calls[-1][0] == "move"
        assert State(str(tmp_path)).open == state.open          # sobrevive a un reinicio
        await bot.close("ETH-USDT", state.open["ETH-USDT"]["stop"], "STOP")

    asyncio.run(run())
    again = State(str(tmp_path))
    assert not again.open and len(again.closed) == 1 and again.closed[0]["r"] > 0
    assert again.signals_today() == 1


def test_negative_edge_blocks_order_but_keeps_signal(tmp_path):
    state = State(str(tmp_path))
    for _ in range(30):
        state.add_closed({"sym": "X", "r": -1.0, "ts": 0, "real": False})
    state.save()
    bars = make_bars(int(time.time() * 1000) // TF * TF - TF)
    broker = FakeBroker()
    bot = Bot(config(), FakeMarket(bars[-1].c), broker, FakeTg(), state)

    async def run():
        c = await bot.evaluate("ETH-USDT", bars)
        await bot.open("ETH-USDT", "SHORT", c[4], c[3], c[5])

    asyncio.run(run())
    assert not broker.calls and state.open["ETH-USDT"]["real"] is False


def test_size_factor_never_increases_risk():
    assert size_factor([3.0] * 50, [3.0] * 10)[0] == 1.0
    assert size_factor([], [-1, -1])[0] == 0.75
    assert size_factor([], [-1, -1, -1])[0] == 0.5
    assert size_factor([-1.0] * 30, [])[0] == 0.0


def test_filters_off_change_nothing():
    bars = make_bars(10_000 * TF)
    assert extra_filters("SHORT", 102.0, bars, len(bars) - 1, [], [], Config(), 3) == (None, 1.0)


def test_import_old_state_json_only_once(tmp_path):
    old = {"open": {"BTC-USDT": {"side": "SHORT", "entry": 1, "stop": 2, "bar": 0, "real": False}},
           "closed": [{"sym": "A", "r": 1.0, "ts": 1, "real": False}], "paused": True}
    (tmp_path / "state.json").write_text(json.dumps(old))
    for _ in range(3):
        s = State(str(tmp_path))
        assert len(s.closed) == 1 and s.paused and "BTC-USDT" in s.open
    assert not (tmp_path / "state.json").exists()


def test_corrupt_database_starts_paused(tmp_path):
    (tmp_path / "bot.db").write_bytes(b"esto no es sqlite" * 100)
    s = State(str(tmp_path))
    assert s.paused and s.warning


def test_backtest_runs_with_every_option(monkeypatch):
    bars = []
    for k in range(40):
        for b in make_bars((k * 80 + 79) * TF):
            bars.append(b)
    monkeypatch.setattr(backtest, "download", lambda *a: bars)
    text = backtest.run(Config(), ["ETHUSDT"], 1, ("3m",))
    assert "+ TODAS" in text and "trailing" in text
