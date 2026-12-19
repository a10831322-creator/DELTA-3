"""Configuración por variables de entorno (ver .env.example)."""
import os
from dataclasses import dataclass, field

from strategy import Params

TF_MS = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000,
         "30m": 1_800_000, "1h": 3_600_000, "4h": 14_400_000}


def _s(name, default=""):
    v = os.getenv(name, "").strip()
    return v if v else default


def _b(name, default):
    return _s(name, str(default)).lower() in ("1", "true", "si", "sí", "yes", "on")


def _f(name, default):
    return float(_s(name, str(default)).replace(",", "."))


def _i(name, default):
    return int(_f(name, default))


@dataclass
class Config:
    tg_token: str = field(default_factory=lambda: _s("TELEGRAM_BOT_TOKEN"))
    tg_chat: str = field(default_factory=lambda: _s("TELEGRAM_CHAT_ID"))

    tf: str = field(default_factory=lambda: _s("TIMEFRAME", "3m").lower())
    symbols: str = field(default_factory=lambda: _s("SYMBOLS", "ALL").upper())
    top_n: int = field(default_factory=lambda: _i("TOP_N", 20))
    max_symbols: int = field(default_factory=lambda: _i("MAX_MONEDAS", 0))          # 0 = sin tope
    min_vol_usdt: float = field(default_factory=lambda: _f("VOL_MIN_USDT", 10_000_000.0))    # volumen 24h mínimo
    max_signals: int = field(default_factory=lambda: _i("MAX_SENALES_VELA", 0))     # 0 = sin tope
    refresh_h: float = field(default_factory=lambda: _f("REFRESCO_MONEDAS_H", 1.0))
    ws_chunk: int = field(default_factory=lambda: _i("WS_POR_CONEXION", 100))
    bingx_rps: float = field(default_factory=lambda: _f("BINGX_RPS", 10.0))
    binance_rps: float = field(default_factory=lambda: _f("BINANCE_RPS", 30.0))
    data_source: str = field(default_factory=lambda: _s("DATA_SOURCE", "auto").lower())
    direction: str = field(default_factory=lambda: _s("DIRECCION", "short").lower())

    params: Params = field(default_factory=lambda: Params(
        thr=_f("DELTA_FUERTE", 30), vol_mult=_f("VOL_MULT", 1.2),
        look_hl=_i("TECHO_N", 20), zone_bars=_i("ZONA_N", 5), cvd_len=_i("CVD_N", 60)))

    trend_filter: bool = field(default_factory=lambda: _b("FILTRO_TENDENCIA", True))
    trend_tf: str = field(default_factory=lambda: _s("TF_TENDENCIA", "15m").lower())
    trend_ema: int = field(default_factory=lambda: _i("EMA_TENDENCIA", 50))
    stop_min_pct: float = field(default_factory=lambda: _f("STOP_MIN_PCT", 0.25))
    stop_max_pct: float = field(default_factory=lambda: _f("STOP_MAX_PCT", 3.0))
    absorption: bool = field(default_factory=lambda: _b("AVISOS_ABSORCION", False))
    fee_pct: float = field(default_factory=lambda: _f("COMISION_PCT", 0.05))

    max_spread_pct: float = field(default_factory=lambda: _f("SPREAD_MAX_PCT", 0.15))   # 0 = sin filtro
    atr_min_pct: float = field(default_factory=lambda: _f("ATR_MIN_PCT", 0.0))
    breakeven_r: float = field(default_factory=lambda: _f("BREAKEVEN_R", 1.0))          # 0 = desactivado
    cooldown_bars: int = field(default_factory=lambda: _i("ENFRIAMIENTO_VELAS", 0))     # tras un stop
    max_day_signals: int = field(default_factory=lambda: _i("MAX_SENALES_DIA", 0))
    loss_counts_signals: bool = field(default_factory=lambda: _b("LIMITE_INCLUYE_SENALES", False))
    slippage_pct: float = field(default_factory=lambda: _f("DESLIZAMIENTO_PCT", 0.02))
    cost_max_r: float = field(default_factory=lambda: _f("COSTE_MAX_R", 0.25))          # 0 = sin filtro
    tp_r: float = field(default_factory=lambda: _f("TP_R", 0.0))                        # 0 = sin objetivo
    max_hold_bars: int = field(default_factory=lambda: _i("MAX_VELAS_POSICION", 0))     # 0 = sin límite

    mtf_min: int = field(default_factory=lambda: _i("MTF_MARCOS", 2))        # 0 = sin confirmación
    mtf_thr3: float = field(default_factory=lambda: _f("MTF_DELTA_3M", 10.0))
    mtf_thr5: float = field(default_factory=lambda: _f("MTF_DELTA_5M", 5.0))
    mtf_thr15: float = field(default_factory=lambda: _f("MTF_DELTA_15M", 0.0))

    # Mejoras opcionales: apagadas hasta que el backtest las apoye
    rr_min: float = field(default_factory=lambda: _f("RR_MIN", 0.0))                   # 0 = sin filtro
    divergence: bool = field(default_factory=lambda: _b("FILTRO_DIVERGENCIA", False))
    btc_filter: bool = field(default_factory=lambda: _b("FILTRO_BTC", False))
    corr_max: float = field(default_factory=lambda: _f("CORR_MAX", 0.7))
    adx_filter: bool = field(default_factory=lambda: _b("FILTRO_ADX", False))
    range_stop_max_pct: float = field(default_factory=lambda: _f("STOP_MAX_RANGO_PCT", 1.5))
    block_asia: bool = field(default_factory=lambda: _b("BLOQUEAR_ASIA", False))       # 00-05 UTC
    trailing_r: float = field(default_factory=lambda: _f("TRAILING_R", 0.0))           # 0 = sin trailing
    trailing_atr: float = field(default_factory=lambda: _f("TRAILING_ATR", 1.5))
    # Tamaño adaptativo: solo puede reducir el riesgo
    adaptive_size: bool = field(default_factory=lambda: _b("TAMANO_ADAPTATIVO", True))
    edge_min_trades: int = field(default_factory=lambda: _i("MIN_OPERACIONES_VENTAJA", 30))

    auto_trade: bool = field(default_factory=lambda: _b("AUTO_TRADE", False))
    demo: bool = field(default_factory=lambda: _b("BINGX_DEMO", True))
    api_key: str = field(default_factory=lambda: _s("BINGX_API_KEY"))
    secret_key: str = field(default_factory=lambda: _s("BINGX_SECRET_KEY"))
    risk_usdt: float = field(default_factory=lambda: _f("RIESGO_USDT", 1.0))
    max_notional: float = field(default_factory=lambda: _f("NOCIONAL_MAX_USDT", 100.0))
    leverage: int = field(default_factory=lambda: _i("APALANCAMIENTO", 3))
    max_positions: int = field(default_factory=lambda: _i("MAX_POSICIONES", 3))
    max_day_loss_r: float = field(default_factory=lambda: _f("MAX_PERDIDA_DIA_R", 3.0))

    data_dir: str = field(default_factory=lambda: _s("DATA_DIR", _s("RAILWAY_VOLUME_MOUNT_PATH", ".")))

    bingx_url: str = field(default_factory=lambda: _s("BINGX_URL", "https://open-api.bingx.com"))
    bingx_demo_url: str = field(default_factory=lambda: _s("BINGX_DEMO_URL", "https://open-api-vst.bingx.com"))
    bingx_ws: str = field(default_factory=lambda: _s("BINGX_WS_URL", "wss://open-api-swap.bingx.com/swap-market"))
    binance_url: str = field(default_factory=lambda: _s("BINANCE_URL", "https://fapi.binance.com"))
    telegram_url: str = field(default_factory=lambda: _s("TELEGRAM_URL", "https://api.telegram.org"))
    close_delay: float = field(default_factory=lambda: _f("ESPERA_CIERRE_S", 2.0))

    def validate(self):
        err = []
        if not self.tg_token or not self.tg_chat:
            err.append("Faltan TELEGRAM_BOT_TOKEN y/o TELEGRAM_CHAT_ID")
        if self.tf not in TF_MS or self.trend_tf not in TF_MS:
            err.append(f"TIMEFRAME / TF_TENDENCIA deben ser uno de {list(TF_MS)}")
        if self.symbols == "TOP" and self.top_n < 1:
            err.append("TOP_N debe ser al menos 1")
        if self.ws_chunk < 1 or self.bingx_rps <= 0 or self.binance_rps <= 0:
            err.append("WS_POR_CONEXION, BINGX_RPS y BINANCE_RPS deben ser positivos")
        if self.direction not in ("short", "long", "both"):
            err.append("DIRECCION debe ser short, long o both")
        if self.data_source not in ("auto", "binance", "bingx"):
            err.append("DATA_SOURCE debe ser auto, binance o bingx")
        if self.auto_trade and not (self.api_key and self.secret_key):
            err.append("AUTO_TRADE=true necesita BINGX_API_KEY y BINGX_SECRET_KEY")
        if self.auto_trade and (self.risk_usdt <= 0 or self.max_notional <= 0 or self.leverage < 1):
            err.append("RIESGO_USDT, NOCIONAL_MAX_USDT y APALANCAMIENTO deben ser positivos")
        if self.trailing_r and self.trailing_atr <= 0:
            err.append("TRAILING_ATR debe ser positivo")
        if self.edge_min_trades < 20:
            err.append("MIN_OPERACIONES_VENTAJA debe ser al menos 20")
        if min(self.tp_r, self.cost_max_r, self.breakeven_r) < 0 or self.max_hold_bars < 0:
            err.append("TP_R, COSTE_MAX_R, BREAKEVEN_R y MAX_VELAS_POSICION no pueden ser negativos")
        if self.tp_r and self.breakeven_r and self.tp_r <= self.breakeven_r:
            err.append("TP_R debe ser mayor que BREAKEVEN_R (o pon uno de los dos a 0)")
        if err:
            raise SystemExit("CONFIGURACIÓN INCORRECTA:\n- " + "\n- ".join(err))
