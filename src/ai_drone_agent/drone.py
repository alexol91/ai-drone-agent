"""Enlace con el operador `flight-web` de dji-neo2-lan-client.

Todo pasa por `FlightOperatorClient`, el cliente oficial del repositorio de
referencia: ventanas de operador de un solo uso, token de página y conexión
fijada. Este módulo no reimplementa el protocolo DJI.

Regla de diseño: nunca se reintenta una mutación incierta (despegue, aterrizaje,
foto). Si la respuesta se pierde, se relee el estado y se informa.
"""
from __future__ import annotations

from dataclasses import dataclass
import threading
from typing import Any, Callable

from neo2_control.buffered_operator_client import BufferedFlightOperatorClient
from neo2_control.operator_client import FlightOperatorClient, OperatorError

ClientFactory = Callable[[], Any]


class DroneError(RuntimeError):
    """Error legible para el usuario final."""


REASONS_ES = {
    "operator_request_uncertain": "No hay respuesta de flight-web (¿está arrancado el servicio en el host Linux?).",
    "operator_page_token_unavailable": "flight-web responde pero no entrega su token; revisa la versión de neo2-control.",
    "session_already_open": "La sesión con el dron ya estaba abierta.",
    "ground_state_unconfirmed": "No se puede cerrar: falta confirmar que el dron está en el suelo y con motores parados.",
    "ground_confirmation_unavailable": "Aún no hay telemetría suficiente para confirmar el suelo.",
    "camera_not_ready": "La cámara todavía se está preparando.",
    "command_pending": "Hay otra orden de cámara en curso.",
    "camera_busy": "Para la grabación antes de hacer otra captura.",
    "operator_lease_invalid": "La autorización de vuelo caducó.",
    "drone_or_wifi_interface_already_owned": "Otra página o proceso controla el dron. Ciérralo primero.",
    "controller_owner_unavailable": "El proceso controlador no responde.",
    "operator_mutation_busy": "Hay otra orden en curso; espera a que termine.",
    "flight_recovery_required": "El controlador exige una recuperación tras un vuelo anterior incierto.",
    "landing_confirmation_unavailable": "El dron no ofrece ahora mismo confirmación de aterrizaje.",
    "reset_requires_confirmed_ground": "Para reiniciar el fallo hay que confirmar antes el suelo.",
    "pitch_requires_degrees": "El gimbal necesita un ángulo en grados.",
}


def explain(error: Exception) -> str:
    code = str(error)
    return f"{REASONS_ES.get(code, code)} [{code}]"


@dataclass(frozen=True)
class Frame:
    jpeg: bytes
    generation: str
    age_seconds: float
    yaw_deg: float | None = None
    altitude_m: float | None = None


def summarize(status: dict[str, Any]) -> dict[str, Any]:
    """Resumen compacto y estable del estado de flight-web para el modelo."""
    t = status.get("telemetry") or {}
    conn = status.get("connection") or {}
    camera = conn.get("camera") or {}
    video = conn.get("video") or {}
    program = (status.get("remote_control") or {}).get("program") or {}
    limits = status.get("limits") or {}
    landing = status.get("landing_confirmation") or {}
    recovery = status.get("recovery") or {}
    return {
        "estado": status.get("state"),
        "conectado": status.get("connected"),
        "simulado": bool(status.get("synthetic")),
        "posible_en_el_aire": status.get("possible_airborne"),
        "fallo": status.get("fault_reason"),
        "perfil": {
            "yaw_trial": status.get("yaw_trial"),
            "acquisition_trial": status.get("acquisition_trial"),
            "translation_trial": status.get("translation_trial"),
            "vertical_trial": status.get("vertical_trial"),
        },
        "telemetria": {
            "bateria_pct": t.get("battery_percent"),
            "altura_m": t.get("altitude_m"),
            "yaw_grados": t.get("yaw_deg"),
            "volando": t.get("flying"),
            "motores": t.get("motors_on"),
            "en_suelo": t.get("grounded"),
            "valida": t.get("valid"),
        },
        "video_en_directo": video.get("live"),
        "camara": {
            "lista": camera.get("ready"),
            "grabando": camera.get("recording"),
            "pitch_gimbal": camera.get("commanded_pitch"),
            "limites_pitch": camera.get("pitch_limits"),
        },
        "limites": {
            "vuelo_max_s": limits.get("maximum_flight_seconds"),
            "altura_max_m": limits.get("maximum_altitude_m"),
            "canal_max": limits.get("maximum_channel"),
            "bateria_min_pct": limits.get("minimum_battery_percent"),
        },
        "programa": {k: program.get(k) for k in ("phase", "reason", "step_index", "step_count")} if program else None,
        "aterrizaje": {"confirmacion_disponible": landing.get("available"), "necesaria": landing.get("needed")},
        "recuperacion_requerida": recovery.get("required"),
    }


class DroneLink:
    """Fachada fina y segura alrededor del cliente de operador."""

    def __init__(self, url: str, *, client_factory: ClientFactory | None = None,
                 mission_client_factory: ClientFactory | None = None):
        self.url = url
        self._factory = client_factory or (lambda: FlightOperatorClient(url, timeout=3.0))
        # Las misiones necesitan el cliente "buffered" de la referencia (el mismo que usa
        # `neo2ctl run-program`): añade los sellos de entrega que exige run_program_mission y
        # envía program_start/program_keepalive por /api/remote-flight, donde el controlador los admite.
        self._mission_factory = mission_client_factory or (
            client_factory if client_factory is not None else lambda: BufferedFlightOperatorClient(url))
        self._client = None
        self._lock = threading.RLock()

    # -- cliente ---------------------------------------------------------
    def new_client(self):
        """Cliente independiente (p. ej. para misiones o lectura de frames)."""
        try:
            return self._factory()
        except OperatorError as error:
            raise DroneError(explain(error)) from None

    def new_mission_client(self):
        try:
            return self._mission_factory()
        except OperatorError as error:
            raise DroneError(explain(error)) from None

    def client(self):
        with self._lock:
            if self._client is None:
                self._client = self.new_client()
            return self._client

    def _reset_client(self):
        with self._lock:
            self._client = None

    # -- lectura ---------------------------------------------------------
    def status(self) -> dict[str, Any]:
        try:
            return self.client().status()
        except OperatorError as error:
            self._reset_client()
            raise DroneError(explain(error)) from None

    def summary(self) -> dict[str, Any]:
        return summarize(self.status())

    def snapshot(self, client=None) -> Frame:
        """Lee el último frame del preview (solo lectura, sin mutar nada)."""
        client = client or self.new_client()
        try:
            status = client.status()
            if not (status.get("connection") or {}).get("video", {}).get("live"):
                raise DroneError("No hay vídeo en directo: conecta el dron y espera a que llegue la imagen.")
            client.pin_connection(status)
            frame = client.read_frame()
        except OperatorError as error:
            raise DroneError(explain(error)) from None
        t = status.get("telemetry") or {}
        return Frame(frame.data, frame.connection_generation, frame.encoded_age_seconds,
                     t.get("yaw_deg"), t.get("altitude_m"))

    # -- mutaciones (nunca se reintentan) ---------------------------------
    def _intent(self, action: str, parameters: dict | None = None) -> dict:
        try:
            return self.client().intent(action, parameters or {})
        except OperatorError as error:
            # El contexto fijado puede haber cambiado (nueva conexión): cliente nuevo
            # para la próxima orden, pero esta NO se repite.
            self._reset_client()
            raise DroneError(explain(error)) from None

    def _camera(self, action: str, parameters: dict | None = None) -> dict:
        try:
            client = self.client()
            client.pin_connection(client.status())
            return client.camera(action, parameters or {})
        except OperatorError as error:
            self._reset_client()
            raise DroneError(explain(error)) from None

    def connect(self) -> dict:
        state = self.status().get("state")
        if state != "disconnected":
            return {"ya_conectado": True, "estado": state}
        self._intent("open")
        self._reset_client()  # nueva generación de conexión
        return {"abriendo": True}

    def disconnect(self) -> dict:
        result = self._intent("close")
        self._reset_client()
        return result

    def reconnect(self) -> dict:
        result = self._intent("reconnect")
        self._reset_client()
        return result

    def gimbal_pitch(self, degrees: float) -> dict:
        return self._camera("pitch", {"degrees": degrees})

    def gimbal_recenter(self) -> dict:
        return self._camera("recenter")

    def photo(self) -> dict:
        return self._camera("photo")

    def record(self, start: bool) -> dict:
        return self._camera("record" if start else "stop_record")

    def land(self, *, force: bool = False) -> dict:
        # Cliente nuevo: si una misión tiene el suyo ocupado, el aterrizaje no espera.
        client = self.new_client()
        try:
            return client.intent("force_land" if force else "land", {})
        except OperatorError as error:
            raise DroneError(explain(error)) from None

    def confirm_landing(self) -> dict:
        prepared = self._intent("prepare", {"operation": "landing"})
        return self._intent("confirm_landing", {"confirmation_token": prepared["confirmation_token"]})

    def confirm_ground(self) -> dict:
        prepared = self._intent("prepare", {"operation": "ground"})
        result = self._intent("confirm_ground", {"confirmation_token": prepared["confirmation_token"]})
        # El intent nativo no devuelve `status`: se relee para saber si quedó un fallo que reiniciar.
        if self.status().get("state") == "fault":
            self._intent("reset")
        return result
