"""Dron simulado para probar el servidor MCP sin hardware (AI_DRONE_SIMULATE=1).

Imita la forma de las respuestas de flight-web lo justo para ejercitar las
herramientas. No modela física ni el supervisor real; nada de lo que ocurre
aquí demuestra que un vuelo real vaya a funcionar.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from importlib.resources import files
import io
import os
import secrets
import threading
import time

from neo2_control.operator_client import OperatorError

from .missions import MissionRecord

FRAME = files("ai_drone_agent").joinpath("assets/sim_frame.jpg").read_bytes()


_SCENES: dict[str, "object"] = {}


def _scene(name: str):
    """Habitación sintética determinista por estación: panorama de 360° (2560×360) con muebles."""
    if name not in _SCENES:
        import random
        from PIL import Image, ImageDraw
        rnd = random.Random(name)
        image = Image.new("RGB", (2560, 360), tuple(rnd.randint(150, 225) for _ in range(3)))
        draw = ImageDraw.Draw(image)
        draw.rectangle([0, 250, 2560, 360], fill=tuple(rnd.randint(60, 140) for _ in range(3)))
        for _ in range(140):
            x, y = rnd.randint(0, 2560), rnd.randint(20, 300)
            w, h = rnd.randint(25, 160), rnd.randint(20, 140)
            color = tuple(rnd.randint(0, 255) for _ in range(3))
            (draw.rectangle if rnd.random() < 0.6 else draw.ellipse)([x, y, x + w, y + h], fill=color, outline=(0, 0, 0))
        draw.text((10, 10), f"[simulador] {name}", fill=(255, 255, 255))
        _SCENES[name] = image
    return _SCENES[name]


def render_frame(world: "SimWorld") -> bytes:
    """Frame sintético vivo: hora, yaw y pitch; con AI_DRONE_SIM_EVENTS=1 aparece a ratos
    un «intruso» (rectángulo) para demostrar el centinela."""
    from PIL import Image, ImageDraw
    if world.scene:
        offset = int(((world.yaw + 180) % 360) / 360 * (2560 - 640))  # girar = desplazar la vista
        image = _scene(world.scene).crop((offset, 0, offset + 640, 360)).copy()
        draw = ImageDraw.Draw(image)
        if world.pitch:
            draw.rectangle([0, int(250 + world.pitch * 6), 640, 360], fill=(70, 110, 70))
    else:
        image = Image.open(io.BytesIO(FRAME)).convert("RGB")
        draw = ImageDraw.Draw(image)
        horizon = int(240 + world.pitch * 6)  # mirar abajo (pitch negativo) sube el horizonte
        draw.rectangle([0, horizon, 640, 360], fill=(60, 120, 60))
    draw.text((20, 300), f"{datetime.now():%H:%M:%S}  yaw {world.yaw:+.0f}  pitch {world.pitch:+.0f}",
              fill=(255, 255, 255))
    if os.environ.get("AI_DRONE_SIM_EVENTS") == "1" and int(time.time()) % 40 >= 30:
        draw.rectangle([380, 120, 470, 330], fill=(200, 60, 40))
        draw.ellipse([395, 80, 455, 140], fill=(230, 180, 150))
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=75)
    return out.getvalue()


@dataclass
class _SimFrame:
    data: bytes
    connection_generation: str
    encoded_age_seconds: float
    frame_id: str = "sim"


def _translation_profile() -> bool:
    """AI_DRONE_SIM_PERFIL=traslacion imita flight-web con --translation-trial (saltos)."""
    return os.environ.get("AI_DRONE_SIM_PERFIL") == "traslacion"


class SimWorld:
    def __init__(self):
        self.lock = threading.Lock()
        self.epoch = secrets.token_hex(24)
        self.generation = None
        self.state = "disconnected"
        self.yaw = 0.0
        self.altitude = 0.0
        self.battery = 87.0
        self.pitch = 0.0
        self.recording = False
        self.photos = 0
        self.possible_airborne = False
        self.scene: str | None = None  # estación donde «está» el dron simulado (para reconocer lugares)

    def status(self) -> dict:
        with self.lock:
            connected = self.state != "disconnected"
            flying = self.altitude > 0
            return {
                "mode": "flight", "state": self.state, "synthetic": True, "connected": connected,
                "possible_airborne": self.possible_airborne if connected else False,
                "yaw_trial": True, "acquisition_trial": not _translation_profile(),
                "translation_trial": _translation_profile(), "vertical_trial": False,
                "fault_reason": None, "now": time.monotonic(),
                "limits": {"maximum_flight_seconds": 30.0 if _translation_profile() else 60.0,
                           "maximum_altitude_m": 1.5 if _translation_profile() else 1.8,
                           "maximum_channel": 600 if _translation_profile() else 400,
                           "minimum_battery_percent": 20.0},
                "telemetry": None if not connected else {
                    "battery_percent": self.battery, "altitude_m": self.altitude, "yaw_deg": self.yaw,
                    "flying": flying, "motors_on": flying, "grounded": not flying, "valid": True,
                    "position_valid": False, "distance_m": None},
                "connection": {"generation": self.generation, "video": {"live": connected},
                               "camera": {"ready": connected, "recording": self.recording,
                                          "commanded_pitch": self.pitch,
                                          "pitch_limits": {"minimum": -30, "maximum": 0}}},
                "controller_owner": {"epoch": self.epoch},
                "landing_confirmation": {"available": False, "needed": None},
                "recovery": {"required": False},
            }


WORLD = SimWorld()


class SimClient:
    """Mismo contrato que FlightOperatorClient en lo que usa este proyecto."""

    def __init__(self, world: SimWorld = WORLD):
        self.world = world
        self._pinned = None

    def status(self):
        return self.world.status()

    def pin_connection(self, status):
        generation = (status.get("connection") or {}).get("generation")
        if generation is None:
            raise OperatorError("operator_connection_identity_unavailable")
        if self._pinned and self._pinned != generation:
            raise OperatorError("operator_request_generation_changed")
        self._pinned = generation

    def read_frame(self):
        if self.world.state == "disconnected":
            raise OperatorError("frame_unavailable")
        return _SimFrame(render_frame(self.world), self.world.generation, 0.1)

    def intent(self, action, parameters=None):
        w = self.world
        with w.lock:
            if action == "open":
                if w.state != "disconnected":
                    raise OperatorError("session_already_open")
                w.state, w.generation = "ready", secrets.token_hex(12)
            elif action == "close":
                if w.altitude > 0:
                    raise OperatorError("ground_state_unconfirmed")
                w.state, w.generation = "disconnected", None
            elif action == "reconnect":
                w.generation = secrets.token_hex(12)
            elif action in ("land", "force_land"):
                w.altitude = 0.0
                w.state = "ready"
            elif action == "prepare":
                return {"confirmation_token": secrets.token_hex(8)}
            elif action in ("confirm_ground", "confirm_landing", "reset"):
                w.possible_airborne = False
                w.state = "ready"
            else:
                raise OperatorError("invalid_intent")
        return {"accepted": True, "status": w.status()}

    def camera(self, action, parameters=None):
        w = self.world
        with w.lock:
            if w.state == "disconnected":
                raise OperatorError("camera_not_ready")
            if action == "pitch":
                w.pitch = float(parameters["degrees"])
            elif action == "recenter":
                w.pitch = 0.0
            elif action == "photo":
                w.photos += 1
            elif action == "record":
                w.recording = True
            elif action == "stop_record":
                w.recording = False
        return {"accepted": True}


def simulate_execute(record: MissionRecord, *, operator_confirmed: bool, world: SimWorld = WORLD,
                     speed: float = 0.0) -> MissionRecord:
    """Recorre el programa sin física: guarda un frame sintético por pausa."""
    if not operator_confirmed:
        raise ValueError("operator_readiness_required")
    with world.lock:
        world.altitude, world.state, world.possible_airborne = 1.0, "flying", True
        if record.station:
            world.scene = record.station
    for index, step in enumerate(record.program["steps"]):
        if step["kind"] == "rotate":
            with world.lock:
                world.yaw = ((world.yaw + step["degrees"] + 180) % 360) - 180
        elif step["kind"] == "hold":
            path = record.folder / f"vista-{len(record.frames) + 1:02d}.jpg"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(render_frame(world))
            record.frames.append({"archivo": path.name, "paso": index, "yaw_grados": round(world.yaw, 1),
                                  "altura_m": world.altitude, "antiguedad_frame_s": 0.1})
        if speed:
            time.sleep(min(step.get("seconds", step.get("timeout_seconds", 1)), 5) * speed)
    with world.lock:
        world.altitude, world.state = 0.0, "ready"
        world.battery = max(0.0, world.battery - 4.0)
    record.result = {"failure": None, "motion_complete": True, "land_requested": True,
                     "needs_landing_confirmation": False, "needs_operator_ground_confirmation": True,
                     "estado_final": "ready", "simulado": True}
    record.save()
    return record
