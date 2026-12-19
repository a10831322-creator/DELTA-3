"""Optimizador walk-forward: busca ajustes que sigan ganando en datos que NO se usaron para elegirlos.

    python optimize.py --top 30 --days 90 --tf 5m
    python optimize.py --symbols BTCUSDT,ETHUSDT,SOLUSDT --days 60 --tf 3m --train 0.6

Cómo funciona
1. Descarga velas de Binance Futures (con delta real) de muchas monedas.
2. Prueba una rejilla CERRADA y pequeña (dirección, delta, salidas, filtro de coste, tendencia).
   No se tocan umbrales finos: cuantas más combinaciones, más fácil que alguna gane por azar.
3. Ordena por el tramo de ajuste (primeros 60% del tiempo) y enseña cómo le fue en el tramo
   de prueba (últimos 40%), que la elección no ha visto.
4. Solo recomienda algo si gana en AMBOS tramos. Si no, lo dice: no hay nada que activar.
"""
import argparse
import dataclasses
import datetime as dt
import itertools
import json
import math
import statistics
import urllib.request
from concurrent.futures import ProcessPoolExecutor

import backtest
from config import Config
from math_edge import bootstrap_edge
from strategy import features

DEFAULT_SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "BNBUSDT", "ADAUSDT",
                   "AVAXUSDT", "LINKUSDT", "SUIUSDT", "LTCUSDT", "BCHUSDT", "NEARUSDT", "DOTUSDT",
                   "APTUSDT", "ARBUSDT", "OPUSDT", "INJUSDT", "ATOMUSDT", "AAVEUSDT", "ZECUSDT",
                   "HYPEUSDT", "TRXUSDT", "UNIUSDT", "FILUSDT", "TONUSDT", "ENAUSDT", "WLDUSDT",
                   "TIAUSDT", "SEIUSDT"]

# Rejilla cerrada. exit = (breakeven_r, tp_r, max_velas)
GRID = dict(
    direction=("short", "both"),
    thr=(30.0, 40.0),
    exit=((0.0, 0.0, 0), (1.0, 0.0, 0), (1.0, 2.0, 0), (1.0, 3.0, 0), (0.0, 2.0, 0), (1.0, 0.0, 36)),
    cost_max_r=(0.25, 0.4),
    trend=(True, False),
)


def top_symbols(n):
    """Las n monedas USDT de más volumen en Binance Futures (o una lista fija si no hay acceso)."""
    try:
        with urllib.request.urlopen("https://fapi.binance.com/fapi/v1/ticker/24hr", timeout=20) as r:
            data = json.load(r)
        usdt = [d for d in data if d["symbol"].isascii() and d["symbol"].endswith("USDT")
                and not d["symbol"].startswith(("USDC", "FDUSD", "TUSD"))]
        usdt.sort(key=lambda d: float(d["quoteVolume"]), reverse=True)
        return [d["symbol"] for d in usdt[:n]]
    except Exception as e:  # noqa: BLE001
        print(f"No pude pedir el ranking a Binance ({type(e).__name__}); uso una lista fija.")
        return DEFAULT_SYMBOLS[:n]


def build_grid(cfg):
    base = dataclasses.replace(cfg, **backtest.OFF)
    grid = []
    for direction, thr, (be, tp, hold), cmax, trend in itertools.product(*GRID.values()):
        grid.append(dataclasses.replace(
            base, direction=direction, trend_filter=trend, breakeven_r=be, tp_r=tp,
            max_hold_bars=hold, cost_max_r=cmax, params=dataclasses.replace(cfg.params, thr=thr)))
    return grid


def label(c):
    return (f"{c.direction:<5} Δ{c.params.thr:g} BE{c.breakeven_r:g} TP{c.tp_r:g} T{c.max_hold_bars} "
            f"coste≤{c.cost_max_r:g} {'EMA' if c.trend_filter else '---'}")


def env_lines(c):
    return "\n".join([f"DIRECCION={c.direction}", f"DELTA_FUERTE={c.params.thr:g}",
                      f"FILTRO_TENDENCIA={str(c.trend_filter).lower()}", f"BREAKEVEN_R={c.breakeven_r:g}",
                      f"TP_R={c.tp_r:g}", f"MAX_VELAS_POSICION={c.max_hold_bars}",
                      f"COSTE_MAX_R={c.cost_max_r:g}"])


def _work(job):
    sym, bars, tf, configs = job
    cache, out = {}, []
    for c in configs:
        p = c.params
        key = (p.thr, p.vol_mult, p.look_hl, p.zone_bars, p.cvd_len)
        if key not in cache:
            cache[key] = [features(bars, i, p) for i in range(len(bars))]
        out.append(backtest.simulate(bars, c, tf, c.trend_filter, feats=cache[key], detail=True))
    return sym, out


def _part(rs):
    if not rs:
        return "   0 ops"
    gan, per = sum(r for r in rs if r > 0), -sum(r for r in rs if r < 0)
    pf = gan / per if per else math.inf
    ci = ""
    if len(rs) >= 20:
        e = bootstrap_edge(rs)
        ci = f" IC95 [{e['ci_lo']:+.2f}, {e['ci_hi']:+.2f}]"
    return f"{len(rs):>4} ops · {statistics.fmean(rs):+.2f}R · PF {pf:.2f}{ci}"


def _mean(rs):
    return statistics.fmean(rs) if rs else 0.0


def run(cfg, symbols, days, tf, train_frac=0.6, workers=None, min_train=40, min_test=30, show=8):
    data = {}
    for s in symbols:
        try:
            bars = backtest.download(s, tf, days)
        except Exception as e:  # noqa: BLE001
            print(f"{s}: sin datos ({type(e).__name__})")
            continue
        if bars:
            data[s] = bars
    if not data:
        return "Sin datos: no se pudo descargar ninguna moneda (¿Binance bloqueado en esta red?)."
    configs = [cfg] + build_grid(cfg)                      # el primero es TU CONFIG
    t0 = min(b[0].t for b in data.values())
    t1 = max(b[-1].t for b in data.values())
    cut = t0 + train_frac * (t1 - t0)
    jobs = [(s, bars, tf, configs) for s, bars in data.items()]
    if workers == 1 or len(jobs) == 1:
        done = [_work(j) for j in jobs]
    else:
        with ProcessPoolExecutor(workers) as pool:
            done = list(pool.map(_work, jobs))
    per = [[] for _ in configs]
    for _, out in done:
        for k, trades in enumerate(out):
            per[k].extend(trades)
    stats = [([r for t, r in tr if t < cut], [r for t, r in tr if t >= cut]) for tr in per]

    day = lambda ms: dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%Y-%m-%d")  # noqa: E731
    lines = [f"Optimizador · {len(data)} monedas · {days} días · {tf}",
             f"AJUSTE (train): {day(t0)} → {day(cut)}   ·   PRUEBA (test, no vista): {day(cut)} → {day(t1)}",
             "", "TU CONFIG", f"  train {_part(stats[0][0])}", f"  test  {_part(stats[0][1])}", ""]
    grid = list(zip(configs[1:], stats[1:]))
    cand = sorted((x for x in grid if len(x[1][0]) >= min_train and _mean(x[1][0]) > 0),
                  key=lambda x: _mean(x[1][0]), reverse=True)
    also = [x for x in cand if len(x[1][1]) >= min_test and _mean(x[1][1]) > 0]
    lines.append(f"Configuraciones probadas: {len(grid)} · con media>0 en train (≥{min_train} ops): "
                 f"{len(cand)} · de ellas también >0 en test: {len(also)}")
    lines.append("Si 'también >0 en test' ronda la mitad de las de train, es ruido: no hay ventaja.")
    lines.append("")
    for c, (tr, te) in cand[:show]:
        lines += [label(c), f"  train {_part(tr)}", f"  test  {_part(te)}"]
    if not cand:
        lines.append("Ninguna configuración gana en el tramo de ajuste con suficientes operaciones.")
    best = cand[0] if cand else None
    lines.append("")
    if best and len(best[1][1]) >= min_test and _mean(best[1][1]) > 0:
        e = bootstrap_edge(best[1][1])
        veredicto = ("DEMOSTRADA fuera de muestra" if e["significant"]
                     else "positiva en test pero NO demostrada (el IC95 incluye 0)")
        lines += [f"Mejor por train: {label(best[0])} → {veredicto}.",
                  "Variables para Railway:", env_lines(best[0]),
                  "Úsala primero en DEMO y repite esto con otro periodo antes de dinero real."]
    else:
        lines.append("Ninguna configuración que gane en el ajuste aguanta en la prueba "
                     "(o hay pocas operaciones). No actives dinero real con esta estrategia.")
    return "\n".join(lines)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default="")
    ap.add_argument("--top", type=int, default=30)
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--tf", default="5m")
    ap.add_argument("--train", type=float, default=0.6)
    ap.add_argument("--workers", type=int, default=None)
    a = ap.parse_args()
    syms = a.symbols.upper().split(",") if a.symbols else top_symbols(a.top)
    print(run(Config(), syms, a.days, a.tf, a.train, a.workers))
