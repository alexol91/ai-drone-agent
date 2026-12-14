"""Misiones de alto nivel compiladas a programas de movimiento acotados.

El ejecutor real es `run_program_mission` de dji-neo2-lan-client: despega,
espera a que la altura se estabilice, ejecuta el programa en el proceso
dueño del control y aterriza siempre al terminar o fallar.

Mientras vuela, un hilo de solo lectura guarda el frame del preview en cada
pausa (`hold`). No se envían órdenes de cámara en vuelo: cualquier mutación
paralela consumiría una ventana de operador y podría invalidar el keepalive
de la misión, que entonces aterrizaría antes de tiempo.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import json
import math
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any, Callable

from neo2_control.motion_program import MotionProgram
from neo2_control.flight import trial_channels_allowed
from neo2_control.operator_client import OperatorError
from neo2_control.program_mission import run_program_mission

# Margen que exige run_program_mission: budget + 3 < min(25, vuelo_max * 0.9)
MISSION_CEILING_SECONDS = 25.0
SAFETY_MARGIN_SECONDS = 3.0
# Medido en el repo de referencia: 360° a canal 200 en <18 s. Escalado y con holgura.
SECONDS_PER_DEGREE_AT_200 = 18.0 / 360.0
ROTATION_TIMEOUT_SLACK = 1.3


class MissionRejected(ValueError):
    pass


def rotation_timeout(degrees: float, channel: int) -> float:
    seconds = degrees * SECONDS_PER_DEGREE_AT_200 * (200.0 / abs(channel)) * ROTATION_TIMEOUT_SLACK
    return round(min(25.0, max(2.0, seconds)), 1)


def budget_limit(status: dict[str, Any]) -> float:
    maximum_flight = (status.get("limits") or {}).get("maximum_flight_seconds") or 30.0
    return min(MISSION_CEILING_SECONDS, maximum_flight * 0.9) - SAFETY_MARGIN_SECONDS


def effective_yaw_channel(status: dict[str, Any], wanted: int) -> int:
    maximum = (status.get("limits") or {}).get("maximum_channel") or 200
    return max(40, min(int(wanted), int(maximum)))


def panorama_program(views: int, *, channel: int, hold_seconds: float = 1.2) -> dict:
    """`views` capturas repartidas en 360°: pausa, giro, pausa, giro…"""
    if not 1 <= views <= 12:
        raise MissionRejected("Las vistas de una panorámica van de 1 a 12.")
    steps: list[dict] = [{"kind": "hold", "seconds": hold_seconds}]
    if views > 1:
        degrees = round(360.0 / views, 1)
        for _ in range(views - 1):
            steps.append({"kind": "rotate", "degrees": degrees, "channel": channel,
                          "timeout_seconds": rotation_timeout(degrees, channel)})
            steps.append({"kind": "hold", "seconds": hold_seconds})
    return {"version": 1, "finish": "land", "steps": steps}


# Navegación experimental por saltos (perfil --translation-trial). Amplitudes y tiempos medidos en
# el repo de referencia: 600 durante 0,8 s ≈ 8 cm hacia delante. La distancia real NO se mide.
HOPS = {"corto": (400, 0.8), "medio": (600, 1.2), "largo": (600, 2.0)}


def hop_program(turn_degrees: float, advance: str, *, yaw_channel: int, max_channel: int = 600) -> dict:
    """Salto: mira (captura), gira, mira, avanza un poco, mira y aterriza donde quede.
    run_program_mission limita TODOS los canales al máximo del perfil: con --yaw-channel-limit 400
    el avance se recorta a 400 (para 600 hay que arrancar flight-web con --yaw-channel-limit 600)."""
    if advance not in HOPS:
        raise MissionRejected(f"avance debe ser uno de {', '.join(HOPS)}.")
    if not -180 <= turn_degrees <= 180:
        raise MissionRejected("giro entre -180 y 180 grados.")
    amplitude, seconds = HOPS[advance]
    amplitude = min(amplitude, max_channel)
    yaw_channel = min(yaw_channel, max_channel)
    steps: list[dict] = [{"kind": "hold", "seconds": 0.8}]
    if abs(turn_degrees) >= 5:
        channel = yaw_channel if turn_degrees > 0 else -yaw_channel
        steps.append({"kind": "rotate", "degrees": round(abs(turn_degrees), 1), "channel": channel,
                      "timeout_seconds": rotation_timeout(abs(turn_degrees), yaw_channel)})
        steps.append({"kind": "hold", "seconds": 0.8})
    steps.append({"kind": "translate", "seconds": seconds, "right": 0, "forward": amplitude, "up": 0})
    steps.append({"kind": "hold", "seconds": 1.2})
    return {"version": 1, "finish": "land", "steps": steps}


def hover_program(seconds: float) -> dict:
    """Despegue, estacionario y aterrizaje. Útil como primera prueba."""
    steps = []
    remaining = float(seconds)
    while remaining > 0.2:
        chunk = min(5.0, remaining)
        steps.append({"kind": "hold", "seconds": round(chunk, 1)})
        remaining -= chunk
    return {"version": 1, "finish": "land", "steps": steps or [{"kind": "hold", "seconds": 1.0}]}


def validate(program: dict, status: dict[str, Any]) -> MotionProgram:
    """Misma admisión que run_program_mission, pero antes de despegar y con mensajes claros."""
    try:
        parsed = MotionProgram.from_dict(program)
    except ValueError as error:
        raise MissionRejected(f"Programa inválido según neo2-control: {error}") from None
    limit = budget_limit(status)
    if parsed.budget_seconds > limit:
        raise MissionRejected(
            f"El programa dura {parsed.budget_seconds:.1f} s y el máximo por vuelo es {limit:.1f} s. "
            "Reduce vistas o divide la misión en varios vuelos.")
    maximum = (status.get("limits") or {}).get("maximum_channel")
    for step in parsed.steps:
        if maximum is not None and any(abs(v) > maximum for v in step.channels):
            raise MissionRejected(f"Un paso supera el canal máximo del perfil ({maximum}).")
        if status.get("yaw_trial") and not trial_channels_allowed(
                step.channels, translation_trial=status.get("translation_trial") is True):
            raise MissionRejected(
                "El perfil activo de flight-web solo permite giros (yaw). Para traslaciones arranca "
                "flight-web con --translation-trial (desplazamientos de centímetros, sin GPS).")
    return parsed


def fit_panorama(status: dict[str, Any], views: int, wanted_channel: int) -> tuple[dict, int, list[str]]:
    """Ajusta la panorámica al presupuesto del perfil reduciendo vistas si hace falta."""
    notes: list[str] = []
    channel = effective_yaw_channel(status, wanted_channel)
    if channel < wanted_channel:
        notes.append(f"Canal de giro limitado a {channel} por el perfil de flight-web "
                     f"(arráncalo con --yaw-channel-limit {wanted_channel} para girar más rápido).")
    for candidate in range(views, 0, -1):
        program = panorama_program(candidate, channel=channel)
        try:
            validate(program, status)
        except MissionRejected:
            continue
        if candidate < views:
            notes.append(f"Reducida de {views} a {candidate} vistas para caber en un vuelo.")
        return program, candidate, notes
    raise MissionRejected("Ni una sola vista cabe en el presupuesto de vuelo del perfil activo.")


def preflight_problems(status: dict[str, Any], min_battery: float) -> list[str]:
    t = status.get("telemetry") or {}
    video = ((status.get("connection") or {}).get("video") or {})
    problems = []
    if status.get("connected") is not True:
        problems.append("El dron no está conectado (usa conectar_dron).")
    if status.get("possible_airborne") is not False:
        problems.append("El controlador cree que el dron podría estar en el aire: confirma el suelo primero.")
    if status.get("state") not in ("ready", "not_ready"):
        problems.append(f"Estado del controlador no apto para despegar: {status.get('state')}.")
    if t.get("motors_on") is not False or t.get("flying") is not False:
        problems.append("La telemetría no confirma motores parados y dron en tierra.")
    if video.get("live") is not True:
        problems.append("No hay vídeo en directo (el supervisor lo exige para volar).")
    battery = t.get("battery_percent")
    if not isinstance(battery, (int, float)) or battery < min_battery:
        problems.append(f"Batería {battery}% por debajo del mínimo configurado ({min_battery:.0f}%).")
    if (status.get("recovery") or {}).get("required"):
        problems.append("Hay un incidente de vuelo previo pendiente de recuperación.")
    return problems


@dataclass
class MissionRecord:
    mission_id: str
    folder: Path
    kind: str
    station: str | None
    program: dict
    started_at: str
    dry_run: bool
    frames: list[dict] = field(default_factory=list)
    result: dict | None = None
    notes: list[str] = field(default_factory=list)

    def save(self):
        self.folder.mkdir(parents=True, exist_ok=True)
        data = {"mission_id": self.mission_id, "kind": self.kind, "station": self.station,
                "program": self.program, "started_at": self.started_at, "dry_run": self.dry_run,
                "frames": self.frames, "result": self.result, "notes": self.notes}
        (self.folder / "mision.json").write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def new_record(missions_dir: Path, kind: str, station: str | None, program: dict, dry_run: bool) -> MissionRecord:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    slug = re.sub(r"[^a-z0-9_-]+", "-", (station or kind).lower()).strip("-") or "mision"
    mission_id = f"{stamp}-{slug}-{secrets.token_hex(2)}"  # único aunque coincidan en el segundo
    return MissionRecord(mission_id, missions_dir / mission_id, kind, station, program,
                         datetime.now().isoformat(timespec="seconds"), dry_run)


class FrameRecorder(threading.Thread):
    """Guarda un frame por cada pausa del programa. Solo lectura (GET)."""

    def __init__(self, client, record: MissionRecord, program: dict, *, settle_seconds: float = 0.5,
                 poll: float = 0.2, clock: Callable[[], float] = time.monotonic):
        super().__init__(daemon=True, name="frame-recorder")
        self.client, self.record, self.program = client, record, program
        self.settle, self.poll, self.clock = settle_seconds, poll, clock
        self.stop_event = threading.Event()
        self.captured: set[int] = set()
        self.errors: list[str] = []

    def run(self):
        steps = self.program["steps"]
        pinned = False
        while not self.stop_event.is_set():
            try:
                status = self.client.status()
                if not pinned:
                    self.client.pin_connection(status)
                    pinned = True
                program = (status.get("remote_control") or {}).get("program") or {}
                index = program.get("step_index")
                started = program.get("step_started_at")
                if (program.get("phase") == "running" and isinstance(index, int)
                        and 0 <= index < len(steps) and steps[index]["kind"] == "hold"
                        and index not in self.captured and isinstance(started, (int, float))
                        and self.clock() - started >= self.settle):
                    frame = self.client.read_frame()
                    t = status.get("telemetry") or {}
                    self._store(index, frame.data, t.get("yaw_deg"), t.get("altitude_m"), frame.encoded_age_seconds)
            except (OperatorError, ValueError, OSError) as error:
                if len(self.errors) < 20:
                    self.errors.append(str(error))
            self.stop_event.wait(self.poll)

    def _store(self, index, data, yaw, altitude, age):
        self.captured.add(index)
        number = len(self.record.frames) + 1
        path = self.record.folder / f"vista-{number:02d}.jpg"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        self.record.frames.append({"archivo": path.name, "paso": index, "yaw_grados": yaw,
                                   "altura_m": altitude, "antiguedad_frame_s": age})

    def stop(self):
        self.stop_event.set()


def execute(mission_client_factory: Callable[[], Any], reader_factory: Callable[[], Any], record: MissionRecord,
            *, operator_confirmed: bool) -> MissionRecord:
    """Vuelo real: run_program_mission con el cliente de misión + grabador de frames (solo lectura)."""
    mission_client = mission_client_factory()
    recorder = FrameRecorder(reader_factory(), record, record.program)
    recorder.start()
    try:
        result = run_program_mission(mission_client, record.program, operator_confirmed_grounded=operator_confirmed)
    finally:
        recorder.stop()
        recorder.join(timeout=2)
    last = result.pop("last_status", {}) or {}
    record.result = {**result, "estado_final": last.get("state"),
                     "telemetria_final": {k: (last.get("telemetry") or {}).get(k)
                                          for k in ("altitude_m", "battery_percent", "flying", "motors_on")}}
    if recorder.errors:
        record.notes.append(f"Errores de captura (no afectan al vuelo): {recorder.errors[:5]}")
    record.save()
    return record
