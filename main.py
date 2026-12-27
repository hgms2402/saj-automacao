"""Interface de linha de comando (CLI) da Automação SAJ/PG5 (TJAL)."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import datetime
from pathlib import Path

from saj_rpa.config import carregar_config
from saj_rpa.ia_providencia import gerar_providencias_pendentes
from saj_rpa.notifier import notificar
from saj_rpa.ocr_engine import WindowsOcrWorker
from saj_rpa.saj_controller import SAJController
from saj_rpa.state_db import StateDB
from saj_rpa.vpn_guard import verificar_vpn
from saj_rpa.web_ui import iniciar_painel_web


def _limpar_logs_antigos(pasta_logs: Path, dias_retencao: int = 30) -> None:
    limite = time.time() - (dias_retencao * 86400)
    for arq in pasta_logs.glob("saj_automacao_*.log"):
        try:
            st = arq.stat()
            if st.st_size == 0 or st.st_mtime < limite:
                arq.unlink()
        except OSError:
            pass


def configurar_logging(pasta_logs: Path, verbose: bool = False, gravar_arquivo: bool = True) -> Path | None:
    nivel = logging.DEBUG if verbose else logging.INFO
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    log_file: Path | None = None
    if gravar_arquivo:
        pasta_logs.mkdir(parents=True, exist_ok=True)
        _limpar_logs_antigos(pasta_logs)
        log_file = pasta_logs / f"saj_automacao_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
        handlers.insert(0, logging.FileHandler(log_file, encoding="utf-8"))
    logging.basicConfig(
        level=nivel,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
    )
    return log_file


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Automação SAJ/PG5 (TJAL) — Extração programada de autos em PDF"
    )
    parser.add_argument("--config", help="Caminho para config.json alternativo")
    parser.add_argument("--verbose", action="store_true", help="Logs detalhados (DEBUG)")

    grupo = parser.add_mutually_exclusive_group(required=True)
    grupo.add_argument("--diagnostico", action="store_true", help="Verifica VPN, janelas do SAJ, árvore de filas e cabeçalhos (somente leitura)")
    grupo.add_argument("--calibrar", action="store_true", help="Assistente interativo de calibração dos botões IMPRIMIR e SALVAR PDF")
    grupo.add_argument("--dry-run", action="store_true", help="Percorre as 4 filas e simula seleção (20/10/10/10) sem abrir autos nem baixar PDFs")
    grupo.add_argument("--executar", action="store_true", help="Executa o lote completo de download de PDFs")
    grupo.add_argument("--gerar-providencias", action="store_true", help="Gera providencia.pdf via IA para todos os processos que ainda não possuem")
    grupo.add_argument("--dry-run-providencias", action="store_true", help="Lista processos com PDF sem providencia.pdf sem chamar a IA")
    grupo.add_argument("--status", action="store_true", help="Exibe estatísticas de downloads e últimas execuções do banco SQLite")
    grupo.add_argument("--exportar-csv", metavar="ARQUIVO", help="Exporta relatório CSV de todos os processos baixados")
    grupo.add_argument("--reset-fila", metavar="FILA_ID", help="Limpa histórico de processos baixados de uma fila específica no banco")
    grupo.add_argument("--painel", action="store_true", help="Abre o Painel Web visual em modo aplicativo (http://127.0.0.1:8765)")

    parser.add_argument("--fila", help="Limita --executar ou --dry-run a um único fila_id (ex: concluso_urgente)")
    parser.add_argument("--com-providencias", action="store_true", help="Encadeia automaticamente --gerar-providencias ao final de --executar")
    parser.add_argument("--porta", type=int, default=8765, help="Porta local do --painel (padrão: 8765)")
    parser.add_argument("--sem-navegador", action="store_true", help="Inicia o --painel sem abrir automaticamente a janela do navegador")
    args = parser.parse_args()

    cfg = carregar_config(args.config)
    precisa_log_arquivo = bool(
        args.executar or args.dry_run or args.gerar_providencias or args.dry_run_providencias or args.calibrar
    )
    log_path = configurar_logging(cfg.pasta_logs, verbose=args.verbose, gravar_arquivo=precisa_log_arquivo)
    db = StateDB(cfg.banco_estado)

    if args.status:
        print(json.dumps(db.resumo(), ensure_ascii=False, indent=2))
        return 0

    if args.exportar_csv:
        out = db.exportar_csv(args.exportar_csv)
        print(f"Relatório CSV exportado para: {out}")
        return 0

    if args.reset_fila:
        removidos = db.limpar_fila(args.reset_fila)
        print(f"Removidos {removidos} registros da fila '{args.reset_fila}'.")
        return 0

    if args.painel:
        return iniciar_painel_web(
            cfg,
            db,
            porta=args.porta,
            config_path=args.config,
            abrir_navegador=not args.sem_navegador,
        )

    # Fase 2 independente: não exige VPN nem SAJ aberto (opera apenas sobre a pasta PROCESSOS)
    if args.gerar_providencias or args.dry_run_providencias:
        resumo_ia = gerar_providencias_pendentes(cfg, db, dry_run=args.dry_run_providencias)
        print("\n=== RESUMO PROVIDÊNCIAS (IA) ===")
        print(
            f"Pendentes encontrados: {resumo_ia.encontrados_pendentes} | "
            f"Gerados: {resumo_ia.gerados_com_sucesso} | Erros: {resumo_ia.erros}"
        )
        print(f"Log completo: {log_path}")
        if args.gerar_providencias and resumo_ia.encontrados_pendentes > 0:
            notificar(
                "SAJ Automação — Providências IA",
                f"Geradas: {resumo_ia.gerados_com_sucesso}/{resumo_ia.encontrados_pendentes} | Erros: {resumo_ia.erros}",
                cfg.notificacoes,
            )
        return 0 if resumo_ia.erros == 0 else 1

    # Pré-requisito obrigatório 1: VPN já conectada (nunca tenta abrir FortiClient nem tocar em credenciais)
    vpn_status = verificar_vpn(cfg.vpn)

    if args.diagnostico:
        resultado = {"vpn": vpn_status.__dict__}
        try:
            with WindowsOcrWorker() as ocr:
                ctrl = SAJController(cfg, db, ocr)
                saj_ok, saj_msg = ctrl.verificar_saj_aberto_e_logado()
                resultado["saj_prerequisito"] = {"ok": saj_ok, "detalhe": saj_msg}
                if saj_ok:
                    resultado["saj"] = ctrl.diagnostico()
        except Exception as exc:
            resultado["saj_erro"] = str(exc)
        print(json.dumps(resultado, ensure_ascii=False, indent=2))
        return 0 if (vpn_status.conectada and resultado.get("saj_prerequisito", {}).get("ok")) else 2

    if not vpn_status.conectada:
        logging.error("Execução bloqueada — %s", vpn_status.detalhe)
        notificar("SAJ Automação — VPN desconectada", vpn_status.detalhe, cfg.notificacoes)
        return 2

    resumos = []
    erro_lote: Exception | None = None
    with WindowsOcrWorker() as ocr:
        ctrl = SAJController(cfg, db, ocr)
        # Pré-requisito obrigatório 2: SAJ/PG5 já aberto e logado (Zero Credenciais)
        saj_ok, saj_msg = ctrl.verificar_saj_aberto_e_logado()
        if not saj_ok:
            logging.error("Execução bloqueada — %s", saj_msg)
            notificar("SAJ Automação — SAJ não está aberto", saj_msg, cfg.notificacoes)
            return 3

        if args.calibrar:
            ctrl.calibrar_interativo()
            return 0

        try:
            resumos = ctrl.executar_lote(dry_run=args.dry_run, somente_fila=args.fila)
        except Exception as exc:
            erro_lote = exc
            logging.exception("Falha inesperada durante a Fase 1 (SAJ): %s", exc)

    total_ok = sum(r.baixados for r in resumos)
    total_err = sum(r.erros for r in resumos) + (1 if erro_lote is not None else 0)
    print("\n=== RESUMO DA EXECUÇÃO ===")
    for r in resumos:
        print(
            f"- {r.fila_nome}: baixados={r.baixados}/{r.alvo} | vazios_vistos={r.encontrados_vazios} "
            f"| ignorados_ja_baixados={r.ignorados_ja_baixados} | erros={r.erros}"
            + (f" | obs={r.observacao}" if r.observacao else "")
        )
    if erro_lote is not None:
        print(f"- ERRO NA FASE 1 (SAJ): {erro_lote}")
    print(f"Log completo: {log_path}")

    # Mesmo que a Fase 1 tenha sido interrompida ou terminado com erros,
    # executa a Fase 2 (IA) para gerar providencia.pdf de todos os PDFs já baixados.
    if args.executar and args.com_providencias:
        resumo_ia = gerar_providencias_pendentes(cfg, db, dry_run=False)
        print("\n=== RESUMO PROVIDÊNCIAS (IA) ===")
        print(
            f"Pendentes encontrados: {resumo_ia.encontrados_pendentes} | "
            f"Gerados: {resumo_ia.gerados_com_sucesso} | Erros: {resumo_ia.erros}"
        )
        total_err += resumo_ia.erros

    if args.executar:
        notificar(
            "SAJ Automação concluída",
            f"PDFs baixados: {total_ok} | Erros: {total_err}",
            cfg.notificacoes,
        )
    return 0 if total_err == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
