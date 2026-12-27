"""Testes unitários dos módulos principais (CNJ, filas, grade OCR e banco SQLite)."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

from saj_rpa.config import DEFAULT_CONFIG_PATH, FilaConfig, carregar_config, extrair_cnj
from saj_rpa.ia_providencia import encontrar_processos_pendentes
from saj_rpa.ocr_engine import OcrLine, OcrWord, localizar_coluna_cabecalho_crop, parse_grid_ocr
from saj_rpa.pdf_renderer import markdown_para_html, montar_documento_html, renderizar_providencia_pdf
from saj_rpa.saj_controller import SAJController, _corresponder_linha_fila
from saj_rpa.state_db import StateDB


class TestCoreSAJ(unittest.TestCase):
    def test_extrair_cnj_normalizacao(self) -> None:
        self.assertEqual(extrair_cnj("0001946-18.2012.8.02.0046"), "0001946-18.2012.8.02.0046")
        # OCR sem ponto entre dígito verificador e ano (caso real observado no SAJ!)
        self.assertEqual(extrair_cnj("0001946-182012.8.02.0046"), "0001946-18.2012.8.02.0046")
        # OCR com espaço e O no lugar de zero
        self.assertEqual(extrair_cnj("O703426-96 2026.8.02.0046"), "0703426-96.2026.8.02.0046")
        # OCR lendo borda pontilhada esquerda como '1' antes dos 7 dígitos
        self.assertEqual(extrair_cnj("10703364-5620268020046"), "0703364-56.2026.8.02.0046")
        self.assertIsNone(extrair_cnj("Mostrando 39 de 39"))

    def test_corresponder_fila_nao_confunde_justica_efetiva(self) -> None:
        padroes = ["Concluso para Despacho", "Concluso para despacho"]
        pts_correto = _corresponder_linha_fila("Concluso para Despacho (325)", padroes)
        pts_errado = _corresponder_linha_fila("Concluso - Despacho - Justiça Efetiva - N", padroes)
        self.assertGreaterEqual(pts_correto, 90)
        self.assertEqual(pts_errado, 0)

        pts_urg = _corresponder_linha_fila("Concluso - Urgente (12)", ["Concluso - Urgente", "Concluso Urgente"])
        self.assertGreaterEqual(pts_urg, 90)

    def test_parse_grid_ocr_alocado_vazio_e_preenchido(self) -> None:
        # Monta um OCR sintético imitando TspDxDBGrid:
        # Header em y=30: Processo (x=20..180), Classe (x=220..360), Alocado para (x=400..540), Data (x=580..650)
        lines = [
            OcrLine(
                text="Arraste um cabeçalho de coluna aqui para agrupar pela coluna",
                x=10, y=5, w=300, h=14,
                words=[OcrWord("Arraste", 10, 5, 50, 14), OcrWord("um", 65, 5, 20, 14), OcrWord("cabeçalho", 90, 5, 60, 14)],
            ),
            OcrLine(
                text="Processo Classe Alocado para Data",
                x=20, y=28, w=630, h=14,
                words=[
                    OcrWord("Processo", 20, 28, 60, 14),
                    OcrWord("Classe", 220, 28, 45, 14),
                    OcrWord("Alocado", 400, 28, 52, 14),
                    OcrWord("para", 456, 28, 30, 14),
                    OcrWord("Data", 580, 28, 35, 14),
                ],
            ),
            # Linha 1: Alocado para VAZIO (sem texto e tinta 0.001)
            OcrLine(
                text="0700001-11.2026.8.02.0046 Procedimento 01/12/2026",
                x=20, y=52, w=620, h=14,
                words=[
                    OcrWord("0700001-11.2026.8.02.0046", 20, 52, 155, 14),
                    OcrWord("Procedimento", 220, 52, 85, 14),
                    OcrWord("01/12/2026", 580, 52, 60, 14),
                ],
            ),
            # Linha 2: Alocado para PREENCHIDO por OCR ('Maria')
            OcrLine(
                text="0700002-22.2026.8.02.0046 Execução Maria 02/12/2026",
                x=20, y=72, w=620, h=14,
                words=[
                    OcrWord("0700002-22.2026.8.02.0046", 20, 72, 155, 14),
                    OcrWord("Execução", 220, 72, 65, 14),
                    OcrWord("Maria", 410, 72, 40, 14),
                    OcrWord("02/12/2026", 580, 72, 60, 14),
                ],
            ),
            # Linha 3: OCR perdeu sigla curta na coluna, mas tinta detectou 0.05 (PREENCHIDO!)
            OcrLine(
                text="0700003-33.2026.8.02.0046 Alimentos 03/12/2026",
                x=20, y=92, w=620, h=14,
                words=[
                    OcrWord("0700003-33.2026.8.02.0046", 20, 92, 155, 14),
                    OcrWord("Alimentos", 220, 92, 65, 14),
                    OcrWord("03/12/2026", 580, 92, 60, 14),
                ],
            ),
        ]

        res = parse_grid_ocr(
            hwnd_grid=0,
            width=700,
            height=400,
            lines=lines,
            padroes_processo=["Processo"],
            padroes_alocado=["Alocado para", "Alocado"],
            limiar_tinta=0.012,
            ink_fn=lambda boxes: [0.001, 0.08, 0.05],
        )
        self.assertIsNotNone(res.col_processo)
        self.assertIsNotNone(res.col_alocado)
        self.assertEqual(len(res.rows), 3)
        self.assertTrue(res.rows[0].alocado_vazio)
        self.assertFalse(res.rows[1].alocado_vazio)
        self.assertEqual(res.rows[1].alocado_texto, "Maria")
        # Proteção dupla (OCR + tinta) pega linha 3 mesmo sem OCR na sigla curta
        self.assertFalse(res.rows[2].alocado_vazio)

    def test_localizar_coluna_alocado_nao_invade_tarjas(self) -> None:
        hdr = [
            OcrLine(
                text="[SI Alocado para Tarjas",
                x=124, y=8, w=170, h=14,
                words=[
                    OcrWord("[SI", 124, 8, 18, 14),
                    OcrWord("Alocado", 145, 8, 41, 14),
                    OcrWord("para", 190, 8, 22, 14),
                    OcrWord("Tarjas", 265, 8, 28, 14),
                ],
            )
        ]
        col, _ = localizar_coluna_cabecalho_crop(hdr, width=349, padroes_alvo=["Alocado para", "Alocado"])
        self.assertIsNotNone(col)
        assert col is not None
        self.assertEqual(col[0], 145)
        # Deve parar antes de x=244 (onde começam os ícones da coluna Tarjas)
        self.assertLess(col[1], 240)

    def test_state_db_deduplicacao_e_csv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "estado.db")
            exec_id = db.iniciar_execucao("executar")
            cnj = "0700001-11.2026.8.02.0046"
            self.assertFalse(db.processo_ja_baixado(cnj, "concluso_despacho"))
            db.registrar_download(cnj, "concluso_despacho", "Concluso para Despacho", Path(tmp) / "a.pdf", 2048, exec_id)
            self.assertTrue(db.processo_ja_baixado(cnj, "concluso_despacho"))
            # Deve reconhecer mesmo se OCR trocar o dígito '8' por '3' em .8.02.
            self.assertTrue(db.processo_ja_baixado("0700001-11.2026.3.02.0046"))
            self.assertFalse(db.processo_ja_baixado(cnj, "concluso_urgente"))
            db.finalizar_execucao(exec_id, "concluido", 1, 0)

            resumo = db.resumo()
            self.assertEqual(resumo["total_processos"], 1)
            self.assertEqual(db.obter_fila_processo(cnj), "Concluso para Despacho")
            csv_path = db.exportar_csv(Path(tmp) / "out.csv")
            self.assertTrue(csv_path.exists())
            self.assertIn(cnj, csv_path.read_text(encoding="utf-8-sig"))

    def test_caminho_pdf_filtrado_por_data_e_zero_credenciais(self) -> None:
        raw_text = DEFAULT_CONFIG_PATH.read_text(encoding="utf-8").lower()
        for termo_proibido in ("senha", "password", "token", "usuario", "username", "forticlient_exe"):
            self.assertNotIn(termo_proibido, raw_text)

        raw = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertTrue(raw["saida"]["organizar_por_data"])
        self.assertTrue(raw["saida"]["pasta_por_processo"])
        self.assertFalse(raw["saida"]["incluir_subpasta_fila"])
        self.assertTrue(raw["saj"]["exigir_saj_ja_aberto_e_logado"])

        with tempfile.TemporaryDirectory() as tmp:
            raw["saida"]["pasta_pdfs"] = str(Path(tmp) / "PROCESSOS")
            raw["saida"]["banco_estado"] = str(Path(tmp) / "estado.db")
            raw["saida"]["pasta_logs"] = str(Path(tmp) / "logs")
            raw["saida"]["arquivo_calibracao"] = str(Path(tmp) / "cal.json")
            cfg_file = Path(tmp) / "config.json"
            cfg_file.write_text(json.dumps(raw), encoding="utf-8")

            cfg = carregar_config(cfg_file)
            db = StateDB(cfg.banco_estado)
            ctrl = SAJController(cfg, db, ocr=None)  # type: ignore[arg-type]
            fila = FilaConfig("concluso_urgente", "Concluso - Urgente", ["Concluso - Urgente"], 10, "04_Concluso_Urgente")
            cnj = "0700001-11.2026.8.02.0046"
            destino = ctrl._caminho_pdf_destino(fila, cnj, data_ref=date(2026, 12, 24))
            self.assertEqual(
                destino,
                Path(tmp) / "PROCESSOS" / "2026-12-24" / cnj / f"{cnj}.pdf",
            )
            # Por padrão NÃO deve criar a pasta antecipadamente (só quando o PDF estiver pronto para salvar!)
            self.assertFalse(destino.parent.exists())
            self.assertFalse(ctrl._processo_ja_coletado(cnj)[0])
            destino_criado = ctrl._caminho_pdf_destino(fila, cnj, data_ref=date(2026, 12, 24), criar_pasta=True)
            self.assertTrue(destino_criado.parent.is_dir())
            # Mesmo sem registro no SQLite, se o PDF válido existir em disco (qualquer data), deve detectar e ignorar!
            destino_criado.write_bytes(b"%PDF-1.4\n" + b"0" * 200)
            self.assertTrue(ctrl._processo_ja_coletado(cnj)[0])
            self.assertTrue(ctrl._processo_ja_coletado("0700001-11.2026.3.02.0046")[0])

    def test_encontrar_pendentes_e_renderizar_providencia_pdf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            raiz = Path(tmp) / "PROCESSOS" / "2026-12-24"
            p1 = raiz / "0700001-11.2026.8.02.0046"
            p2 = raiz / "0700002-22.2026.8.02.0046"
            p1.mkdir(parents=True)
            p2.mkdir(parents=True)

            # p1 tem PDF dos autos e NÃO tem providencia.pdf -> deve ser pendente
            (p1 / "0700001-11.2026.8.02.0046.pdf").write_bytes(b"%PDF-1.4\n" + b"0" * 200)
            # p2 já tem ambos -> deve ser ignorado
            (p2 / "0700002-22.2026.8.02.0046.pdf").write_bytes(b"%PDF-1.4\n" + b"0" * 200)
            (p2 / "providencia.pdf").write_bytes(b"%PDF-1.4\n" + b"0" * 200)

            pendentes = encontrar_processos_pendentes(Path(tmp) / "PROCESSOS")
            self.assertEqual(len(pendentes), 1)
            self.assertEqual(pendentes[0].numero_cnj, "0700001-11.2026.8.02.0046")

            # Testa geração real de providencia.pdf via Edge Headless (com fila no cabeçalho e sub-listas)
            md_exemplo = (
                "## Síntese\n\n"
                "- **Estado Atual:**\n"
                "  - Tutela indeferida.\n"
                "  - Réplica apresentada.\n\n"
                "## Providência Recomendada\n\n"
                "1. Intimar a parte autora em 15 dias."
            )
            html_gerado = montar_documento_html(
                numero_cnj=pendentes[0].numero_cnj,
                prompt="Como juízo, qual providência adotar?",
                resposta_md=md_exemplo,
                provedor="gemini",
                modelo="gemini-3.5-flash-lite",
                fila_origem="Concluso para Despacho",
            )
            self.assertIn("Concluso para Despacho", html_gerado)
            self.assertGreaterEqual(markdown_para_html(md_exemplo).count("<ul>"), 2)

            pdf_out = renderizar_providencia_pdf(
                destino_pdf=pendentes[0].destino_providencia,
                numero_cnj=pendentes[0].numero_cnj,
                prompt="Como juízo, qual providência adotar?",
                resposta_md=md_exemplo,
                provedor="gemini",
                modelo="gemini-3.5-flash-lite",
                fila_origem="Concluso para Despacho",
            )
            self.assertTrue(pdf_out.exists())
            self.assertGreater(pdf_out.stat().st_size, 1000)
            self.assertEqual(pdf_out.read_bytes()[:5], b"%PDF-")
            # Após gerar providencia.pdf, não deve mais aparecer como pendente
            self.assertEqual(len(encontrar_processos_pendentes(Path(tmp) / "PROCESSOS")), 0)

    def test_painel_web_estado_e_parser_logs(self) -> None:
        from saj_rpa.web_ui import PainelManager

        with tempfile.TemporaryDirectory() as tmp:
            cfg_data = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8-sig"))
            cfg_data["saida"]["pasta_pdfs"] = str(Path(tmp) / "PROCESSOS")
            cfg_data["saida"]["banco_estado"] = str(Path(tmp) / "estado.db")
            cfg_data["saida"]["pasta_logs"] = str(Path(tmp) / "logs")
            cfg_file = Path(tmp) / "config.json"
            cfg_file.write_text(json.dumps(cfg_data), encoding="utf-8")

            cfg = carregar_config(cfg_file)
            db = StateDB(cfg.banco_estado)
            db.registrar_download(
                "0700001-11.2026.8.02.0046",
                "concluso_despacho",
                "Concluso para Despacho",
                Path(tmp) / "PROCESSOS" / "2026-12-26" / "0700001-11.2026.8.02.0046" / "0700001-11.2026.8.02.0046.pdf",
                20480,
                total_paginas=1441,
                pagina_inicio=1142,
                pagina_fim=1441,
                recortado=True,
            )
            rec = db.obter_info_recorte_processo("0700001-11.2026.8.02.0046")
            self.assertIsNotNone(rec)
            self.assertTrue(rec["recortado"])
            self.assertEqual(rec["pagina_inicio"], 1142)

            mgr = PainelManager(cfg, db, config_path=str(cfg_file))
            mgr.processar_linha_log("2026-12-26 13:27:03 [INFO] Localizando fila 'Concluso para Despacho' na árvore...")
            mgr.processar_linha_log("2026-12-26 13:27:12 [INFO] [Concluso para Despacho] 0000622-27.2011.8.02.0046 já baixado anteriormente (banco SQLite) — ignorando.")
            mgr.processar_linha_log("2026-12-26 13:27:13 [INFO] [Concluso para Despacho] Baixando (1/20): 0702395-46.2023.8.02.0046")
            mgr.processar_linha_log("2026-12-26 13:27:36 [INFO] SAJ processando páginas do PDF (TfspProcessamento)... 45s / 1200s.")
            mgr.processar_linha_log(r"2026-12-26 13:29:32 [INFO] Salvo com sucesso: C:\x\0702395-46.2023.8.02.0046.pdf (9866 KB)")
            mgr.processar_linha_log("2026-12-26 14:59:17 [INFO] [IA 1/2] Analisando 0702395-46.2023.8.02.0046 (0702395-46.2023.8.02.0046.pdf) via gemini...")
            mgr.processar_linha_log(r"2026-12-26 15:01:41 [INFO] Providência salva: C:\x\0702395-46.2023.8.02.0046\providencia.pdf (81 KB)")

            st = mgr.obter_estado()
            self.assertEqual(st["resumo"]["baixados"], 1)
            self.assertEqual(st["resumo"]["ignorados"], 1)
            self.assertEqual(st["resumo"]["providencias"], 1)
            self.assertEqual(st["ia"]["pendentes"], 2)
            self.assertEqual(st["ia"]["gerados"], 1)
            self.assertEqual(len(st["banco"]["processos_recentes"]), 1)
            self.assertFalse(st["banco"]["processos_recentes"][0]["concluido"])
            self.assertTrue(db.marcar_concluido("0700001-11.2026.8.02.0046", True))
            st2 = mgr.obter_estado()
            self.assertTrue(st2["banco"]["processos_recentes"][0]["concluido"])
            self.assertEqual(st2["banco"]["total_concluidos"], 1)
            self.assertEqual(st2["banco"]["total_em_aberto"], 0)
            # Etiquetas, anotação e extração da seção 4 / triagem
            from saj_rpa.ia_providencia import (
                extrair_alertas_triagem,
                extrair_minuta_secao4,
                montar_instrucao_por_fila,
            )
            self.assertTrue(db.salvar_anotacao_etiquetas("0700001-11.2026.8.02.0046", ["Urgente", "Revisar"], "Prioridade"))
            md_ex = (
                "## 1. Síntese\nAutor idoso.\n"
                "## 2. Questões\nHá tutela de urgência pendente e prescrição quinquenal.\n"
                "## 4. Dispositivo / Minuta da Decisão Recomendada\n**DECISÃO**\nDefiro a liminar.\n"
                "## 5. Pontos de Atenção\nVerificar certidão."
            )
            minuta = extrair_minuta_secao4(md_ex)
            self.assertIn("Defiro a liminar.", minuta)
            self.assertNotIn("Verificar certidão", minuta)
            alertas = extrair_alertas_triagem(md_ex, "Concluso - Urgente")
            self.assertIn("Urgência / Tutela", alertas)
            self.assertIn("Prescrição", alertas)
            self.assertIn("SENTENÇA", montar_instrucao_por_fila("Base", "Concluso para Sentença"))
            # Edição de config via PainelManager
            ok_cfg, _ = mgr.salvar_config_editavel({"filas": [{"id": "concluso_despacho", "quantidade_alvo": 12}]})
            self.assertTrue(ok_cfg)
            self.assertEqual(mgr.obter_config_editavel()["filas"][0]["quantidade_alvo"], 12)
            # Segurança: não permite abrir caminho fora de PROCESSOS/logs
            ok_fora, _ = mgr.abrir_caminho_seguro(r"C:\Windows\System32\cmd.exe")
            self.assertFalse(ok_fora)


if __name__ == "__main__":
    unittest.main()
