"""Agenda: tareas periódicas que se ejecutan en el hub. NUNCA despega el dron.

Tipos:
  comprobacion   orienta la cámara, captura, responde la pregunta (Claude si está activo) y avisa
  foto           captura y (opcional) envía al móvil
  timelapse      captura etiquetada para montar después un vídeo (timelapse_video)
  resumen        resumen de lo ocurrido en las últimas N horas, al móvil
  centinela      activa o desactiva el modo centinela
  recordatorio   aviso al móvil (p. ej. «es la hora de la patrulla»: el vuelo lo inicia una persona)
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
import json
from pathlib import Path
import re
import secrets
import threading
from typing import Callable

TYPES = ("comprobacion", "foto", "timelapse", "resumen", "centinela", "recordatorio")
DAY_NAMES = ["lun", "mar", "mie", "jue", "vie", "sab", "dom"]
DAY_SETS = {"diario": list(range(7)), "laborables": list(range(5)), "finde": [5, 6]}
CATCH_UP = timedelta(minutes=5)


def parse_days(value) -> list[int]:
    """'diario' | 'laborables' | 'finde' | ['lun','mie'] | 'lun,mie' → [0, 2]."""
    if isinstance(value, str):
        key = value.strip().lower()
        if key in DAY_SETS:
            return DAY_SETS[key]
        value = [v for v in re.split(r"[,\s]+", key) if v]
    days = []
    for item in value or []:
        name = str(item).strip().lower().replace("é", "e").replace("á", "a")[:3]
        if name not in DAY_NAMES:
            raise ValueError(f"Día desconocido '{item}'. Usa lun..dom, 'diario', 'laborables' o 'finde'.")
        days.append(DAY_NAMES.index(name))
    if not days:
        raise ValueError("Indica al menos un día.")
    return sorted(set(days))


@dataclass
class Task:
    id: str
    tipo: str
    hora: str
    dias: list[int]
    parametros: dict = field(default_factory=dict)
    descripcion: str = ""
    activa: bool = True
    ultima: str | None = None          # "YYYY-MM-DD HH:MM" de la última ejecución programada
    ultimo_resultado: dict | None = None

    def validate(self):
        if self.tipo not in TYPES:
            raise ValueError(f"tipo debe ser uno de: {', '.join(TYPES)}")
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", self.hora):
            raise ValueError("hora con formato HH:MM (24 h)")
        if not self.dias or any(d not in range(7) for d in self.dias):
            raise ValueError("días inválidos")

    def due(self, now: datetime) -> str | None:
        """Clave de ejecución si toca ahora (con margen de recuperación tras un reinicio)."""
        if not self.activa or now.weekday() not in self.dias:
            return None
        hour, minute = map(int, self.hora.split(":"))
        slot = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        key = slot.strftime("%Y-%m-%d %H:%M")
        if slot <= now < slot + CATCH_UP and self.ultima != key:
            return key
        return None

    def summary(self) -> dict:
        data = asdict(self)
        data["dias"] = "diario" if self.dias == DAY_SETS["diario"] else [DAY_NAMES[d] for d in self.dias]
        return data


class Scheduler:
    def __init__(self, path: Path, actions: dict[str, Callable[[dict], dict]], *,
                 now: Callable[[], datetime] = datetime.now, on_result: Callable[[Task, dict], None] | None = None):
        self.path = path
        self.actions = actions
        self.now = now
        self.on_result = on_result
        self.lock = threading.Lock()       # protege el fichero
        self.run_lock = threading.Lock()   # una tarea a la vez (gimbal y cámara son compartidos)
        self._stop = threading.Event()

    # -- persistencia ------------------------------------------------------
    def tasks(self) -> list[Task]:
        if not self.path.exists():
            return []
        return [Task(**t) for t in json.loads(self.path.read_text(encoding="utf-8"))]

    def _save(self, tasks: list[Task]):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps([asdict(t) for t in tasks], ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def add(self, tipo: str, hora: str, dias, parametros: dict | None = None, descripcion: str = "") -> Task:
        task = Task(f"t{secrets.token_hex(3)}", tipo, hora, parse_days(dias), parametros or {}, descripcion)
        task.validate()
        with self.lock:
            tasks = self.tasks()
            tasks.append(task)
            self._save(tasks)
        return task

    def remove(self, task_id: str) -> bool:
        with self.lock:
            tasks = self.tasks()
            kept = [t for t in tasks if t.id != task_id]
            self._save(kept)
            return len(kept) != len(tasks)

    def set_active(self, task_id: str, active: bool) -> Task:
        with self.lock:
            tasks = self.tasks()
            for task in tasks:
                if task.id == task_id:
                    task.activa = active
                    self._save(tasks)
                    return task
        raise KeyError(task_id)

    def _record(self, task_id: str, key: str | None, result: dict):
        with self.lock:
            tasks = self.tasks()
            for task in tasks:
                if task.id == task_id:
                    if key:
                        task.ultima = key
                    task.ultimo_resultado = {"fecha": self.now().isoformat(timespec="seconds"), **result}
            self._save(tasks)

    # -- ejecución ---------------------------------------------------------
    def run_task(self, task: Task, key: str | None = None) -> dict:
        action = self.actions.get(task.tipo)
        with self.run_lock:
            try:
                result = action(task.parametros) if action else {"ok": False, "error": "sin ejecutor"}
            except Exception as error:  # una tarea rota no tumba la agenda
                result = {"ok": False, "error": str(error)[:300]}
        self._record(task.id, key, result)
        if self.on_result:
            self.on_result(task, result)
        return result

    def run_now(self, task_id: str) -> dict:
        for task in self.tasks():
            if task.id == task_id:
                return self.run_task(task)
        raise KeyError(task_id)

    def tick(self) -> list[str]:
        """Ejecuta lo que toque ahora. Devuelve los ids ejecutados."""
        fired = []
        now = self.now()
        for task in self.tasks():
            key = task.due(now)
            if key:
                self._record(task.id, key, {"estado": "en_curso"})  # evita dobles ejecuciones
                self.run_task(task, key)
                fired.append(task.id)
        return fired

    def loop(self, interval: float = 15.0):
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                pass
            self._stop.wait(interval)

    def stop(self):
        self._stop.set()
