"""Carregamento e validação de configurações e calibração do sistema SAJ."""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = BASE_DIR / "config.json"


def normalizar_texto(texto: str) -> str:
    """Remove acentos, pontuação redundante e normaliza espaços em minúsculas."""
    sem_acento = "".join(
        c for c in unicodedata.normalize("NFKD", texto or "")
        if not unicodedata.combining(c)
    )
    sem_acento = re.sub(r"[^a-zA-Z0-9\s-]", " ", sem_acento)
    return re.sub(r"\s+", " ", sem_acento).strip().lower()


def extrair_cnj(texto: str) -> str | None:
    """Extrai e normaliza número CNJ (20 dígitos) para NNNNNNN-DD.AAAA.J.TR.OOOO.

    Tolerante a falhas comuns de OCR (ponto faltando, espaço extra, O->0, l/I->1,
    ou borda de foco lida como dígito '1' antes dos 7 dígitos iniciais).
    """
    if not texto:
        return None
    candidato = texto.replace("O", "0").replace("o", "0").replace("l", "1").replace("I", "1")
    # 1. Padrão ancorado no hífen: exatamente os 7 dígitos imediatamente antes de '-' + 13 dígitos depois
    m_hifen = re.search(r"(\d{7})\s*-\s*([\d\.\s]{13,20})", candidato)
    if m_hifen:
        parte1 = m_hifen.group(1)
        parte2 = re.sub(r"\D", "", m_hifen.group(2))
        if len(parte2) >= 13:
            digitos = parte1 + parte2[:13]
            return (
                f"{digitos[0:7]}-{digitos[7:9]}.{digitos[9:13]}."
                f"{digitos[13]}.{digitos[14:16]}.{digitos[16:20]}"
            )
    # 2. Fallback sem hífen: busca exatamente 20 dígitos contíguos após limpar separadores
    limpo = re.sub(r"[\.\-\s/]", "", candidato)
    m2 = re.search(r"\d{20}", limpo)
    if not m2:
        return None
    digitos = m2.group(0)
    return (
        f"{digitos[0:7]}-{digitos[7:9]}.{digitos[9:13]}."
        f"{digitos[13]}.{digitos[14:16]}.{digitos[16:20]}"
    )


@dataclass
class FilaConfig:
    id: str
    nome_exibicao: str
    padroes_busca: list[str]
    quantidade_alvo: int
    subpasta: str


@dataclass
class AppConfig:
    raw: dict[str, Any]
    filas: list[FilaConfig] = field(default_factory=list)
    config_path: Path = DEFAULT_CONFIG_PATH

    @property
    def vpn(self) -> dict[str, Any]:
        return self.raw["vpn"]

    @property
    def saj(self) -> dict[str, Any]:
        return self.raw["saj"]

    @property
    def filtro(self) -> dict[str, Any]:
        return self.raw["filtro"]

    @property
    def saida(self) -> dict[str, Any]:
        return self.raw["saida"]

    @property
    def notificacoes(self) -> dict[str, Any]:
        return self.raw.get("notificacoes", {})

    @property
    def pasta_pdfs(self) -> Path:
        return Path(self.saida["pasta_pdfs"])

    @property
    def banco_estado(self) -> Path:
        return Path(self.saida["banco_estado"])

    @property
    def pasta_logs(self) -> Path:
        return Path(self.saida["pasta_logs"])

    @property
    def arquivo_calibracao(self) -> Path:
        return Path(self.saida["arquivo_calibracao"])

    def garantir_diretorios(self) -> None:
        self.pasta_pdfs.mkdir(parents=True, exist_ok=True)
        self.banco_estado.parent.mkdir(parents=True, exist_ok=True)
        self.pasta_logs.mkdir(parents=True, exist_ok=True)
        self.arquivo_calibracao.parent.mkdir(parents=True, exist_ok=True)
        if not self.saida.get("organizar_por_data", True) and self.saida.get("incluir_subpasta_fila", False):
            for fila in self.filas:
                (self.pasta_pdfs / fila.subpasta).mkdir(parents=True, exist_ok=True)


def carregar_config(caminho: Path | str | None = None) -> AppConfig:
    path = Path(caminho) if caminho else DEFAULT_CONFIG_PATH
    with path.open("r", encoding="utf-8-sig") as f:
        raw = json.load(f)
    filas = [
        FilaConfig(
            id=item["id"],
            nome_exibicao=item["nome_exibicao"],
            padroes_busca=list(item["padroes_busca"]),
            quantidade_alvo=int(item["quantidade_alvo"]),
            subpasta=item["subpasta"],
        )
        for item in raw["filas"]
    ]
    cfg = AppConfig(raw=raw, filas=filas, config_path=path)
    cfg.garantir_diretorios()
    return cfg


def carregar_calibracao(caminho: Path) -> dict[str, Any]:
    if not caminho.exists():
        return {}
    with caminho.open("r", encoding="utf-8") as f:
        return json.load(f)


def salvar_calibracao(caminho: Path, dados: dict[str, Any]) -> None:
    caminho.parent.mkdir(parents=True, exist_ok=True)
    with caminho.open("w", encoding="utf-8") as f:
        json.dump(dados, f, ensure_ascii=False, indent=2)
