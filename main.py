"""Delta Bot: señales a Telegram y (opcional) órdenes en BingX. Vigila todas las monedas."""
import asyncio
import datetime as dt
import html
import logging
import random
import statistics
import time

import aiohttp

import backtest
from broker import Broker, ceil_to, floor_to, position_size
from config import TF_MS, Config
from market import Market, now_ms
from math_edge import edge_text, extra_filters, size_factor
from state_db import State
from strategy import (atr_pct, breakeven_stop, cost_in_r, entry_side, exit_by_delta, features,
                      mtf_ok, stop_crossed, tp_price, tp_reached, trailing_stop, trend_ok)
from telegram import Telegram

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bot")


def fmt(x):
    return f"{x:.8g}"


class Bot:
    def __init__(self, cfg, market, broker, tg, state):
        self.cfg, self.market, self.broker, self.tg, self.state = cfg, market, broker, tg, state
        self.tf = TF_MS[cfg.tf]
        self.symbols, self.source = [], ""
        self.lock = asyncio.Lock()
        self.blocked = {}          # símbolo -> vela en la que salió (no reentra)
        self.htf_cache = {}
        self.last_cycle = None
        self.last_info = "aún ninguna"
        self.backtest_running = False
        self.warned = {}           # tipo de aviso -> última vez

    # ───────── Entradas y salidas ─────────
    async def tf_bars(self, sym, tf):
        """Velas cerradas de un marco mayor, pedidas una sola vez por vela."""
        ms = TF_MS[tf]
        expected = now_ms() // ms * ms - ms
        cached = self.htf_cache.get((sym, tf))
        if cached and cached[0] == expected:
            return cached[1]
        bars = await self.market.klines(sym, tf, 200)
        if bars and bars[-1].t == expected:
            self.htf_cache[(sym, tf)] = (expected, bars)
        return bars

    async def htf_closes(self, sym):
        return [b.c for b in await self.tf_bars(sym, self.cfg.trend_tf)]

    async def evaluate(self, sym, bars):
        """Gestiona la posición abierta. Si hay señal de entrada válida, devuelve el candidato.

        Candidato = (fuerza, símbolo, lado, stop, vela, features). Se abre después, ordenados.
        """
        cfg, i = self.cfg, len(bars) - 1
        b, pos = bars[i], self.state.open.get(sym)
        f = features(bars, i, cfg.params)
        if pos:
            if b.t <= pos["bar"]:
                return None
            # El stop se vigila con el precio en vivo; esto cubre mechas entre dos consultas.
            if (b.t >= max(pos.get("be_t", 0), pos.get("mv_t", 0))   # no juzgar mechas anteriores al cambio
                    and stop_crossed(pos["side"], b.h if pos["side"] == "SHORT" else b.l, pos["stop"])):
                await self.close(sym, pos["stop"], "STOP", bar_t=b.t)
            elif pos.get("tp") and tp_reached(pos["side"], b.l if pos["side"] == "SHORT" else b.h, pos["tp"]):
                await self.close(sym, pos["tp"], "TP", bar_t=b.t)
            elif f and exit_by_delta(pos["side"], bars, i, f):
                await self.close(sym, b.c, "SALIR", f, bar_t=b.t)
            elif cfg.max_hold_bars and (b.t - pos["bar"]) // self.tf >= cfg.max_hold_bars:
                await self.close(sym, b.c, "TIEMPO", f, bar_t=b.t)
            elif cfg.trailing_r:
                await self.trail(sym, pos, bars, i)
            return None
        if f is None or self.blocked.get(sym, -1) >= b.t:
            return None
        if cfg.absorption and ((f.is_top and f.delta < 0) or (f.is_bot and f.delta > 0)):
            donde = "techo" if f.is_top and f.delta < 0 else "suelo"
            await self.tg.send(f"✖️ Absorción en {donde} · <b>{html.escape(sym)}</b> · delta {f.dpct:+.0f}%")
        sig = entry_side(bars, i, f, cfg.direction)
        if not sig or self.state.paused:
            return None
        side, stop = sig
        dist = abs(stop - b.c) / b.c * 100
        if not cfg.stop_min_pct <= dist <= cfg.stop_max_pct:
            log.info("%s %s descartada: stop a %.2f%%", sym, side, dist)
            return None
        if cfg.cost_max_r:
            coste = cost_in_r(dist, cfg.fee_pct, cfg.slippage_pct)
            if coste > cfg.cost_max_r:
                log.info("%s %s descartada: costes %.2fR (máx %.2fR)", sym, side, coste, cfg.cost_max_r)
                return None
        if not mtf_ok(side, bars, i, self.tf / 60_000, cfg):
            log.info("%s %s descartada: 5m/15m no confirman", sym, side)
            return None
        if cfg.atr_min_pct and atr_pct(bars, i) < cfg.atr_min_pct:
            log.info("%s %s descartada: ATR bajo", sym, side)
            return None
        if cfg.trend_filter and not trend_ok(side, await self.htf_closes(sym), cfg.trend_ema):
            log.info("%s %s descartada por tendencia %s", sym, side, cfg.trend_tf)
            return None
        if cfg.max_spread_pct:
            spread = await self.market.spread_pct(sym)
            if spread is not None and spread > cfg.max_spread_pct:
                log.info("%s %s descartada: spread %.2f%%", sym, side, spread)
                return None
        need_1h = cfg.adx_filter or cfg.btc_filter
        sym_1h = await self.tf_bars(sym, "1h") if need_1h else []
        btc_1h = await self.tf_bars("BTC-USDT", "1h") if cfg.btc_filter and sym != "BTC-USDT" else []
        hour = dt.datetime.fromtimestamp((b.t + self.tf) / 1000, dt.timezone.utc).hour
        reason, bonus = extra_filters(side, stop, bars, i, sym_1h, btc_1h, cfg, hour)
        if reason:
            log.info("%s %s descartada: %s", sym, side, reason)
            return None
        # Fuerza: delta y volumen, premiando CVD a favor y stop corto.
        favor = f.cvd is not None and (f.cvd < 0 if side == "SHORT" else f.cvd > 0)
        score = abs(f.dpct) * f.vol_ratio * (1.25 if favor else 1.0) / (1 + dist) * bonus
        return score, sym, side, stop, b, f

    async def open(self, sym, side, bar, stop, f):
        cfg = self.cfg
        async with self.lock:
            decimals = int(self.market.contracts.get(sym, {}).get("pricePrecision", 6))
            stop = ceil_to(stop, decimals) if side == "SHORT" else floor_to(stop, decimals)
            entry, real, order = bar.c, False, "Solo señal (entra tú en BingX)"
            if cfg.auto_trade:
                price = (await self.market.last_prices()).get(sym, entry)
                n_real = sum(p["real"] for p in self.state.open.values())
                factor, why = 1.0, ""
                if cfg.adaptive_size:
                    factor, why = size_factor([c["r"] for c in self.state.closed[-100:]],
                                              [c["r"] for c in self.state.closed if c["real"]][-10:],
                                              cfg.edge_min_trades)
                # Se escalan riesgo y nocional: así reduce aunque mande el tope de nocional.
                qty = position_size(price, stop, self.market.contracts.get(sym, {}),
                                    cfg.risk_usdt * factor, cfg.max_notional * factor)
                if stop_crossed(side, price, stop):
                    order = "Sin orden: el precio ya pasó el stop"
                elif n_real >= cfg.max_positions:
                    order = f"Sin orden: máximo {cfg.max_positions} posiciones"
                elif self.state.today_r(only_real=not cfg.loss_counts_signals) <= -cfg.max_day_loss_r:
                    order = f"Sin orden: límite diario de -{cfg.max_day_loss_r:g}R alcanzado"
                elif factor <= 0:
                    order = f"Sin orden: {why}"
                elif qty <= 0:
                    order = "Sin orden: tamaño inferior al mínimo de BingX (sube RIESGO_USDT)"
                else:
                    try:
                        status = await self.broker.open(sym, side, qty, stop)
                        entry, real = price, True
                        order = f"{'DEMO' if cfg.demo else 'REAL'}: {fmt(qty)} · {status}"
                        if factor < 1:
                            order += f"\nTamaño reducido al {factor:.0%}"
                    except Exception as e:  # noqa: BLE001
                        order = f"⚠️ Orden fallida: {html.escape(str(e))}"
                        if getattr(e, "exposed", False):     # puede haber posición: vigilarla
                            entry, real = price, True
            risk = abs(stop - entry)
            tp = round(tp_price(side, entry, risk, cfg.tp_r), decimals) if cfg.tp_r and risk > 0 else None
            self.state.open[sym] = {"side": side, "entry": entry, "stop": stop, "bar": bar.t, "real": real,
                                    "risk": risk, "tp": tp}
            self.state.count_signal()
            self.state.save()
        dist = abs(stop - entry) / entry * 100
        coste = cost_in_r(dist, cfg.fee_pct, cfg.slippage_pct)
        tp_line = f"Objetivo: <code>{fmt(tp)}</code> ({cfg.tp_r:g}R)\n" if tp else ""
        icon = "🔴" if side == "SHORT" else "🟢"
        cvd = "" if f.cvd is None else f"\nCVD {cfg.params.cvd_len}: {f.cvd:+,.0f}"
        await self.tg.send(
            f"{icon} <b>{side} {html.escape(sym)}</b> · {cfg.tf}\n"
            f"Entrada: <code>{fmt(entry)}</code>\nStop: <code>{fmt(stop)}</code> ({dist:.2f}%)\n{tp_line}"
            f"Coste estimado: {coste:.2f}R\n"
            f"Delta: {f.dpct:+.0f}% · Volumen x{f.vol_ratio:.1f}{cvd}\n"
            f"Dato: {'Binance' if self.market.uses_binance(sym) else 'BingX'}\n{order}")

    async def close(self, sym, price, reason, f=None, already_closed=False, bar_t=None):
        async with self.lock:
            pos = self.state.open.get(sym)
            if not pos or time.time() - pos.get("fail_ts", 0) < 60:
                return
            note = ""
            if pos["real"] and self.broker:
                try:
                    if already_closed:
                        await self.broker.cancel_stops(sym, pos["side"])
                        note = "\nBingX: posición ya cerrada"
                    else:
                        done = await self.broker.close(sym, pos["side"])
                        note = "\nBingX: cerrada ✅" if done else "\nBingX: ya estaba cerrada"
                except Exception as e:  # noqa: BLE001 - se mantiene y se reintenta
                    pos["fail_ts"] = time.time()
                    await self.tg.send(f"🚨 <b>NO se pudo cerrar {html.escape(sym)}</b>: "
                                       f"{html.escape(str(e))}\nRevísala en BingX.")
                    return
            entry, stop, side = pos["entry"], pos["stop"], pos["side"]
            move = entry - price if side == "SHORT" else price - entry
            cost = self.cfg.fee_pct / 100 * (entry + price)
            risk = pos.get("risk") or abs(stop - entry) or entry * 0.001
            r = (move - cost) / risk
            del self.state.open[sym]
            self.state.add_closed({"sym": sym, "side": side, "r": r, "ts": time.time(),
                                   "real": pos["real"], "reason": reason})
            last = bar_t if bar_t is not None else now_ms() // self.tf * self.tf
            self.blocked[sym] = last + (self.cfg.cooldown_bars * self.tf if reason == "STOP" else 0)
            self.state.save()
        icon = {"STOP": "🟤 STOP", "SALIR": "🔵 SALIR", "TP": "🟢 OBJETIVO", "TIEMPO": "⏱ TIEMPO"}.get(reason, "⚪ " + reason)
        delta = f"\nDelta: {f.dpct:+.0f}%" if f else ""
        await self.tg.send(
            f"<b>{icon} {side} {html.escape(sym)}</b>\n"
            f"Entrada <code>{fmt(entry)}</code> → salida ~<code>{fmt(price)}</code>\n"
            f"Resultado estimado: {move / entry * 100:+.2f}% · {r:+.2f}R neto{delta}{note}")

    # ───────── Bucles ─────────
    async def cycle(self, expected_t):
        t0 = time.time()
        cands, st = [], {"skip": 0, "falta": 0, "full": 0}
        full = set(self.state.open)                  # las posiciones abiertas se vigilan siempre
        if self.cfg.absorption:
            full |= set(self.symbols)
        # Pocas monedas de WebSocket se traen enteras para medir cuántos trades llegan.
        ws_syms = [s for s in self.symbols if not self.market.uses_binance(s) and s not in full]
        full |= set(random.sample(ws_syms, min(5, len(ws_syms))))

        async def one(sym):
            try:
                bars = await self.market.bars(sym, expected_t, full=sym in full)
                if bars is not None and not bars:
                    await asyncio.sleep(2)
                    bars = await self.market.bars(sym, expected_t, full=sym in full)
                if bars is None:
                    st["skip"] += 1
                elif not bars:
                    st["falta"] += 1
                    log.warning("%s: la vela cerrada aún no está disponible", sym)
                else:
                    st["full"] += 1
                    c = await self.evaluate(sym, bars)
                    if c:
                        cands.append(c)
            except Exception:  # noqa: BLE001 - un símbolo no para el resto
                log.exception("Error en %s", sym)

        await asyncio.gather(*(one(s) for s in sorted(set(self.symbols) | set(self.state.open))))
        # Las más fuertes primero: con límite de posiciones se queda con las mejores.
        cands.sort(key=lambda c: c[0], reverse=True)
        if self.cfg.max_signals:
            cands = cands[:self.cfg.max_signals]
        if self.cfg.max_day_signals:
            cands = cands[:max(0, self.cfg.max_day_signals - self.state.signals_today())]
        for _, sym, side, stop, b, f in cands:
            await self.open(sym, side, b, stop, f)
        self.last_cycle = time.time()
        self.last_info = (f"{len(self.symbols)} monedas · {st['skip']} descartadas · "
                          f"{st['full']} analizadas · {len(cands)} señales · {self.last_cycle - t0:.1f}s")
        log.info("Vela %s: %s", expected_t, self.last_info)
        cov = self.market.coverage
        if len(cov) >= 30 and statistics.median(cov) < 0.7:
            await self.alert("cov", f"⚠️ Cobertura WebSocket baja ({statistics.median(cov) * 100:.0f}%): se pierden señales.")
        if st["falta"] > max(5, 0.3 * len(self.symbols)):
            await self.alert("falta", f"⚠️ BingX entrega tarde las velas ({st['falta']} sin datos). Sube ESPERA_CIERRE_S.")
        if self.last_cycle - t0 > 0.8 * self.tf / 1000:
            await self.alert("lento", f"⚠️ El análisis tarda {self.last_cycle - t0:.0f}s: reduce monedas.")

    async def alert(self, kind, text):
        """Como mucho un aviso de cada tipo por hora."""
        if time.time() - self.warned.get(kind, 0) > 3600:
            self.warned[kind] = time.time()
            await self.tg.send(text)

    async def candle_loop(self):
        while True:
            boundary = (now_ms() // self.tf + 1) * self.tf
            await asyncio.sleep((boundary - now_ms()) / 1000 + self.cfg.close_delay)
            try:
                await self.cycle(boundary - self.tf)
            except Exception as e:  # noqa: BLE001
                log.exception("Fallo en el ciclo")
                await self.alert("ciclo", f"🚨 Fallo en el análisis: {html.escape(type(e).__name__)}")

    async def watch_once(self, check_positions):
        if not self.state.open:
            return
        abiertas = list(self.state.open.items())     # foto ANTES de consultar BingX
        prices = await self.market.last_prices()
        live = None
        if check_positions and self.broker and any(p["real"] for p in self.state.open.values()):
            live = await self.broker.positions()
        for sym, pos in abiertas:
            price = prices.get(sym)
            if price is None or self.state.open.get(sym) is not pos:
                continue
            if stop_crossed(pos["side"], price, pos["stop"]):
                await self.close(sym, price, "STOP")
                continue
            elif pos.get("tp") and tp_reached(pos["side"], price, pos["tp"]):
                await self.close(sym, price, "TP")
                continue
            elif live is not None and pos["real"] and (sym, pos["side"]) not in live:
                cerca = abs(price - pos["stop"]) / pos["stop"] < 0.003
                await self.close(sym, pos["stop"] if cerca else price,
                                 "CERRADA EN BINGX (stop o manual)", already_closed=True)
                continue
            await self.breakeven(sym, pos, price)

    async def breakeven(self, sym, pos, price):
        cfg, risk = self.cfg, pos.get("risk")
        if not cfg.breakeven_r or not risk or pos.get("be_t"):
            return
        gain = pos["entry"] - price if pos["side"] == "SHORT" else price - pos["entry"]
        if gain < cfg.breakeven_r * risk:
            return
        decimals = int(self.market.contracts.get(sym, {}).get("pricePrecision", 6))
        stop = breakeven_stop(pos["side"], pos["entry"], cfg.fee_pct)
        stop = floor_to(stop, decimals) if pos["side"] == "SHORT" else ceil_to(stop, decimals)
        async with self.lock:
            if self.state.open.get(sym) is not pos:
                return
            if stop >= pos["stop"] if pos["side"] == "SHORT" else stop <= pos["stop"]:
                return                      # el trailing ya dejó un stop mejor
            note = ""
            if pos["real"] and self.broker:
                try:
                    await self.broker.move_stop(sym, pos["side"], stop)
                    note = " (actualizado en BingX)"
                except Exception as e:  # noqa: BLE001
                    note = f"\n⚠️ Revisa el stop en BingX: {html.escape(str(e))}"
            pos["stop"], pos["be_t"] = stop, now_ms()
            self.state.save()
        await self.tg.send(f"🛡 <b>{html.escape(sym)}</b>: stop a break-even <code>{fmt(stop)}</code>{note}")

    async def trail(self, sym, pos, bars, i):
        """Con ganancia suficiente, acerca el stop a ATR del precio. Nunca lo aleja."""
        cfg, b, risk = self.cfg, bars[i], pos.get("risk")
        side = pos["side"]
        gain = pos["entry"] - b.c if side == "SHORT" else b.c - pos["entry"]
        if not risk or gain < cfg.trailing_r * risk:
            return
        stop = trailing_stop(side, b.c, bars, i, cfg.trailing_atr)
        if stop is None:
            return
        decimals = int(self.market.contracts.get(sym, {}).get("pricePrecision", 6))
        stop = ceil_to(stop, decimals) if side == "SHORT" else floor_to(stop, decimals)
        better = pos["stop"] - stop if side == "SHORT" else stop - pos["stop"]
        if better < 0.25 * risk:            # cambios pequeños: no merece tocar la orden
            return
        async with self.lock:
            if self.state.open.get(sym) is not pos:
                return
            note = ""
            if pos["real"] and self.broker:
                try:
                    await self.broker.move_stop(sym, side, stop)
                    note = " (actualizado en BingX)"
                except Exception as e:  # noqa: BLE001 - se conserva el stop anterior
                    log.warning("Trailing %s: %s", sym, e)
                    await self.alert(f"trail-{sym}", f"⚠️ No pude mover el stop de {html.escape(sym)}: "
                                                     f"{html.escape(str(e))}. Revísalo en BingX.")
                    return
            pos["stop"], pos["mv_t"] = stop, b.t + self.tf
            self.state.save()
        await self.tg.send(f"🪜 <b>{html.escape(sym)}</b>: trailing, stop a <code>{fmt(stop)}</code>{note}")

    async def sync_positions(self):
        """Al arrancar: avisa de diferencias entre BingX y lo que el bot recuerda."""
        live = await self.broker.positions()
        mine = {(s, p["side"]) for s, p in self.state.open.items() if p["real"]}
        out = [f"• {s} {d}: abierta en BingX, el bot NO la gestiona" for s, d in set(live) - mine]
        out += [f"• {s} {d}: ya no está en BingX" for s, d in mine - set(live)]
        for s, d in mine & set(live):
            if not await self.broker.stop_orders(s, d):
                out.append(f"• 🚨 {s} {d}: SIN STOP en BingX")
        if out:
            await self.tg.send("🔎 <b>Revisión de posiciones</b>\n" + "\n".join(out))

    async def positions_text(self, only_real=False):
        items = [(s, p) for s, p in self.state.open.items() if p["real"] or not only_real]
        if not items:
            return "Sin posiciones abiertas" if only_real else "Sin señales abiertas"
        try:
            prices = await self.market.last_prices()
        except Exception:  # noqa: BLE001
            prices = {}
        lines = []
        for s, p in items:
            line = f"• {p['side']} {s} @ {fmt(p['entry'])} · stop {fmt(p['stop'])}{' (orden)' if p['real'] else ''}{f" · TP {fmt(p['tp'])}" if p.get('tp') else ''}"
            if s in prices and p.get("risk"):
                move = p["entry"] - prices[s] if p["side"] == "SHORT" else prices[s] - p["entry"]
                line += f" · {move / p['risk']:+.2f}R"
            lines.append(line)
        return "\n".join(lines)

    async def daily_loop(self):
        while True:
            now = dt.datetime.now(dt.timezone.utc)
            nxt = now.replace(hour=0, minute=5, second=0, microsecond=0)
            if nxt <= now:
                nxt += dt.timedelta(days=1)
            await asyncio.sleep((nxt - now).total_seconds())
            end = nxt.replace(minute=0).timestamp()
            day = [c for c in self.state.closed if end - 86400 <= c["ts"] < end]
            total = peak = dd = 0.0
            for c in day:
                total += c["r"]
                peak = max(peak, total)
                dd = max(dd, peak - total)
            real = sum(c["r"] for c in day if c["real"])
            await self.tg.send(f"📅 <b>Resumen de ayer (UTC)</b>\n{backtest.summary([c['r'] for c in day])}\n"
                               f"Con orden: {real:+.1f}R · caída máxima {dd:.1f}R")

    async def price_loop(self):
        n = 0
        while True:
            await asyncio.sleep(3)
            n += 1
            try:
                await self.watch_once(check_positions=n % 10 == 0)
            except Exception as e:  # noqa: BLE001
                log.warning("Vigilancia de stops: %s", e)

    async def refresh_symbols(self):
        symbols = await self.market.pick_symbols()
        if symbols:
            self.symbols = symbols
            await self.market.set_symbols(set(symbols) | set(self.state.open))

    async def symbol_loop(self):
        while True:
            await asyncio.sleep(max(300.0, self.cfg.refresh_h * 3600))
            try:
                antes = len(self.symbols)
                await self.refresh_symbols()
                if len(self.symbols) != antes:
                    log.info("Lista de monedas: %d → %d", antes, len(self.symbols))
            except Exception as e:  # noqa: BLE001
                log.warning("No se actualizó la lista de monedas: %s", e)

    # ───────── Comandos ─────────
    async def command(self, cmd, args=()):
        if cmd == "/estado":
            cov = self.market.coverage
            extra = f"\nCobertura trades BingX: {statistics.median(cov) * 100:.0f}%" if cov else ""
            ago = "aún ninguna" if not self.last_cycle else f"hace {time.time() - self.last_cycle:.0f}s"
            await self.tg.send(
                f"{'⏸ PAUSADO' if self.state.paused else '▶️ Activo'} · {self.cfg.tf} · "
                f"{len(self.symbols)} monedas\nDato: {self.source}{extra}\n"
                f"Última vela: {ago}\nÚltimo análisis: {self.last_info}\n"
                f"Hoy: {self.state.today_r():+.1f}R (con orden {self.state.today_r(True):+.1f}R) · "
                f"{self.state.signals_today()} señales\n"
                f"{edge_text([c['r'] for c in self.state.closed[-100:]])}\n"
                + "".join(f"\n{c['sym']} {c['r']:+.2f}R" for c in self.state.closed[-5:])
                + f"\n\n{await self.positions_text()}")
        elif cmd == "/pos":
            await self.tg.send(await self.positions_text(only_real=True))
        elif cmd == "/stats":
            res = [c["r"] for c in self.state.closed]
            await self.tg.send(f"Hoy: {self.state.today_r():+.1f}R\nHistórico: {backtest.summary(res)}\n"
                               f"{edge_text(res[-100:])}")
        elif cmd == "/pausa":
            self.state.paused = True
            self.state.save()
            await self.tg.send("⏸ Sin nuevas entradas. Las salidas y stops siguen activos.")
        elif cmd == "/reanudar":
            self.state.paused = False
            self.state.save()
            await self.tg.send("▶️ Entradas reanudadas.")
        elif cmd == "/backtest":
            # /backtest [días] [monedas]
            nums = [int(a) for a in args[:2] if a.isdecimal()]
            days = min(max(nums[0], 1), 90) if nums else 14
            count = min(max(nums[1], 1), 30) if len(nums) > 1 else 5
            if self.backtest_running:
                await self.tg.send("Ya hay un backtest en marcha.")
            else:
                self.backtest_running = True
                asyncio.create_task(self.run_backtest(days, count))
        else:
            await self.tg.send("Comandos: /estado /pos /stats /pausa /reanudar /backtest [días] [monedas]")

    async def run_backtest(self, days=14, count=5):
        try:
            # El histórico viene de Binance: solo sirven las monedas que existen allí.
            syms = [s.replace("-", "") for s in self.symbols if self.market.uses_binance(s)][:count]
            if not syms:
                await self.tg.send("Backtest no disponible: Binance no es accesible desde este servidor.")
                return
            await self.tg.send(f"⏳ Backtest de {days} días y {len(syms)} monedas en marcha (puede tardar varios minutos)…")
            text = await asyncio.to_thread(backtest.run, self.cfg, syms, days, (self.cfg.tf,))
            await self.tg.send(f"<pre>{html.escape(text)}</pre>")
        except Exception as e:  # noqa: BLE001
            await self.tg.send(f"Backtest fallido: {html.escape(str(e))}")
        finally:
            self.backtest_running = False


def extras_text(cfg):
    on = [name for name, active in (
        (f"R:R≥{cfg.rr_min:g}", cfg.rr_min), ("divergencia", cfg.divergence), ("BTC", cfg.btc_filter),
        ("ADX", cfg.adx_filter), ("sin Asia", cfg.block_asia), ("trailing", cfg.trailing_r),
        (f"BE {cfg.breakeven_r:g}R", cfg.breakeven_r), (f"TP {cfg.tp_r:g}R", cfg.tp_r),
        (f"coste≤{cfg.cost_max_r:g}R", cfg.cost_max_r), (f"tiempo {cfg.max_hold_bars} velas", cfg.max_hold_bars),
        ("tamaño adaptativo", cfg.adaptive_size)) if active]
    return ", ".join(on) or "ninguna"


async def main():
    cfg = Config()
    cfg.validate()
    async with aiohttp.ClientSession() as session:
        market, tg = Market(cfg, session), Telegram(cfg, session)
        broker = Broker(cfg, session) if cfg.auto_trade else None
        state = State(cfg.data_dir)
        bot = Bot(cfg, market, broker, tg, state)
        account = ""
        if broker:
            account = f"\nCuenta {'DEMO' if cfg.demo else 'REAL'}: {await broker.init()}"
        bot.source = await market.init_source()
        await bot.refresh_symbols()
        if not bot.symbols:
            raise SystemExit("No hay símbolos válidos: revisa SYMBOLS")
        n_bin = sum(market.uses_binance(s) for s in bot.symbols)
        await tg.send(
            f"🤖 <b>Delta Bot arrancado</b> · {cfg.tf} · dirección {cfg.direction}\n"
            f"{len(bot.symbols)} monedas ({cfg.symbols}) · Binance {n_bin} · WebSocket BingX "
            f"{len(bot.symbols) - n_bin}\nDato: {bot.source}\n"
            f"Filtro {cfg.trend_tf} EMA{cfg.trend_ema}: {'sí' if cfg.trend_filter else 'no'}\n"
            f"Mejoras: {extras_text(cfg)}\n"
            f"Órdenes: {'ACTIVADAS' if cfg.auto_trade else 'desactivadas (solo señales)'}{account}")
        if state.warning:
            await tg.send("🚨 " + state.warning)
        if broker:
            try:
                await bot.sync_positions()
            except Exception as e:  # noqa: BLE001
                await tg.send(f"⚠️ No pude revisar las posiciones: {html.escape(str(e))}")
        await asyncio.gather(bot.daily_loop(), market.flow.run(), bot.candle_loop(), bot.price_loop(),
                             bot.symbol_loop(), tg.listen(bot.command))


if __name__ == "__main__":
    asyncio.run(main())
