"""Painel Web local (modo App) para operar e acompanhar a Automação SAJ/PG5 + Gemini IA."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .config import DEFAULT_CONFIG_PATH, AppConfig, carregar_config
from .ia_providencia import _ler_var_ambiente, gerar_providencia_unica
from .state_db import StateDB
from .vpn_guard import verificar_vpn
from . import win32_engine as w32

logger = logging.getLogger(__name__)

PAINEL_TITULO_JANELA = "Painel — Automação SAJ/PG5"
ASSETS_DIR = Path(__file__).resolve().parent / "web_assets"

# Expressões regulares para acompanhar o progresso em tempo real a partir da saída do main.py
_RE_FILA_SELEC = re.compile(r"Localizando fila '([^']+)'")
_RE_BAIXANDO = re.compile(r"\[([^\]]+)\] Baixando \((\d+)/(\d+)\): ([0-9.-]+)")
_RE_DRY_SELEC = re.compile(r"\[DRY-RUN\]\[([^\]]+)\] Selecionaria \((\d+)/(\d+)\): ([0-9.-]+)")
_RE_IGNORADO = re.compile(r"\[([^\]]+)\] ([0-9.-]+) (?:já baixado anteriormente|suspenso no SAJ)")
_RE_SALVO = re.compile(r"Salvo com sucesso: .+\\([0-9.-]+)\.pdf \((\d+) KB\)")
_RE_PROC_PDF = re.compile(r"SAJ processando páginas do PDF \(TfspProcessamento\)\.\.\. (\d+)s / (\d+)s")
_RE_ERRO_PROC = re.compile(r"Erro ao baixar ([0-9.-]+): (.+)")
_RE_IA_ITEM = re.compile(r"\[IA (\d+)/(\d+)\] Analisando ([0-9.-]+)")
_RE_IA_SALVA = re.compile(r"Providência salva: .+\\([0-9.-]+)\\providencia\.pdf")
_RE_IA_ERRO = re.compile(r"Falha ao gerar providência para ([0-9.-]+)")
_RE_RESUMO_FILA = re.compile(
    r"^- ([^:]+): baixados=(\d+)/(\d+) \| vazios_vistos=(\d+) \| ignorados_ja_baixados=(\d+) \| erros=(\d+)"
)
_RE_RESUMO_IA = re.compile(r"Pendentes encontrados: (\d+) \| Gerados: (\d+) \| Erros: (\d+)")


def _minimizar_ou_restaurar_janela_painel(minimizar: bool) -> None:
    """Minimiza ou restaura a janela do Painel Web para não cobrir o SAJ durante a Fase 1."""
    try:
        for w in w32.enumerar_janelas_topo(somente_visiveis=True):
            if "Automação SAJ/PG5" in w.title or "Painel" in w.title and "SAJ" in w.title:
                w32.user32.ShowWindow(w.hwnd, 6 if minimizar else 9)  # SW_MINIMIZE=6 / SW_RESTORE=9
                break
    except Exception:
        pass


def _verificar_prerequisitos_rapido(cfg: AppConfig) -> dict[str, Any]:
    """Checa VPN e SAJ/PG5 sem disparar OCR nem alterar janelas."""
    vpn = verificar_vpn(cfg.vpn)
    exe_name = cfg.saj.get("processo_app", "SAJPG5APP.exe")
    pids = w32.encontrar_pids_por_nome(exe_name)
    saj_ok = False
    saj_detalhe = f"SAJ/PG5 ({exe_name}) não está aberto."
    if pids:
        janelas = w32.enumerar_janelas_topo(pid=pids[0], somente_visiveis=True)
        menu = next((w for w in janelas if w.class_name == "TffpgMenu"), None)
        alerta = next(
            (w for w in janelas if w.class_name in {"TfspExceptionForm", "TfspProcessamento"}),
            None,
        )
        if alerta:
            saj_detalhe = f"SAJ/PG5 possui janela bloqueante aberta ({alerta.class_name})."
        elif menu is None:
            saj_detalhe = "SAJ/PG5 aberto, mas ainda não autenticado."
        else:
            fluxo = w32.encontrar_filho(menu.hwnd, class_name="TffpgVisualizaFluxoTrabalhoPG")
            if fluxo is None:
                saj_detalhe = "SAJ/PG5 aberto, mas a tela 'Fluxo de Trabalho' não está ativa."
            else:
                saj_ok = True
                saj_detalhe = f"SAJ/PG5 pronto (PID {pids[0]}) com Fluxo de Trabalho ativo."

    return {
        "vpn_ok": bool(vpn.conectada),
        "vpn_detalhe": vpn.detalhe,
        "saj_ok": saj_ok,
        "saj_detalhe": saj_detalhe,
        "verificado_em": datetime.now().strftime("%H:%M:%S"),
    }


class PainelManager:
    """Gerencia o estado em tempo real do painel e o subprocesso da automação."""

    def __init__(self, cfg: AppConfig, db: StateDB, config_path: str | None = None) -> None:
        self.cfg = cfg
        self.db = db
        self.config_path = config_path
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._minimizado_na_fase1 = False

        self._executando = False
        self._acao_atual = ""
        self._regerando_cnj = ""
        self._em_fase1_saj = False
        self._cancelado_antes_inicio = False
        self._fase_atual = "Aguardando comando"
        self._processo_atual = ""
        self._progresso_pdf = ""
        self._inicio_monotonic: float | None = None
        self._inicio_iso = ""
        self._fim_iso = ""
        self._ultimo_codigo: int | None = None
        self._fila_ativa_nome = ""
        self._filas: list[dict[str, Any]] = self._criar_estado_filas()
        self._ia = {"pendentes": 0, "gerados": 0, "erros": 0, "processo_atual": ""}
        self._resumo = {"baixados": 0, "ignorados": 0, "providencias": 0, "erros": 0}
        self._logs: list[dict[str, str]] = []
        self._prerequisitos = _verificar_prerequisitos_rapido(cfg)
        self._cache_modelos: list[dict[str, str]] | None = None

    def _criar_estado_filas(self) -> list[dict[str, Any]]:
        return [
            {
                "id": f.id,
                "nome": f.nome_exibicao,
                "alvo": int(f.quantidade_alvo),
                "baixados": 0,
                "ignorados": 0,
                "erros": 0,
                "status": "pendente",
            }
            for f in self.cfg.filas
        ]

    def _buscar_fila(self, nome: str) -> dict[str, Any] | None:
        alvo = nome.strip().lower()
        for f in self._filas:
            if f["nome"].strip().lower() == alvo:
                return f
        return None

    def _registrar_log(self, linha: str) -> None:
        texto = linha.rstrip("\r\n")
        if not texto:
            return
        nivel = "INFO"
        if "[ERROR]" in texto or "Traceback" in texto or "TimeoutError" in texto:
            nivel = "ERROR"
        elif "[WARNING]" in texto:
            nivel = "WARNING"
        self._logs.append(
            {
                "hora": datetime.now().strftime("%H:%M:%S"),
                "nivel": nivel,
                "texto": texto,
            }
        )
        if len(self._logs) > 250:
            self._logs = self._logs[-250:]

    def processar_linha_log(self, linha: str) -> None:
        """Atualiza o estado em tempo real a partir de uma linha de log do main.py."""
        restaurar_janela = False
        with self._lock:
            self._registrar_log(linha)

            m = _RE_FILA_SELEC.search(linha)
            if m:
                nome_fila = m.group(1)
                for f in self._filas:
                    if f["status"] == "em_andamento" and f["nome"] != nome_fila:
                        f["status"] = "concluida" if f["erros"] == 0 else "erro"
                fila = self._buscar_fila(nome_fila)
                if fila:
                    fila["status"] = "em_andamento"
                self._fila_ativa_nome = nome_fila
                self._fase_atual = f"Fase 1 (SAJ) — {nome_fila}"
                self._progresso_pdf = ""
                return

            m = _RE_BAIXANDO.search(linha) or _RE_DRY_SELEC.search(linha)
            if m:
                nome_fila, idx_s, total_s, cnj = m.group(1), m.group(2), m.group(3), m.group(4)
                self._fila_ativa_nome = nome_fila
                self._processo_atual = cnj
                self._progresso_pdf = ""
                prefixo = "Simulação (Dry-Run)" if "[DRY-RUN]" in linha else "Fase 1 (SAJ)"
                self._fase_atual = f"{prefixo} — {nome_fila} ({idx_s}/{total_s})"
                if "[DRY-RUN]" in linha:
                    fila = self._buscar_fila(nome_fila)
                    if fila:
                        fila["baixados"] = int(idx_s)
                    self._resumo["baixados"] += 1
                return

            m = _RE_IGNORADO.search(linha)
            if m:
                fila = self._buscar_fila(m.group(1))
                if fila:
                    fila["ignorados"] += 1
                self._resumo["ignorados"] += 1
                return

            m = _RE_PROC_PDF.search(linha)
            if m:
                self._progresso_pdf = f"Consolidando PDF no SAJ: {m.group(1)}s / {m.group(2)}s"
                return

            m = _RE_SALVO.search(linha)
            if m:
                cnj, kb = m.group(1), m.group(2)
                self._progresso_pdf = f"PDF salvo ({kb} KB): {cnj}"
                fila = self._buscar_fila(self._fila_ativa_nome)
                if fila:
                    fila["baixados"] += 1
                self._resumo["baixados"] += 1
                return

            m = _RE_ERRO_PROC.search(linha)
            if m:
                fila = self._buscar_fila(self._fila_ativa_nome)
                if fila:
                    fila["erros"] += 1
                self._resumo["erros"] += 1
                self._progresso_pdf = ""
                return

            m = _RE_IA_ITEM.search(linha)
            if m:
                idx_s, total_s, cnj = m.group(1), m.group(2), m.group(3)
                for f in self._filas:
                    if f["status"] == "em_andamento":
                        f["status"] = "concluida" if f["erros"] == 0 else "erro"
                self._ia["pendentes"] = int(total_s)
                self._ia["processo_atual"] = cnj
                self._processo_atual = cnj
                self._em_fase1_saj = False
                self._progresso_pdf = f"Gemini analisando processo {idx_s}/{total_s}..."
                self._fase_atual = f"Fase 2 (Gemini IA) — {idx_s}/{total_s}"
                if self._minimizado_na_fase1:
                    self._minimizado_na_fase1 = False
                    restaurar_janela = True

            m = _RE_IA_SALVA.search(linha)
            if m:
                self._ia["gerados"] += 1
                self._resumo["providencias"] += 1
                self._progresso_pdf = f"Providência salva: {m.group(1)}"

            m = _RE_IA_ERRO.search(linha)
            if m:
                self._ia["erros"] += 1
                self._resumo["erros"] += 1

            m = _RE_RESUMO_FILA.search(linha)
            if m:
                fila = self._buscar_fila(m.group(1))
                if fila:
                    fila["baixados"] = int(m.group(2))
                    fila["alvo"] = int(m.group(3))
                    fila["ignorados"] = int(m.group(5))
                    fila["erros"] = int(m.group(6))
                    fila["status"] = "concluida" if fila["erros"] == 0 else "erro"

            m = _RE_RESUMO_IA.search(linha)
            if m:
                self._ia["pendentes"] = int(m.group(1))
                self._ia["gerados"] = int(m.group(2))
                self._ia["erros"] = int(m.group(3))
                self._resumo["providencias"] = int(m.group(2))

        if restaurar_janela:
            _minimizar_ou_restaurar_janela_painel(minimizar=False)

    def atualizar_prerequisitos(self) -> dict[str, Any]:
        st = _verificar_prerequisitos_rapido(self.cfg)
        with self._lock:
            self._prerequisitos = st
        return st

    def iniciar_acao(self, acao: str, minimizar_fase1: bool = True) -> tuple[bool, str]:
        mapa_args = {
            "executar_tudo": ["--executar", "--com-providencias"],
            "baixar_saj": ["--executar"],
            "gerar_providencias": ["--gerar-providencias"],
            "dry_run": ["--dry-run"],
        }
        if acao not in mapa_args:
            return False, f"Ação inválida: {acao}"

        usa_saj = acao in {"executar_tudo", "baixar_saj", "dry_run"}
        if usa_saj:
            pre = self.atualizar_prerequisitos()
            if not pre["vpn_ok"]:
                return False, f"VPN desconectada: {pre['vpn_detalhe']}"
            if not pre["saj_ok"]:
                return False, f"SAJ/PG5 não está pronto: {pre['saj_detalhe']}"

        with self._lock:
            if self._executando:
                return False, "Já existe uma execução em andamento."
            self._executando = True
            self._acao_atual = acao
            self._em_fase1_saj = bool(usa_saj)
            self._cancelado_antes_inicio = False
            self._fase_atual = (
                "Fase 2 (Gemini IA) — Iniciando..."
                if acao == "gerar_providencias"
                else "Fase 1 (SAJ) — Retornando ao SAJ em 5s..."
            )
            self._processo_atual = ""
            self._progresso_pdf = ""
            self._inicio_monotonic = time.monotonic()
            self._inicio_iso = datetime.now().strftime("%H:%M:%S")
            self._fim_iso = ""
            self._ultimo_codigo = None
            self._fila_ativa_nome = ""
            self._filas = self._criar_estado_filas()
            self._ia = {"pendentes": 0, "gerados": 0, "erros": 0, "processo_atual": ""}
            self._resumo = {"baixados": 0, "ignorados": 0, "providencias": 0, "erros": 0}
            self._logs = []
            self._minimizado_na_fase1 = bool(usa_saj and minimizar_fase1)

        t = threading.Thread(
            target=self._executar_worker,
            args=(acao, mapa_args[acao], usa_saj and minimizar_fase1),
            daemon=True,
        )
        t.start()
        return True, "Execução iniciada."

    def _executar_worker(self, acao: str, cli_args: list[str], minimizar: bool) -> None:
        if minimizar:
            # Aguarda 5s (sincronizado com o contador visual do painel) para o usuário poder cancelar se quiser
            for seg in range(5, 0, -1):
                with self._lock:
                    if self._cancelado_antes_inicio:
                        self._executando = False
                        self._em_fase1_saj = False
                        self._minimizado_na_fase1 = False
                        self._fase_atual = "Cancelado pelo usuário"
                        return
                    self._fase_atual = f"Fase 1 (SAJ) — Voltando ao SAJ em {seg}s..."
                time.sleep(1.0)
            _minimizar_ou_restaurar_janela_painel(minimizar=True)
            time.sleep(0.4)

        raiz = Path(__file__).resolve().parent.parent
        cmd = [sys.executable, "-u", str(raiz / "main.py")]
        if self.config_path:
            cmd.extend(["--config", self.config_path])
        cmd.extend(cli_args)

        codigo = -1
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(raiz),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            with self._lock:
                self._proc = proc
            assert proc.stdout is not None
            for linha in proc.stdout:
                self.processar_linha_log(linha)
            codigo = proc.wait()
        except Exception as exc:
            self.processar_linha_log(f"[ERROR] Falha ao executar subprocesso: {exc}")
        finally:
            deve_restaurar = False
            with self._lock:
                self._proc = None
                self._executando = False
                self._em_fase1_saj = False
                self._ultimo_codigo = codigo
                self._fim_iso = datetime.now().strftime("%H:%M:%S")
                self._progresso_pdf = ""
                for f in self._filas:
                    if f["status"] == "em_andamento":
                        f["status"] = "concluida" if f["erros"] == 0 else "erro"
                if codigo == 0:
                    self._fase_atual = "Concluído com sucesso"
                elif codigo == 2:
                    self._fase_atual = "Bloqueado — VPN desconectada"
                elif codigo == 3:
                    self._fase_atual = "Bloqueado — SAJ/PG5 não está pronto"
                else:
                    self._fase_atual = f"Finalizado com alertas (código {codigo})"
                if self._minimizado_na_fase1:
                    self._minimizado_na_fase1 = False
                    deve_restaurar = True
            if deve_restaurar:
                _minimizar_ou_restaurar_janela_painel(minimizar=False)

    def parar_acao(self) -> tuple[bool, str]:
        with self._lock:
            proc = self._proc
            if not self._executando:
                return False, "Nenhuma execução em andamento."
            if proc is None:
                self._cancelado_antes_inicio = True
                self.processar_linha_log("[WARNING] Execução cancelada durante a contagem regressiva.")
                return True, "Execução cancelada antes de iniciar."
        try:
            proc.terminate()
            self.processar_linha_log("[WARNING] Execução interrompida pelo usuário via Painel.")
            return True, "Solicitação de parada enviada."
        except Exception as exc:
            return False, f"Erro ao encerrar processo: {exc}"

    def minimizar_para_saj(self) -> tuple[bool, str]:
        _minimizar_ou_restaurar_janela_painel(minimizar=True)
        return True, "Painel minimizado para o SAJ."

    def iniciar_regeracao_providencia(self, numero_cnj: str, instrucao_extra: str = "") -> tuple[bool, str]:
        pdf_path = self.db.obter_caminho_pdf_processo(numero_cnj)
        if not pdf_path or not pdf_path.exists():
            return False, f"PDF dos autos não encontrado em disco para {numero_cnj}."
        with self._lock:
            if self._regerando_cnj:
                return False, f"Já existe uma regeração em andamento ({self._regerando_cnj})."
            self._regerando_cnj = numero_cnj

        def _worker() -> None:
            try:
                self.processar_linha_log(f"[INFO] Regerando providência para {numero_cnj}...")
                pdf_gerado, _, _ = gerar_providencia_unica(
                    self.cfg,
                    self.db,
                    numero_cnj=numero_cnj,
                    pdf_processo=pdf_path,
                    instrucao_extra=instrucao_extra,
                )
                self.processar_linha_log(f"[INFO] Providência regerada com sucesso: {pdf_gerado}")
            except Exception as exc:
                self.processar_linha_log(f"[ERROR] Falha ao regerar providência para {numero_cnj}: {exc}")
            finally:
                with self._lock:
                    self._regerando_cnj = ""

        threading.Thread(target=_worker, daemon=True).start()
        return True, f"Regerando providência de {numero_cnj} via Gemini..."

    def listar_modelos_disponiveis(self, forcar_atualizacao: bool = False) -> list[dict[str, str]]:
        """Lista os modelos Gemini de análise de PDF/texto disponíveis na GEMINI_API_KEY."""
        if self._cache_modelos is not None and not forcar_atualizacao:
            return self._cache_modelos

        fallback = [
            {"id": "gemini-3.5-flash-lite", "nome": "Gemini 3.5 Flash Lite"},
            {"id": "gemini-3.5-flash", "nome": "Gemini 3.5 Flash"},
            {"id": "gemini-3.8-flash", "nome": "Gemini 3.8 Flash"},
            {"id": "gemini-4-hydrogen", "nome": "Gemini 4 Hydrogen"},
            {"id": "gemini-4-carbon", "nome": "Gemini 4 Carbon"},
            {"id": "gemini-4-neon", "nome": "Gemini 4 Neon"},
            {"id": "gemini-2.5-flash", "nome": "Gemini 2.5 Flash"},
            {"id": "gemini-2.5-pro", "nome": "Gemini 2.5 Pro"},
        ]
        ia_cfg = self.cfg.raw.get("ia") or {}
        env_var = str(ia_cfg.get("var_ambiente_chave") or "GEMINI_API_KEY")
        api_key = _ler_var_ambiente(env_var)
        if not api_key:
            return fallback

        try:
            import urllib.request

            url = f"https://generativelanguage.googleapis.com/v1beta/models?pageSize=100&key={api_key}"
            with urllib.request.urlopen(url, timeout=12) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            ignorados = ("tts", "image", "banana", "robotics", "computer-use", "transcribe", "omni", "customtools")
            encontrados: list[dict[str, str]] = []
            for m in data.get("models") or []:
                metodos = m.get("supportedGenerationMethods") or []
                if "generateContent" not in metodos:
                    continue
                mid = str(m.get("name", "")).replace("models/", "").strip()
                mid_low = mid.lower()
                if not mid_low.startswith("gemini"):
                    continue
                if any(k in mid_low for k in ignorados):
                    continue
                if int(m.get("inputTokenLimit") or 0) < 500_000:
                    continue
                encontrados.append(
                    {
                        "id": mid,
                        "nome": str(m.get("displayName") or mid),
                    }
                )
            if encontrados:
                self._cache_modelos = encontrados
                return encontrados
        except Exception as exc:
            logger.debug("Falha ao consultar modelos Gemini online (usando lista padrão): %s", exc)
        return fallback

    def obter_config_editavel(self) -> dict[str, Any]:
        ia_cfg = self.cfg.raw.get("ia") or {}
        return {
            "filas": [
                {"id": f.id, "nome": f.nome_exibicao, "quantidade_alvo": int(f.quantidade_alvo)}
                for f in self.cfg.filas
            ],
            "saj": {
                "timeout_abrir_autos_segundos": int(self.cfg.saj.get("timeout_abrir_autos_segundos", 120)),
                "timeout_dialogo_salvar_segundos": int(self.cfg.saj.get("timeout_dialogo_salvar_segundos", 1200)),
                "timeout_escrita_pdf_segundos": int(self.cfg.saj.get("timeout_escrita_pdf_segundos", 1200)),
                "max_erros_consecutivos": int(self.cfg.saj.get("max_erros_consecutivos", 3)),
                "limite_paginas_completo": int(self.cfg.saj.get("limite_paginas_completo", 1000)),
                "paginas_finais_quando_exceder": int(self.cfg.saj.get("paginas_finais_quando_exceder", 300)),
            },
            "ia": {
                "modelo": str(ia_cfg.get("modelo", "gemini-3.5-flash-lite")),
                "prompt": str(ia_cfg.get("prompt", "Como juízo, qual providência adotar?")),
                "instrucao_sistema": str(ia_cfg.get("instrucao_sistema", "")),
            },
        }

    def salvar_config_editavel(self, dados: dict[str, Any]) -> tuple[bool, str]:
        cfg_file = Path(self.config_path) if self.config_path else DEFAULT_CONFIG_PATH
        try:
            bruto = json.loads(cfg_file.read_text(encoding="utf-8-sig"))
            # Atualiza metas por fila
            novas_filas = {str(x["id"]): max(1, min(200, int(x["quantidade_alvo"]))) for x in (dados.get("filas") or []) if "id" in x}
            for f in bruto.get("filas") or []:
                if f.get("id") in novas_filas:
                    f["quantidade_alvo"] = novas_filas[f["id"]]
            # Atualiza timeouts SAJ
            saj_in = dados.get("saj") or {}
            saj_dst = bruto.setdefault("saj", {})
            for chave, minimo, maximo in (
                ("timeout_abrir_autos_segundos", 15, 600),
                ("timeout_dialogo_salvar_segundos", 60, 3600),
                ("timeout_escrita_pdf_segundos", 60, 3600),
                ("max_erros_consecutivos", 1, 20),
                ("limite_paginas_completo", 0, 5000),
                ("paginas_finais_quando_exceder", 10, 1000),
            ):
                if chave in saj_in:
                    saj_dst[chave] = max(minimo, min(maximo, int(saj_in[chave])))
            # Atualiza IA
            ia_in = dados.get("ia") or {}
            ia_dst = bruto.setdefault("ia", {})
            for chave in ("modelo", "prompt", "instrucao_sistema"):
                if chave in ia_in and str(ia_in[chave]).strip():
                    ia_dst[chave] = str(ia_in[chave]).strip()

            cfg_file.write_text(json.dumps(bruto, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            nova_cfg = carregar_config(cfg_file)
            with self._lock:
                self.cfg = nova_cfg
                if not self._executando:
                    self._filas = self._criar_estado_filas()
            return True, "Configurações salvas em config.json com sucesso."
        except Exception as exc:
            return False, f"Erro ao salvar configurações: {exc}"

    def abrir_caminho_seguro(self, alvo: str) -> tuple[bool, str]:
        if alvo == "__PROCESSOS__":
            destino = self.cfg.pasta_pdfs
            destino.mkdir(parents=True, exist_ok=True)
        elif alvo == "__LOGS__":
            destino = self.cfg.pasta_logs
            destino.mkdir(parents=True, exist_ok=True)
        else:
            destino = Path(alvo)

        try:
            res = destino.resolve()
            permitidos = [self.cfg.pasta_pdfs.resolve(), self.cfg.pasta_logs.resolve()]
            if not any(res == p or p in res.parents for p in permitidos):
                return False, "Caminho fora das pastas permitidas do projeto."
            if not res.exists():
                return False, f"Arquivo ou pasta não encontrado: {res.name}"
            os.startfile(str(res))  # type: ignore[attr-defined]
            return True, f"Aberto: {res.name}"
        except Exception as exc:
            return False, f"Não foi possível abrir: {exc}"

    def obter_estado(self) -> dict[str, Any]:
        banco_resumo = self.db.resumo()
        processos_recentes = self.db.listar_processos_recentes(limite=500)
        with self._lock:
            duracao = (
                int(time.monotonic() - self._inicio_monotonic)
                if (self._executando and self._inicio_monotonic is not None)
                else 0
            )
            return {
                "executando": self._executando,
                "acao_atual": self._acao_atual,
                "regerando_cnj": self._regerando_cnj,
                "em_fase1_saj": self._em_fase1_saj,
                "fase_atual": self._fase_atual,
                "processo_atual": self._processo_atual,
                "progresso_pdf": self._progresso_pdf,
                "inicio_em": self._inicio_iso,
                "fim_em": self._fim_iso,
                "duracao_segundos": duracao,
                "ultimo_codigo": self._ultimo_codigo,
                "filas": list(self._filas),
                "ia": dict(self._ia),
                "resumo": dict(self._resumo),
                "prerequisitos": dict(self._prerequisitos),
                "banco": {
                    "total_processos": banco_resumo["total_processos"],
                    "total_providencias": banco_resumo["total_providencias"],
                    "total_concluidos": banco_resumo.get("total_concluidos", 0),
                    "total_em_aberto": banco_resumo.get("total_em_aberto", banco_resumo["total_processos"]),
                    "por_fila": banco_resumo["por_fila"],
                    "processos_recentes": processos_recentes,
                },
                "logs": list(self._logs),
            }


def _criar_handler(manager: PainelManager) -> type[BaseHTTPRequestHandler]:
    html_path = ASSETS_DIR / "index.html"

    class PainelHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:  # silencia spam HTTP no console
            logger.debug("HTTP %s - " + fmt, self.address_string(), *args)

        def _enviar_json(self, dados: dict[str, Any], status: int = HTTPStatus.OK) -> None:
            corpo = json.dumps(dados, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(corpo)))
            self.end_headers()
            self.wfile.write(corpo)

        def _ler_json(self) -> dict[str, Any]:
            tam = int(self.headers.get("Content-Length", "0") or "0")
            if tam <= 0:
                return {}
            bruto = self.rfile.read(tam)
            return json.loads(bruto.decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            rota = parsed.path
            if rota in {"/", "/index.html"}:
                conteudo = html_path.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(conteudo)))
                self.end_headers()
                self.wfile.write(conteudo)
                return
            if rota == "/api/estado":
                self._enviar_json(manager.obter_estado())
                return
            if rota == "/api/config":
                self._enviar_json(manager.obter_config_editavel())
                return
            if rota == "/api/modelos":
                self._enviar_json({"modelos": manager.listar_modelos_disponiveis()})
                return
            if rota == "/api/pdf":
                qs = parse_qs(parsed.query)
                caminho_str = (qs.get("caminho") or [""])[0]
                if not caminho_str:
                    self._enviar_json({"erro": "Parâmetro 'caminho' obrigatório"}, status=HTTPStatus.BAD_REQUEST)
                    return
                try:
                    alvo = Path(caminho_str).resolve()
                    raiz_pdfs = manager.cfg.pasta_pdfs.resolve()
                    if not (alvo == raiz_pdfs or raiz_pdfs in alvo.parents):
                        self._enviar_json({"erro": "Caminho não permitido"}, status=HTTPStatus.FORBIDDEN)
                        return
                    if not alvo.is_file() or alvo.suffix.lower() != ".pdf":
                        self._enviar_json({"erro": "Arquivo PDF não encontrado"}, status=HTTPStatus.NOT_FOUND)
                        return
                    dados_pdf = alvo.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/pdf")
                    self.send_header("Content-Disposition", f'inline; filename="{alvo.name}"')
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(dados_pdf)))
                    self.end_headers()
                    self.wfile.write(dados_pdf)
                except Exception as exc:
                    self._enviar_json({"erro": f"Erro ao ler PDF: {exc}"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                return
            self._enviar_json({"erro": "Rota não encontrada"}, status=HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            rota = urlparse(self.path).path
            try:
                body = self._ler_json()
            except Exception:
                self._enviar_json({"ok": False, "mensagem": "JSON inválido"}, status=HTTPStatus.BAD_REQUEST)
                return

            if rota == "/api/verificar":
                st = manager.atualizar_prerequisitos()
                self._enviar_json({"ok": True, "prerequisitos": st})
                return
            if rota == "/api/acao":
                acao = str(body.get("acao", ""))
                minimizar = bool(body.get("minimizar_fase1", True))
                ok, msg = manager.iniciar_acao(acao, minimizar_fase1=minimizar)
                self._enviar_json({"ok": ok, "mensagem": msg}, status=HTTPStatus.OK if ok else HTTPStatus.CONFLICT)
                return
            if rota == "/api/parar":
                ok, msg = manager.parar_acao()
                self._enviar_json({"ok": ok, "mensagem": msg})
                return
            if rota == "/api/minimizar":
                ok, msg = manager.minimizar_para_saj()
                self._enviar_json({"ok": ok, "mensagem": msg})
                return
            if rota == "/api/abrir":
                alvo = str(body.get("caminho", ""))
                ok, msg = manager.abrir_caminho_seguro(alvo)
                self._enviar_json({"ok": ok, "mensagem": msg}, status=HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST)
                return
            if rota == "/api/concluir":
                cnj = str(body.get("numero_cnj", "")).strip()
                concluido = bool(body.get("concluido", True))
                if not cnj:
                    self._enviar_json({"ok": False, "mensagem": "Número CNJ obrigatório."}, status=HTTPStatus.BAD_REQUEST)
                    return
                ok = manager.db.marcar_concluido(cnj, concluido=concluido)
                msg = (
                    f"Processo {cnj} marcado como concluído."
                    if concluido
                    else f"Processo {cnj} reaberto para trabalho."
                )
                self._enviar_json(
                    {"ok": ok, "concluido": concluido, "mensagem": msg if ok else "Processo não encontrado no banco."},
                    status=HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND,
                )
                return
            if rota == "/api/anotacao":
                cnj = str(body.get("numero_cnj", "")).strip()
                etiquetas = [str(t) for t in (body.get("etiquetas") or [])]
                anotacao = str(body.get("anotacao", ""))
                if not cnj:
                    self._enviar_json({"ok": False, "mensagem": "Número CNJ obrigatório."}, status=HTTPStatus.BAD_REQUEST)
                    return
                ok = manager.db.salvar_anotacao_etiquetas(cnj, etiquetas=etiquetas, anotacao=anotacao)
                self._enviar_json(
                    {"ok": ok, "mensagem": "Anotação e etiquetas salvas." if ok else "Processo não encontrado."},
                    status=HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND,
                )
                return
            if rota == "/api/regerar":
                cnj = str(body.get("numero_cnj", "")).strip()
                extra = str(body.get("instrucao_extra", ""))
                if not cnj:
                    self._enviar_json({"ok": False, "mensagem": "Número CNJ obrigatório."}, status=HTTPStatus.BAD_REQUEST)
                    return
                ok, msg = manager.iniciar_regeracao_providencia(cnj, instrucao_extra=extra)
                self._enviar_json({"ok": ok, "mensagem": msg}, status=HTTPStatus.OK if ok else HTTPStatus.CONFLICT)
                return
            if rota == "/api/config":
                ok, msg = manager.salvar_config_editavel(body)
                self._enviar_json({"ok": ok, "mensagem": msg}, status=HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST)
                return
            self._enviar_json({"erro": "Rota não encontrada"}, status=HTTPStatus.NOT_FOUND)

    return PainelHandler


def _encontrar_porta_livre(porta_preferida: int) -> int:
    for porta in [porta_preferida, *range(porta_preferida + 1, porta_preferida + 20)]:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", porta))
                return porta
            except OSError:
                continue
    return 0


def _encontrar_navegador_app() -> Path | None:
    candidatos = [
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    ]
    for c in candidatos:
        if c.exists():
            return c
    for nome in ("msedge", "msedge.exe", "chrome", "chrome.exe"):
        achado = shutil.which(nome)
        if achado:
            return Path(achado)
    return None


def _abrir_janela_app(url: str) -> None:
    """Abre o painel em modo aplicativo (janela dedicada sem barra de endereço) via Edge/Chrome."""
    browser = _encontrar_navegador_app()
    if browser is not None:
        try:
            subprocess.Popen(
                [
                    str(browser),
                    f"--app={url}",
                    "--window-size=1180,740",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return
        except Exception:
            pass
    webbrowser.open(url)


def iniciar_painel_web(
    cfg: AppConfig,
    db: StateDB,
    porta: int = 8765,
    config_path: str | None = None,
    abrir_navegador: bool = True,
) -> int:
    """Inicia o servidor local 127.0.0.1 e abre o painel em modo aplicativo."""
    porta_real = _encontrar_porta_livre(porta)
    manager = PainelManager(cfg, db, config_path=config_path)
    handler_cls = _criar_handler(manager)
    server = ThreadingHTTPServer(("127.0.0.1", porta_real), handler_cls)
    porta_efetiva = server.server_address[1]
    url = f"http://127.0.0.1:{porta_efetiva}"

    print(f"Painel Web SAJ/PG5 ativo em: {url}")
    print("Feche esta janela ou pressione Ctrl+C para encerrar o servidor do painel.")
    if abrir_navegador:
        threading.Timer(0.4, _abrir_janela_app, args=(url,)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        manager.parar_acao()
        server.server_close()
    return 0
