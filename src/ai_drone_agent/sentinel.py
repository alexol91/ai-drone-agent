"""Modo centinela: el dron posado como cámara inteligente. Nunca despega ni manda órdenes.

Bucle: frame cada N s → comparación con la referencia → si el cambio persiste en
dos lecturas seguidas, evento (imagen marcada + clasificación opcional con
Claude) → aviso si es relevante → enfriamiento. La referencia se renueva sola
mientras no hay cambios, para adaptarse a la luz del día.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, time as dtime
import json
from pathlib import Path
import threading
import time
from typing import Callable

from . import vision
from .drone import DroneError
from .media import MediaLibrary
from .notify import Notifier


@dataclass
class SentinelConfig:
    intervalo_s: float = 3.0
    sensibilidad: float = 0.5
    horario: str | None = None          # "22:00-07:00"; None = siempre
    enfriamiento_s: float = 60.0
    clasificar_con_claude: bool = True  # solo si AI_DRONE_VISION=1
    avisar: bool = True
    nombre: str = "centinela"
    # Zonas que el centinela ignora: [[x0, y0, x1, y1], …] en fracciones 0..1 (p. ej. la tele).
    zonas_ignoradas: list = field(default_factory=list)

    def validate(self):
        self.zonas_ignoradas = [list(z) for z in vision.validate_zones(self.zonas_ignoradas)]
        if not 1.0 <= self.intervalo_s <= 300:
            raise ValueError("intervalo_s entre 1 y 300")
        if not 0 <= self.sensibilidad <= 1:
            raise ValueError("sensibilidad entre 0 y 1")
        if self.horario:
            parse_window(self.horario)


def parse_window(text: str) -> tuple[dtime, dtime]:
    try:
        start, end = (dtime.fromisoformat(part.strip()) for part in text.split("-"))
    except ValueError:
        raise ValueError("horario con formato HH:MM-HH:MM, p. ej. 22:00-07:00") from None
    return start, end


def in_window(text: str | None, now: datetime) -> bool:
    if not text:
        return True
    start, end = parse_window(text)
    current = now.time()
    return start <= current < end if start <= end else (current >= start or current < end)


@dataclass
class SentinelEvent:
    id: str
    fecha: str
    puntuacion: float
    tipo: str
    relevante: bool
    resumen: str
    media_id: str | None
    avisos: dict = field(default_factory=dict)


class EventLog:
    def __init__(self, path: Path):
        self.path = path

    def add(self, event: SentinelEvent):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(asdict(event), ensure_ascii=False) + "\n")

    def update(self, event_id: str, **fields):
        """Añade datos a un evento ya emitido (p. ej. su vídeo) sin reescribir el fichero."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as stream:
            stream.write(json.dumps({"id": event_id, "_actualizacion": True, **fields}, ensure_ascii=False) + "\n")

    def recent(self, limit: int = 20, since: str | None = None) -> list[dict]:
        if not self.path.exists():
            return []
        merged: dict[str, dict] = {}
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            item = json.loads(line)
            if item.pop("_actualizacion", False):
                if item["id"] in merged:
                    merged[item["id"]].update(item)
                continue
            merged[item["id"]] = item
        items = list(merged.values())
        if since:
            items = [i for i in items if i["fecha"] >= since]
        return items[-limit:][::-1]


class Sentinel:
    def __init__(self, get_frame: Callable[[], bytes], get_status: Callable[[], dict], media: MediaLibrary,
                 events: EventLog, notifier: Notifier, *, classify=vision.classify_change,
                 clip_maker: Callable[[str], dict | None] | None = None,
                 now: Callable[[], datetime] = datetime.now, sleep: Callable[[float], None] | None = None):
        self.clip_maker = clip_maker  # vídeo del evento (antes + después), en segundo plano
        self.get_frame, self.get_status = get_frame, get_status
        self.media, self.events, self.notifier, self.classify = media, events, notifier, classify
        self.now = now
        self._stop = threading.Event()
        self.sleep = sleep or (lambda s: self._stop.wait(s))
        self.config: SentinelConfig | None = None
        self.thread: threading.Thread | None = None
        self.state = "parado"
        self.detail = ""
        self.stats = {"frames": 0, "eventos": 0, "avisos": 0, "desde": None}
        self._reference: bytes | None = None
        self._pending: bytes | None = None
        self._last_event = 0.0

    # -- control ----------------------------------------------------------
    def start(self, config: SentinelConfig) -> dict:
        config.validate()
        if self.thread and self.thread.is_alive():
            self.config = config  # reconfiguración en caliente
            return self.status()
        self.config = config
        self._stop.clear()
        self._reference = self._pending = None
        self.stats = {"frames": 0, "eventos": 0, "avisos": 0, "desde": self.now().isoformat(timespec="seconds")}
        self.thread = threading.Thread(target=self._run, daemon=True, name="sentinel")
        self.thread.start()
        self.state = "vigilando"
        return self.status()

    def stop(self) -> dict:
        self._stop.set()
        if self.thread:
            self.thread.join(timeout=5)
        self.state = "parado"
        return self.status()

    def status(self) -> dict:
        return {"estado": self.state, "detalle": self.detail,
                "config": asdict(self.config) if self.config else None, "estadisticas": self.stats}

    # -- bucle -------------------------------------------------------------
    def _run(self):
        while not self._stop.is_set():
            try:
                self.step()
            except Exception as error:  # el centinela no debe morir por un fallo puntual
                self.state, self.detail = "error_reintentando", str(error)[:200]
            self.sleep(self.config.intervalo_s)

    def step(self):
        cfg = self.config
        if not in_window(cfg.horario, self.now()):
            self.state, self.detail = "fuera_de_horario", cfg.horario or ""
            self._reference = None
            return
        status = self.get_status()
        telemetry = status.get("telemetry") or {}
        if telemetry.get("flying") or telemetry.get("motors_on"):
            self.state, self.detail = "pausado_en_vuelo", "El centinela no actúa con el dron volando."
            self._reference = None
            return
        try:
            frame = self.get_frame()
        except DroneError as error:
            self.state, self.detail = "sin_imagen", str(error)[:200]
            return
        self.state, self.detail = "vigilando", ""
        self.stats["frames"] += 1
        if self._reference is None:
            self._reference = frame
            return
        result = vision.compare(self._reference, frame, sensitivity=cfg.sensibilidad, ignore=cfg.zonas_ignoradas)
        if not result.changed:
            self._pending = None
            if self.stats["frames"] % 20 == 0:
                self._reference = frame  # deriva lenta de luz
            return
        if self._pending is None:  # primera lectura con cambio: esperar confirmación
            self._pending = frame
            return
        confirm = vision.compare(self._reference, frame, sensitivity=cfg.sensibilidad, ignore=cfg.zonas_ignoradas)
        self._pending = None
        if not confirm.changed:
            return
        if time.monotonic() - self._last_event < cfg.enfriamiento_s:
            self._reference = frame
            return
        self._last_event = time.monotonic()
        self._emit(self._reference, frame, confirm)
        self._reference = frame

    def _emit(self, before: bytes, after: bytes, change: vision.ChangeResult):
        cfg = self.config
        classification = {"tipo": "cambio", "relevante": True, "resumen": "Cambio detectado en la imagen."}
        if cfg.clasificar_con_claude and vision.enabled():
            try:
                classification = self.classify(before, after)
            except vision.VisionUnavailable as error:
                classification["resumen"] += f" (sin clasificar: {error})"
        marked = vision.before_after(before, after, change.box)
        item = self.media.add_bytes("alerta", marked, ".jpg", descripcion=classification.get("resumen", ""),
                                    etiquetas=[cfg.nombre, str(classification.get("tipo", ""))],
                                    meta={"puntuacion": change.score, "zona": change.box})
        when = self.now()
        event = SentinelEvent(item.id, when.isoformat(timespec="seconds"), change.score,
                              str(classification.get("tipo", "cambio")), bool(classification.get("relevante", True)),
                              str(classification.get("resumen", ""))[:300], item.id)
        self.stats["eventos"] += 1
        if cfg.avisar and event.relevante:
            event.avisos = self.notifier.send(f"🛸 {cfg.nombre}: {event.tipo}",
                                              f"{event.resumen}\n{when:%d/%m %H:%M:%S}", marked,
                                              priority="high", extra={"evento": event.id})
            if any(str(v).startswith("ok") for v in event.avisos.values()):
                self.stats["avisos"] += 1
        self.events.add(event)
        if self.clip_maker is not None:
            def clip():
                try:
                    info = self.clip_maker(event.id)
                except Exception as error:
                    info = {"error": str(error)[:200]}
                if info:
                    self.events.update(event.id, video=info.get("id"), video_error=info.get("error"))
            threading.Thread(target=clip, daemon=True, name="event-clip").start()
