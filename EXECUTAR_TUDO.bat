@echo off
chcp 65001 >nul
setlocal
title Automacao Completa - SAJ/PG5 + Providencia IA
cd /d "%~dp0"

echo ====================================================================
echo   EXECUCAO COMPLETA: FASE 1 (SAJ/PG5) + FASE 2 (PROVIDENCIA IA)
echo ====================================================================
echo   Seguranca: so roda o SAJ se VPN e SAJ/PG5 ja estiverem abertos.
echo ====================================================================
echo.

set "SEM_PAUSA=1"

call "%~dp001_BAIXAR_PDFS_SAJ.bat"
set "RC1=%ERRORLEVEL%"

echo.
call "%~dp002_GERAR_PROVIDENCIAS_IA.bat"
set "RC2=%ERRORLEVEL%"

echo.
echo ====================================================================
echo   RESUMO FINAL
echo ====================================================================
echo   Fase 1 (SAJ):        codigo %RC1%  (0=OK, 2=VPN off, 3=SAJ fechado)
echo   Fase 2 (Gemini IA):  codigo %RC2%  (0=OK)
echo.
python main.py --status
echo.
echo Pasta dos processos: %~dp0PROCESSOS
echo.
pause
if not "%RC1%"=="0" exit /b %RC1%
exit /b %RC2%
