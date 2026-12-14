"""Configuración por variables de entorno. Valores por defecto seguros: sin vuelo real."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "si", "sí", "yes")


@dataclass(frozen=True)
class Settings:
    neo2_url: str
    data_dir: Path
    map_path: Path
    flight_enabled: bool
    simulate: bool
    min_battery_percent: float
    yaw_channel: int
    # Cómo se obtiene la confirmación humana de despegue cuando el cliente no soporta MCP elicitation:
    # "elicitation" (por defecto: sin elicitation no se despega) o "permiso_cliente" (se confía en
    # que el cliente, p. ej. Claude Code, pide permiso al humano en cada llamada a herramienta).
    confirm_mode: str = "elicitation"
    auto_analysis: bool = True       # analizar cada vuelo sin que nadie lo pida
    auto_video: bool = True          # grabar en la galería el vídeo de cada vuelo
    experimental_nav: bool = False   # saltos con traslación (perfil --translation-trial)

    @property
    def missions_dir(self) -> Path:
        return self.data_dir / "misiones"

    @property
    def photos_dir(self) -> Path:
        return self.data_dir / "fotos"

    @classmethod
    def from_env(cls) -> "Settings":
        data_dir = Path(os.environ.get("AI_DRONE_HOME", Path.home() / ".local/share/ai-drone-agent")).expanduser()
        return cls(
            neo2_url=os.environ.get("NEO2_URL", "http://127.0.0.1:8794"),
            data_dir=data_dir,
            map_path=Path(os.environ.get("AI_DRONE_MAP", data_dir / "casa.yaml")).expanduser(),
            # Los vuelos reales exigen activarlo explícitamente; si no, todo es dry-run.
            flight_enabled=_flag("AI_DRONE_FLIGHT_ENABLED"),
            simulate=_flag("AI_DRONE_SIMULATE"),
            min_battery_percent=float(os.environ.get("AI_DRONE_MIN_BATTERY", "40")),
            yaw_channel=int(os.environ.get("AI_DRONE_YAW_CHANNEL", "400")),
            auto_analysis=os.environ.get("AI_DRONE_AUTOANALISIS", "1") != "0",
            auto_video=os.environ.get("AI_DRONE_AUTOVIDEO", "1") != "0",
            experimental_nav=_flag("AI_DRONE_NAV_EXPERIMENTAL"),
            confirm_mode=("permiso_cliente" if os.environ.get("AI_DRONE_CONFIRMACION") == "permiso_cliente"
                          else "elicitation"),
        )
