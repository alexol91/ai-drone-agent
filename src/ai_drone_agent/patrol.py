"""Patrulla encadenada: una ruta de estaciones con estado persistente.

El usuario solo mueve el dron y confirma; el sistema vuela, analiza, anota, avisa y avanza.
Persistir el estado permite retomar la patrulla si se cae la conexión o se reinicia el MCP.
Los saltos experimentales desde una estación se apuntan aquí para dar la «ubicación».
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
import json
from pathlib import Path


@dataclass
class PatrolState:
    ruta: str
    estaciones: list[str]
    indice: int = 0
    iniciada: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    misiones: list[str] = field(default_factory=list)
    hallazgos: list[dict] = field(default_factory=list)
    terminada: bool = False

    @property
    def actual(self) -> str | None:
        return self.estaciones[self.indice] if self.indice < len(self.estaciones) else None


@dataclass
class Whereabouts:
    """Última ubicación conocida: estación de despegue + saltos experimentales desde ella."""
    estacion: str | None = None
    fecha: str | None = None
    saltos: list[dict] = field(default_factory=list)


class PatrolStore:
    def __init__(self, data_dir: Path):
        self.path = data_dir / "patrulla.json"
        self.where_path = data_dir / "ubicacion.json"

    def load(self) -> PatrolState | None:
        if not self.path.exists():
            return None
        return PatrolState(**json.loads(self.path.read_text(encoding="utf-8")))

    def save(self, state: PatrolState):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(asdict(state), ensure_ascii=False, indent=2), encoding="utf-8")

    def clear(self):
        self.path.unlink(missing_ok=True)

    def where(self) -> Whereabouts:
        if not self.where_path.exists():
            return Whereabouts()
        return Whereabouts(**json.loads(self.where_path.read_text(encoding="utf-8")))

    def at_station(self, station: str | None):
        self._save_where(Whereabouts(station, datetime.now().isoformat(timespec="seconds"), []))

    def add_hop(self, hop: dict):
        where = self.where()
        where.saltos.append(hop)
        where.fecha = datetime.now().isoformat(timespec="seconds")
        self._save_where(where)

    def _save_where(self, where: Whereabouts):
        self.where_path.parent.mkdir(parents=True, exist_ok=True)
        self.where_path.write_text(json.dumps(asdict(where), ensure_ascii=False, indent=2), encoding="utf-8")
