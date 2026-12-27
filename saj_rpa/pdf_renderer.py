"""Renderização de resposta Markdown da IA para providencia.pdf via Microsoft Edge Headless.

Zero dependências externas (não requer ReportLab, WeasyPrint ou bibliotecas C).
"""

from __future__ import annotations

import html
import re
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

_BROWSER_CANDIDATES = (
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
)


def localizar_navegador_pdf() -> Path:
    for p in _BROWSER_CANDIDATES:
        if p.exists():
            return p
    raise FileNotFoundError(
        "Microsoft Edge ou Google Chrome não encontrado para geração de PDF. "
        "Instale o Edge/Chrome para renderizar providencia.pdf."
    )


def _inline_md(texto: str) -> str:
    esc = html.escape(texto)
    # Negrito (**texto**) e itálico (*texto*) e código (`texto`)
    esc = re.sub(r"`([^`]+)`", r"<code>\1</code>", esc)
    esc = re.sub(r"\*\*([^\*]+)\*\*", r"<strong>\1</strong>", esc)
    esc = re.sub(r"(?<!\*)\*([^\*]+)\*(?!\*)", r"<em>\1</em>", esc)
    return esc


def markdown_para_html(md_texto: str) -> str:
    """Converte Markdown comum (títulos, listas simples e aninhadas, citações, parágrafos) para HTML limpo."""
    linhas = (md_texto or "").replace("\r\n", "\n").split("\n")
    out: list[str] = []
    # Pilha de listas abertas: cada item é (tipo 'ul'|'ol', indentacao_em_espacos)
    pilha_listas: list[tuple[str, int]] = []
    paragrafo: list[str] = []

    def fechar_paragrafo() -> None:
        nonlocal paragrafo
        if paragrafo:
            out.append("<p>" + "<br>".join(_inline_md(p) for p in paragrafo) + "</p>")
            paragrafo = []

    def fechar_todas_listas() -> None:
        while pilha_listas:
            tipo, _ = pilha_listas.pop()
            out.append(f"</{tipo}>")

    def ajustar_lista(tipo: str, indent: int) -> None:
        # Fecha listas mais profundas que a indentação atual
        while pilha_listas and pilha_listas[-1][1] > indent:
            t_ant, _ = pilha_listas.pop()
            out.append(f"</{t_ant}>")
        # Se estamos no mesmo nível mas trocou de ul <-> ol, fecha e reabre
        if pilha_listas and pilha_listas[-1][1] == indent and pilha_listas[-1][0] != tipo:
            t_ant, _ = pilha_listas.pop()
            out.append(f"</{t_ant}>")
        if not pilha_listas or pilha_listas[-1][1] < indent:
            pilha_listas.append((tipo, indent))
            out.append(f"<{tipo}>")

    for raw in linhas:
        expandida = raw.replace("\t", "    ")
        indent = len(expandida) - len(expandida.lstrip(" "))
        s = expandida.strip()
        if not s:
            fechar_paragrafo()
            fechar_todas_listas()
            continue

        if s.startswith("```"):
            fechar_paragrafo()
            fechar_todas_listas()
            continue

        if re.match(r"^-{3,}$|^\*{3,}$", s):
            fechar_paragrafo()
            fechar_todas_listas()
            out.append("<hr>")
            continue

        m_h = re.match(r"^(#{1,4})\s+(.*)$", s)
        if m_h:
            fechar_paragrafo()
            fechar_todas_listas()
            nivel = min(4, len(m_h.group(1)))
            out.append(f"<h{nivel}>{_inline_md(m_h.group(2))}</h{nivel}>")
            continue

        m_bq = re.match(r"^>\s?(.*)$", s)
        if m_bq:
            fechar_paragrafo()
            fechar_todas_listas()
            out.append(f"<blockquote>{_inline_md(m_bq.group(1))}</blockquote>")
            continue

        m_ul = re.match(r"^[-*•]\s+(.*)$", s)
        if m_ul:
            fechar_paragrafo()
            ajustar_lista("ul", indent)
            out.append(f"<li>{_inline_md(m_ul.group(1))}</li>")
            continue

        m_ol = re.match(r"^\d+[\.\)]\s+(.*)$", s)
        if m_ol:
            fechar_paragrafo()
            ajustar_lista("ol", indent)
            out.append(f"<li>{_inline_md(m_ol.group(1))}</li>")
            continue

        fechar_todas_listas()
        paragrafo.append(s)

    fechar_paragrafo()
    fechar_todas_listas()
    return "\n".join(out)


def montar_documento_html(
    numero_cnj: str,
    prompt: str,
    resposta_md: str,
    provedor: str,
    modelo: str,
    gerado_em: datetime | None = None,
    fila_origem: str | None = None,
) -> str:
    data_str = (gerado_em or datetime.now()).strftime("%d/%m/%Y %H:%M")
    corpo = markdown_para_html(resposta_md)
    linha_fila = (
        f" &nbsp;|&nbsp; <strong>Fila SAJ:</strong> {html.escape(fila_origem)}"
        if fila_origem
        else ""
    )
    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<title>Providência — {html.escape(numero_cnj)}</title>
<style>
  @page {{
    size: A4;
    margin: 20mm 18mm 20mm 18mm;
  }}
  body {{
    font-family: "Segoe UI", Calibri, Arial, sans-serif;
    font-size: 10.5pt;
    line-height: 1.55;
    color: #1f2937;
    margin: 0;
  }}
  .header {{
    border-bottom: 2px solid #1e3a5f;
    padding-bottom: 10px;
    margin-bottom: 18px;
  }}
  .header h1 {{
    font-size: 14pt;
    color: #1e3a5f;
    margin: 0 0 6px 0;
    letter-spacing: 0.2px;
  }}
  .meta {{
    font-size: 9pt;
    color: #4b5563;
    line-height: 1.45;
  }}
  .meta strong {{
    color: #111827;
  }}
  .prompt-box {{
    background: #f3f6fa;
    border-left: 3px solid #1e3a5f;
    padding: 8px 12px;
    margin: 12px 0 18px 0;
    font-size: 9.5pt;
    color: #374151;
  }}
  .content h1, .content h2, .content h3, .content h4 {{
    color: #1e3a5f;
    margin-top: 14px;
    margin-bottom: 6px;
    page-break-after: avoid;
  }}
  .content h1 {{ font-size: 13pt; }}
  .content h2 {{ font-size: 11.5pt; border-bottom: 1px solid #e5e7eb; padding-bottom: 3px; }}
  .content h3 {{ font-size: 10.5pt; }}
  .content p {{
    margin: 0 0 9px 0;
    text-align: justify;
  }}
  .content ul, .content ol {{
    margin: 4px 0 10px 0;
    padding-left: 22px;
  }}
  .content li {{
    margin-bottom: 4px;
    text-align: justify;
  }}
  .content blockquote {{
    margin: 8px 0;
    padding: 6px 12px;
    border-left: 3px solid #9ca3af;
    background: #f9fafb;
    color: #374151;
    font-style: italic;
  }}
  .content code {{
    font-family: Consolas, monospace;
    font-size: 9.5pt;
    background: #f3f4f6;
    padding: 1px 4px;
    border-radius: 3px;
  }}
  .footer-note {{
    margin-top: 24px;
    padding-top: 8px;
    border-top: 1px solid #d1d5db;
    font-size: 8pt;
    color: #6b7280;
  }}
</style>
</head>
<body>
  <div class="header">
    <h1>Análise de Providência Judicial</h1>
    <div class="meta">
      <div><strong>Processo:</strong> {html.escape(numero_cnj)}{linha_fila}</div>
      <div><strong>Gerado em:</strong> {html.escape(data_str)} &nbsp;|&nbsp; <strong>Motor IA:</strong> {html.escape(provedor)} ({html.escape(modelo)})</div>
    </div>
  </div>
  <div class="prompt-box">
    <strong>Consulta aplicada:</strong> {html.escape(prompt)}
  </div>
  <div class="content">
    {corpo}
  </div>
  <div class="footer-note">
    Documento auxiliar gerado automaticamente por Inteligência Artificial para apoio à triagem e análise de gabinete. Sujeito à revisão e validação do magistrado.
  </div>
</body>
</html>
"""


def renderizar_providencia_pdf(
    destino_pdf: Path | str,
    numero_cnj: str,
    prompt: str,
    resposta_md: str,
    provedor: str = "gemini",
    modelo: str = "gemini-3.5-flash-lite",
    fila_origem: str | None = None,
) -> Path:
    """Gera o arquivo providencia.pdf formatado em A4 usando Edge/Chrome Headless."""
    destino = Path(destino_pdf).resolve()
    destino.parent.mkdir(parents=True, exist_ok=True)
    navegador = localizar_navegador_pdf()

    conteudo_html = montar_documento_html(
        numero_cnj=numero_cnj,
        prompt=prompt,
        resposta_md=resposta_md,
        provedor=provedor,
        modelo=modelo,
        fila_origem=fila_origem,
    )

    with tempfile.TemporaryDirectory(prefix="saj_prov_") as tmp_dir:
        html_path = Path(tmp_dir) / "providencia.html"
        html_path.write_text(conteudo_html, encoding="utf-8")
        file_uri = html_path.as_uri()

        cmd = [
            str(navegador),
            "--headless=new",
            "--disable-gpu",
            "--no-sandbox",
            "--no-pdf-header-footer",
            f"--print-to-pdf={destino}",
            file_uri,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
        if not destino.exists() or destino.stat().st_size < 500:
            # Fallback para flag legada --headless
            cmd[1] = "--headless"
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)

    if not destino.exists() or destino.stat().st_size < 500:
        raise RuntimeError(
            f"Falha ao gerar {destino} via {navegador.name} (rc={proc.returncode}): {proc.stderr}"
        )
    with destino.open("rb") as f:
        if f.read(5) != b"%PDF-":
            raise RuntimeError(f"Arquivo gerado em {destino} não possui cabeçalho %PDF- válido.")
    return destino
