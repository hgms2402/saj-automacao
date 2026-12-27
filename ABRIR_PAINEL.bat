@echo off
chcp 65001 >nul
title Painel — Automacao SAJ/PG5 + Gemini IA
cd /d "%~dp0"

echo ====================================================================
echo   PAINEL VISUAL — AUTOMACAO SAJ/PG5 (TJAL) + GEMINI IA
echo ====================================================================
echo   O painel abrira automaticamente em modo aplicativo.
echo   Mantenha esta janela minimizada enquanto estiver usando o painel.
echo ====================================================================
echo.

python main.py --painel
