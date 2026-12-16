"""Backtest con datos reales de Binance Futures (incluyen volumen taker = delta real).

    python backtest.py --symbols BTCUSDT,ETHUSDT,SOLUSDT --days 30

Compara 1m / 3m / 5m, con y sin filtro de tendencia, descontando comisión y deslizamiento.
"""
import argparse
import bisect
import csv
import dataclasses
import datetime as dt
import io
import urllib.error
import urllib.request
import zipfile

from config import TF_MS, Config
from math_edge import extra_filters
from strategy import (Bar, atr_pct, breakeven_stop, entry_side, exit_by_delta, features,
                      min_bars, mtf_ok, trailing_stop, trend_ok)

ARCHIVE = "https://data.binance.vision/data/futures/um/daily/klines"
HOUR = TF_MS["1h"]
# Con todo apagado queda la estrategia base; así cada mejora se mide por separado.
OFF = dict(rr_min=0.0, divergence=False, btc_filter=False, adx_filter=False,
           block_asia=False, trailing_r=0.0, breakeven_r=0.0)
EXTRAS = {"+ R:R 1.5    ": dict(rr_min=1.5), "+ divergencia": dict(divergence=True),
          "+ filtro BTC ": dict(btc_filter=True), "+ filtro ADX ": dict(adx_filter=True),
          "+ sin Asia   ": dict(block_asia=True), "+ trailing 1R": dict(trailing_r=1.0)}


def resample(bars, ms):
    """Agrupa velas en un marco mayor."""
    out = []
    for b in bars:
        t = b.t - b.t % ms
        if out and out[-1].t == t:
            x = out[-1]
            x.h, x.l, x.c = max(x.h, b.h), min(x.l, b.l), b.c
            x.vol, x.delta = x.vol + b.vol, x.delta + b.delta
        else:
            out.append(Bar(t, b.o, b.h, b.l, b.c, b.vol, b.delta))
    return out


def parse_csv(text):
    out = []
    for r in csv.reader(io.StringIO(text)):
        if not r or not r[0].isdigit():
            continue                                  # cabecera
        vol = float(r[5])
        out.append(Bar(int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]),
                       vol, 2 * float(r[9]) - vol))
    return out


def download(symbol, tf, days):
    bars, hoy = [], dt.datetime.now(dt.timezone.utc).date()
    for n in range(days, 0, -1):
        d = hoy - dt.timedelta(days=n)
        url = f"{ARCHIVE}/{symbol}/{tf}/{symbol}-{tf}-{d}.zip"
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                z = zipfile.ZipFile(io.BytesIO(r.read()))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue
            raise
        bars += parse_csv(z.read(z.namelist()[0]).decode())
    return bars


def simulate(bars, cfg, tf, use_trend, slippage_pct=None, breakeven_r=None, btc_1h=()):
    """Lista de resultados en R (netos). Entrada al cierre de la vela de señal."""
    p, htf_ms = cfg.params, TF_MS[cfg.trend_tf]
    slip = cfg.slippage_pct if slippage_pct is None else slippage_pct
    be = cfg.breakeven_r if breakeven_r is None else breakeven_r
    cost = (cfg.fee_pct + slip) / 100
    htf_closes, htf_bucket, last_close = [], None, None
    trades, pos, last_exit = [], None, -1
    sym_1h = resample(bars, HOUR) if cfg.adx_filter or cfg.btc_filter else []
    sym_t, btc_t = [x.t for x in sym_1h], [x.t for x in btc_1h]
    for i, b in enumerate(bars):
        bucket = b.t - b.t % htf_ms
        if htf_bucket is not None and bucket != htf_bucket:
            htf_closes.append(last_close)
        htf_bucket, last_close = bucket, b.c
        if (b.t + TF_MS[tf]) % htf_ms == 0:           # la vela mayor cierra con esta
            htf_closes.append(b.c)
            htf_bucket = None
        if i < min_bars(p):
            continue
        f = features(bars, i, p)
        if f is None:
            continue
        if pos:
            side, entry, stop, risk = pos
            price = None
            if side == "SHORT" and b.h > stop:
                price = max(stop, b.o)
            elif side == "LONG" and b.l < stop:
                price = min(stop, b.o)
            elif exit_by_delta(side, bars, i, f):
                price = b.c
            if price is not None:
                move = entry - price if side == "SHORT" else price - entry
                trades.append((move - cost * (entry + price)) / risk)
                pos, last_exit = None, i + (cfg.cooldown_bars if price != b.c else 0)
            elif be and (entry - b.l if side == "SHORT" else b.h - entry) >= be * risk:
                new = breakeven_stop(side, entry, cfg.fee_pct)
                pos = (side, entry, min(stop, new) if side == "SHORT" else max(stop, new), risk)
            if pos and cfg.trailing_r and (entry - b.c if side == "SHORT" else b.c - entry) >= cfg.trailing_r * risk:
                new = trailing_stop(side, b.c, bars, i, cfg.trailing_atr)
                if new is not None:
                    pos = (side, entry, min(pos[2], new) if side == "SHORT" else max(pos[2], new), risk)
            continue                                  # como en Pine: no reentra en la misma vela
        if i <= last_exit or (cfg.atr_min_pct and atr_pct(bars, i) < cfg.atr_min_pct):
            continue
        sig = entry_side(bars, i, f, cfg.direction)
        if not sig:
            continue
        side, stop = sig
        if not mtf_ok(side, bars, i, TF_MS[tf] / 60_000, cfg):
            continue
        dist = abs(stop - b.c) / b.c * 100
        if not cfg.stop_min_pct <= dist <= cfg.stop_max_pct:
            continue
        if use_trend and not trend_ok(side, htf_closes[-200:], cfg.trend_ema):
            continue
        close_t = b.t + TF_MS[tf]                     # solo horas ya cerradas
        k, m = bisect.bisect_right(sym_t, close_t - HOUR), bisect.bisect_right(btc_t, close_t - HOUR)
        hour = dt.datetime.fromtimestamp(close_t / 1000, dt.timezone.utc).hour
        if extra_filters(side, stop, bars, i, sym_1h[max(0, k - 199):k], btc_1h[max(0, m - 199):m],
                         cfg, hour)[0]:
            continue
        pos = (side, b.c, stop, abs(stop - b.c))
    return trades


def summary(trades):
    if not trades:
        return "0 ops"
    gan = sum(t for t in trades if t > 0)
    per = -sum(t for t in trades if t < 0)
    pf = gan / per if per else float("inf")
    wins = sum(t > 0 for t in trades) / len(trades) * 100
    return (f"{len(trades)} ops · acierto {wins:.0f}% · media {sum(trades) / len(trades):+.2f}R"
            f" · total {sum(trades):+.1f}R · PF {pf:.2f}")


def run(cfg, symbols, days, tfs=("1m", "3m", "5m")):
    lines = [f"Backtest {days} días · {', '.join(symbols)} · dirección {cfg.direction}"]
    base = dataclasses.replace(cfg, **OFF)
    variants = {name: dataclasses.replace(base, **change) for name, change in EXTRAS.items()}
    variants["+ TODAS      "] = dataclasses.replace(base, **{k: v for c in EXTRAS.values() for k, v in c.items()})
    variants["tu config    "] = cfg
    for tf in tfs:
        extra = {name: [] for name in variants}
        btc = download("BTCUSDT", tf, days)
        btc_1h = resample(btc, HOUR)
        results = {True: [], False: []}
        velas, con_be, sin_mtf, mitades = 0, [], [], ([], [])
        no_mtf = dataclasses.replace(base, mtf_min=0)
        for sym in symbols:
            bars = btc if sym == "BTCUSDT" else download(sym, tf, days)
            for name, c in variants.items():
                trend = cfg.trend_filter if name.startswith("tu config") else True
                extra[name] += simulate(bars, c, tf, trend, btc_1h=() if sym == "BTCUSDT" else btc_1h)
            velas += len(bars)
            for use_trend in results:
                results[use_trend] += simulate(bars, base, tf, use_trend, breakeven_r=0)
            con_be += simulate(bars, base, tf, True, breakeven_r=cfg.breakeven_r or 1.0)
            sin_mtf += simulate(bars, no_mtf, tf, True, breakeven_r=0)
            mid = len(bars) // 2
            for k, parte in enumerate((bars[:mid], bars[mid:])):
                mitades[k].extend(simulate(parte, base, tf, True, breakeven_r=0))
        if not velas:
            lines.append(f"{tf}: sin datos")
            continue
        lines.append(f"{tf} sin filtro : {summary(results[False])}")
        lines.append(f"{tf} con filtro : {summary(results[True])}")
        lines.append(f"{tf} filtro + BE: {summary(con_be)}")
        lines.append(f"{tf} sin 5m/15m : {summary(sin_mtf)}")
        lines.append(f"{tf} 1ª mitad   : {summary(mitades[0])}")
        lines.append(f"{tf} 2ª mitad   : {summary(mitades[1])}")
        lines += [f"{tf} {name}: {summary(t)}" for name, t in extra.items()]
    lines.append("R = lo arriesgado por operación. Neto de comisión y deslizamiento.")
    return "\n".join(lines)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default="BTCUSDT,ETHUSDT,SOLUSDT")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--tfs", default="1m,3m,5m")
    a = ap.parse_args()
    print(run(Config(), a.symbols.upper().split(","), a.days, a.tfs.split(",")))
