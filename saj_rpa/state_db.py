"""Persistência de estado em SQLite para deduplicação e auditoria de downloads."""

from __future__ import annotations

import csv
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator


class StateDB:
    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS execucoes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    inicio_em TEXT NOT NULL,
                    fim_em TEXT,
                    status TEXT NOT NULL,
                    modo TEXT NOT NULL,
                    total_baixados INTEGER DEFAULT 0,
                    total_erros INTEGER DEFAULT 0,
                    observacao TEXT
                );

                CREATE TABLE IF NOT EXISTS processos_baixados (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    numero_cnj TEXT NOT NULL,
                    fila_id TEXT NOT NULL,
                    fila_nome TEXT NOT NULL,
                    caminho_pdf TEXT NOT NULL,
                    tamanho_bytes INTEGER NOT NULL,
                    baixado_em TEXT NOT NULL,
                    execucao_id INTEGER,
                    UNIQUE(numero_cnj, fila_id),
                    FOREIGN KEY(execucao_id) REFERENCES execucoes(id)
                );

                CREATE TABLE IF NOT EXISTS eventos_erro (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    execucao_id INTEGER,
                    fila_id TEXT,
                    numero_cnj TEXT,
                    etapa TEXT NOT NULL,
                    mensagem TEXT NOT NULL,
                    ocorrido_em TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS providencias_geradas (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    numero_cnj TEXT NOT NULL UNIQUE,
                    caminho_providencia TEXT NOT NULL,
                    provedor TEXT NOT NULL,
                    modelo TEXT NOT NULL,
                    tamanho_bytes INTEGER NOT NULL,
                    gerado_em TEXT NOT NULL,
                    execucao_id INTEGER,
                    FOREIGN KEY(execucao_id) REFERENCES execucoes(id)
                );
                """
            )

    def iniciar_execucao(self, modo: str = "executar") -> int:
        agora = datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO execucoes (inicio_em, status, modo) VALUES (?, ?, ?)",
                (agora, "em_andamento", modo),
            )
            return int(cur.lastrowid)

    def finalizar_execucao(
        self,
        execucao_id: int,
        status: str,
        total_baixados: int,
        total_erros: int,
        observacao: str = "",
    ) -> None:
        agora = datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE execucoes
                   SET fim_em = ?, status = ?, total_baixados = ?, total_erros = ?, observacao = ?
                 WHERE id = ?
                """,
                (agora, status, total_baixados, total_erros, observacao, execucao_id),
            )

    def processo_ja_baixado(self, numero_cnj: str, fila_id: str | None = None) -> bool:
        """Verifica se o processo já foi baixado anteriormente (por CNJ exato ou prefixo único NNNNNNN-DD.AAAA)."""
        prefixo = numero_cnj[:15]
        with self._connect() as conn:
            if fila_id:
                row = conn.execute(
                    """
                    SELECT 1 FROM processos_baixados
                     WHERE (numero_cnj = ? OR substr(numero_cnj, 1, 15) = ?)
                       AND fila_id = ?
                     LIMIT 1
                    """,
                    (numero_cnj, prefixo, fila_id),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT 1 FROM processos_baixados
                     WHERE numero_cnj = ? OR substr(numero_cnj, 1, 15) = ?
                     LIMIT 1
                    """,
                    (numero_cnj, prefixo),
                ).fetchone()
            return row is not None

    def obter_fila_processo(self, numero_cnj: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT fila_nome FROM processos_baixados
                 WHERE numero_cnj = ?
                 ORDER BY baixado_em DESC
                 LIMIT 1
                """,
                (numero_cnj,),
            ).fetchone()
            return str(row["fila_nome"]) if row else None

    def registrar_download(
        self,
        numero_cnj: str,
        fila_id: str,
        fila_nome: str,
        caminho_pdf: str | Path,
        tamanho_bytes: int,
        execucao_id: int | None = None,
    ) -> None:
        agora = datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO processos_baixados
                    (numero_cnj, fila_id, fila_nome, caminho_pdf, tamanho_bytes, baixado_em, execucao_id)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(numero_cnj, fila_id) DO UPDATE SET
                    caminho_pdf = excluded.caminho_pdf,
                    tamanho_bytes = excluded.tamanho_bytes,
                    baixado_em = excluded.baixado_em,
                    execucao_id = excluded.execucao_id
                """,
                (
                    numero_cnj,
                    fila_id,
                    fila_nome,
                    str(caminho_pdf),
                    int(tamanho_bytes),
                    agora,
                    execucao_id,
                ),
            )

    def registrar_providencia(
        self,
        numero_cnj: str,
        caminho_providencia: str | Path,
        provedor: str,
        modelo: str,
        tamanho_bytes: int,
        execucao_id: int | None = None,
    ) -> None:
        agora = datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO providencias_geradas
                    (numero_cnj, caminho_providencia, provedor, modelo, tamanho_bytes, gerado_em, execucao_id)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(numero_cnj) DO UPDATE SET
                    caminho_providencia = excluded.caminho_providencia,
                    provedor = excluded.provedor,
                    modelo = excluded.modelo,
                    tamanho_bytes = excluded.tamanho_bytes,
                    gerado_em = excluded.gerado_em,
                    execucao_id = excluded.execucao_id
                """,
                (numero_cnj, str(caminho_providencia), provedor, modelo, int(tamanho_bytes), agora, execucao_id),
            )

    def registrar_erro(
        self,
        etapa: str,
        mensagem: str,
        execucao_id: int | None = None,
        fila_id: str | None = None,
        numero_cnj: str | None = None,
    ) -> None:
        agora = datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO eventos_erro
                    (execucao_id, fila_id, numero_cnj, etapa, mensagem, ocorrido_em)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (execucao_id, fila_id, numero_cnj, etapa, mensagem, agora),
            )

    def limpar_fila(self, fila_id: str) -> int:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM processos_baixados WHERE fila_id = ?", (fila_id,))
            return cur.rowcount

    def resumo(self) -> dict[str, Any]:
        with self._connect() as conn:
            por_fila = conn.execute(
                """
                SELECT fila_id, fila_nome, COUNT(*) as qtd, MAX(baixado_em) as ultimo
                  FROM processos_baixados
                 GROUP BY fila_id, fila_nome
                 ORDER BY fila_id
                """
            ).fetchall()
            ultimas_execs = conn.execute(
                """
                SELECT id, inicio_em, fim_em, status, modo, total_baixados, total_erros, observacao
                  FROM execucoes
                 ORDER BY id DESC
                 LIMIT 5
                """
            ).fetchall()
            total = conn.execute("SELECT COUNT(*) as c FROM processos_baixados").fetchone()["c"]
            total_prov = conn.execute("SELECT COUNT(*) as c FROM providencias_geradas").fetchone()["c"]
        return {
            "total_processos": total,
            "total_providencias": total_prov,
            "por_fila": [dict(r) for r in por_fila],
            "ultimas_execucoes": [dict(r) for r in ultimas_execs],
        }

    def exportar_csv(self, destino: Path | str) -> Path:
        destino_path = Path(destino)
        destino_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT numero_cnj, fila_id, fila_nome, caminho_pdf, tamanho_bytes, baixado_em
                  FROM processos_baixados
                 ORDER BY baixado_em DESC
                """
            ).fetchall()
        with destino_path.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f, delimiter=";")
            writer.writerow(["numero_cnj", "fila_id", "fila_nome", "caminho_pdf", "tamanho_bytes", "baixado_em"])
            for r in rows:
                writer.writerow([r["numero_cnj"], r["fila_id"], r["fila_nome"], r["caminho_pdf"], r["tamanho_bytes"], r["baixado_em"]])
        return destino_path
