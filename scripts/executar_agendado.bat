@echo off
setlocal
cd /d "%~dp0.."

REM Execucao agendada (sem pausa):
REM 1) Tenta Fase 1 (SAJ) + Fase 2 (IA) encadeadas — so executa SAJ se VPN e SAJ ja estiverem abertos.
python main.py --executar --com-providencias
set "RC=%ERRORLEVEL%"

REM 2) Se VPN (2) ou SAJ (3) nao estiverem abertos, ainda processa eventuais PDFs ja baixados sem providencia.pdf
if "%RC%"=="2" python main.py --gerar-providencias
if "%RC%"=="3" python main.py --gerar-providencias

exit /b %RC%
