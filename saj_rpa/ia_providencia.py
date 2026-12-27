"""Fase 2: Análise automática de PDFs de processos via API direta (Gemini / OpenAI) e geração de providencia.pdf.

Política de segurança:
- Zero credenciais em arquivos do projeto: a chave de API é lida exclusivamente de variável de ambiente
  (GEMINI_API_KEY ou OPENAI_API_KEY).
- Após a geração da resposta, o PDF enviado à API é excluído imediatamente do armazenamento remoto.
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import AppConfig, normalizar_texto
from .pdf_renderer import renderizar_providencia_pdf
from .state_db import StateDB

logger = logging.getLogger(__name__)


@dataclass
class ProcessoPendente:
    pasta: Path
    pdf_processo: Path
    destino_providencia: Path
    numero_cnj: str
    data_pasta: str


@dataclass
class ResumoProvidencias:
    encontrados_pendentes: int = 0
    gerados_com_sucesso: int = 0
    erros: int = 0


def _ler_var_ambiente(nome: str) -> str:
    val = os.environ.get(nome, "").strip()
    if val:
        return val
    # Fallback no Windows: lê diretamente HKCU\Environment caso a variável tenha sido gravada recentemente
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as key:
            v, _ = winreg.QueryValueEx(key, nome)
            return str(v).strip()
    except Exception:
        return ""


def _eh_pdf_valido(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size < 100:
            return False
        with path.open("rb") as f:
            return f.read(5) == b"%PDF-"
    except OSError:
        return False


def encontrar_processos_pendentes(
    pasta_processos: Path | str,
    nome_arquivo_providencia: str = "providencia.pdf",
) -> list[ProcessoPendente]:
    """Localiza pastas de processo que contêm o PDF dos autos mas ainda NÃO contêm providencia.pdf."""
    raiz = Path(pasta_processos)
    if not raiz.exists():
        return []

    alvo_lower = nome_arquivo_providencia.lower()
    pendentes: list[ProcessoPendente] = []

    for dirpath, _dirnames, filenames in os.walk(raiz):
        pasta = Path(dirpath)
        nomes_lower = {f.lower() for f in filenames}
        if alvo_lower in nomes_lower:
            continue

        pdfs_autos = [
            pasta / f
            for f in sorted(filenames)
            if f.lower().endswith(".pdf") and f.lower() != alvo_lower
        ]
        pdf_valido = next((p for p in pdfs_autos if _eh_pdf_valido(p)), None)
        if pdf_valido is None:
            continue

        numero_cnj = pasta.name
        data_pasta = pasta.parent.name if pasta.parent != raiz else ""
        pendentes.append(
            ProcessoPendente(
                pasta=pasta,
                pdf_processo=pdf_valido,
                destino_providencia=pasta / nome_arquivo_providencia,
                numero_cnj=numero_cnj,
                data_pasta=data_pasta,
            )
        )

    pendentes.sort(key=lambda p: (p.data_pasta, p.numero_cnj))
    return pendentes


# ----------------------------------------------------------------------
# Provedor 1: Google Gemini API (File API resumable + generateContent)
# ----------------------------------------------------------------------
def _gemini_upload_pdf(pdf_path: Path, api_key: str, timeout: int) -> tuple[str, str]:
    """Faz upload resumable de PDF (até 50 MB / 1000 páginas) para a Gemini File API."""
    num_bytes = pdf_path.stat().st_size
    init_url = f"https://generativelanguage.googleapis.com/upload/v1beta/files?key={api_key}"
    meta = json.dumps({"file": {"display_name": pdf_path.name}}).encode("utf-8")

    req_init = urllib.request.Request(
        init_url,
        data=meta,
        method="POST",
        headers={
            "X-Goog-Upload-Protocol": "resumable",
            "X-Goog-Upload-Command": "start",
            "X-Goog-Upload-Header-Content-Length": str(num_bytes),
            "X-Goog-Upload-Header-Content-Type": "application/pdf",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req_init, timeout=timeout) as resp:
        upload_url = resp.headers.get("X-Goog-Upload-URL") or resp.headers.get("x-goog-upload-url")
    if not upload_url:
        raise RuntimeError("Gemini File API não retornou X-Goog-Upload-URL.")

    dados_pdf = pdf_path.read_bytes()
    req_up = urllib.request.Request(
        upload_url,
        data=dados_pdf,
        method="POST",
        headers={
            "Content-Length": str(num_bytes),
            "X-Goog-Upload-Offset": "0",
            "X-Goog-Upload-Command": "upload, finalize",
        },
    )
    with urllib.request.urlopen(req_up, timeout=timeout) as resp:
        body = json.loads(resp.read().decode("utf-8"))

    file_obj = body.get("file") or body
    file_name = file_obj["name"]
    file_uri = file_obj["uri"]
    state = file_obj.get("state", "ACTIVE")

    # Aguarda processamento do arquivo na File API até ficar ACTIVE
    t0 = time.monotonic()
    while state == "PROCESSING" and (time.monotonic() - t0) < timeout:
        time.sleep(2.0)
        poll_url = f"https://generativelanguage.googleapis.com/v1beta/{file_name}?key={api_key}"
        with urllib.request.urlopen(poll_url, timeout=30) as resp:
            info = json.loads(resp.read().decode("utf-8"))
        state = info.get("state", "ACTIVE")
        file_uri = info.get("uri", file_uri)
        if state == "FAILED":
            raise RuntimeError(f"Gemini File API falhou ao processar {pdf_path.name}: {info}")

    return file_name, file_uri


def _gemini_deletar_arquivo(file_name: str, api_key: str) -> None:
    url = f"https://generativelanguage.googleapis.com/v1beta/{file_name}?key={api_key}"
    req = urllib.request.Request(url, method="DELETE")
    try:
        with urllib.request.urlopen(req, timeout=20):
            pass
    except Exception as exc:
        logger.debug("Não foi possível excluir arquivo temporário no Gemini (%s): %s", file_name, exc)


def analisar_pdf_gemini(
    pdf_path: Path,
    prompt: str,
    instrucao_sistema: str,
    modelo: str,
    api_key: str,
    timeout: int = 300,
    excluir_apos_uso: bool = True,
) -> str:
    logger.info("Enviando %s (%d KB) para Gemini (%s)...", pdf_path.name, pdf_path.stat().st_size // 1024, modelo)
    file_name, file_uri = _gemini_upload_pdf(pdf_path, api_key=api_key, timeout=timeout)
    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent?key={api_key}"
        payload: dict[str, Any] = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"file_data": {"mime_type": "application/pdf", "file_uri": file_uri}},
                        {"text": prompt},
                    ],
                }
            ],
            "generationConfig": {"temperature": 0.2},
        }
        if instrucao_sistema:
            payload["systemInstruction"] = {"parts": [{"text": instrucao_sistema}]}

        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        candidatos = data.get("candidates") or []
        if not candidatos:
            raise RuntimeError(f"Gemini não retornou resposta: {data}")
        partes = candidatos[0].get("content", {}).get("parts") or []
        texto = "\n".join(p.get("text", "") for p in partes if p.get("text")).strip()
        if not texto:
            raise RuntimeError(f"Resposta vazia do Gemini: {data}")
        return texto
    finally:
        if excluir_apos_uso:
            _gemini_deletar_arquivo(file_name, api_key)


# ----------------------------------------------------------------------
# Provedor 2: OpenAI API (Files + Responses API)
# ----------------------------------------------------------------------
def _openai_upload_pdf(pdf_path: Path, api_key: str, timeout: int) -> str:
    boundary = f"----SAJBoundary{uuid.uuid4().hex}"
    partes = [
        f"--{boundary}\r\n".encode("utf-8"),
        b'Content-Disposition: form-data; name="purpose"\r\n\r\nuser_data\r\n',
        f"--{boundary}\r\n".encode("utf-8"),
        f'Content-Disposition: form-data; name="file"; filename="{pdf_path.name}"\r\n'.encode("utf-8"),
        b"Content-Type: application/pdf\r\n\r\n",
        pdf_path.read_bytes(),
        f"\r\n--{boundary}--\r\n".encode("utf-8"),
    ]
    body = b"".join(partes)
    req = urllib.request.Request(
        "https://api.openai.com/v1/files",
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(body)),
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return str(data["id"])


def _openai_deletar_arquivo(file_id: str, api_key: str) -> None:
    req = urllib.request.Request(
        f"https://api.openai.com/v1/files/{file_id}",
        method="DELETE",
        headers={"Authorization": f"Bearer {api_key}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20):
            pass
    except Exception as exc:
        logger.debug("Não foi possível excluir arquivo temporário na OpenAI (%s): %s", file_id, exc)


def analisar_pdf_openai(
    pdf_path: Path,
    prompt: str,
    instrucao_sistema: str,
    modelo: str,
    api_key: str,
    timeout: int = 300,
    excluir_apos_uso: bool = True,
) -> str:
    logger.info("Enviando %s (%d KB) para OpenAI (%s)...", pdf_path.name, pdf_path.stat().st_size // 1024, modelo)
    file_id = _openai_upload_pdf(pdf_path, api_key=api_key, timeout=timeout)
    try:
        payload: dict[str, Any] = {
            "model": modelo,
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_file", "file_id": file_id},
                        {"type": "input_text", "text": prompt},
                    ],
                }
            ],
        }
        if instrucao_sistema:
            payload["instructions"] = instrucao_sistema

        req = urllib.request.Request(
            "https://api.openai.com/v1/responses",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        if data.get("output_text"):
            return str(data["output_text"]).strip()

        textos: list[str] = []
        for item in data.get("output") or []:
            for c in item.get("content") or []:
                if c.get("type") in {"output_text", "text"} and c.get("text"):
                    textos.append(str(c["text"]))
        texto = "\n".join(textos).strip()
        if not texto:
            raise RuntimeError(f"Resposta vazia da OpenAI: {data}")
        return texto
    finally:
        if excluir_apos_uso:
            _openai_deletar_arquivo(file_id, api_key)


# ----------------------------------------------------------------------
# Adaptação por fila SAJ, extração da Minuta (Seção 4) e triagem visual
# ----------------------------------------------------------------------
def montar_instrucao_por_fila(
    instrucao_base: str,
    fila_origem: str | None,
    instrucao_extra: str = "",
) -> str:
    """Enriquece a instrução do sistema com diretrizes específicas da fila SAJ do processo."""
    partes = [instrucao_base.strip()] if instrucao_base else []
    fila_norm = normalizar_texto(fila_origem or "")
    if "sentenc" in fila_norm:
        partes.append(
            "CONTEXTO DA FILA (Concluso para Sentença): Na seção 4, redija minuta completa de SENTENÇA "
            "com I. RELATÓRIO, II. FUNDAMENTAÇÃO e III. DISPOSITIVO (incluindo custas, honorários e art. 98, § 3º, do CPC quando aplicável)."
        )
    elif "urgente" in fila_norm:
        partes.append(
            "CONTEXTO DA FILA (Concluso - Urgente): Destaque logo no início da seção 2 eventual pedido liminar, "
            "tutela de urgência ou risco de perecimento de direito, e redija na seção 4 minuta objetiva de DECISÃO DE URGÊNCIA."
        )
    elif "interlocutor" in fila_norm:
        partes.append(
            "CONTEXTO DA FILA (Concluso para Decisão Interlocutória): Foque em saneamento, preliminares, provas, "
            "embargos de declaração ou incidentes pendentes, redigindo na seção 4 minuta completa de DECISÃO INTERLOCUTÓRIA."
        )
    elif "despacho" in fila_norm:
        partes.append(
            "CONTEXTO DA FILA (Concluso para Despacho): Redija na seção 4 minuta concisa e direta de DESPACHO "
            "de impulso processual com comandos claros à secretaria judicial e prazos às partes."
        )
    if instrucao_extra and instrucao_extra.strip():
        partes.append(f"FOCO ADICIONAL SOLICITADO PELO GABINETE: {instrucao_extra.strip()}")
    return "\n\n".join(partes)


def extrair_minuta_secao4(resposta_md: str) -> str:
    """Extrai o texto limpo da seção 4 (Dispositivo / Minuta) pronto para colar no editor do SAJ."""
    texto = (resposta_md or "").replace("\r\n", "\n")
    m_ini = re.search(
        r"(?im)^#{1,4}\s*4\.\s*(?:Dispositivo|Minuta|Sugest[ãa]o de Minuta)[^\n]*\n",
        texto,
    )
    if not m_ini:
        return ""
    trecho = texto[m_ini.end() :]
    m_fim = re.search(r"(?im)^#{1,4}\s*5\.\s+", trecho)
    if m_fim:
        trecho = trecho[: m_fim.start()]
    linhas_limpas: list[str] = []
    for ln in trecho.splitlines():
        s = ln.strip()
        if s.startswith("```"):
            continue
        ln = re.sub(r"^#{1,4}\s+", "", ln)
        ln = re.sub(r"\*\*(.+?)\*\*", r"\1", ln)
        ln = re.sub(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", r"\1", ln)
        linhas_limpas.append(ln)
    return "\n".join(linhas_limpas).strip()


def extrair_alertas_triagem(resposta_md: str, fila_origem: str | None = None) -> list[str]:
    """Extrai até 3 etiquetas curtas de triagem jurídica para destaque visual na lista do Painel."""
    norm = normalizar_texto(resposta_md or "")
    fila_norm = normalizar_texto(fila_origem or "")
    alertas: list[str] = []

    if "urgente" in fila_norm or (
        any(k in norm for k in ("tutela de urgencia", "pedido liminar", "periculum in mora", "urgencia pendente"))
        and "nao ha tutelas de urgencia" not in norm
        and "nao ha urgencias pendentes" not in norm
        and "nao ha medidas urgentes" not in norm
    ):
        alertas.append("Urgência / Tutela")

    if any(k in norm for k in ("prescricao quinquenal", "prescricao intercorrente", "prescricao originaria", "reconhecer a prescricao")):
        alertas.append("Prescrição")

    if any(k in norm for k in ("cerceamento de defesa", "nulidade processual", "nulidade da citacao")) and "inexistencia de nulidades" not in norm and "nao ha nulidades" not in norm:
        alertas.append("Nulidade / Risco")

    if any(k in norm for k in ("idoso", "idosa", "analfabet", "bpc/loas", "estatuto do idoso")):
        alertas.append("Prioridade Legal")

    return alertas[:3]


def _chamar_provedor_com_retry(
    provedor: str,
    pdf_path: Path,
    prompt: str,
    instrucao: str,
    modelo: str,
    api_key: str,
    timeout: int,
    excluir_remoto: bool,
    numero_cnj: str,
) -> str:
    for tentativa in range(1, 4):
        try:
            if provedor == "gemini":
                return analisar_pdf_gemini(
                    pdf_path=pdf_path,
                    prompt=prompt,
                    instrucao_sistema=instrucao,
                    modelo=modelo,
                    api_key=api_key,
                    timeout=timeout,
                    excluir_apos_uso=excluir_remoto,
                )
            if provedor == "openai":
                return analisar_pdf_openai(
                    pdf_path=pdf_path,
                    prompt=prompt,
                    instrucao_sistema=instrucao,
                    modelo=modelo,
                    api_key=api_key,
                    timeout=timeout,
                    excluir_apos_uso=excluir_remoto,
                )
            raise ValueError(f"Provedor de IA não suportado: {provedor!r} (use 'gemini' ou 'openai').")
        except urllib.error.HTTPError as exc:
            if exc.code in {429, 500, 502, 503, 504} and tentativa < 3:
                espera = 5 * tentativa
                logger.warning("API retornou HTTP %d em %s; tentando novamente em %ds (%d/3)...", exc.code, numero_cnj, espera, tentativa)
                time.sleep(espera)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if tentativa < 3:
                espera = 5 * tentativa
                logger.warning("Erro transitório de rede em %s (%s); tentando novamente em %ds (%d/3)...", numero_cnj, exc, espera, tentativa)
                time.sleep(espera)
                continue
            raise
    raise RuntimeError(f"Falha após 3 tentativas em {numero_cnj}")


def _preparar_credencial_e_rede(ia_cfg: dict[str, Any], provedor: str) -> str:
    if provedor not in {"gemini", "openai"}:
        return ""
    env_var = str(
        ia_cfg.get("var_ambiente_chave")
        or ("GEMINI_API_KEY" if provedor == "gemini" else "OPENAI_API_KEY")
    )
    api_key = _ler_var_ambiente(env_var)
    if not api_key:
        raise RuntimeError(
            f"Variável de ambiente '{env_var}' não definida. "
            f"Defina no PowerShell antes de executar: $env:{env_var}='SUA_CHAVE' "
            f"(ou configure permanentemente com [Environment]::SetEnvironmentVariable('{env_var}','SUA_CHAVE','User'))."
        )
    host_api = "generativelanguage.googleapis.com" if provedor == "gemini" else "api.openai.com"
    try:
        socket.getaddrinfo(host_api, 443)
    except OSError as exc:
        raise RuntimeError(
            f"Sem acesso à internet/DNS para {host_api} ({exc}). "
            "Verifique sua conexão (ou se a VPN bloqueou o DNS) e tente novamente."
        ) from exc
    return api_key


def gerar_providencia_unica(
    cfg: AppConfig,
    db: StateDB,
    numero_cnj: str,
    pdf_processo: Path,
    instrucao_extra: str = "",
) -> tuple[Path, str, list[str]]:
    """Regera ou gera a providencia.pdf de um único processo (usado pelo botão Regerar do Painel)."""
    ia_cfg = cfg.raw.get("ia") or {}
    provedor = str(ia_cfg.get("provedor", "gemini")).strip().lower()
    modelo = str(ia_cfg.get("modelo", "gemini-3.5-flash-lite")).strip()
    prompt = str(ia_cfg.get("prompt", "Como juízo, qual providência adotar?")).strip()
    instrucao_base = str(ia_cfg.get("instrucao_sistema", "")).strip()
    nome_saida = str(ia_cfg.get("nome_arquivo_saida", "providencia.pdf")).strip()
    timeout = int(ia_cfg.get("timeout_segundos", 300))
    excluir_remoto = bool(ia_cfg.get("excluir_arquivo_nuvem_apos_uso", True))
    salvar_md = bool(ia_cfg.get("salvar_markdown_junto", False))

    if not pdf_processo.exists():
        raise FileNotFoundError(f"PDF do processo não encontrado em disco: {pdf_processo}")

    api_key = _preparar_credencial_e_rede(ia_cfg, provedor)
    fila_origem = db.obter_fila_processo(numero_cnj)
    recorte = db.obter_info_recorte_processo(numero_cnj)
    aviso_recorte = ""
    if recorte and recorte.get("recortado"):
        aviso_recorte = (
            f"ATENÇÃO SOBRE RECORTE DO PDF: Este arquivo contém apenas as páginas finais "
            f"{recorte['pagina_inicio']} a {recorte['pagina_fim']} de um total de {recorte['total_paginas']} páginas dos autos. "
            "Considere os atos mais recentes constantes neste trecho e registre essa limitação na seção 5."
        )
    extra_combinada = " ".join(p for p in (aviso_recorte, instrucao_extra) if p).strip()
    instrucao_final = montar_instrucao_por_fila(instrucao_base, fila_origem, instrucao_extra=extra_combinada)

    resposta_md = _chamar_provedor_com_retry(
        provedor=provedor,
        pdf_path=pdf_processo,
        prompt=prompt,
        instrucao=instrucao_final,
        modelo=modelo,
        api_key=api_key,
        timeout=timeout,
        excluir_remoto=excluir_remoto,
        numero_cnj=numero_cnj,
    )
    destino_pdf = pdf_processo.parent / nome_saida
    pdf_gerado = renderizar_providencia_pdf(
        destino_pdf=destino_pdf,
        numero_cnj=numero_cnj,
        prompt=prompt,
        resposta_md=resposta_md,
        provedor=provedor,
        modelo=modelo,
        fila_origem=fila_origem,
    )
    if salvar_md:
        destino_pdf.with_suffix(".md").write_text(resposta_md, encoding="utf-8")

    minuta = extrair_minuta_secao4(resposta_md)
    alertas = extrair_alertas_triagem(resposta_md, fila_origem=fila_origem)
    db.registrar_providencia(
        numero_cnj=numero_cnj,
        caminho_providencia=pdf_gerado,
        provedor=provedor,
        modelo=modelo,
        tamanho_bytes=pdf_gerado.stat().st_size,
        minuta_texto=minuta,
        alertas_triagem=alertas,
    )
    return pdf_gerado, minuta, alertas


# ----------------------------------------------------------------------
# Orquestrador da Fase 2
# ----------------------------------------------------------------------
def gerar_providencias_pendentes(
    cfg: AppConfig,
    db: StateDB,
    dry_run: bool = False,
) -> ResumoProvidencias:
    ia_cfg = cfg.raw.get("ia") or {}
    provedor = str(ia_cfg.get("provedor", "gemini")).strip().lower()
    modelo = str(ia_cfg.get("modelo", "gemini-3.5-flash-lite")).strip()
    prompt = str(ia_cfg.get("prompt", "Como juízo, qual providência adotar?")).strip()
    instrucao_base = str(ia_cfg.get("instrucao_sistema", "")).strip()
    nome_saida = str(ia_cfg.get("nome_arquivo_saida", "providencia.pdf")).strip()
    timeout = int(ia_cfg.get("timeout_segundos", 300))
    excluir_remoto = bool(ia_cfg.get("excluir_arquivo_nuvem_apos_uso", True))
    salvar_md = bool(ia_cfg.get("salvar_markdown_junto", False))

    pendentes = encontrar_processos_pendentes(cfg.pasta_pdfs, nome_arquivo_providencia=nome_saida)
    resumo = ResumoProvidencias(encontrados_pendentes=len(pendentes))

    if not pendentes:
        logger.info("Nenhum processo pendente de '%s' encontrado em %s.", nome_saida, cfg.pasta_pdfs)
        return resumo

    if dry_run:
        for p in pendentes:
            logger.info("[DRY-RUN-IA] Pendente: %s (%s, %d KB) -> %s", p.numero_cnj, p.pdf_processo.name, p.pdf_processo.stat().st_size // 1024, p.destino_providencia)
        return resumo

    api_key = _preparar_credencial_e_rede(ia_cfg, provedor)

    exec_id = db.iniciar_execucao(modo="gerar_providencias")
    for idx, item in enumerate(pendentes, start=1):
        logger.info(
            "[IA %d/%d] Analisando %s (%s) via %s...",
            idx,
            len(pendentes),
            item.numero_cnj,
            item.pdf_processo.name,
            provedor,
        )
        try:
            fila_origem = db.obter_fila_processo(item.numero_cnj)
            recorte = db.obter_info_recorte_processo(item.numero_cnj)
            aviso_recorte = ""
            if recorte and recorte.get("recortado"):
                aviso_recorte = (
                    f"ATENÇÃO SOBRE RECORTE DO PDF: Este arquivo contém apenas as páginas finais "
                    f"{recorte['pagina_inicio']} a {recorte['pagina_fim']} de um total de {recorte['total_paginas']} páginas dos autos. "
                    "Considere os atos mais recentes constantes neste trecho e registre essa limitação na seção 5."
                )
            instrucao_final = montar_instrucao_por_fila(instrucao_base, fila_origem, instrucao_extra=aviso_recorte)
            resposta_md = _chamar_provedor_com_retry(
                provedor=provedor,
                pdf_path=item.pdf_processo,
                prompt=prompt,
                instrucao=instrucao_final,
                modelo=modelo,
                api_key=api_key,
                timeout=timeout,
                excluir_remoto=excluir_remoto,
                numero_cnj=item.numero_cnj,
            )
            pdf_gerado = renderizar_providencia_pdf(
                destino_pdf=item.destino_providencia,
                numero_cnj=item.numero_cnj,
                prompt=prompt,
                resposta_md=resposta_md,
                provedor=provedor,
                modelo=modelo,
                fila_origem=fila_origem,
            )
            if salvar_md:
                item.destino_providencia.with_suffix(".md").write_text(resposta_md, encoding="utf-8")

            tam = pdf_gerado.stat().st_size
            minuta = extrair_minuta_secao4(resposta_md)
            alertas = extrair_alertas_triagem(resposta_md, fila_origem=fila_origem)
            db.registrar_providencia(
                numero_cnj=item.numero_cnj,
                caminho_providencia=pdf_gerado,
                provedor=provedor,
                modelo=modelo,
                tamanho_bytes=tam,
                execucao_id=exec_id,
                minuta_texto=minuta,
                alertas_triagem=alertas,
            )
            resumo.gerados_com_sucesso += 1
            logger.info("Providência salva: %s (%d KB)", pdf_gerado, tam // 1024)
        except urllib.error.HTTPError as exc:
            detalhe = exc.read().decode("utf-8", errors="ignore")[:400]
            msg = f"HTTP {exc.code} na API {provedor}: {detalhe}"
            logger.error("Erro em %s: %s", item.numero_cnj, msg)
            db.registrar_erro("gerar_providencia", msg, execucao_id=exec_id, numero_cnj=item.numero_cnj)
            resumo.erros += 1
        except Exception as exc:
            logger.exception("Erro ao gerar providência para %s: %s", item.numero_cnj, exc)
            db.registrar_erro("gerar_providencia", str(exc), execucao_id=exec_id, numero_cnj=item.numero_cnj)
            resumo.erros += 1

    status = "concluido" if resumo.erros == 0 else "concluido_com_erros"
    db.finalizar_execucao(exec_id, status, resumo.gerados_com_sucesso, resumo.erros)
    return resumo
