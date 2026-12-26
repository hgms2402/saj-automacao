"""Notificações locais (Windows Toast) e webhook opcional (Discord/Telegram/Teams)."""

from __future__ import annotations

import json
import logging
import subprocess
import urllib.request
from typing import Any

logger = logging.getLogger(__name__)


def notificar(titulo: str, mensagem: str, cfg_notif: dict[str, Any]) -> None:
    if cfg_notif.get("windows_toast", True):
        _enviar_toast_windows(titulo, mensagem)

    webhook = (cfg_notif.get("webhook_url") or "").strip()
    if webhook:
        _enviar_webhook(webhook, titulo, mensagem)


def _enviar_toast_windows(titulo: str, mensagem: str) -> None:
    t = titulo.replace("'", "''")
    m = mensagem.replace("'", "''")
    ps = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null;"
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null;"
        f"$xml = New-Object Windows.Data.Xml.Dom.XmlDocument;"
        f"$xml.LoadXml('<toast><visual><binding template=\"ToastText02\"><text id=\"1\">{t}</text><text id=\"2\">{m}</text></binding></visual></toast>');"
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml);"
        "$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Windows PowerShell');"
        "$notifier.Show($toast);"
    )
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True,
            timeout=8,
            check=False,
        )
    except Exception as exc:
        logger.debug("Falha ao enviar toast Windows: %s", exc)


def _enviar_webhook(url: str, titulo: str, mensagem: str) -> None:
    payload = json.dumps({"content": f"**{titulo}**\n{mensagem}", "text": f"{titulo}: {mensagem}"}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "SAJ-Automacao/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10):
            pass
    except Exception as exc:
        logger.warning("Falha ao enviar webhook: %s", exc)
