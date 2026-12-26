@echo off
chcp 65001 >nul
setlocal
title Verificar Sistema (VPN + SAJ + Pendentes)
cd /d "%~dp0"

echo ====================================================================
echo   DIAGNOSTICO RAPIDO (SOMENTE LEITURA - NAO ALTERA NADA)
echo ====================================================================
echo.
python main.py --diagnostico
echo.
echo ====================================================================
echo   PROCESSOS PENDENTES DE providencia.pdf
echo ====================================================================
python main.py --dry-run-providencias
echo.
echo ====================================================================
echo   HISTORICO GERAL
echo ====================================================================
python main.py --status
echo.
if not defined SEM_PAUSA pause
exit /b 0
