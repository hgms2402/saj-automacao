"""Controlador principal de automação do SAJ/PG5 Desktop (TJAL)."""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from .config import (
    AppConfig,
    FilaConfig,
    carregar_calibracao,
    extrair_cnj,
    normalizar_texto,
    salvar_calibracao,
)
from .ocr_engine import GridScanResult, OcrLine, WindowsOcrWorker
from .state_db import StateDB
from .vpn_guard import verificar_vpn
from . import win32_engine as w32

logger = logging.getLogger(__name__)


class ProcessoSuspensoError(Exception):
    """Indica que o SAJ exibiu alerta de processo suspenso e o robô optou por 'Não'."""


@dataclass
class ResumoFila:
    fila_id: str
    fila_nome: str
    alvo: int
    encontrados_vazios: int = 0
    ignorados_ja_baixados: int = 0
    ignorados_suspensos: int = 0
    baixados: int = 0
    erros: int = 0
    observacao: str = ""
    abortar_lote: bool = False


def _corresponder_linha_fila(texto_linha: str, padroes: list[str]) -> int:
    """Pontua quão bem uma linha da árvore de filas corresponde aos padrões desejados.

    Retorna pontuação >= 0 (maior = melhor). Evita confundir 'Concluso para Despacho'
    com 'Concluso - Despacho - Justiça Efetiva'.
    """
    # Remove contagem final como '(325)' ou '(9)'
    limpo = re.sub(r"\(\s*\d+\s*\)\s*$", "", texto_linha).strip()
    norm_linha = normalizar_texto(limpo)
    melhor = 0
    for padrao in padroes:
        norm_pad = normalizar_texto(padrao)
        if not norm_pad:
            continue
        if norm_linha == norm_pad:
            melhor = max(melhor, 100)
        elif norm_linha.startswith(norm_pad):
            # Prefixo exato sem sufixo extra muito longo (ex: linha truncada)
            melhor = max(melhor, 85)
        elif norm_pad in norm_linha and "justica efetiva" not in norm_linha:
            melhor = max(melhor, 60)
    return melhor


def _validar_pdf_pronto(caminho: Path, timeout: float) -> tuple[bool, int]:
    """Aguarda o PDF existir, começar com %PDF- e estabilizar de tamanho em disco.

    Se o arquivo continuar crescendo em disco quando o timeout base vencer, estende a espera
    enquanto houver escrita ativa (até o teto de segurança).
    """
    inicio = time.monotonic()
    timeout_max = max(timeout * 2.0, 2400.0)
    tamanho_anterior = -1
    estavel_desde: float | None = None
    ultimo_crescimento = inicio

    while True:
        agora = time.monotonic()
        decorrido = agora - inicio
        if decorrido >= timeout_max:
            break
        if decorrido >= timeout and (agora - ultimo_crescimento) > 120.0:
            break

        if caminho.exists():
            try:
                tam = caminho.stat().st_size
                if tam > 100:
                    with caminho.open("rb") as f:
                        cabecalho = f.read(5)
                    if cabecalho == b"%PDF-":
                        if tam == tamanho_anterior:
                            if estavel_desde is None:
                                estavel_desde = agora
                            elif agora - estavel_desde >= 1.2:
                                return True, tam
                        else:
                            if tam > tamanho_anterior:
                                ultimo_crescimento = agora
                            tamanho_anterior = tam
                            estavel_desde = None
            except OSError:
                # Arquivo ainda bloqueado para escrita pelo SAJ
                ultimo_crescimento = agora
                estavel_desde = None
        time.sleep(0.4)

    if caminho.exists():
        try:
            tam = caminho.stat().st_size
            with caminho.open("rb") as f:
                if f.read(5) == b"%PDF-" and tam > 100:
                    return True, tam
        except OSError:
            pass
    return False, 0


class SAJController:
    def __init__(self, config: AppConfig, db: StateDB, ocr: WindowsOcrWorker) -> None:
        self.cfg = config
        self.db = db
        self.ocr = ocr
        self.calibracao = carregar_calibracao(config.arquivo_calibracao)
        self.pid: int | None = None

    # ------------------------------------------------------------------
    # Descoberta de janelas e controles do SAJ/PG5
    # ------------------------------------------------------------------
    def verificar_saj_aberto_e_logado(self) -> tuple[bool, str]:
        """Valida estritamente se o SAJ/PG5 já está aberto e autenticado pelo usuário.

        Política de segurança (Zero Credenciais): o robô NUNCA abre o SAJ,
        NUNCA interage com telas de login e NUNCA acessa ou armazena senhas.
        """
        exe_name = self.cfg.saj.get("processo_app", "SAJPG5APP.exe")
        pids = w32.encontrar_pids_por_nome(exe_name)
        if not pids:
            return (
                False,
                f"SAJ/PG5 ({exe_name}) não está aberto. Abra e faça login manualmente antes de executar.",
            )
        self.pid = pids[0]
        janelas = w32.enumerar_janelas_topo(pid=self.pid, somente_visiveis=True)

        # Bloqueia explicitamente se houver janela de login/autenticação ou modal de erro travando o SAJ
        for w in janelas:
            cls_low = w.class_name.lower()
            tit_low = normalizar_texto(w.title)
            if "login" in cls_low or "senha" in tit_low or "autenticacao" in tit_low:
                return (
                    False,
                    "Tela de login do SAJ detectada. Conclua o login manualmente — a automação não acessa senhas.",
                )
            if w.class_name in {"TfspExceptionForm", "TMessageForm"} and "erro" in tit_low:
                return (
                    False,
                    f"O SAJ/PG5 possui um alerta modal de erro aberto ('{w.title}' / {w.class_name}) "
                    "bloqueando a interface. Feche o alerta ou reinicie o SAJ antes de executar.",
                )

        menu = next((w for w in janelas if w.class_name == "TffpgMenu"), None)
        if menu is None:
            return (
                False,
                "Janela principal do SAJ/PG5 (TffpgMenu) não está aberta/autenticada. Faça login manualmente primeiro.",
            )

        fluxo = w32.encontrar_filho(menu.hwnd, class_name="TffpgVisualizaFluxoTrabalhoPG")
        if fluxo is None:
            return (
                False,
                "SAJ/PG5 está aberto, mas a tela 'Fluxo de Trabalho' não está aberta. Abra o Fluxo de Trabalho primeiro.",
            )

        return True, f"SAJ/PG5 aberto e autenticado (PID {self.pid}) com Fluxo de Trabalho ativo."

    def localizar_pid_saj(self) -> int:
        exe_name = self.cfg.saj.get("processo_app", "SAJPG5APP.exe")
        pids = w32.encontrar_pids_por_nome(exe_name)
        if not pids:
            raise RuntimeError(
                f"Processo {exe_name} não encontrado. Abra o SAJ/PG5 e faça login manualmente antes de executar."
            )
        self.pid = pids[0]
        return self.pid

    def localizar_janela_principal(self) -> w32.WindowInfo:
        pid = self.localizar_pid_saj()
        for w in w32.enumerar_janelas_topo(pid=pid, somente_visiveis=True):
            if w.class_name == "TffpgMenu":
                return w
        raise RuntimeError("Janela principal do SAJ/PG5 (TffpgMenu) não está visível.")

    def localizar_janela_autos(self) -> w32.WindowInfo | None:
        pid = self.pid or self.localizar_pid_saj()
        for w in w32.enumerar_janelas_topo(pid=pid, somente_visiveis=True):
            if w.class_name == "TffpgVisualizaProcesso":
                return w
        return None

    def _aplicar_layout_fixo(self, hwnd: int, chave: str) -> None:
        layout = self.cfg.saj.get("layout_janelas") or {}
        if not layout.get("aplicar_geometria_fixa", False):
            return
        rect = layout.get(chave)
        if rect and len(rect) == 4:
            w32.posicionar_janela(hwnd, int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))

    def localizar_controles_fluxo(
        self,
        focar: bool = True,
        maximizar: bool | None = None,
    ) -> tuple[w32.WindowInfo, w32.WindowInfo, w32.WindowInfo, w32.WindowInfo | None]:
        menu = self.localizar_janela_principal()
        deve_max = self.cfg.saj.get("maximizar_janela_principal", False) if maximizar is None else maximizar
        if focar:
            self._aplicar_layout_fixo(menu.hwnd, "menu_rect")
            w32.focar_janela(menu.hwnd, maximizar=deve_max)
            menu = w32.info_janela(menu.hwnd)

        fluxo = w32.encontrar_filho(menu.hwnd, class_name="TffpgVisualizaFluxoTrabalhoPG")
        if not fluxo:
            raise RuntimeError(
                "A tela 'Fluxo de Trabalho' (TffpgVisualizaFluxoTrabalhoPG) não está aberta no SAJ/PG5. "
                "Abra o Fluxo de Trabalho e tente novamente."
            )
        arvore = w32.encontrar_filho(menu.hwnd, class_name="TspDCInfoTree")
        grade = w32.encontrar_filho(menu.hwnd, class_name="TspDxDBGrid")
        if not arvore or not grade:
            raise RuntimeError(
                "Controles da árvore de filas (TspDCInfoTree) ou grade (TspDxDBGrid) não encontrados."
            )
        contador = None
        for f in w32.enumerar_filhos(menu.hwnd, somente_visiveis=True):
            if f.class_name == "TspEdit" and "mostrando" in w32.send_wm_gettext(f.hwnd).lower():
                contador = f
                break
        return menu, arvore, grade, contador

    def ler_contador_fila(self, contador: w32.WindowInfo | None) -> str:
        if not contador:
            return ""
        return w32.send_wm_gettext(contador.hwnd).strip()

    # ------------------------------------------------------------------
    # Diagnóstico somente-leitura
    # ------------------------------------------------------------------
    def diagnostico(self) -> dict[str, Any]:
        menu, arvore, grade, contador = self.localizar_controles_fluxo(focar=False, maximizar=False)
        _, _, linhas_arvore = self.ocr.ocr_hwnd(arvore.hwnd, scale=2)
        scan = self.ocr.scan_grid(
            hwnd_grid=grade.hwnd,
            padroes_processo=self.cfg.filtro["padroes_coluna_processo"],
            padroes_alocado=self.cfg.filtro["padroes_coluna_alocado"],
            limiar_tinta=float(self.cfg.filtro.get("limiar_tinta_celula_vazia", 0.012)),
        )
        autos = self.localizar_janela_autos()
        botoes_autos_info = None
        if autos:
            bbar = w32.encontrar_filho(autos.hwnd, class_name="TspBotoesCadastro")
            if bbar:
                _, _, blines = self.ocr.ocr_hwnd(bbar.hwnd, scale=3)
                botoes_autos_info = {
                    "rect": f"{bbar.width}x{bbar.height} @ ({bbar.left},{bbar.top})",
                    "ocr": [ln.text for ln in blines],
                }
        filas_visiveis = [ln.text for ln in linhas_arvore]
        filas_mapeadas = {}
        for fila in self.cfg.filas:
            melhor_txt = None
            melhor_pts = 0
            for ln in linhas_arvore:
                pts = _corresponder_linha_fila(ln.text, fila.padroes_busca)
                if pts > melhor_pts:
                    melhor_pts = pts
                    melhor_txt = ln.text
            filas_mapeadas[fila.nome_exibicao] = melhor_txt or "(não visível sem rolar a árvore)"

        janelas_abertas = [
            {"class": w.class_name, "title": w.title, "size": f"{w.width}x{w.height}"}
            for w in w32.enumerar_janelas_topo(pid=self.pid, somente_visiveis=True)
            if w.class_name != "TApplication"
        ]
        return {
            "pid_saj": self.pid,
            "janelas_abertas": janelas_abertas,
            "janela_principal": f"{menu.width}x{menu.height} @ ({menu.left},{menu.top})",
            "contador_fila_atual": self.ler_contador_fila(contador),
            "grade_dimensoes": f"{grade.width}x{grade.height}",
            "cabecalhos_detectados": scan.raw_headers,
            "coluna_processo_ok": scan.col_processo is not None,
            "coluna_alocado_ok": scan.col_alocado is not None,
            "linhas_visiveis_na_grade": len(scan.rows),
            "linhas_com_alocado_vazio_visiveis": sum(1 for r in scan.rows if r.alocado_vazio),
            "filas_visiveis_na_arvore": filas_visiveis,
            "correspondencia_filas": filas_mapeadas,
            "visualizacao_autos_aberta": autos is not None,
            "visualizacao_autos_cnj_lido": self._ler_cnj_em_autos(autos, focar=False) if autos else None,
            "botoes_autos": botoes_autos_info,
            "calibracao_salva": bool(self.calibracao),
        }

    # ------------------------------------------------------------------
    # Navegação nas filas (TspDCInfoTree)
    # ------------------------------------------------------------------
    def _buscar_linha_na_arvore(self, arvore: w32.WindowInfo, fila: FilaConfig) -> OcrLine | None:
        _, _, linhas = self.ocr.ocr_hwnd(arvore.hwnd, scale=2)
        melhor_ln: OcrLine | None = None
        melhor_pts = 0
        for ln in linhas:
            pts = _corresponder_linha_fila(ln.text, fila.padroes_busca)
            if pts > melhor_pts:
                melhor_pts = pts
                melhor_ln = ln
        return melhor_ln if melhor_pts >= 60 else None

    def selecionar_fila(self, arvore: w32.WindowInfo, contador: w32.WindowInfo | None, fila: FilaConfig) -> bool:
        logger.info("Localizando fila '%s' na árvore do Fluxo de Trabalho...", fila.nome_exibicao)
        max_scrolls = int(self.cfg.saj.get("max_scrolls_arvore", 12))
        arvore = w32.info_janela(arvore.hwnd)

        # 1. Tenta localizar imediatamente sem rolar
        alvo = self._buscar_linha_na_arvore(arvore, fila)

        # 2. Se não estiver visível, rola ao topo via WM_VSCROLL e percorre página por página
        if alvo is None:
            w32.rolar_vertical(arvore.hwnd, "top", pausa=0.25)
            for _ in range(max_scrolls):
                alvo = self._buscar_linha_na_arvore(arvore, fila)
                if alvo is not None:
                    break
                w32.rolar_vertical(arvore.hwnd, "pagedown", pausa=0.25)

        if alvo is None:
            logger.error("Fila '%s' não encontrada na árvore TspDCInfoTree.", fila.nome_exibicao)
            return False

        arvore = w32.info_janela(arvore.hwnd)
        click_x = int(arvore.left + alvo.cx)
        click_y = int(arvore.top + alvo.cy)
        contador_antes = self.ler_contador_fila(contador)

        logger.info("Clicando na fila '%s' (texto OCR: '%s')", fila.nome_exibicao, alvo.text)
        w32.clicar(click_x, click_y)
        time.sleep(0.9)

        # Aguarda estabilização do carregamento da fila (contador pode mudar ou permanecer igual)
        inicio = time.monotonic()
        while time.monotonic() - inicio < 8.0:
            atual = self.ler_contador_fila(contador)
            if atual and atual != contador_antes:
                time.sleep(0.6)
                break
            time.sleep(0.3)
        return True

    def _escanear_grade_com_alocado(
        self,
        grade: w32.WindowInfo,
        limiar_tinta: float,
        col_alocado_fallback: tuple[float, float] | None = None,
    ) -> GridScanResult:
        """Lê a grade em 1 fase (tela larga) ou em 2 fases via WM_HSCROLL (tela dividida Dois em Um)."""
        w32.rolar_horizontal(grade.hwnd, "left", pausa=0.2)
        scan: GridScanResult = self.ocr.scan_grid(
            hwnd_grid=grade.hwnd,
            padroes_processo=self.cfg.filtro["padroes_coluna_processo"],
            padroes_alocado=self.cfg.filtro["padroes_coluna_alocado"],
            limiar_tinta=limiar_tinta,
            col_alocado_fallback=col_alocado_fallback,
        )
        if scan.col_alocado is not None or not scan.rows:
            return scan

        # Fase 2: rola horizontalmente em passos menores (lineright) para nunca pular 'Alocado para'
        # mesmo quando cada fila usa um estilo de largura de colunas diferente.
        headers_vistos = list(scan.raw_headers)
        ultimo_hdr_tuple = tuple(scan.raw_headers)
        sem_mudanca = 0
        for _ in range(24):
            w32.rolar_horizontal(grade.hwnd, "lineright", pausa=0.05)
            w32.rolar_horizontal(grade.hwnd, "lineright", pausa=0.12)
            col_aloc, hdrs_fase2, rows_atualizadas = self.ocr.detectar_coluna_alocado_e_avaliar(
                hwnd_grid=grade.hwnd,
                rows_fase1=scan.rows,
                padroes_alocado=self.cfg.filtro["padroes_coluna_alocado"],
                limiar_tinta=limiar_tinta,
            )
            for h in hdrs_fase2:
                if h not in headers_vistos:
                    headers_vistos.append(h)
            if col_aloc is not None:
                w32.rolar_horizontal(grade.hwnd, "left", pausa=0.2)
                return GridScanResult(
                    width=scan.width,
                    height=scan.height,
                    header_y=scan.header_y,
                    col_processo=scan.col_processo,
                    col_alocado=col_aloc,
                    rows=rows_atualizadas,
                    raw_headers=headers_vistos,
                )
            hdr_atual = tuple(hdrs_fase2)
            if hdr_atual == ultimo_hdr_tuple:
                sem_mudanca += 1
                if sem_mudanca >= 4:
                    break
            else:
                ultimo_hdr_tuple = hdr_atual
                sem_mudanca = 0

        # Fallback Fase 2b: tenta rolagem por página horizontal (pageright) caso lineright não alcance
        w32.rolar_horizontal(grade.hwnd, "left", pausa=0.2)
        for _ in range(8):
            w32.rolar_horizontal(grade.hwnd, "pageright", pausa=0.2)
            col_aloc, hdrs_fase2, rows_atualizadas = self.ocr.detectar_coluna_alocado_e_avaliar(
                hwnd_grid=grade.hwnd,
                rows_fase1=scan.rows,
                padroes_alocado=self.cfg.filtro["padroes_coluna_alocado"],
                limiar_tinta=limiar_tinta,
            )
            for h in hdrs_fase2:
                if h not in headers_vistos:
                    headers_vistos.append(h)
            if col_aloc is not None:
                w32.rolar_horizontal(grade.hwnd, "left", pausa=0.2)
                return GridScanResult(
                    width=scan.width,
                    height=scan.height,
                    header_y=scan.header_y,
                    col_processo=scan.col_processo,
                    col_alocado=col_aloc,
                    rows=rows_atualizadas,
                    raw_headers=headers_vistos,
                )

        w32.rolar_horizontal(grade.hwnd, "left", pausa=0.2)
        scan.raw_headers = headers_vistos
        return scan

    # ------------------------------------------------------------------
    # Fluxo F12 -> IMPRIMIR -> SALVAR PDF
    # ------------------------------------------------------------------
    def _ler_cnj_em_autos(self, autos: w32.WindowInfo, focar: bool = True) -> str | None:
        if focar:
            w32.focar_janela(autos.hwnd)
            time.sleep(0.12)
        campo_num = w32.encontrar_filho(autos.hwnd, class_name="TsajNumeroProcesso")
        if campo_num:
            # Captura o campo inteiro (342x42) para o OCR manter margem superior adequada
            # e filtra em Python apenas as palavras da metade inferior (y >= 14), ignorando 'Processo' e 'Outro nº'.
            _, _, linhas = self.ocr.ocr_hwnd(campo_num.hwnd, scale=3)
            palavras = sorted(
                [w for ln in linhas for w in ln.words if w.y >= 14.0],
                key=lambda w: w.x,
            )
            cnj = extrair_cnj(" ".join(w.text for w in palavras))
            if cnj:
                return cnj
        # Fallback: tenta barra de título da janela
        return extrair_cnj(autos.title)

    def _tratar_popups_intermediarios(self) -> bool:
        """Detecta e confirma popups intermediários do SAJ (ex.: 'processo suspenso, deseja continuar?').

        Retorna True se algum popup foi tratado.
        - Confirma diálogos de aviso/confirmação ('suspenso', 'deseja continuar', 'ok') para não travar
          nem acionar indevidamente o Circuit Breaker.
        - Nunca confirma 'Deseja abrir/visualizar o arquivo?' (clica em 'Não').
        """
        for w in w32.enumerar_janelas_topo(pid=self.pid, somente_visiveis=True):
            if w.class_name not in {"TMessageForm", "#32770"}:
                continue
            filhos = w32.enumerar_filhos(w.hwnd, somente_visiveis=True)
            # Não confundir com diálogo Salvar como (#32770 com campo Edit)
            if w.class_name == "#32770" and any(f.class_name == "Edit" for f in filhos):
                continue

            texto_total = normalizar_texto(
                w.title + " " + " ".join(w32.send_wm_gettext(f.hwnd) for f in filhos)
            )
            if w.class_name == "TMessageForm":
                # Em Delphi VCL (MessageDlg), o texto da mensagem fica em TLabel sem HWND próprio
                try:
                    _, _, linhas = self.ocr.ocr_hwnd(w.hwnd, scale=2)
                    texto_ocr = normalizar_texto(" ".join(ln.text for ln in linhas))
                    texto_total = f"{texto_total} {texto_ocr}".strip()
                except Exception:
                    pass

            botoes = {
                normalizar_texto(f.title.replace("&", "")): f
                for f in filhos
                if any(k in f.class_name.lower() for k in ("button", "bitbtn"))
            }

            if any(
                k in texto_total
                for k in ("deseja abrir", "deseja abri", "abrir o arquivo", "abrir o pdf", "visualizar o arquivo", "salvo com sucesso", "gerado com sucesso")
            ):
                alvo_nao = botoes.get("nao") or botoes.get("no")
                if alvo_nao:
                    logger.info("Diálogo 'Deseja abrir PDF?' detectado ('%s') — clicando em 'Não'.", w.title)
                    w32.focar_janela(w.hwnd)
                    time.sleep(0.1)
                    w32.clicar(*alvo_nao.center)
                    time.sleep(0.35)
                    return True
                continue

            alvo_confirmar = botoes.get("sim") or botoes.get("yes") or botoes.get("ok")
            if alvo_confirmar and any(
                k in texto_total
                for k in ("suspenso", "deseja continuar", "confirmacao", "aviso", "atencao", "informacao", "prosseguir")
            ):
                logger.info(
                    "Popup intermediário do SAJ detectado ('%s' / %s) — confirmando automaticamente para prosseguir.",
                    w.title,
                    w.class_name,
                )
                w32.focar_janela(w.hwnd)
                time.sleep(0.1)
                w32.clicar(*alvo_confirmar.center)
                time.sleep(0.45)
                return True

        return False

    def _abrir_visualizacao_autos(
        self,
        cnj_esperado: str,
        menu_hwnd: int | None = None,
        ponto_clique_grade: tuple[int, int] | None = None,
    ) -> w32.WindowInfo:
        autos_antes = self.localizar_janela_autos()
        # IMPORTANTE: não focar autos_antes aqui para NÃO roubar o foco da grade antes de enviar F12!
        tecla = self.cfg.saj.get("abrir_autos_tecla", "F12")
        w32.pressionar_tecla(tecla)

        espera_pos = float(self.cfg.saj.get("espera_pos_abrir_autos_segundos", 5.0))
        timeout = float(self.cfg.saj.get("timeout_abrir_autos_segundos", 120))
        inicio = time.monotonic()
        ultimo_reenvio = inicio
        tentativa_f12 = 1
        ultimo_cnj_lido: str | None = None

        # Aguarda um breve tempo inicial para o SAJ iniciar a abertura/troca dos autos sem interromper o VCL
        time.sleep(1.5)

        while time.monotonic() - inicio < timeout:
            if self._tratar_popups_intermediarios():
                time.sleep(0.8)
                continue
            autos = self.localizar_janela_autos()
            if autos is not None:
                self._aplicar_layout_fixo(autos.hwnd, "autos_rect")
                cnj_atual = self._ler_cnj_em_autos(autos, focar=True)
                ultimo_cnj_lido = cnj_atual
                logger.debug("Visualização de Autos aberta — CNJ lido=%s | esperado=%s", cnj_atual, cnj_esperado)
                # Compara o prefixo único NNNNNNN-DD.AAAA (caixa preta nítida); a caixa '8.02.0046' fica em cinza claro
                # e o dígito '8' pode ser lido como '3' pelo OCR.
                if cnj_atual and (cnj_atual == cnj_esperado or cnj_atual[:15] == cnj_esperado[:15]):
                    logger.info(
                        "Visualização de Autos carregada para %s; aguardando %.1fs para estabilização da página...",
                        cnj_esperado,
                        espera_pos,
                    )
                    time.sleep(espera_pos)
                    return w32.info_janela(autos.hwnd)
                if autos_antes is None and cnj_atual and (time.monotonic() - inicio) > 3.5:
                    logger.info(
                        "Visualização de Autos aberta (%s); aguardando %.1fs para estabilização...",
                        cnj_atual,
                        espera_pos,
                    )
                    time.sleep(espera_pos)
                    return w32.info_janela(autos.hwnd)

            # Autorrecuperação: se após 12s a janela de Autos ainda não trocou para o CNJ esperado,
            # devolve o foco ao Fluxo de Trabalho, reclica na linha e reenvia F12 (até 3 tentativas).
            agora = time.monotonic()
            if (
                tentativa_f12 < 3
                and menu_hwnd is not None
                and ponto_clique_grade is not None
                and (agora - ultimo_reenvio) >= 12.0
            ):
                tentativa_f12 += 1
                ultimo_reenvio = agora
                logger.info(
                    "Visualização de Autos ainda não mudou para %s (lido=%s); reenviando clique + %s (tentativa %d/3)...",
                    cnj_esperado,
                    ultimo_cnj_lido,
                    tecla,
                    tentativa_f12,
                )
                # Na 3ª tentativa, fecha a janela antiga de Autos para forçar abertura limpa
                if tentativa_f12 == 3 and autos is not None and w32.is_window_visible(autos.hwnd):
                    logger.info("Fechando Visualização de Autos anterior para forçar abertura limpa de %s.", cnj_esperado)
                    w32.fechar_janela(autos.hwnd)
                    time.sleep(0.8)
                    autos_antes = None
                w32.focar_janela(menu_hwnd)
                time.sleep(0.35)
                w32.clicar(ponto_clique_grade[0], ponto_clique_grade[1])
                time.sleep(0.6)
                w32.pressionar_tecla(tecla)
                time.sleep(1.2)
                continue

            time.sleep(0.7)

        raise TimeoutError(
            f"Timeout ({timeout}s) aguardando 'Visualização de Autos' carregar para {cnj_esperado} "
            f"(último CNJ lido na janela: {ultimo_cnj_lido})."
        )

    def _clicar_imprimir_em_autos(self, autos: w32.WindowInfo, aguardar_habilitar: float = 12.0, usar_atalho: bool = False) -> None:
        w32.focar_janela(autos.hwnd)
        time.sleep(0.35)

        if usar_atalho:
            logger.info("Acionando 'Imprimir' via atalho nativo Alt+I (&Imprimir).")
            w32.atalho("ALT", "I")
            return

        # 1. Prioridade: localizar 'Imprimir' no recorte de 48px do rodapé de TffpgVisualizaProcesso
        #    (mantém margem superior/inferior para o OCR reconhecer 'Salvar | Limpar | Imprimir | Fechar')
        inicio = time.monotonic()
        while time.monotonic() - inicio < aguardar_habilitar:
            autos = w32.info_janela(autos.hwnd)
            crop_y = max(0, autos.height - 48)
            try:
                _, _, bot_linhas = self.ocr.ocr_hwnd(
                    autos.hwnd, crop=(0, crop_y, autos.width, autos.height - crop_y), scale=2
                )
            except Exception:
                time.sleep(0.4)
                continue
            logger.debug("Rodapé Visualização de Autos OCR: %s", [l.text for l in bot_linhas])
            for ln in bot_linhas:
                for wd in ln.words:
                    if "imprim" in normalizar_texto(wd.text):
                        tx, ty = int(autos.left + wd.cx), int(autos.top + crop_y + wd.cy)
                        logger.info("Acionando 'Imprimir' localizado via OCR em (%d, %d).", tx, ty)
                        w32.clicar(tx, ty)
                        return
            time.sleep(0.8)

        # 2. Fallback: posição relativa em TspBotoesCadastro ou atalho Alt+I
        botoes_bar = w32.encontrar_filho(autos.hwnd, class_name="TspBotoesCadastro")
        if botoes_bar is not None:
            bar_info = w32.info_janela(botoes_bar.hwnd)
            tx, ty = int(bar_info.left + 129), int(bar_info.top + bar_info.height // 2)
            logger.info("Acionando 'Imprimir' via posição calibrada em TspBotoesCadastro (%d, %d).", tx, ty)
            w32.clicar(tx, ty)
            return

        logger.info("Tentando atalho Alt+I (&Imprimir) na Visualização de Autos.")
        w32.atalho("ALT", "I")

    def _tratar_reconexao_saj(self) -> bool:
        """Se o SAJ exibir 'Aplicação não conectada' (TfspComunicacaoServidor), clica em 'Tentar novamente'."""
        for w in w32.enumerar_janelas_topo(pid=self.pid, somente_visiveis=True):
            if w.class_name == "TfspComunicacaoServidor":
                for f in w32.enumerar_filhos(w.hwnd, somente_visiveis=True):
                    if "tentar novamente" in normalizar_texto(f.title):
                        logger.warning("SAJ perdeu conexão temporária; clicando em 'Tentar novamente'...")
                        w32.clicar(*f.center)
                        time.sleep(2.0)
                        return True
        return False

    def _aguardar_janela_impressao(
        self, hwnds_ignorados: set[int], timeout_override: float | None = None
    ) -> w32.WindowInfo:
        timeout = float(timeout_override if timeout_override is not None else self.cfg.saj.get("timeout_abrir_impressao_segundos", 25))
        classe_calibrada = self.calibracao.get("classe_janela_impressao") or "TffpgConfigImpressao"
        inicio = time.monotonic()

        while time.monotonic() - inicio < timeout:
            if self._tratar_reconexao_saj():
                continue
            if self._tratar_popups_intermediarios():
                continue
            for w in w32.enumerar_janelas_topo(pid=self.pid, somente_visiveis=True):
                if w.class_name == classe_calibrada:
                    return w
                if w.hwnd in hwnds_ignorados:
                    continue
                if w.class_name in {"TApplication", "TffpgMenu", "TffpgVisualizaProcesso", "TfspComunicacaoServidor"}:
                    continue
                if w.width < 180 or w.height < 100:
                    continue
                titulo_norm = normalizar_texto(w.title)
                if any(k in titulo_norm for k in ("imprim", "impress", "pasta digital", "autos", "pdf")):
                    return w
                if w.class_name.startswith("Tf"):
                    return w
            time.sleep(0.35)

        raise TimeoutError(
            "Tela de impressão não apareceu após acionar IMPRIMIR. "
            "Execute 'python main.py --calibrar' para gravar a posição exata dos botões."
        )

    def _configurar_intervalo_paginas(self, win_imp: w32.WindowInfo) -> tuple[int, int, int, bool]:
        """Inspeciona o total de páginas via TRadioButton 'Páginas'.

        Se total_paginas <= limite_paginas_completo (padrão 1000), baixa TUDO ('Todas').
        Se total_paginas > limite_paginas_completo, baixa apenas as últimas N páginas (padrão 300).
        Retorna (total_paginas, pagina_inicio, pagina_fim, recortado).
        """
        limite_completo = int(self.cfg.saj.get("limite_paginas_completo", 1000) or 0)
        paginas_finais = int(self.cfg.saj.get("paginas_finais_quando_exceder", 300) or 300)
        filhos = w32.enumerar_filhos(win_imp.hwnd, somente_visiveis=True)
        rb_todas = next(
            (f for f in filhos if f.class_name == "TRadioButton" and normalizar_texto(f.title.replace("&", "")) == "todas"),
            None,
        )
        rb_paginas = next(
            (f for f in filhos if f.class_name == "TRadioButton" and normalizar_texto(f.title.replace("&", "")) == "paginas"),
            None,
        )

        if rb_paginas is None or limite_completo <= 0:
            if rb_todas:
                w32.clicar(*rb_todas.center)
                time.sleep(0.15)
            return 0, 0, 0, False

        # Clica em 'Páginas' para o SAJ exibir os dois TEdit nativos pré-preenchidos com '1' e '<total_paginas>'
        w32.clicar(*rb_paginas.center)
        time.sleep(0.35)

        filhos_pos = w32.enumerar_filhos(win_imp.hwnd, somente_visiveis=True)
        edits_linha = sorted(
            [
                f
                for f in filhos_pos
                if f.class_name == "TEdit" and abs(f.top - rb_paginas.top) <= 14
            ],
            key=lambda f: f.left,
        )
        if len(edits_linha) < 2:
            logger.debug("Campos de intervalo de páginas não encontrados; usando 'Todas'.")
            if rb_todas:
                w32.clicar(*rb_todas.center)
                time.sleep(0.15)
            return 0, 0, 0, False

        edit_de, edit_ate = edits_linha[0], edits_linha[1]
        txt_ate = w32.send_wm_gettext(edit_ate.hwnd).strip()
        try:
            total_paginas = int(re.sub(r"\D", "", txt_ate))
        except ValueError:
            total_paginas = 0

        if total_paginas <= 0 or total_paginas <= limite_completo:
            logger.info(
                "Total de páginas do processo: %d (<= limite %d) — baixando completo ('Todas').",
                total_paginas,
                limite_completo,
            )
            if rb_todas:
                w32.clicar(*rb_todas.center)
                time.sleep(0.15)
            return total_paginas, 1 if total_paginas > 0 else 0, total_paginas, False

        # Processo excede limite_completo (>1000): preenche apenas as últimas paginas_finais (300)
        qtd_recorte = max(1, min(paginas_finais, total_paginas))
        pagina_inicio = total_paginas - qtd_recorte + 1
        logger.info(
            "Processo gigante (%d páginas > limite %d) — configurando intervalo para últimas %d páginas (%d a %d).",
            total_paginas,
            limite_completo,
            qtd_recorte,
            pagina_inicio,
            total_paginas,
        )
        w32.clicar(*edit_de.center)
        time.sleep(0.1)
        w32.atalho("CTRL", "A")
        time.sleep(0.08)
        w32.digitar_texto(str(pagina_inicio))
        time.sleep(0.15)
        # Confirma que o campo foi preenchido corretamente; se necessário usa WM_SETTEXT como fallback
        if w32.send_wm_gettext(edit_de.hwnd).strip() != str(pagina_inicio):
            w32.send_wm_settext(edit_de.hwnd, str(pagina_inicio))
            time.sleep(0.1)
        return total_paginas, pagina_inicio, total_paginas, True

    def _clicar_salvar_pdf(self, win_imp: w32.WindowInfo) -> tuple[int, int, int, bool]:
        w32.focar_janela(win_imp.hwnd)
        time.sleep(0.3)
        win_imp = w32.info_janela(win_imp.hwnd)

        info_paginas = self._configurar_intervalo_paginas(win_imp)
        filhos = w32.enumerar_filhos(win_imp.hwnd, somente_visiveis=True)

        # 1. Botão Win32 nativo com texto '&Salvar PDF' / 'Salvar PDF'
        for filho in filhos:
            t = normalizar_texto(filho.title.replace("&", ""))
            if "salvar pdf" in t or t == "pdf" or "gerar pdf" in t:
                logger.info("Clicando botão nativo '%s' (%s).", filho.title, filho.class_name)
                w32.clicar(*filho.center)
                return info_paginas

        # 2. OCR na tela de impressão procurando 'Salvar PDF'
        _, _, linhas = self.ocr.ocr_hwnd(win_imp.hwnd, scale=2, use_screen=True)
        for ln in linhas:
            t = normalizar_texto(ln.text)
            if "salvar pdf" in t or "gerar pdf" in t or "exportar pdf" in t:
                logger.info("Clicando 'Salvar PDF' localizado via OCR ('%s').", ln.text)
                w32.clicar(int(win_imp.left + ln.cx), int(win_imp.top + ln.cy))
                return info_paginas

        # 3. Fallback: calibração relativa salva
        rel = self.calibracao.get("botao_salvar_pdf_rel")
        if rel and len(rel) == 2:
            logger.info("Clicando 'SALVAR PDF' via calibração relativa (%d, %d).", rel[0], rel[1])
            w32.clicar(int(win_imp.left + rel[0]), int(win_imp.top + rel[1]))
            return info_paginas

        raise RuntimeError(
            "Botão 'SALVAR PDF' não localizado automaticamente na tela de impressão. "
            "Execute 'python main.py --calibrar' para calibrá-lo."
        )

    def _ler_assinatura_processamento(self, proc_win: w32.WindowInfo) -> str:
        """Lê o estado atual da janela TfspProcessamento (barra de progresso + OCR) sem clicar nela."""
        partes: list[str] = []
        try:
            for f in w32.enumerar_filhos(proc_win.hwnd, somente_visiveis=True):
                if "progress" in f.class_name.lower():
                    pos = int(w32.user32.SendMessageW(f.hwnd, 0x0408, 0, 0))  # PBM_GETPOS
                    if pos > 0:
                        partes.append(f"bar={pos}")
                txt = w32.send_wm_gettext(f.hwnd).strip()
                if txt:
                    partes.append(txt)
        except Exception:
            pass
        try:
            _, _, linhas = self.ocr.ocr_hwnd(proc_win.hwnd, scale=2, use_screen=True)
            texto_ocr = " ".join(ln.text.strip() for ln in linhas if ln.text.strip())
            if texto_ocr:
                partes.append(texto_ocr)
        except Exception:
            pass
        return " | ".join(partes).strip()

    def _aguardar_dialogo_salvar(self, hwnds_antes: set[int]) -> w32.WindowInfo:
        timeout_base = float(self.cfg.saj.get("timeout_dialogo_salvar_segundos", 1200))
        timeout_max = max(timeout_base * 3.0, 3600.0)
        janela_progresso_ativo = 180.0  # Se houve avanço nos últimos 3 min, SAJ não está travado
        inicio = time.monotonic()
        ultimo_log_proc = 0.0
        ultima_assinatura_proc = ""
        ultimo_progresso_em: float | None = None
        estendeu_logado = False

        while True:
            janelas = w32.enumerar_janelas_topo(pid=self.pid, somente_visiveis=True)
            for w in janelas:
                if w.hwnd in hwnds_antes:
                    continue
                if w.class_name == "#32770":
                    filhos = w32.enumerar_filhos(w.hwnd, somente_visiveis=True)
                    tem_edit = any(f.class_name == "Edit" for f in filhos)
                    titulo = normalizar_texto(w.title)
                    if tem_edit or any(k in titulo for k in ("salvar", "save", "export", "pdf", "arquivo", "pasta", "selecionar")):
                        logger.info("Diálogo de salvamento detectado: '%s' (#32770).", w.title)
                        return w

            proc_win = next(
                (w for w in janelas if w.class_name in {"TfspProcessamento", "TfsajProcessamento"}),
                None,
            )
            agora = time.monotonic()
            decorrido = agora - inicio

            # Informa no log a cada 15s e verifica se TfspProcessamento está avançando (não congelado)
            if proc_win is not None and (agora - ultimo_log_proc >= 15.0):
                assinatura = self._ler_assinatura_processamento(proc_win)
                if assinatura and assinatura != ultima_assinatura_proc:
                    ultima_assinatura_proc = assinatura
                    ultimo_progresso_em = agora
                detalhe_prog = f" [{ultima_assinatura_proc[:80]}]" if ultima_assinatura_proc else ""
                logger.info(
                    "SAJ processando páginas do PDF (TfspProcessamento)... %ds / %ds.%s",
                    int(decorrido),
                    int(timeout_base),
                    detalhe_prog,
                )
                ultimo_log_proc = agora

            # Também checa popups de confirmação intermediários (ex: "Imprimir todas as páginas?")
            self._tratar_popup_confirmacao(hwnds_antes, aceitar_padrao=True)

            if decorrido >= timeout_max:
                raise TimeoutError(
                    f"Diálogo 'Salvar como' (#32770) não apareceu dentro do teto máximo de {int(timeout_max)}s."
                )

            if decorrido >= timeout_base:
                progresso_recente = (
                    proc_win is not None
                    and ultimo_progresso_em is not None
                    and (agora - ultimo_progresso_em) <= janela_progresso_ativo
                )
                if progresso_recente:
                    if not estendeu_logado:
                        logger.info(
                            "Timeout base (%ds) atingido, mas TfspProcessamento segue avançando ('%s') — "
                            "estendendo espera automaticamente (teto %ds).",
                            int(timeout_base),
                            ultima_assinatura_proc[:80],
                            int(timeout_max),
                        )
                        estendeu_logado = True
                else:
                    raise TimeoutError(
                        f"Diálogo 'Salvar como' (#32770) não apareceu dentro de {timeout_base}s "
                        f"(sem progresso ativo em TfspProcessamento)."
                    )

            time.sleep(0.6)

    def _tratar_popup_confirmacao(self, hwnds_ignorados: set[int], aceitar_padrao: bool = False) -> bool:
        """Fecha popups auxiliares como 'Deseja abrir o arquivo?' (clica Não) ou 'Substituir?' (clica Sim)."""
        tratou = False
        for w in w32.enumerar_janelas_topo(pid=self.pid, somente_visiveis=True):
            if w.hwnd in hwnds_ignorados:
                continue
            if w.class_name not in {"#32770", "TMessageForm"}:
                continue
            filhos = w32.enumerar_filhos(w.hwnd, somente_visiveis=True)
            if w.class_name == "#32770" and any(f.class_name == "Edit" for f in filhos):
                continue
            texto_total = normalizar_texto(
                w.title + " " + " ".join(w32.send_wm_gettext(f.hwnd) for f in filhos)
            )
            if w.class_name == "TMessageForm":
                # Em Delphi VCL (MessageDlg), o texto 'Deseja abrir?' fica em TLabel sem HWND próprio
                try:
                    _, _, linhas = self.ocr.ocr_hwnd(w.hwnd, scale=2, use_screen=True)
                    texto_ocr = normalizar_texto(" ".join(ln.text for ln in linhas))
                    texto_total = f"{texto_total} {texto_ocr}".strip()
                except Exception:
                    pass
            botoes = {
                normalizar_texto(f.title.replace("&", "")): f
                for f in filhos
                if any(k in f.class_name.lower() for k in ("button", "bitbtn"))
            }
            if "ja existe" in texto_total or "substituir" in texto_total:
                alvo = botoes.get("sim") or botoes.get("yes")
                if alvo:
                    w32.focar_janela(w.hwnd)
                    time.sleep(0.1)
                    w32.clicar(*alvo.center)
                    time.sleep(0.35)
                    tratou = True
            elif any(
                k in texto_total
                for k in ("deseja abrir", "deseja abri", "abrir o arquivo", "abrir o pdf", "visualizar o arquivo", "salvo com sucesso", "gerado com sucesso")
            ):
                alvo = botoes.get("nao") or botoes.get("no")
                logger.info("Diálogo pós-salvamento 'Deseja abrir?' detectado ('%s') — clicando em 'Não'.", w.title)
                w32.focar_janela(w.hwnd)
                time.sleep(0.1)
                if alvo:
                    w32.clicar(*alvo.center)
                else:
                    w32.pressionar_tecla("ESC")
                time.sleep(0.35)
                tratou = True
            elif aceitar_padrao and "ok" in botoes and len(botoes) == 1:
                w32.focar_janela(w.hwnd)
                time.sleep(0.1)
                w32.clicar(*botoes["ok"].center)
                time.sleep(0.35)
                tratou = True
        return tratou

    def _caminho_pdf_destino(
        self,
        fila: FilaConfig,
        cnj: str,
        data_ref: date | None = None,
        criar_pasta: bool = False,
    ) -> Path:
        pasta = self.cfg.pasta_pdfs
        if self.cfg.saida.get("organizar_por_data", True):
            formato = self.cfg.saida.get("formato_pasta_data", "%Y-%m-%d")
            pasta = pasta / (data_ref or date.today()).strftime(formato)
        if self.cfg.saida.get("incluir_subpasta_fila", False):
            pasta = pasta / fila.subpasta
        nome_limpo = re.sub(r'[\\/:*?"<>|]', "_", cnj)
        if self.cfg.saida.get("pasta_por_processo", True):
            pasta = pasta / nome_limpo
        if criar_pasta:
            pasta.mkdir(parents=True, exist_ok=True)
        return pasta / f"{nome_limpo}.pdf"

    @staticmethod
    def _remover_pasta_se_vazia(pasta: Path) -> None:
        try:
            if pasta.is_dir() and not any(pasta.iterdir()):
                pasta.rmdir()
        except OSError:
            pass

    def baixar_pdf_processo(
        self,
        fila: FilaConfig,
        cnj: str,
        execucao_id: int,
        menu_hwnd: int | None = None,
        ponto_clique_grade: tuple[int, int] | None = None,
    ) -> tuple[bool, Path | None, int]:
        # Calcula apenas o caminho lógico; NÃO cria a pasta do processo ainda!
        destino = self._caminho_pdf_destino(fila, cnj, criar_pasta=False)
        hwnds_base = {w.hwnd for w in w32.enumerar_janelas_topo(pid=self.pid, somente_visiveis=True)}

        # 1. Abrir Visualização de Autos (F12) com autorrecuperação de foco/clique
        autos = self._abrir_visualizacao_autos(
            cnj,
            menu_hwnd=menu_hwnd,
            ponto_clique_grade=ponto_clique_grade,
        )
        # Se a Visualização de Autos confirmou o CNJ canônico do TJAL (.8.02.), usa-o como nome da pasta/PDF
        cnj_autos = self._ler_cnj_em_autos(autos, focar=False)
        if cnj_autos and cnj_autos[:15] == cnj[:15] and ".8.02." in cnj_autos:
            cnj = cnj_autos
            destino = self._caminho_pdf_destino(fila, cnj, criar_pasta=False)

        # 2. Clicar em IMPRIMIR (tentativa 1: OCR/clique rodapé; tentativa 2: Alt+I; tentativa 3: clique)
        win_imp = None
        for tentativa in range(3):
            hwnds_pre_imp = {w.hwnd for w in w32.enumerar_janelas_topo(pid=self.pid, somente_visiveis=True)}
            self._clicar_imprimir_em_autos(
                autos,
                aguardar_habilitar=10.0 if tentativa == 0 else 4.0,
                usar_atalho=(tentativa == 1),
            )
            try:
                win_imp = self._aguardar_janela_impressao(hwnds_pre_imp, timeout_override=8.0)
                break
            except TimeoutError:
                abertas = [(w.class_name, w.title) for w in w32.enumerar_janelas_topo(pid=self.pid, somente_visiveis=True)]
                logger.debug("Janelas SAJ abertas após tentativa %d: %s", tentativa + 1, abertas)
                if tentativa == 2:
                    raise
                logger.info("Tela de impressão ainda não abriu (tentativa %d/3); aguardando e tentando novamente...", tentativa + 1)
                time.sleep(2.0)
        assert win_imp is not None
        hwnds_pre_salvar = {w.hwnd for w in w32.enumerar_janelas_topo(pid=self.pid, somente_visiveis=True)}
        total_pags, pag_ini, pag_fim, recortado = self._clicar_salvar_pdf(win_imp)

        # 4. Preencher 'Salvar como' (#32770) — SÓ cria a pasta do processo agora que o PDF está pronto para salvar!
        dlg_salvar = self._aguardar_dialogo_salvar(hwnds_pre_salvar)
        destino.parent.mkdir(parents=True, exist_ok=True)
        if destino.exists():
            try:
                destino.unlink()
            except OSError:
                pass
        w32.preencher_dialogo_salvar_como(dlg_salvar.hwnd, str(destino))
        time.sleep(0.6)

        # Trata eventual confirmação de sobrescrita / abertura do PDF
        self._tratar_popup_confirmacao(hwnds_base, aceitar_padrao=False)

        # 5. Aguardar PDF finalizado em disco
        timeout_pdf = float(self.cfg.saj.get("timeout_escrita_pdf_segundos", 1200))
        ok, tamanho = _validar_pdf_pronto(destino, timeout=timeout_pdf)
        # Aguarda brevemente o popup 'Salvo com sucesso. Deseja abrir?' aparecer após gravar o PDF e clica 'Não'
        for _ in range(4):
            if self._tratar_popup_confirmacao(hwnds_base, aceitar_padrao=True):
                break
            time.sleep(0.4)

        # Fecha tela de impressão caso continue aberta
        if w32.is_window_visible(win_imp.hwnd):
            w32.fechar_janela(win_imp.hwnd)
            time.sleep(0.3)

        if self.cfg.saj.get("fechar_autos_apos_salvar", False) and w32.is_window_visible(autos.hwnd):
            w32.fechar_janela(autos.hwnd)
            time.sleep(0.3)

        if not ok:
            # Limpa a pasta recém-criada se o PDF não foi gravado com sucesso
            self._remover_pasta_se_vazia(destino.parent)
            self._remover_pasta_se_vazia(destino.parent.parent)
            self.db.registrar_erro(
                etapa="salvar_pdf",
                mensagem=f"PDF não gerado ou inválido em {destino}",
                execucao_id=execucao_id,
                fila_id=fila.id,
                numero_cnj=cnj,
            )
            return False, None, 0

        self.db.registrar_download(
            numero_cnj=cnj,
            fila_id=fila.id,
            fila_nome=fila.nome_exibicao,
            caminho_pdf=destino,
            tamanho_bytes=tamanho,
            execucao_id=execucao_id,
            total_paginas=total_pags,
            pagina_inicio=pag_ini,
            pagina_fim=pag_fim,
            recortado=recortado,
        )
        return True, destino, tamanho

    def _pdf_ja_existe_em_disco(self, numero_cnj: str) -> Path | None:
        """Verifica em toda a pasta PROCESSOS (qualquer data) se já há PDF válido deste processo."""
        raiz = self.cfg.pasta_pdfs
        if not raiz.exists():
            return None
        prefixo = numero_cnj[:15]
        for pasta_data in raiz.iterdir():
            if not pasta_data.is_dir():
                continue
            for sub in pasta_data.iterdir():
                if not sub.is_dir():
                    continue
                if sub.name == numero_cnj or sub.name.startswith(prefixo):
                    for arq in sub.glob("*.pdf"):
                        if arq.name.lower() == "providencia.pdf":
                            continue
                        try:
                            if arq.stat().st_size > 100:
                                with arq.open("rb") as f:
                                    if f.read(5) == b"%PDF-":
                                        return arq
                        except OSError:
                            continue
        return None

    def _processo_ja_coletado(self, numero_cnj: str) -> tuple[bool, str]:
        """Dupla verificação (SQLite + disco) para nunca baixar novamente um processo já baixado."""
        if self.db.processo_ja_baixado(numero_cnj):
            return True, "banco SQLite"
        em_disco = self._pdf_ja_existe_em_disco(numero_cnj)
        if em_disco is not None:
            return True, f"disco ({em_disco})"
        return False, ""

    def _recuperar_apos_erro(self) -> tuple[bool, str]:
        """Limpa modais residuais após erro em um processo e verifica se VPN/SAJ continuam saudáveis.

        Retorna (pode_continuar, motivo_parada).
        """
        # 1. Verifica se a VPN ainda está conectada
        vpn_st = verificar_vpn(self.cfg.vpn)
        if not vpn_st.conectada:
            return False, f"VPN desconectou durante o lote: {vpn_st.detalhe}"

        # 2. Fecha diálogos residuais (#32770 Salvar como, TffpgConfigImpressao, TMessageForm)
        for _ in range(3):
            fechou_algo = False
            for w in w32.enumerar_janelas_topo(pid=self.pid, somente_visiveis=True):
                if w.class_name == "TfspExceptionForm":
                    return False, "SAJ/PG5 exibiu janela de exceção interna (TfspExceptionForm)."
                if w.class_name in {"#32770", "TffpgConfigImpressao", "TMessageForm"}:
                    logger.warning("Fechando janela residual '%s' (%s) após erro...", w.title, w.class_name)
                    w32.fechar_janela(w.hwnd)
                    time.sleep(0.4)
                    fechou_algo = True
            if not fechou_algo:
                break

        # 3. Aguarda TfspProcessamento encerrar (até 20s) antes de avançar para o próximo processo
        inicio = time.monotonic()
        while time.monotonic() - inicio < 20.0:
            janelas = w32.enumerar_janelas_topo(pid=self.pid, somente_visiveis=True)
            if not any(w.class_name in {"TfspProcessamento", "TfsajProcessamento"} for w in janelas):
                break
            time.sleep(1.0)
        else:
            return False, "SAJ permaneceu travado em TfspProcessamento por mais de 20s após erro."

        return True, ""

    def _garantir_tela_cheia_fluxo(self, menu_hwnd: int) -> None:
        """Fecha Visualização de Autos (se aberta) e força TffpgMenu na resolução fixa completa (menu_rect).

        No modo 'Dois em Um' do SAJ, manter Visualização de Autos aberta reduz a grade para ~343px,
        ocultando a coluna 'Alocado para'. Fechá-la antes de ler a grade garante largura total (~1026px).
        """
        autos = self.localizar_janela_autos()
        if autos is not None and w32.is_window_visible(autos.hwnd):
            logger.info("Fechando Visualização de Autos aberta para expandir a grade do Fluxo de Trabalho...")
            w32.fechar_janela(autos.hwnd)
            time.sleep(0.6)
        self._aplicar_layout_fixo(menu_hwnd, "menu_rect")
        w32.focar_janela(menu_hwnd)
        time.sleep(0.25)

    # ------------------------------------------------------------------
    # Processamento completo das 4 filas
    # ------------------------------------------------------------------
    def processar_fila(self, fila: FilaConfig, execucao_id: int, dry_run: bool = False) -> ResumoFila:
        resumo = ResumoFila(fila_id=fila.id, fila_nome=fila.nome_exibicao, alvo=fila.quantidade_alvo)

        # Revalida VPN antes de iniciar cada fila
        vpn_st = verificar_vpn(self.cfg.vpn)
        if not vpn_st.conectada:
            resumo.observacao = f"VPN desconectada antes da fila: {vpn_st.detalhe}"
            resumo.erros += 1
            resumo.abortar_lote = True
            return resumo

        menu, arvore, grade, contador = self.localizar_controles_fluxo()
        # Força resolução fixa completa (1366x728) no início de cada fila
        self._garantir_tela_cheia_fluxo(menu.hwnd)
        menu, arvore, grade, contador = self.localizar_controles_fluxo()

        if not self.selecionar_fila(arvore, contador, fila):
            resumo.observacao = "Fila não encontrada na árvore."
            resumo.erros += 1
            return resumo

        # Garante geometria consistente da janela principal após troca de fila
        self._aplicar_layout_fixo(menu.hwnd, "menu_rect")
        grade = w32.info_janela(grade.hwnd)

        vistos: set[str] = set()
        max_paginas = int(self.cfg.saj.get("max_paginas_grade", 40))
        max_erros_consecutivos = int(self.cfg.saj.get("max_erros_consecutivos", 3))
        ignorar_baixados = bool(self.cfg.saida.get("ignorar_ja_baixados", True))
        limiar_tinta = float(self.cfg.filtro.get("limiar_tinta_celula_vazia", 0.012))
        intervalo = float(self.cfg.saj.get("intervalo_acoes_segundos", 0.6))

        w32.rolar_vertical(grade.hwnd, "top", pausa=0.25)
        pagina = 0
        erros_consecutivos = 0
        interromper_fila = False
        ultima_assinatura_pagina: tuple[str, ...] = ()
        cache_col_alocado: dict[int, tuple[float, float]] = {}

        while resumo.baixados < fila.quantidade_alvo and pagina < max_paginas and not interromper_fila:
            pagina += 1
            w32.focar_janela(menu.hwnd)
            grade = w32.info_janela(grade.hwnd)
            dim_grade_scan = (grade.width, grade.height)
            reescanear_pagina = False

            scan: GridScanResult = self._escanear_grade_com_alocado(
                grade,
                limiar_tinta=limiar_tinta,
                col_alocado_fallback=cache_col_alocado.get(grade.width),
            )

            if scan.col_alocado is None:
                # Se a grade encolheu após abrir Visualização de Autos, força tela cheia novamente e tenta 1x
                logger.info(
                    "Coluna '%s' não localizada com grade %dx%d; expandindo SAJ para resolução fixa e reescaneando...",
                    self.cfg.filtro["nome_coluna_alocado"],
                    grade.width,
                    grade.height,
                )
                self._garantir_tela_cheia_fluxo(menu.hwnd)
                grade = w32.info_janela(grade.hwnd)
                dim_grade_scan = (grade.width, grade.height)
                scan = self._escanear_grade_com_alocado(
                    grade,
                    limiar_tinta=limiar_tinta,
                    col_alocado_fallback=cache_col_alocado.get(grade.width),
                )

            if scan.col_alocado is not None:
                cache_col_alocado[grade.width] = scan.col_alocado

            if scan.col_alocado is None:
                msg = (
                    f"Coluna '{self.cfg.filtro['nome_coluna_alocado']}' não está visível na grade "
                    f"(cabeçalhos lidos: {scan.raw_headers}). Maximize o SAJ ou arraste a coluna "
                    "'Alocado para' para junto da coluna 'Processo'."
                )
                logger.error(msg)
                resumo.observacao = msg
                resumo.erros += 1
                self.db.registrar_erro("ler_grade", msg, execucao_id=execucao_id, fila_id=fila.id)
                break

            assinatura_atual = tuple(r.cnj for r in scan.rows)
            if not assinatura_atual:
                logger.info("Fila '%s' sem processos visíveis na página %d.", fila.nome_exibicao, pagina)
                break
            if assinatura_atual == ultima_assinatura_pagina and pagina > 1:
                logger.info("Fim da grade atingido na fila '%s' (página %d).", fila.nome_exibicao, pagina)
                break
            ultima_assinatura_pagina = assinatura_atual

            for row in scan.rows:
                if resumo.baixados >= fila.quantidade_alvo:
                    break
                if row.cnj in vistos:
                    continue
                vistos.add(row.cnj)

                if not row.alocado_vazio:
                    logger.debug("Ignorando %s (Alocado para preenchido: '%s', tinta=%.3f)", row.cnj, row.alocado_texto, row.ink_ratio)
                    continue

                resumo.encontrados_vazios += 1
                if ignorar_baixados:
                    ja_coletado, origem = self._processo_ja_coletado(row.cnj)
                    if ja_coletado:
                        resumo.ignorados_ja_baixados += 1
                        logger.info(
                            "[%s] %s já baixado anteriormente (%s) — ignorando.",
                            fila.nome_exibicao,
                            row.cnj,
                            origem,
                        )
                        continue

                if dry_run:
                    resumo.baixados += 1
                    logger.info(
                        "[DRY-RUN][%s] Selecionaria (%d/%d): %s (Alocado vazio, tinta=%.4f)",
                        fila.nome_exibicao,
                        resumo.baixados,
                        fila.quantidade_alvo,
                        row.cnj,
                        row.ink_ratio,
                    )
                    continue

                # Seleciona a linha exata na grade e executa F12 -> Imprimir -> Salvar PDF
                logger.info(
                    "[%s] Baixando (%d/%d): %s",
                    fila.nome_exibicao,
                    resumo.baixados + 1,
                    fila.quantidade_alvo,
                    row.cnj,
                )
                w32.focar_janela(menu.hwnd)
                time.sleep(0.25)
                grade = w32.info_janela(grade.hwnd)
                ponto_clique = (int(grade.left + row.x_processo), int(grade.top + row.y_center))
                w32.clicar(ponto_clique[0], ponto_clique[1])
                time.sleep(intervalo)

                try:
                    ok, destino, tam = self.baixar_pdf_processo(
                        fila,
                        row.cnj,
                        execucao_id,
                        menu_hwnd=menu.hwnd,
                        ponto_clique_grade=ponto_clique,
                    )
                    if ok:
                        resumo.baixados += 1
                        erros_consecutivos = 0
                        logger.info("Salvo com sucesso: %s (%d KB)", destino, tam // 1024)
                    else:
                        resumo.erros += 1
                        erros_consecutivos += 1
                        pode_seguir, motivo = self._recuperar_apos_erro()
                        if not pode_seguir:
                            resumo.observacao = motivo
                            resumo.abortar_lote = True
                            logger.error("Interrompendo lote SAJ na fila '%s': %s", fila.nome_exibicao, motivo)
                            interromper_fila = True
                            break
                except ProcessoSuspensoError:
                    resumo.ignorados_suspensos += 1
                    logger.info(
                        "[%s] %s suspenso no SAJ — ignorando e seguindo para o próximo processo.",
                        fila.nome_exibicao,
                        row.cnj,
                    )
                    continue
                except Exception as exc:
                    resumo.erros += 1
                    erros_consecutivos += 1
                    logger.exception("Erro ao baixar %s: %s", row.cnj, exc)
                    self.db.registrar_erro(
                        etapa="baixar_pdf_processo",
                        mensagem=str(exc),
                        execucao_id=execucao_id,
                        fila_id=fila.id,
                        numero_cnj=row.cnj,
                    )
                    pode_seguir, motivo = self._recuperar_apos_erro()
                    if not pode_seguir:
                        resumo.observacao = motivo
                        resumo.abortar_lote = True
                        logger.error("Interrompendo lote SAJ na fila '%s': %s", fila.nome_exibicao, motivo)
                        interromper_fila = True
                        break

                if erros_consecutivos >= max_erros_consecutivos:
                    msg_cb = (
                        f"Circuit breaker acionado após {erros_consecutivos} erros consecutivos "
                        f"na fila '{fila.nome_exibicao}'."
                    )
                    logger.error(msg_cb)
                    resumo.observacao = msg_cb
                    interromper_fila = True
                    break

                # Se o SAJ redimensionou a grade (ex.: modo Dois em Um ao abrir a 1ª Visualização de Autos),
                # reescaneia a página atual com as novas coordenadas antes de clicar no próximo processo.
                grade_pos = w32.info_janela(grade.hwnd)
                if (grade_pos.width, grade_pos.height) != dim_grade_scan:
                    logger.info(
                        "Dimensão da grade mudou (%dx%d -> %dx%d); reescaneando página atual.",
                        dim_grade_scan[0],
                        dim_grade_scan[1],
                        grade_pos.width,
                        grade_pos.height,
                    )
                    reescanear_pagina = True
                    ultima_assinatura_pagina = ()
                    break

            if resumo.baixados >= fila.quantidade_alvo or interromper_fila:
                break

            if reescanear_pagina:
                continue

            # Avança a grade para a próxima página via WM_VSCROLL
            w32.rolar_vertical(grade.hwnd, "pagedown", pausa=0.55)

        return resumo

    def executar_lote(self, dry_run: bool = False, somente_fila: str | None = None) -> list[ResumoFila]:
        execucao_id = self.db.iniciar_execucao(modo="dry_run" if dry_run else "executar")
        resumos: list[ResumoFila] = []
        total_baixados = 0
        total_erros = 0
        try:
            filas = [f for f in self.cfg.filas if not somente_fila or f.id == somente_fila]
            if not filas:
                raise ValueError(f"Fila '{somente_fila}' não encontrada em config.json.")
            for fila in filas:
                r = self.processar_fila(fila, execucao_id=execucao_id, dry_run=dry_run)
                resumos.append(r)
                total_baixados += r.baixados
                total_erros += r.erros
                if r.abortar_lote:
                    logger.error(
                        "Abortando demais filas do lote SAJ após bloqueio em '%s': %s",
                        fila.nome_exibicao,
                        r.observacao,
                    )
                    break
            status = "concluido" if total_erros == 0 else "concluido_com_erros"
            self.db.finalizar_execucao(execucao_id, status, total_baixados, total_erros)
        except Exception as exc:
            self.db.registrar_erro("executar_lote", str(exc), execucao_id=execucao_id)
            self.db.finalizar_execucao(execucao_id, "falhou", total_baixados, total_erros + 1, str(exc))
            raise
        return resumos

    # ------------------------------------------------------------------
    # Assistente interativo de calibração (~20 segundos)
    # ------------------------------------------------------------------
    def calibrar_interativo(self) -> dict[str, Any]:
        print("\n=== ASSISTENTE DE CALIBRAÇÃO SAJ/PG5 ===")
        print("Este assistente grava as posições RELATIVAS dos botões IMPRIMIR e SALVAR PDF.")
        print("Como são relativas às janelas, funcionam mesmo se você mover as janelas depois.\n")

        self.localizar_pid_saj()
        autos = self.localizar_janela_autos()
        if not autos:
            input("1) Abra manualmente uma tela 'Visualização de Autos' (F12) no SAJ e pressione ENTER aqui...")
            autos = self.localizar_janela_autos()
            if not autos:
                raise RuntimeError("Janela 'Visualização de Autos' (TffpgVisualizaProcesso) não encontrada.")

        input("2) Posicione o mouse SOBRE o botão 'IMPRIMIR' na Visualização de Autos (SEM clicar) e pressione ENTER aqui...")
        mx, my = w32.posicao_cursor()
        autos = w32.info_janela(autos.hwnd)
        rel_imprimir = [mx - autos.left, my - autos.top]
        print(f"   -> IMPRIMIR gravado em offset relativo {rel_imprimir} (janela {autos.class_name}).")

        hwnds_antes = {w.hwnd for w in w32.enumerar_janelas_topo(pid=self.pid, somente_visiveis=True)}
        input("3) Agora CLIQUE em IMPRIMIR no SAJ para abrir a tela de impressão, posicione o mouse SOBRE 'SALVAR PDF' e pressione ENTER aqui...")
        sx, sy = w32.posicao_cursor()

        win_imp = None
        for w in w32.enumerar_janelas_topo(pid=self.pid, somente_visiveis=True):
            if w.hwnd not in hwnds_antes and w.class_name not in {"TApplication", "TffpgMenu", "TffpgVisualizaProcesso"}:
                if w.left <= sx <= w.right and w.top <= sy <= w.bottom:
                    win_imp = w
                    break
        if win_imp is None:
            for w in w32.enumerar_janelas_topo(pid=self.pid, somente_visiveis=True):
                if w.class_name not in {"TApplication", "TffpgMenu", "TffpgVisualizaProcesso"} and w.left <= sx <= w.right and w.top <= sy <= w.bottom:
                    win_imp = w
                    break

        dados = dict(self.calibracao)
        dados["botao_imprimir_rel"] = rel_imprimir
        if win_imp:
            dados["classe_janela_impressao"] = win_imp.class_name
            dados["titulo_janela_impressao"] = win_imp.title
            dados["botao_salvar_pdf_rel"] = [sx - win_imp.left, sy - win_imp.top]
            print(
                f"   -> SALVAR PDF gravado em offset relativo {dados['botao_salvar_pdf_rel']} "
                f"(janela '{win_imp.title}', classe '{win_imp.class_name}')."
            )
        else:
            print("   -> Aviso: janela de impressão não identificada automaticamente; o robô usará detecção por OCR/botão nativo.")

        salvar_calibracao(self.cfg.arquivo_calibracao, dados)
        self.calibracao = dados
        print(f"\nCalibração salva em: {self.cfg.arquivo_calibracao}\n")
        return dados
