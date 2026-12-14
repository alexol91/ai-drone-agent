"""Diagnóstico de instalación: qué falla y cómo arreglarlo, sin tocar el dron."""
from __future__ import annotations

import importlib.util
import platform
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass

from .config import Settings
from .drone import DroneError, DroneLink


@dataclass
class Check:
    nombre: str
    ok: bool | None  # None = aviso / no aplica
    detalle: str
    arreglo: str = ""


def _run(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def run_checks(settings: Settings, drone: DroneLink, *, hub_client=None, interface: str | None = None) -> list[Check]:
    checks: list[Check] = []
    linux = platform.system() == "Linux"
    checks.append(Check("Sistema", True if linux or settings.simulate else False,
                        f"{platform.system()} {platform.machine()}, Python {sys.version.split()[0]}",
                        "" if linux or settings.simulate else "neo2-control necesita Linux (Raspberry Pi o PC)."))
    mode = "simulador" if settings.simulate else "vuelo real" if settings.flight_enabled else "dry-run"
    checks.append(Check("Modo", None, mode, "AI_DRONE_FLIGHT_ENABLED=1 para vuelos reales" if mode == "dry-run" else ""))
    if linux and not settings.simulate:
        bt = _run(["bluetoothctl", "show"])
        checks.append(Check("Bluetooth", "Powered: yes" in bt, "encendido" if "Powered: yes" in bt else "apagado o sin bluez",
                            "sudo apt install bluez && bluetoothctl power on"))
        if interface:
            exists = bool(_run(["ip", "link", "show", interface]))
            checks.append(Check("Wi-Fi dedicada", exists, interface, "Conecta el adaptador USB o corrige --interface"))
        nm = shutil.which("nmcli") is not None
        checks.append(Check("NetworkManager", nm, "nmcli disponible" if nm else "falta", "sudo apt install network-manager"))
    checks.append(Check("ffmpeg", shutil.which("ffmpeg") is not None, "para clips MP4",
                        "sudo apt install ffmpeg (sin él los clips se guardan como MJPEG)"))
    free = shutil.disk_usage(settings.data_dir if settings.data_dir.exists() else settings.data_dir.parent).free / 1e9
    checks.append(Check("Espacio en disco", free > 2, f"{free:.1f} GB libres en {settings.data_dir}", "Libera espacio o cambia AI_DRONE_HOME"))
    try:
        status = drone.status()
        summary = drone.summary()
        checks.append(Check("flight-web", True, f"responde en {settings.neo2_url}, estado {summary['estado']}"))
        t = summary["telemetria"]
        checks.append(Check("Conexión con el dron", bool(summary["conectado"]),
                            "conectado" if summary["conectado"] else "desconectado",
                            "Enciende el dron y pide «conecta el dron»"))
        if summary["conectado"]:
            battery = t.get("bateria_pct")
            checks.append(Check("Batería", battery is not None and battery >= settings.min_battery_percent,
                                f"{battery}%", f"Carga el dron (mínimo {settings.min_battery_percent:.0f}% para volar)"))
            checks.append(Check("Vídeo en directo", bool(summary["video_en_directo"]),
                                "llega imagen" if summary["video_en_directo"] else "sin imagen",
                                "Espera unos segundos o reconecta"))
        profile = summary["perfil"]
        checks.append(Check("Perfil de vuelo", None,
                            ", ".join(k for k, v in profile.items() if v) or "estándar",
                            "Recomendado: --yaw-trial --acquisition-trial --yaw-channel-limit 400"))
        if (status.get("recovery") or {}).get("required"):
            checks.append(Check("Incidente previo", False, "recuperación pendiente", "Revisa el dron y usa reconectar_dron"))
    except DroneError as error:
        checks.append(Check("flight-web", False, str(error), "systemctl --user start neo2-flight-web"))
    if hub_client is not None:
        try:
            hub_client.status()
            checks.append(Check("Hub (directo/centinela)", True, hub_client.url))
        except DroneError as error:
            checks.append(Check("Hub (directo/centinela)", False, str(error), "systemctl --user start ai-drone-hub"))
    from .notify import NotifyConfig
    from . import vision
    channels = NotifyConfig.from_env().channels
    checks.append(Check("Avisos", None, ", ".join(channels) or "ninguno configurado",
                        "" if channels else "Configura AI_DRONE_NTFY_URL o AI_DRONE_TELEGRAM_TOKEN/CHAT_ID"))
    has_sdk = importlib.util.find_spec("anthropic") is not None
    checks.append(Check("Visión con Claude (centinela)", None,
                        "activa" if vision.enabled() and has_sdk else "desactivada",
                        "" if vision.enabled() else "AI_DRONE_VISION=1 + credenciales de la API para clasificar eventos"))
    return checks


def as_text(checks: list[Check]) -> str:
    icon = {True: "✅", False: "❌", None: "ℹ️ "}
    lines = []
    for check in checks:
        line = f"{icon[check.ok]} {check.nombre}: {check.detalle}"
        if check.ok is False and check.arreglo:
            line += f"\n     → {check.arreglo}"
        lines.append(line)
    return "\n".join(lines)


def as_dicts(checks: list[Check]) -> list[dict]:
    return [asdict(c) for c in checks]
