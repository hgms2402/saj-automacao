"""Verificação de integridade da VPN FortiClient (vpn.tjal.jus.br) respeitando MFA/Token."""

from __future__ import annotations

import logging
import socket
import subprocess
import time
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class VPNStatus:
    conectada: bool
    adaptador_ativo: bool
    servidor_interno_acessivel: bool
    nome_adaptador: str
    detalhe: str


def verificar_adaptador_forticlient(padrao: str = "Fortinet SSL VPN") -> tuple[bool, str]:
    """Consulta os adaptadores de rede do Windows sem depender de pacotes externos."""
    ps_cmd = (
        f"Get-NetAdapter | Where-Object {{ $_.InterfaceDescription -like '*{padrao}*' }} "
        "| Select-Object Name, InterfaceDescription, Status | ConvertTo-Json -Compress"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        out = (proc.stdout or "").strip()
        if not out:
            return False, "Adaptador FortiClient não encontrado"
        import json

        data = json.loads(out)
        if isinstance(data, dict):
            data = [data]
        for item in data:
            status = str(item.get("Status", "")).lower()
            desc = str(item.get("InterfaceDescription", ""))
            if status == "up":
                return True, f"{item.get('Name', '')} ({desc})"
        return False, "Adaptador FortiClient desconectado"
    except Exception as exc:
        return False, f"Erro ao checar adaptador VPN: {exc}"


def testar_porta_tcp(host: str, porta: int, timeout: float = 3.0) -> bool:
    """Verifica se o servidor interno do SAJ responde via túnel VPN."""
    try:
        with socket.create_connection((host, int(porta)), timeout=timeout):
            return True
    except OSError:
        return False


def verificar_vpn(vpn_cfg: dict[str, Any]) -> VPNStatus:
    padrao = vpn_cfg.get("padrao_adaptador", "Fortinet SSL VPN")
    host = vpn_cfg.get("host_teste_interno", "172.17.3.147")
    porta = int(vpn_cfg.get("porta_teste_interno", 211))
    timeout = float(vpn_cfg.get("timeout_teste_segundos", 3.0))

    adaptador_ok, nome = verificar_adaptador_forticlient(padrao)
    tcp_ok = testar_porta_tcp(host, porta, timeout) if adaptador_ok else False

    conectada = adaptador_ok and tcp_ok
    if conectada:
        detalhe = f"VPN conectada ({nome}) e servidor SAJ {host}:{porta} acessível."
    elif adaptador_ok and not tcp_ok:
        detalhe = (
            f"Adaptador VPN ativo ({nome}), mas o servidor SAJ {host}:{porta} não respondeu "
            "(verifique se a sessão da VPN expirou)."
        )
    else:
        detalhe = (
            f"VPN FortiClient desconectada ({nome}). Conecte em {vpn_cfg.get('servidor', 'vpn.tjal.jus.br')} "
            "com seu usuário, senha e token adicional."
        )

    return VPNStatus(
        conectada=conectada,
        adaptador_ativo=adaptador_ok,
        servidor_interno_acessivel=tcp_ok,
        nome_adaptador=nome,
        detalhe=detalhe,
    )


def aguardar_vpn(vpn_cfg: dict[str, Any], max_espera_seg: int = 0) -> VPNStatus:
    """Verifica VPN; se configurada espera > 0, aguarda reconexão manual do token."""
    status = verificar_vpn(vpn_cfg)
    if status.conectada or max_espera_seg <= 0:
        return status

    logger.warning("%s Aguardando até %ds para reconexão manual da VPN...", status.detalhe, max_espera_seg)
    inicio = time.monotonic()
    while time.monotonic() - inicio < max_espera_seg:
        time.sleep(5)
        status = verificar_vpn(vpn_cfg)
        if status.conectada:
            logger.info("VPN reconectada com sucesso!")
            return status
    return status
