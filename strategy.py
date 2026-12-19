"""Lógica del indicador Pine "Delta 1m · Entrada y Salida", portada a Python."""
from dataclasses import dataclass


@dataclass
class Bar:
    t: int          # apertura en ms
    o: float
    h: float
    l: float
    c: float
    vol: float      # volumen de la fuente de flujo
    delta: object   # float (compras agresivas - ventas agresivas) o None si no hay dato


@dataclass
class Params:
    thr: float = 30.0      # Delta fuerte (% del volumen)
    vol_mult: float = 1.2  # Volumen mínimo (x media de 20)
    look_hl: int = 20      # Techo / suelo de N velas
    zone_bars: int = 5     # El techo sigue válido N velas
    cvd_len: int = 60      # CVD: suma de N velas


@dataclass
class Features:
    dpct: float
    vol_ratio: float
    delta: float
    is_top: bool
    is_bot: bool
    top_recent: bool
    bot_recent: bool
    recent_high: float
    recent_low: float
    buy_strong: bool
    sell_strong: bool
    cvd: object


def min_bars(p: Params) -> int:
    return max(p.look_hl + p.zone_bars, 20) + 2


def _is_top(bars, j, n):
    return bars[j].h >= max(b.h for b in bars[j - n + 1:j + 1])


def _is_bot(bars, j, n):
    return bars[j].l <= min(b.l for b in bars[j - n + 1:j + 1])


def features(bars, i, p: Params):
    """Valores de la vela cerrada i. None si falta historia o el delta de esa vela."""
    if i < min_bars(p) - 1 or bars[i].delta is None:
        return None
    b = bars[i]
    dpct = b.delta / b.vol * 100 if b.vol > 0 else 0.0
    sma = sum(x.vol for x in bars[i - 19:i + 1]) / 20
    ratio = b.vol / sma if sma > 0 else 0.0
    vol_ok = sma > 0 and b.vol >= sma * p.vol_mult
    zone = range(i - p.zone_bars, i + 1)
    cvd = None
    if i + 1 >= p.cvd_len:
        ventana = [x.delta for x in bars[i + 1 - p.cvd_len:i + 1]]
        if all(d is not None for d in ventana):
            cvd = sum(ventana)
    return Features(
        dpct=dpct, vol_ratio=ratio, delta=b.delta,
        is_top=_is_top(bars, i, p.look_hl), is_bot=_is_bot(bars, i, p.look_hl),
        top_recent=any(_is_top(bars, j, p.look_hl) for j in zone),
        bot_recent=any(_is_bot(bars, j, p.look_hl) for j in zone),
        recent_high=max(bars[j].h for j in zone),
        recent_low=min(bars[j].l for j in zone),
        buy_strong=dpct >= p.thr and vol_ok,
        sell_strong=dpct <= -p.thr and vol_ok,
        cvd=cvd,
    )


def atr_pct(bars, i, n=14):
    """ATR medio de n velas en % del precio."""
    tr = [max(bars[j].h - bars[j].l, abs(bars[j].h - bars[j - 1].c), abs(bars[j].l - bars[j - 1].c))
          for j in range(max(1, i - n + 1), i + 1)]
    return sum(tr) / len(tr) / bars[i].c * 100 if tr and bars[i].c else 0.0


def breakeven_stop(side, entry, fee_pct):
    """Entrada más comisiones de ida y vuelta, para salir sin pérdida."""
    k = 2 * fee_pct / 100
    return entry * (1 - k) if side == "SHORT" else entry * (1 + k)


def window_pct(bars, i, tf_min, mins):
    """Delta % de los últimos `mins` minutos, como f_win en Pine. None si faltan datos."""
    largo = mins / tf_min
    n = int(largo)
    frac = largo - n
    first = i - n + (0 if frac else 1)
    if first < 0 or any(b.delta is None for b in bars[first:i + 1]):
        return None
    ds = sum(b.delta for b in bars[i - n + 1:i + 1])
    vs = sum(b.vol for b in bars[i - n + 1:i + 1])
    if frac:
        ds += frac * bars[i - n].delta
        vs += frac * bars[i - n].vol
    return ds / vs * 100 if vs > 0 else 0.0


def mtf_ok(side, bars, i, tf_min, cfg):
    """Confirmación de marcos mayores del indicador (espejada para LONG)."""
    frames = [(m, t) for m, t in ((3, cfg.mtf_thr3), (5, cfg.mtf_thr5), (15, cfg.mtf_thr15)) if m > tf_min]
    sign = -1 if side == "SHORT" else 1
    n = 0
    for mins, thr in frames:
        p = window_pct(bars, i, tf_min, mins)
        n += p is not None and p * sign > 0 and p * sign >= thr
    return n >= min(cfg.mtf_min, len(frames))


def could_signal(delta, vol, sma, p: Params, direction: str) -> bool:
    """Condición NECESARIA de entrada (delta fuerte y, si hay media, volumen).

    Solo usa delta y volumen de la última vela, así que permite descartar una moneda
    sin pedir sus velas de precio. Nunca descarta algo que entry_side aceptaría.
    """
    if delta is None or vol <= 0:
        return False
    if sma is not None and not (sma > 0 and vol >= sma * p.vol_mult):
        return False
    dpct = delta / vol * 100
    return ((direction in ("short", "both") and dpct <= -p.thr)
            or (direction in ("long", "both") and dpct >= p.thr))


def entry_side(bars, i, f: Features, direction: str):
    """Devuelve ('SHORT'|'LONG', stop) o None."""
    b, prev = bars[i], bars[i - 1]
    if direction in ("short", "both") and f.top_recent and f.sell_strong and b.c < prev.l:
        return "SHORT", f.recent_high
    if direction in ("long", "both") and f.bot_recent and f.buy_strong and b.c > prev.h:
        return "LONG", f.recent_low
    return None


def exit_by_delta(side: str, bars, i, f: Features) -> bool:
    """Salida "SALIR": delta fuerte en contra que rompe la vela anterior."""
    b, prev = bars[i], bars[i - 1]
    if side == "SHORT":
        return f.buy_strong and b.c > prev.h
    return f.sell_strong and b.c < prev.l


def stop_crossed(side: str, price: float, stop: float) -> bool:
    return price > stop if side == "SHORT" else price < stop


def ema(values, n):
    if len(values) < n:
        return None
    k = 2 / (n + 1)
    e = sum(values[:n]) / n
    for v in values[n:]:
        e += k * (v - e)
    return e


def trend_ok(side: str, closes_htf, n: int) -> bool:
    """SHORT solo bajo la EMA del marco mayor; LONG solo por encima."""
    e = ema(closes_htf, n)
    if e is None:
        return False
    return closes_htf[-1] < e if side == "SHORT" else closes_htf[-1] > e


def divergence(bars, i, lookback=10):
    """'bearish': máximo más alto con delta mucho menor. 'bullish': lo contrario. None: nada."""
    half = lookback // 2
    if i + 1 < 2 * half:
        return None
    first, last = bars[i - 2 * half + 1:i - half + 1], bars[i - half + 1:i + 1]
    if any(b.delta is None for b in first + last):
        return None
    d1, d2 = sum(b.delta for b in first), sum(b.delta for b in last)
    if max(b.h for b in last) > max(b.h for b in first) and d2 < d1 - abs(d1) * 0.5:
        return "bearish"
    if min(b.l for b in last) < min(b.l for b in first) and d2 > d1 + abs(d1) * 0.5:
        return "bullish"
    return None


def trailing_stop(side, price, bars, i, atr_mult=1.5, period=14):
    """Stop dinámico a `atr_mult` x ATR del precio. None si falta historia."""
    if i < period:
        return None
    trs = [max(bars[k].h - bars[k].l, abs(bars[k].h - bars[k - 1].c), abs(bars[k].l - bars[k - 1].c))
           for k in range(i - period + 1, i + 1)]
    dist = atr_mult * sum(trs) / period
    return price - dist if side == "LONG" else price + dist


def cost_pct(fee_pct, slip_pct):
    """Coste de ida y vuelta en % del precio (comisión + deslizamiento, entrada y salida)."""
    return 2 * (fee_pct + slip_pct)


def cost_in_r(dist_pct, fee_pct, slip_pct):
    """Cuánto de cada R se va en costes si el stop está a dist_pct. Stop corto = coste enorme."""
    return cost_pct(fee_pct, slip_pct) / dist_pct if dist_pct > 0 else float("inf")


def tp_price(side, entry, risk, tp_r):
    return entry - tp_r * risk if side == "SHORT" else entry + tp_r * risk


def tp_reached(side, price, tp):
    """SHORT: el mínimo toca el objetivo. LONG: el máximo."""
    return price <= tp if side == "SHORT" else price >= tp
