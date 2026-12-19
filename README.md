# Delta Bot · BingX + Telegram (Railway)

Port de "Delta 1m · Entrada y Salida" a Python, con entradas en velas de 3m.

## Puesta en marcha
1. Telegram: crea el bot con @BotFather (token). Escríbele un mensaje y abre
   `https://api.telegram.org/bot<TOKEN>/getUpdates` para ver tu `chat.id`.
2. GitHub: descomprime el ZIP y sube TODOS los archivos a la raíz del repositorio
   (incluidos `.python-version`, `.gitignore` y `.env.example`, que van ocultos).
3. Railway: New Project → Deploy from GitHub repo → pestaña Variables: añade
   `TELEGRAM_BOT_TOKEN` y `TELEGRAM_CHAT_ID`.
4. Recomendado: añade un Volume montado en `/data` para que las señales abiertas
   sobrevivan a los redeploys.
5. En unos segundos llega "Delta Bot arrancado". Usa **una sola réplica**.

Comandos: `/estado` (incluye el resumen del último análisis) `/stats` `/pausa` `/reanudar` `/backtest`

## Todas las monedas de BingX
`SYMBOLS=ALL` (por defecto) vigila todos los perpetuos USDT de BingX (sin TradFi) y
actualiza la lista cada hora (`REFRESCO_MONEDAS_H`). Cada vela cerrada:

1. **Binance** (si responde): 1 petición ligera por moneda. Las velas de BingX solo se piden
   si la moneda tiene delta fuerte y volumen suficiente (condición necesaria de entrada), o si
   tiene posición abierta. Las que no pueden dar señal no cuestan nada más.
2. **WebSocket de BingX** (monedas que no están en Binance, o todas si Binance está bloqueado):
   se reparte en conexiones de `WS_POR_CONEXION` monedas y el delta se mide sin peticiones.
3. Las señales de la misma vela se ordenan por fuerza (|delta| × volumen relativo): con
   `MAX_POSICIONES` se abren primero las mejores. `MAX_SENALES_VELA` limita cuántas se envían
   (0 = todas).

Opcionales: `VOL_MIN_USDT` (volumen 24h mínimo para vigilar una moneda), `MAX_MONEDAS` (tope),
`BINGX_RPS` / `BINANCE_RPS` (peticiones por segundo; si hay HTTP 429 se pausa solo).
La estrategia, los filtros y las salidas son exactamente los mismos.

## Estrategia
| | SHORT (tu indicador) | LONG (espejo, `DIRECCION=both`) |
|---|---|---|
| Zona | techo de 20 velas en las últimas 6 | suelo de 20 velas |
| Delta | ≤ -30% del volumen | ≥ +30% |
| Volumen | ≥ 1.2 × media 20 | igual |
| Gatillo | cierre < mínimo anterior | cierre > máximo anterior |
| Stop | máximo de las últimas 6 velas | mínimo |
| SALIR | delta ≥ +30% y cierre > máximo anterior | al revés |

Añadido (se puede quitar): filtro EMA50 de 15m y stop entre 0.25% y 3%.
La entrada se evalúa al cierre de la vela. El STOP se avisa en cuanto el precio lo cruza
(tu indicador espera al cierre).

## Análisis del backtest y cambios de esta versión
Backtest de 14 días en 5m (5 monedas): 39 ops sin filtro (-0.34R de media), 12 con filtro (-0.19R),
y +0.03R con break-even. **12 operaciones no demuestran nada** (el IC95 de la media es enorme):
ni el -0.19R es una condena ni el +0.03R una ventaja.

Lo que sí se desprende del código y de esos números:
- **Los costes se comen el R.** Ida y vuelta = 2 × (0.05% comisión + 0.02% deslizamiento) = 0.14%.
  Con un stop al 0.25% son 0.56R por operación; al 0.5%, 0.28R. Antes de saber si la señal
  acierta, ya parte con esa pérdida.
- **No había objetivo.** Las ganadoras solo salían por "SALIR" (raro) y se devolvían: lo único que
  mejoraba era proteger beneficio (break-even, trailing).
- **El backtest usaba monedas grandes; el bot vigilaba todas** (con spreads y deslizamiento mucho
  peores que el 0.02% modelado).

Cambios (todo medible con `/backtest` y `optimize.py`):
| Cambio | Variable | Por defecto |
|---|---|---|
| Rechaza entradas cuyo coste ida y vuelta supere X veces el riesgo | `COSTE_MAX_R` | 0.25 (≈ stop ≥ 0.56%) |
| Break-even a +1R activado | `BREAKEVEN_R` | 1 |
| Objetivo de beneficio (cierra a mercado al tocarlo) | `TP_R` | 0 (apagado) |
| Salida por tiempo | `MAX_VELAS_POSICION` | 0 (apagado) |
| Solo monedas con volumen 24h suficiente | `VOL_MIN_USDT` | 10 000 000 |

Además: el backtest compara dirección short/long/both y salidas (BE, TP 1.5R/2R, tiempo), reparte
por moneda y es mucho más rápido; `optimize.py` ajusta en un tramo y prueba en otro; `bot.db` ya
no se da por corrupta si solo estaba bloqueada; `broker.open` hace una consulta menos.

**Honestidad:** estos cambios quitan pérdidas evitables (costes, ruido en monedas ilíquidas), pero
no crean ventaja. Si `optimize.py` no encuentra nada que gane también en el tramo de prueba, la
estrategia no tiene ventaja demostrada y no debe operar con dinero real.

## Delta: de dónde sale
- **Binance Futures** (si el servidor tiene acceso): volumen taker oficial de cada vela.
- **BingX WebSocket** (automático si Binance está bloqueado): cada trade se clasifica
  como compra o venta agresiva. No da señal en velas que no haya escuchado enteras:
  tras arrancar hay que esperar a la primera vela completa.
- Las velas de precio, el stop y las órdenes son siempre de BingX.

Binance responde HTTP 451 desde muchas IPs de Railway. Con `DATA_SOURCE=auto` no hay
que hacer nada.

## Órdenes automáticas
Primero en demo: `AUTO_TRADE=true`, `BINGX_DEMO=true`, y las claves de BingX
(permiso de trading de futuros, SIN permiso de retiro).
Para dinero real: `BINGX_DEMO=false`.

- Tamaño: `RIESGO_USDT` es lo que pierdes si salta el stop (sin contar comisiones ni
  deslizamiento), con tope `NOCIONAL_MAX_USDT`.
- El stop se envía junto a la orden; si no se puede poner, la posición se cierra.
- No abre si ya tienes posición en esa moneda.
- `MAX_PERDIDA_DIA_R`: deja de abrir órdenes al perder esas R en el día (UTC).

## Novedades
- Confirmación de delta 5m y 15m como en "Delta MTF · Rápido" (`MTF_MARCOS=0` la quita).
  Con datos de WebSocket hacen falta unos 15 min tras arrancar o reconectar.
- El backtest compara con y sin 5m/15m y separa el periodo en dos mitades.
- Al arrancar (con `AUTO_TRADE`) compara las posiciones de BingX con las guardadas y avisa.
- Avisos de cobertura baja, velas tardías y análisis lento; WebSocket sin trades se reconecta.
- Estado dañado: guarda una copia y arranca en pausa.
- `/pos`, `/estado` ampliado y resumen diario a las 00:05 UTC.
- `SPREAD_MAX_PCT=0.15` activado. `BREAKEVEN_R`, `ATR_MIN_PCT`, `ENFRIAMIENTO_VELAS` y
  `MAX_SENALES_DIA` vienen desactivados: actívalos solo si el backtest los apoya.

## Mejoras nuevas
**Activas de serie**
- Estado e historial en SQLite (`bot.db`). El `state.json` anterior se importa solo, una vez.
- Tamaño adaptativo: con 30 señales o más, si la esperanza es ≤ 0 no abre órdenes (las señales
  siguen llegando y contando); si no está demostrada, arriesga la mitad. Tras 2 pérdidas reales
  seguidas, 75%; tras 3, 50%. Nunca arriesga más que `RIESGO_USDT`.
- `/estado` y `/stats` muestran la ventaja en R con su intervalo de confianza.

**Apagadas hasta que las pruebes** (variables en Railway)
| Variable | Valor para activar | Qué hace |
|---|---|---|
| `RR_MIN` | 1.5 | exige recorrido hasta el extremo de 20 velas ≥ 1.5 veces el riesgo |
| `FILTRO_DIVERGENCIA` | true | descarta si precio y delta divergen en contra |
| `FILTRO_BTC` | true | descarta si la moneda sigue a BTC y BTC va en contra |
| `FILTRO_ADX` | true | en rango (1h) descarta stops de más del 1.5% |
| `BLOQUEAR_ASIA` | true | sin entradas de 00:00 a 05:00 UTC |
| `TRAILING_R` | 1.0 | a partir de +1R el stop sigue al precio a 1.5 ATR |

`/backtest` mide cada una por separado, todas juntas y tu configuración. Con tantas variantes
alguna saldrá mejor por azar: activa solo las que mejoren en varios periodos y monedas.

**Para actualizar:** sustituye los archivos en GitHub y conserva el Volume `/data`. Haz el primer
arranque en demo y, si puedes, sin posiciones abiertas.

## Antes de arriesgar dinero
    pip install -r requirements.txt
    python backtest.py --symbols BTCUSDT,ETHUSDT,SOLUSDT --days 30
    python optimize.py --top 30 --days 90 --tf 5m      # ajusta en el 60% y prueba en el 40% no visto
Usa el mismo marco (`--tf`) que `TIMEFRAME` en Railway, y ≥30 monedas: con 12 operaciones no se concluye nada.
Compara 1m, 3m y 5m con y sin filtro (usa precios de Binance, no de BingX).
También desde Telegram con `/backtest`. Si la media en R es negativa, no actives órdenes.

Pruebas: `pip install pytest && pytest -q`

Aviso: no es asesoramiento financiero; los futuros con apalancamiento pueden perder rápido.
