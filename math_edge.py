"""Ventaja estadística, filtros opcionales y ajuste de tamaño. Sin red: lo usan bot y backtest."""
import math
import random
import statistics

from strategy import divergence


# ───────── Estadística del historial (resultados en R) ─────────
def kelly_fraction(rs, frac=0.25):
    """Cuarto de Kelly. 0 = sin esperanza positiva (no apostar)."""
    wins = [r for r in rs if r > 0]
    losses = [-r for r in rs if r < 0]
    if not wins:
        return 0.0
    if not losses:
        return frac
    p = len(wins) / len(rs)
    b = statistics.fmean(wins) / statistics.fmean(losses)
    return max(0.0, min(1.0, (b * p - (1 - p)) / b)) * frac


def bootstrap_edge(rs, n_boot=2000, alpha=0.05, seed=7):
    """Media e intervalo de confianza 95% por remuestreo. Significativo si el mínimo > 0."""
    rs = [r for r in rs if math.isfinite(r)]
    if len(rs) < 20:
        return {"mean": 0.0, "ci_lo": 0.0, "ci_hi": 0.0, "n": len(rs), "significant": False}
    rng = random.Random(seed)
    means = sorted(statistics.fmean(rng.choices(rs, k=len(rs))) for _ in range(n_boot))
    lo, hi = means[int(alpha / 2 * n_boot)], means[int((1 - alpha / 2) * n_boot)]
    return {"mean": statistics.fmean(rs), "ci_lo": lo, "ci_hi": hi, "n": len(rs), "significant": lo > 0}


def edge_text(rs):
    if len(rs) < 20:
        return f"Ventaja: faltan datos ({len(rs)}/20 operaciones)"
    e = bootstrap_edge(rs)
    return (f"Ventaja: {e['mean']:+.2f}R (IC95 {e['ci_lo']:+.2f} a {e['ci_hi']:+.2f}) "
            f"{'✅ significativa' if e['significant'] else '⚠️ no demostrada'}")


def size_multiplier(consecutive_losses):
    """Anti-martingala suave: tras pérdidas seguidas se arriesga menos."""
    if consecutive_losses <= 1:
        return 1.0
    return 0.75 if consecutive_losses == 2 else 0.5


def size_factor(signal_rs, real_rs, min_ops=30):
    """(factor entre 0 y 1, motivo). Solo REDUCE el riesgo: nunca supera RIESGO_USDT."""
    factor = 1.0
    if len(signal_rs) >= min_ops:
        if kelly_fraction(signal_rs) <= 0:
            return 0.0, f"esperanza negativa en las últimas {len(signal_rs)} señales"
        if not bootstrap_edge(signal_rs)["significant"]:
            factor = 0.5
    streak = 0
    for r in reversed(real_rs):
        if r >= 0:
            break
        streak += 1
    return factor * size_multiplier(streak), ""


# ───────── Régimen (ADX) y correlación con BTC, en velas de 1h ─────────
def adx(bars, period=14):
    """ADX aproximado (media de los últimos DX)."""
    trs, plus, minus = [], [], []
    for prev, b in zip(bars, bars[1:]):
        up, down = b.h - prev.h, prev.l - b.l
        trs.append(max(b.h - b.l, abs(b.h - prev.c), abs(b.l - prev.c)))
        plus.append(up if up > down and up > 0 else 0.0)
        minus.append(down if down > up and down > 0 else 0.0)
    if len(trs) <= period:
        return 0.0
    ap, am = sum(plus[:period]) / period, sum(minus[:period]) / period
    dxs = []
    for i in range(period, len(trs)):
        ap = (ap * (period - 1) + plus[i]) / period
        am = (am * (period - 1) + minus[i]) / period
        dxs.append(abs(ap - am) / (ap + am) * 100 if ap + am > 0 else 0.0)
    return statistics.fmean(dxs[-period:])


def regime(bars_1h):
    if len(bars_1h) < 30:
        return "neutral"                      # sin datos suficientes no se filtra
    a = adx(bars_1h[-49:])
    return "trending" if a > 25 else ("neutral" if a > 20 else "ranging")


def correlation_ok(side, btc_1h, sym_1h, max_corr=0.7, window=24):
    """False si la moneda sigue a BTC (24h) y el último movimiento de BTC va en contra."""
    a, b = {x.t: x.c for x in btc_1h}, {x.t: x.c for x in sym_1h}
    ts = sorted(set(a) & set(b))[-(window + 1):]          # mismas horas en ambas
    if len(ts) <= window:
        return True
    xs = [a[t1] / a[t0] - 1 for t0, t1 in zip(ts, ts[1:])]
    ys = [b[t1] / b[t0] - 1 for t0, t1 in zip(ts, ts[1:])]
    try:
        corr = statistics.correlation(xs, ys)
    except statistics.StatisticsError:
        return True
    if abs(corr) < max_corr or xs[-1] == 0:
        return True
    expected = (1 if xs[-1] > 0 else -1) * (1 if corr > 0 else -1)
    return expected == (1 if side == "LONG" else -1)


# ───────── Filtros opcionales de entrada ─────────
def extra_filters(side, stop, bars, i, sym_1h, btc_1h, cfg, hour_utc):
    """(motivo de rechazo o None, multiplicador de puntuación). Todo apagado = (None, 1.0)."""
    entry, bonus = bars[i].c, 1.0
    if cfg.block_asia and hour_utc < 5:
        return "sesión asiática", bonus
    if cfg.rr_min:
        window = bars[max(0, i - 19):i + 1]
        target = max(b.h for b in window) if side == "LONG" else min(b.l for b in window)
        rr = abs(target - entry) / abs(entry - stop) if entry != stop else 0.0
        if rr < cfg.rr_min:
            return f"R:R {rr:.2f}", bonus
        bonus *= min(rr, 3.0)
    if cfg.divergence:
        div = divergence(bars, i)
        if div:
            if (div == "bearish") != (side == "SHORT"):
                return "divergencia en contra", bonus
            bonus *= 1.3
    if (cfg.adx_filter and abs(stop - entry) / entry * 100 > cfg.range_stop_max_pct
            and regime(sym_1h) == "ranging"):
        return "mercado en rango y stop largo", bonus
    if cfg.btc_filter and btc_1h and not correlation_ok(side, btc_1h, sym_1h, cfg.corr_max):
        return "BTC en contra", bonus
    return None, bonus
