"""Backtest con datos reales de Binance Futures (incluyen volumen taker = delta real).

    python backtest.py --symbols BTCUSDT,ETHUSDT,SOLUSDT --days 30

Compara 1m / 3m / 5m, con y sin filtro de tendencia, descontando comisión y deslizamiento.
Para ELEGIR parámetros sin engañarte (ajuste en un tramo, prueba en otro) usa optimize.py.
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
from concurrent.futures import ThreadPoolExecutor

from config import TF_MS, Config
from math_edge import bootstrap_edge, extra_filters
from strategy import (Bar, atr_pct, breakeven_stop, cost_in_r, entry_side, exit_by_delta, features,
                      min_bars, mtf_ok, tp_price, tp_reached, trailing_stop, trend_ok)

ARCHIVE = "https://data.binance.vision/data/futures/um/daily/klines"
HOUR = TF_MS["1h"]
# Con todo apagado queda la estrategia base; así cada mejora se mide por separado.
OFF = dict(rr_min=0.0, divergence=False, btc_filter=False, adx_filter=False, block_asia=False,
           trailing_r=0.0, breakeven_r=0.0, tp_r=0.0, max_hold_bars=0, cost_max_r=0.0)
FILTERS = {"+ R:R 1.5    ": dict(rr_min=1.5), "+ divergencia": dict(divergence=True),
           "+ filtro BTC ": dict(btc_filter=True), "+ filtro ADX ": dict(adx_filter=True),
           "+ sin Asia   ": dict(block_asia=True), "+ stop ≥0.5% ": dict(stop_min_pct=0.5),
           "+ coste≤0.25R": dict(cost_max_r=0.25)}
EXITS = {"+ BE 1R      ": dict(breakeven_r=1.0), "+ trailing 1R": dict(trailing_r=1.0),
         "+ TP 1.5R    ": dict(tp_r=1.5), "+ TP 2R      ": dict(tp_r=2.0),
         "+ BE1R+TP2R  ": dict(breakeven_r=1.0, tp_r=2.0), "+ tiempo 36  ": dict(max_hold_bars=36)}
EXTRAS = {**FILTERS, **EXITS}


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


def _day(url):
    for intento in range(3):
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                z = zipfile.ZipFile(io.BytesIO(r.read()))
            return parse_csv(z.read(z.namelist()[0]).decode())
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return []                             # ese día no existe
            if intento == 2:
                raise
        except OSError:                               # corte de red: reintentar
            if intento == 2:
                raise


def download(symbol, tf, days):
    hoy = dt.datetime.now(dt.timezone.utc).date()
    urls = [f"{ARCHIVE}/{symbol}/{tf}/{symbol}-{tf}-{hoy - dt.timedelta(days=n)}.zip"
            for n in range(days, 0, -1)]
    with ThreadPoolExecutor(8) as pool:
        return [bar for day in pool.map(_day, urls) for bar in day]


def simulate(bars, cfg, tf, use_trend, slippage_pct=None, breakeven_r=None, btc_1h=(),
             feats=None, detail=False):
    """Resultados en R (netos). Entrada al cierre de la vela de señal.

    Orden de salida dentro de una vela (el más prudente primero): stop, objetivo, SALIR por delta,
    tiempo. feats: features() ya calculadas (acelera mucho las comparaciones).
    detail=True devuelve [(apertura de la vela de entrada, R)] en vez de [R].
    """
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
        f = feats[i] if feats is not None else features(bars, i, p)
        if f is None:
            continue
        if pos:
            side, entry, stop, risk, i0, tp = pos
            price, hit_stop = None, False
            if side == "SHORT" and b.h > stop:
                price, hit_stop = max(stop, b.o), True
            elif side == "LONG" and b.l < stop:
                price, hit_stop = min(stop, b.o), True
            elif tp is not None and tp_reached(side, b.l if side == "SHORT" else b.h, tp):
                price = tp
            elif exit_by_delta(side, bars, i, f):
                price = b.c
            elif cfg.max_hold_bars and i - i0 >= cfg.max_hold_bars:
                price = b.c
            if price is not None:
                move = entry - price if side == "SHORT" else price - entry
                trades.append((bars[i0].t, (move - cost * (entry + price)) / risk))
                pos, last_exit = None, i + (cfg.cooldown_bars if hit_stop else 0)
                continue
            if be and (entry - b.l if side == "SHORT" else b.h - entry) >= be * risk:
                new = breakeven_stop(side, entry, cfg.fee_pct)
                pos[2] = min(pos[2], new) if side == "SHORT" else max(pos[2], new)
            if cfg.trailing_r and (entry - b.c if side == "SHORT" else b.c - entry) >= cfg.trailing_r * risk:
                new = trailing_stop(side, b.c, bars, i, cfg.trailing_atr)
                if new is not None:
                    pos[2] = min(pos[2], new) if side == "SHORT" else max(pos[2], new)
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
        if cfg.cost_max_r and cost_in_r(dist, cfg.fee_pct, slip) > cfg.cost_max_r:
            continue
        if use_trend and not trend_ok(side, htf_closes[-200:], cfg.trend_ema):
            continue
        close_t = b.t + TF_MS[tf]                     # solo horas ya cerradas
        k, m = bisect.bisect_right(sym_t, close_t - HOUR), bisect.bisect_right(btc_t, close_t - HOUR)
        hour = dt.datetime.fromtimestamp(close_t / 1000, dt.timezone.utc).hour
        if extra_filters(side, stop, bars, i, sym_1h[max(0, k - 199):k], btc_1h[max(0, m - 199):m],
                         cfg, hour)[0]:
            continue
        risk = abs(stop - b.c)
        tp = tp_price(side, b.c, risk, cfg.tp_r) if cfg.tp_r else None
        pos = [side, b.c, stop, risk, i, tp]
    return trades if detail else [r for _, r in trades]


def summary(trades):
    if not trades:
        return "0 ops"
    gan = sum(t for t in trades if t > 0)
    per = -sum(t for t in trades if t < 0)
    pf = gan / per if per else float("inf")
    wins = sum(t > 0 for t in trades) / len(trades) * 100
    return (f"{len(trades)} ops · acierto {wins:.0f}% · media {sum(trades) / len(trades):+.2f}R"
            f" · total {sum(trades):+.1f}R · PF {pf:.2f}")


def reliability(trades, halves):
    """Segunda línea del resumen: intervalo de confianza y resultado de cada mitad."""
    if len(trades) >= 20:
        e = bootstrap_edge(trades)
        ci = f"IC95 {e['ci_lo']:+.2f} a {e['ci_hi']:+.2f}R"
    else:
        ci = "muy pocas ops para fiarse"
    return f"    ↳ {ci} · mitades {sum(halves[0]):+.1f}R / {sum(halves[1]):+.1f}R"


def run(cfg, symbols, days, tfs=("1m", "3m", "5m")):
    lines = [f"Backtest {days} días · {len(symbols)} monedas · dirección {cfg.direction}",
             f"Coste ida y vuelta: {2 * (cfg.fee_pct + cfg.slippage_pct):.2f}% del precio"]
    base = dataclasses.replace(cfg, **OFF)
    variants = {name: dataclasses.replace(base, **change) for name, change in EXTRAS.items()}
    variants["+ TODAS filtros"] = dataclasses.replace(
        base, **{k: v for c in FILTERS.values() for k, v in c.items()})
    variants["sin 5m/15m    "] = dataclasses.replace(base, mtf_min=0)
    variants["tu config     "] = cfg
    p = cfg.params
    for tf in tfs:
        extra = {name: [] for name in variants}
        by_sym, dirs = {}, {d: [] for d in ("short", "long", "both")}
        results = {True: [], False: []}
        mitades = {True: ([], []), False: ([], [])}
        btc = download("BTCUSDT", tf, days)
        btc_1h = resample(btc, HOUR)
        velas = 0
        for sym in symbols:
            bars = btc if sym == "BTCUSDT" else download(sym, tf, days)
            if not bars:
                continue
            velas += len(bars)
            feats = [features(bars, i, p) for i in range(len(bars))]    # una vez por moneda
            ref = () if sym == "BTCUSDT" else btc_1h
            for name, c in variants.items():
                res = simulate(bars, c, tf, cfg.trend_filter, btc_1h=ref, feats=feats)
                extra[name] += res
                if name.startswith("tu config"):
                    by_sym[sym] = res
            mid = len(bars) // 2
            for use_trend in results:
                results[use_trend] += simulate(bars, base, tf, use_trend, feats=feats)
                for k, (a, z) in enumerate(((0, mid), (mid, len(bars)))):
                    mitades[use_trend][k].extend(simulate(bars[a:z], base, tf, use_trend, feats=feats[a:z]))
            for d in dirs:
                dirs[d] += simulate(bars, dataclasses.replace(base, direction=d), tf,
                                    cfg.trend_filter, feats=feats)
        if not velas:
            lines.append(f"{tf}: sin datos")
            continue
        for use_trend, name in ((False, "sin filtro"), (True, "con filtro")):
            lines.append(f"{tf} {name} : {summary(results[use_trend])}")
            lines.append(reliability(results[use_trend], mitades[use_trend]))
        lines.append(f"Lo siguiente parte de {'CON' if cfg.trend_filter else 'SIN'} filtro (tu FILTRO_TENDENCIA):")
        lines += [f"{tf} {name}: {summary(t)}" for name, t in extra.items()]
        lines += [f"{tf} dirección {d:<5}: {summary(t)}" for d, t in dirs.items()]
        if len(by_sym) > 1:
            ranking = sorted(by_sym.items(), key=lambda kv: -sum(kv[1]))
            lines.append("Por moneda (tu config): " + " · ".join(
                f"{s.replace('USDT', '')} {sum(r):+.1f}R/{len(r)}" for s, r in ranking))
    lines.append("R = lo arriesgado por operación. Neto de comisión y deslizamiento.")
    lines.append("Si el IC95 incluye el 0, no está demostrado que gane. Con <100 ops, es ruido.")
    return "\n".join(lines)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default="BTCUSDT,ETHUSDT,SOLUSDT")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--tfs", default="1m,3m,5m")
    a = ap.parse_args()
    print(run(Config(), a.symbols.upper().split(","), a.days, a.tfs.split(",")))
