"""Mapa semántico de la casa: estaciones, rutas y memoria de observaciones.

El Neo 2 no tiene posicionamiento interior utilizable por este protocolo, así
que "conocer la casa" significa: una lista de estaciones (puntos de despegue
conocidos), lo que el dron ve desde cada una y lo que Claude ha anotado al
mirar sus imágenes. Las rutas encadenan estaciones; entre una y otra el dron
se recoloca a mano.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
import re
import shutil
import threading
from importlib.resources import files
from typing import Any

import yaml

SLUG = re.compile(r"^[a-z0-9_]{1,48}$")


class MapError(ValueError):
    pass


class HomeMap:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(files("ai_drone_agent").joinpath("assets/casa.example.yaml"), path)

    def load(self) -> dict[str, Any]:
        data = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
        data.setdefault("casa", {})
        data.setdefault("estaciones", {})
        data.setdefault("rutas", {})
        data.setdefault("plantas", {})
        return data

    def _save(self, data: dict[str, Any]):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
        tmp.replace(self.path)

    def station(self, name: str) -> dict[str, Any]:
        stations = self.load()["estaciones"]
        if name not in stations:
            raise MapError(f"No existe la estación '{name}'. Disponibles: {', '.join(stations) or 'ninguna'}.")
        return stations[name]

    def upsert_station(self, name: str, *, planta: str, donde_colocar: str, descripcion: str = "",
                       vistas: int = 4, pitch_gimbal: float = 0.0, exterior: bool = False) -> dict:
        if not SLUG.match(name):
            raise MapError("El nombre de estación debe ser minúsculas, números y _ (p. ej. 'salon').")
        if not -30 <= pitch_gimbal <= 0:
            raise MapError("El gimbal del Neo 2 va de -30° (abajo) a 0° (horizonte).")
        with self.lock:
            data = self.load()
            previous = data["estaciones"].get(name, {})
            data["estaciones"][name] = {
                "planta": planta, "descripcion": descripcion, "donde_colocar": donde_colocar,
                "exterior": exterior,
                "mision": {"tipo": "panoramica", "vistas": int(vistas), "pitch_gimbal": pitch_gimbal},
                "observaciones": previous.get("observaciones", []),
                **({"plano_xy": previous["plano_xy"]} if previous.get("plano_xy") else {}),
            }
            self._save(data)
            return data["estaciones"][name]

    def add_observation(self, name: str, text: str, mission_id: str | None = None) -> dict:
        text = text.strip()
        if not text:
            raise MapError("La observación está vacía.")
        with self.lock:
            data = self.load()
            if name not in data["estaciones"]:
                raise MapError(f"No existe la estación '{name}'.")
            entry = {"fecha": datetime.now().isoformat(timespec="minutes"), "texto": text[:2000]}
            if mission_id:
                entry["mision"] = mission_id
            observations = data["estaciones"][name].setdefault("observaciones", [])
            observations.append(entry)
            del observations[:-30]  # memoria acotada por estación
            self._save(data)
            return entry

    def set_route(self, name: str, stations: list[str]) -> list[str]:
        if not SLUG.match(name):
            raise MapError("Nombre de ruta inválido (minúsculas, números y _).")
        with self.lock:
            data = self.load()
            missing = [s for s in stations if s not in data["estaciones"]]
            if missing:
                raise MapError(f"Estaciones inexistentes: {', '.join(missing)}.")
            data["rutas"][name] = list(stations)
            self._save(data)
            return data["rutas"][name]

    # -- comprobaciones con nombre (en tierra, sin volar) ---------------------
    def save_check(self, name: str, *, estacion: str | None, pregunta: str, pitch_gimbal: float = 0.0,
                   instrucciones: str = "") -> dict:
        if not SLUG.match(name):
            raise MapError("Nombre de comprobación inválido (minúsculas, números y _).")
        if not -30 <= pitch_gimbal <= 0:
            raise MapError("pitch_gimbal entre -30 y 0.")
        with self.lock:
            data = self.load()
            if estacion and estacion not in data["estaciones"]:
                raise MapError(f"No existe la estación '{estacion}'.")
            checks = data.setdefault("comprobaciones", {})
            previous = checks.get(name, {})
            checks[name] = {"estacion": estacion, "pregunta": pregunta.strip(), "pitch_gimbal": pitch_gimbal,
                            "instrucciones": instrucciones.strip(), "historial": previous.get("historial", [])}
            self._save(data)
            return checks[name]

    def check(self, name: str) -> dict:
        checks = self.load().get("comprobaciones", {})
        if name not in checks:
            raise MapError(f"No existe la comprobación '{name}'. Disponibles: {', '.join(checks) or 'ninguna'}.")
        return checks[name]

    def record_check_answer(self, name: str, answer: str, media_id: str | None) -> dict:
        with self.lock:
            data = self.load()
            entry = {"fecha": datetime.now().isoformat(timespec="minutes"), "respuesta": answer.strip()[:1000],
                     "medio": media_id}
            history = data["comprobaciones"][name].setdefault("historial", [])
            history.append(entry)
            del history[:-20]
            self._save(data)
            return entry

    def search(self, text: str) -> list[dict]:
        """Búsqueda en la memoria: observaciones, descripciones y respuestas de comprobaciones."""
        needle = text.lower().strip()
        if not needle:
            raise MapError("Texto de búsqueda vacío.")
        data = self.load()
        hits = []
        for name, info in data["estaciones"].items():
            if needle in (info.get("descripcion") or "").lower():
                hits.append({"estacion": name, "fuente": "descripcion", "texto": info["descripcion"]})
            for obs in info.get("observaciones", []):
                if needle in obs.get("texto", "").lower():
                    hits.append({"estacion": name, "fuente": "observacion", "fecha": obs.get("fecha"),
                                 "texto": obs["texto"], "mision": obs.get("mision")})
        for name, check in data.get("comprobaciones", {}).items():
            for answer in check.get("historial", []):
                if needle in answer.get("respuesta", "").lower():
                    hits.append({"comprobacion": name, "fuente": "comprobacion", "fecha": answer.get("fecha"),
                                 "texto": answer["respuesta"]})
        return sorted(hits, key=lambda h: h.get("fecha") or "", reverse=True)

    # -- plantas y planos ----------------------------------------------------
    def floors(self) -> dict[str, dict]:
        return self.load()["plantas"]

    def plan_path(self, floor: str, kind: str = "plano") -> Path:
        """Ruta del plano de una planta. kind: 'plano' (arquitectura) o 'mapa_robot' (Roborock)."""
        floors = self.floors()
        if floor not in floors:
            raise MapError(f"No existe la planta '{floor}'. Plantas: {', '.join(floors) or 'ninguna'}.")
        info = floors[floor]
        relative = info.get(kind) or info.get("plano") or info.get("mapa_robot")
        if not relative:
            raise MapError(f"La planta '{floor}' no tiene imagen de plano.")
        path = Path(relative).expanduser()
        path = path if path.is_absolute() else (self.path.parent / path)
        if not path.exists():
            raise MapError(f"No encuentro el plano {path}.")
        return path

    def set_floor(self, floor: str, *, nombre: str, plano: str | None = None, mapa_robot: str | None = None,
                  notas: str = "") -> dict:
        if not SLUG.match(floor):
            raise MapError("Identificador de planta inválido (minúsculas, números y _).")
        with self.lock:
            data = self.load()
            current = data["plantas"].get(floor, {})
            current.update({"nombre": nombre, **({"plano": plano} if plano else {}),
                            **({"mapa_robot": mapa_robot} if mapa_robot else {}), **({"notas": notas} if notas else {})})
            data["plantas"][floor] = current
            self._save(data)
            return current

    def place_station(self, name: str, xy: list[float]) -> dict:
        with self.lock:
            data = self.load()
            if name not in data["estaciones"]:
                raise MapError(f"No existe la estación '{name}'.")
            data["estaciones"][name]["plano_xy"] = xy
            self._save(data)
            return data["estaciones"][name]

    def rename_station(self, old: str, new: str) -> dict:
        if not SLUG.match(new):
            raise MapError("Nombre nuevo inválido (minúsculas, números y _).")
        with self.lock:
            data = self.load()
            if old not in data["estaciones"]:
                raise MapError(f"No existe la estación '{old}'.")
            if new in data["estaciones"]:
                raise MapError(f"Ya existe una estación '{new}'.")
            data["estaciones"] = {(new if k == old else k): v for k, v in data["estaciones"].items()}
            for route, stations in data["rutas"].items():
                data["rutas"][route] = [new if s == old else s for s in stations]
            for check in (data.get("comprobaciones") or {}).values():
                if check.get("estacion") == old:
                    check["estacion"] = new
            self._save(data)
            return {"antes": old, "ahora": new}

    def route(self, name: str) -> list[dict[str, Any]]:
        data = self.load()
        if name not in data["rutas"]:
            raise MapError(f"No existe la ruta '{name}'. Disponibles: {', '.join(data['rutas']) or 'ninguna'}.")
        plan = []
        for index, station in enumerate(data["rutas"][name], start=1):
            info = data["estaciones"].get(station, {})
            plan.append({"orden": index, "estacion": station, "planta": info.get("planta"),
                         "plano_xy": info.get("plano_xy"),
                         "donde_colocar": info.get("donde_colocar"), "exterior": info.get("exterior", False),
                         "mision": info.get("mision"),
                         "ultima_observacion": (info.get("observaciones") or [{}])[-1].get("texto")})
        return plan
