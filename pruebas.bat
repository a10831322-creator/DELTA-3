@echo off
cd /d "%~dp0"
set PYTHONUTF8=1
set MONEDAS=BTCUSDT,ETHUSDT,SOLUSDT,XRPUSDT,BNBUSDT,DOGEUSDT,ADAUSDT,AVAXUSDT,LINKUSDT,DOTUSDT,LTCUSDT,BCHUSDT,TRXUSDT,SUIUSDT,NEARUSDT,APTUSDT,ZECUSDT,HYPEUSDT,AAVEUSDT,UNIUSDT
set FILTRO_TENDENCIA=true
set COMISION_PCT=0
set DESLIZAMIENTO_PCT=0
set TF_TENDENCIA=15m
echo Prueba 1 de 2: 5m sin comisiones. Espera...
echo === 5m SIN COMISIONES === > resultado_final.txt
py backtest.py --symbols %MONEDAS% --days 180 --tfs 5m >> resultado_final.txt
set COMISION_PCT=0.05
set DESLIZAMIENTO_PCT=0.02
set TF_TENDENCIA=1h
echo Prueba 2 de 2: 15m con comisiones. Espera...
echo === 15m CON COMISIONES === >> resultado_final.txt
py backtest.py --symbols %MONEDAS% --days 180 --tfs 15m >> resultado_final.txt
notepad resultado_final.txt
