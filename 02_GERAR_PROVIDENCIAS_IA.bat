@echo off
chcp 65001 >nul
setlocal
title Fase 2 - Gerar providencia.pdf via Gemini
cd /d "%~dp0"

echo ====================================================================
echo   FASE 2: GERAR providencia.pdf PARA PROCESSOS PENDENTES (GEMINI)
echo ====================================================================
echo   (Nao precisa de VPN nem SAJ aberto - opera apenas na pasta PROCESSOS)
echo ====================================================================
echo.

python main.py --gerar-providencias
set "RC=%ERRORLEVEL%"

echo.
if "%RC%"=="0" (
    echo [OK] Fase 2 concluida com sucesso!
) else (
    echo [AVISO] Fase 2 finalizada com codigo %RC%. Verifique os logs em: %~dp0logs
)

echo.
if not defined SEM_PAUSA pause
exit /b %RC%
