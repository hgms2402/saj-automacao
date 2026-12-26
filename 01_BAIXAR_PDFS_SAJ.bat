@echo off
chcp 65001 >nul
setlocal
title Fase 1 - Baixar PDFs do SAJ/PG5
cd /d "%~dp0"

echo ====================================================================
echo   FASE 1: DOWNLOAD DE PDFs DO SAJ/PG5 (4 FILAS: 20 / 10 / 10 / 10)
echo ====================================================================
echo   Pre-requisitos obrigatorios: VPN conectada + SAJ aberto no Fluxo
echo ====================================================================
echo.

python main.py --executar
set "RC=%ERRORLEVEL%"

echo.
if "%RC%"=="0" (
    echo [OK] Fase 1 concluida com sucesso!
) else if "%RC%"=="2" (
    echo [BLOQUEADO] VPN FortiClient desconectada. Conecte manualmente e tente novamente.
) else if "%RC%"=="3" (
    echo [BLOQUEADO] SAJ/PG5 nao esta aberto/logado no Fluxo de Trabalho.
) else (
    echo [AVISO] Fase 1 finalizada com codigo %RC%. Verifique os logs em: %~dp0logs
)

echo.
if not defined SEM_PAUSA pause
exit /b %RC%
