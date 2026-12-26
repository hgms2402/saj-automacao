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
import socket
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import AppConfig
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
    instrucao = str(ia_cfg.get("instrucao_sistema", "")).strip()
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

    api_key = ""
    if provedor in {"gemini", "openai"}:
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
        # Pré-check rápido de DNS/rede antes de tentar enviar todos os PDFs
        host_api = "generativelanguage.googleapis.com" if provedor == "gemini" else "api.openai.com"
        try:
            socket.getaddrinfo(host_api, 443)
        except OSError as exc:
            raise RuntimeError(
                f"Sem acesso à internet/DNS para {host_api} ({exc}). "
                "Verifique sua conexão (ou se a VPN bloqueou o DNS) e rode 02_GERAR_PROVIDENCIAS_IA.bat novamente."
            ) from exc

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
            resposta_md = ""
            for tentativa in range(1, 4):
                try:
                    if provedor == "gemini":
                        resposta_md = analisar_pdf_gemini(
                            pdf_path=item.pdf_processo,
                            prompt=prompt,
                            instrucao_sistema=instrucao,
                            modelo=modelo,
                            api_key=api_key,
                            timeout=timeout,
                            excluir_apos_uso=excluir_remoto,
                        )
                    elif provedor == "openai":
                        resposta_md = analisar_pdf_openai(
                            pdf_path=item.pdf_processo,
                            prompt=prompt,
                            instrucao_sistema=instrucao,
                            modelo=modelo,
                            api_key=api_key,
                            timeout=timeout,
                            excluir_apos_uso=excluir_remoto,
                        )
                    else:
                        raise ValueError(
                            f"Provedor de IA não suportado: {provedor!r} (use 'gemini' ou 'openai')."
                        )
                    break
                except urllib.error.HTTPError as exc:
                    if exc.code in {429, 500, 502, 503, 504} and tentativa < 3:
                        espera = 5 * tentativa
                        logger.warning("API retornou HTTP %d em %s; tentando novamente em %ds (%d/3)...", exc.code, item.numero_cnj, espera, tentativa)
                        time.sleep(espera)
                        continue
                    raise
                except (urllib.error.URLError, TimeoutError, OSError) as exc:
                    if tentativa < 3:
                        espera = 5 * tentativa
                        logger.warning("Erro transitório de rede em %s (%s); tentando novamente em %ds (%d/3)...", item.numero_cnj, exc, espera, tentativa)
                        time.sleep(espera)
                        continue
                    raise

            fila_origem = db.obter_fila_processo(item.numero_cnj)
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
            db.registrar_providencia(
                numero_cnj=item.numero_cnj,
                caminho_providencia=pdf_gerado,
                provedor=provedor,
                modelo=modelo,
                tamanho_bytes=tam,
                execucao_id=exec_id,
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
