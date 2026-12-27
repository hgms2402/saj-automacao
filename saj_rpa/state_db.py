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
            # Migração segura para bancos já existentes (colunas de conclusão, notas e etiquetas)
            cols_proc = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(processos_baixados)").fetchall()
            }
            if "concluido" not in cols_proc:
                conn.execute("ALTER TABLE processos_baixados ADD COLUMN concluido INTEGER NOT NULL DEFAULT 0")
            if "concluido_em" not in cols_proc:
                conn.execute("ALTER TABLE processos_baixados ADD COLUMN concluido_em TEXT")
            if "etiquetas" not in cols_proc:
                conn.execute("ALTER TABLE processos_baixados ADD COLUMN etiquetas TEXT NOT NULL DEFAULT ''")
            if "anotacao" not in cols_proc:
                conn.execute("ALTER TABLE processos_baixados ADD COLUMN anotacao TEXT NOT NULL DEFAULT ''")
            if "total_paginas" not in cols_proc:
                conn.execute("ALTER TABLE processos_baixados ADD COLUMN total_paginas INTEGER NOT NULL DEFAULT 0")
            if "pagina_inicio" not in cols_proc:
                conn.execute("ALTER TABLE processos_baixados ADD COLUMN pagina_inicio INTEGER NOT NULL DEFAULT 0")
            if "pagina_fim" not in cols_proc:
                conn.execute("ALTER TABLE processos_baixados ADD COLUMN pagina_fim INTEGER NOT NULL DEFAULT 0")
            if "recortado" not in cols_proc:
                conn.execute("ALTER TABLE processos_baixados ADD COLUMN recortado INTEGER NOT NULL DEFAULT 0")

            cols_prov = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(providencias_geradas)").fetchall()
            }
            if "minuta_texto" not in cols_prov:
                conn.execute("ALTER TABLE providencias_geradas ADD COLUMN minuta_texto TEXT NOT NULL DEFAULT ''")
            if "alertas_triagem" not in cols_prov:
                conn.execute("ALTER TABLE providencias_geradas ADD COLUMN alertas_triagem TEXT NOT NULL DEFAULT ''")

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

    def obter_info_recorte_processo(self, numero_cnj: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COALESCE(total_paginas, 0) AS total_paginas,
                       COALESCE(pagina_inicio, 0) AS pagina_inicio,
                       COALESCE(pagina_fim, 0) AS pagina_fim,
                       COALESCE(recortado, 0) AS recortado
                  FROM processos_baixados
                 WHERE numero_cnj = ?
                 ORDER BY baixado_em DESC
                 LIMIT 1
                """,
                (numero_cnj,),
            ).fetchone()
            if not row:
                return None
            return {
                "total_paginas": int(row["total_paginas"]),
                "pagina_inicio": int(row["pagina_inicio"]),
                "pagina_fim": int(row["pagina_fim"]),
                "recortado": bool(row["recortado"]),
            }

    def registrar_download(
        self,
        numero_cnj: str,
        fila_id: str,
        fila_nome: str,
        caminho_pdf: str | Path,
        tamanho_bytes: int,
        execucao_id: int | None = None,
        total_paginas: int = 0,
        pagina_inicio: int = 0,
        pagina_fim: int = 0,
        recortado: bool = False,
    ) -> None:
        agora = datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO processos_baixados
                    (numero_cnj, fila_id, fila_nome, caminho_pdf, tamanho_bytes, baixado_em, execucao_id,
                     total_paginas, pagina_inicio, pagina_fim, recortado)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(numero_cnj, fila_id) DO UPDATE SET
                    caminho_pdf = excluded.caminho_pdf,
                    tamanho_bytes = excluded.tamanho_bytes,
                    baixado_em = excluded.baixado_em,
                    execucao_id = excluded.execucao_id,
                    total_paginas = excluded.total_paginas,
                    pagina_inicio = excluded.pagina_inicio,
                    pagina_fim = excluded.pagina_fim,
                    recortado = excluded.recortado
                """,
                (
                    numero_cnj,
                    fila_id,
                    fila_nome,
                    str(caminho_pdf),
                    int(tamanho_bytes),
                    agora,
                    execucao_id,
                    int(total_paginas),
                    int(pagina_inicio),
                    int(pagina_fim),
                    1 if recortado else 0,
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
        minuta_texto: str = "",
        alertas_triagem: list[str] | None = None,
    ) -> None:
        agora = datetime.now().isoformat(timespec="seconds")
        alertas_str = "|".join(a.strip() for a in (alertas_triagem or []) if a.strip())
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO providencias_geradas
                    (numero_cnj, caminho_providencia, provedor, modelo, tamanho_bytes, gerado_em, execucao_id, minuta_texto, alertas_triagem)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(numero_cnj) DO UPDATE SET
                    caminho_providencia = excluded.caminho_providencia,
                    provedor = excluded.provedor,
                    modelo = excluded.modelo,
                    tamanho_bytes = excluded.tamanho_bytes,
                    gerado_em = excluded.gerado_em,
                    execucao_id = excluded.execucao_id,
                    minuta_texto = excluded.minuta_texto,
                    alertas_triagem = excluded.alertas_triagem
                """,
                (
                    numero_cnj,
                    str(caminho_providencia),
                    provedor,
                    modelo,
                    int(tamanho_bytes),
                    agora,
                    execucao_id,
                    minuta_texto or "",
                    alertas_str,
                ),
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

    def marcar_concluido(self, numero_cnj: str, concluido: bool = True) -> bool:
        agora = datetime.now().isoformat(timespec="seconds") if concluido else None
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE processos_baixados SET concluido = ?, concluido_em = ? WHERE numero_cnj = ?",
                (1 if concluido else 0, agora, numero_cnj),
            )
            return cur.rowcount > 0

    def salvar_anotacao_etiquetas(self, numero_cnj: str, etiquetas: list[str], anotacao: str) -> bool:
        tags_limpas = "|".join(t.strip() for t in etiquetas if t.strip())
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE processos_baixados SET etiquetas = ?, anotacao = ? WHERE numero_cnj = ?",
                (tags_limpas, (anotacao or "").strip(), numero_cnj),
            )
            return cur.rowcount > 0

    def obter_caminho_pdf_processo(self, numero_cnj: str) -> Path | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT caminho_pdf FROM processos_baixados WHERE numero_cnj = ? ORDER BY baixado_em DESC LIMIT 1",
                (numero_cnj,),
            ).fetchone()
            return Path(str(row["caminho_pdf"])) if row and row["caminho_pdf"] else None

    def listar_processos_recentes(self, limite: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT p.numero_cnj,
                       p.fila_id,
                       p.fila_nome,
                       p.caminho_pdf,
                       p.tamanho_bytes,
                       p.baixado_em,
                       COALESCE(p.concluido, 0) AS concluido,
                       p.concluido_em,
                       COALESCE(p.total_paginas, 0) AS total_paginas,
                       COALESCE(p.pagina_inicio, 0) AS pagina_inicio,
                       COALESCE(p.pagina_fim, 0) AS pagina_fim,
                       COALESCE(p.recortado, 0) AS recortado,
                       COALESCE(p.etiquetas, '') AS etiquetas,
                       COALESCE(p.anotacao, '') AS anotacao,
                       g.caminho_providencia,
                       g.gerado_em,
                       COALESCE(g.minuta_texto, '') AS minuta_texto,
                       COALESCE(g.alertas_triagem, '') AS alertas_triagem
                  FROM processos_baixados p
                  LEFT JOIN providencias_geradas g ON g.numero_cnj = p.numero_cnj
                 ORDER BY p.baixado_em DESC
                 LIMIT ?
                """,
                (int(limite),),
            ).fetchall()
            resultado: list[dict[str, Any]] = []
            for r in rows:
                caminho_pdf = str(r["caminho_pdf"])
                pasta = str(Path(caminho_pdf).parent) if caminho_pdf else ""
                caminho_prov = str(r["caminho_providencia"]) if r["caminho_providencia"] else ""
                if not caminho_prov and pasta:
                    cand = Path(pasta) / "providencia.pdf"
                    if cand.exists():
                        caminho_prov = str(cand)
                etiquetas = [t for t in str(r["etiquetas"] or "").split("|") if t]
                alertas = [a for a in str(r["alertas_triagem"] or "").split("|") if a]
                resultado.append(
                    {
                        "numero_cnj": str(r["numero_cnj"]),
                        "fila_id": str(r["fila_id"]),
                        "fila_nome": str(r["fila_nome"]),
                        "caminho_pdf": caminho_pdf,
                        "pasta": pasta,
                        "tamanho_kb": round(int(r["tamanho_bytes"] or 0) / 1024, 1),
                        "baixado_em": str(r["baixado_em"]),
                        "concluido": bool(r["concluido"]),
                        "concluido_em": str(r["concluido_em"] or ""),
                        "total_paginas": int(r["total_paginas"]),
                        "pagina_inicio": int(r["pagina_inicio"]),
                        "pagina_fim": int(r["pagina_fim"]),
                        "recortado": bool(r["recortado"]),
                        "etiquetas": etiquetas,
                        "anotacao": str(r["anotacao"] or ""),
                        "tem_providencia": bool(caminho_prov and Path(caminho_prov).exists()),
                        "caminho_providencia": caminho_prov,
                        "gerado_em": str(r["gerado_em"] or ""),
                        "minuta_texto": str(r["minuta_texto"] or ""),
                        "alertas_triagem": alertas,
                    }
                )
            return resultado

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
            total_conc = conn.execute("SELECT COUNT(*) as c FROM processos_baixados WHERE COALESCE(concluido, 0) = 1").fetchone()["c"]
        return {
            "total_processos": total,
            "total_providencias": total_prov,
            "total_concluidos": total_conc,
            "total_em_aberto": max(0, total - total_conc),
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
