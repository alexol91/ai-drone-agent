"""Prueba guiada de hardware SIN VUELO: `ai-drone prueba`.

Recorre conexión, telemetría, vídeo, captura, gimbal, cadencia del preview y la
validación de una panorámica contra el perfil real, y deja un informe HTML. Es
el paso previo obligatorio antes del primer despegue con este proyecto.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import io
import json
import time
from typing import Callable

from . import doctor, missions, report, vision
from .config import Settings
from .drone import DroneError, DroneLink
from .media import MediaLibrary


@dataclass
class Step:
    nombre: str
    ok: bool | None = None
    detalle: str = ""
    aviso: bool = False  # ni verde ni rojo: no bloquea el vuelo pero hay que leerlo
    imagen: bytes | None = field(default=None, repr=False)
    segundos: float = 0.0


class HardwareTest:
    def __init__(self, settings: Settings, drone: DroneLink, *, ask: Callable[[str], str] = input,
                 say: Callable[[str], None] = print, sleep: Callable[[float], None] = time.sleep,
                 hub_client=None, connect_timeout: float = 90.0):
        self.settings, self.drone = settings, drone
        self.ask, self.say, self.sleep = ask, say, sleep
        self.hub = hub_client
        self.connect_timeout = connect_timeout
        self.steps: list[Step] = []

    def _run(self, name: str, action: Callable[[Step], None]) -> Step:
        step = Step(name)
        self.say(f"\n▶ {name}…")
        started = time.monotonic()
        try:
            action(step)
            if step.ok is None and not step.aviso:
                step.ok = True
        except DroneError as error:
            step.ok, step.detalle = False, str(error)
        except Exception as error:  # una prueba rota no debe ocultar el resto
            step.ok, step.detalle = False, f"error inesperado: {error!r}"
        step.segundos = round(time.monotonic() - started, 1)
        icon = "⚠️" if step.aviso else {True: "✅", False: "❌", None: "ℹ️"}[step.ok]
        self.say(f"  {icon} {step.detalle}")
        self.steps.append(step)
        return step

    # -- pasos -------------------------------------------------------------
    def check_install(self, step: Step):
        checks = doctor.run_checks(self.settings, self.drone, hub_client=self.hub)
        failed = [c for c in checks if c.ok is False and c.nombre not in ("Conexión con el dron", "Hub (directo/centinela)")]
        step.detalle = "; ".join(f"{c.nombre}: {c.detalle}" for c in failed) or "instalación correcta"
        step.ok = not any(c.nombre == "flight-web" for c in failed)

    def connect(self, step: Step):
        status = self.drone.status()
        if status.get("state") == "disconnected":
            self.ask("  Enciende el dron, déjalo POSADO a menos de 2 m del host y pulsa Enter para conectar… ")
            self.drone.connect()
        deadline = time.monotonic() + self.connect_timeout
        while time.monotonic() < deadline:
            summary = self.drone.summary()
            if summary["conectado"] and summary["video_en_directo"]:
                step.detalle = f"conectado y con vídeo (estado {summary['estado']})"
                return
            self.sleep(2)
        summary = self.drone.summary()
        step.ok = False
        step.detalle = (f"tras {self.connect_timeout:.0f} s: conectado={summary['conectado']}, "
                        f"vídeo={summary['video_en_directo']}, fallo={summary['fallo']}")

    def telemetry(self, step: Step):
        t = self.drone.summary()["telemetria"]
        battery = t.get("bateria_pct")
        step.detalle = (f"batería {battery}%, yaw {t.get('yaw_grados')}°, altura {t.get('altura_m')} m, "
                        f"volando={t.get('volando')}, motores={t.get('motores')}")
        step.ok = (battery is not None and t.get("volando") is False and t.get("motores") is False)
        if battery is not None and battery < self.settings.min_battery_percent:
            step.ok = False
            step.detalle += f" — por debajo del mínimo para volar ({self.settings.min_battery_percent:.0f}%)"

    def capture(self, step: Step):
        frame = self.drone.snapshot()
        from PIL import Image
        size = Image.open(io.BytesIO(frame.jpeg)).size
        step.imagen = frame.jpeg
        step.detalle = f"{size[0]}×{size[1]} px, {len(frame.jpeg) // 1024} KB, antigüedad {frame.age_seconds:.2f} s"
        step.ok = frame.age_seconds < 3

    def frame_rate(self, step: Step):
        seen, started, last = set(), time.monotonic(), None
        client = self.drone.new_client()
        while time.monotonic() - started < 5:
            frame = self.drone.snapshot(client)
            if frame.jpeg != last:
                seen.add(hash(frame.jpeg))
                last = frame.jpeg
            self.sleep(0.1)
        fps = len(seen) / 5
        step.detalle = f"{fps:.1f} imágenes nuevas por segundo en el preview"
        step.ok = fps >= 1

    def gimbal(self, step: Step):
        before = self.drone.snapshot().jpeg
        self.drone.gimbal_pitch(-25)
        self.sleep(2)
        after = self.drone.snapshot().jpeg
        self.drone.gimbal_pitch(0)
        difference = vision.raw_difference(before, after)
        step.imagen = vision.before_after(before, after, None)
        step.detalle = f"diferencia de imagen al inclinar a -25°: {difference:.1%}"
        step.ok = difference > 0.02
        if not step.ok:
            step.detalle += " (la imagen apenas cambia: ¿responde el gimbal?)"

    def panorama_validation(self, step: Step):
        status = self.drone.status()
        program, views, notes = missions.fit_panorama(status, 4, self.settings.yaw_channel)
        parsed = missions.validate(program, status)
        limits = status.get("limits") or {}
        step.detalle = (f"panorámica de {views} vistas válida para el perfil real: {parsed.budget_seconds:.1f} s de "
                        f"programa, canal máx {limits.get('maximum_channel')}, vuelo máx "
                        f"{limits.get('maximum_flight_seconds')} s. {' '.join(notes)}").strip()
        problems = missions.preflight_problems(status, self.settings.min_battery_percent)
        if problems:
            step.ok, step.aviso = None, True
            step.detalle += " · Antes de volar: " + " ".join(problems)

    def hub_check(self, step: Step):
        if self.hub is None:
            step.ok, step.aviso, step.detalle = None, True, "sin hub configurado"
            return
        try:
            self.hub.status()
            step.detalle = f"panel en {self.hub.url}"
        except DroneError as error:  # el hub no hace falta para volar: aviso, no fallo
            step.ok, step.aviso, step.detalle = None, True, f"{error} (no impide volar; sí el directo y el centinela)"

    # -- ejecución ---------------------------------------------------------
    def run(self) -> dict:
        self.say("Prueba de hardware de ai-drone-agent. El dron NO va a despegar en ninguna fase.")
        if not self._run("Instalación", self.check_install).ok:
            return self.finish()
        if not self._run("Conexión y vídeo", self.connect).ok:
            return self.finish()
        self._run("Telemetría en tierra", self.telemetry)
        self._run("Captura de imagen", self.capture)
        self._run("Cadencia del vídeo", self.frame_rate)
        answer = self.ask("  ¿Pruebo el gimbal (la cámara se inclinará y volverá)? [S/n] ").strip().lower()
        if answer in ("", "s", "si", "sí", "y"):
            self._run("Gimbal", self.gimbal)
        self._run("Validación de panorámica (sin volar)", self.panorama_validation)
        self._run("Hub (directo/centinela)", self.hub_check)
        return self.finish()

    def finish(self) -> dict:
        media = MediaLibrary(self.settings.data_dir)
        sections = [{"titulo": f"{'⚠️' if s.aviso else '✅' if s.ok else '❌' if s.ok is False else 'ℹ️'} {s.nombre}", "texto": s.detalle,
                     "datos": {"Duración": f"{s.segundos} s"}, "imagenes": [s.imagen] if s.imagen else []}
                    for s in self.steps]
        passed = all(s.ok is not False for s in self.steps) and len(self.steps) >= 7
        verdict = ("Listo para la primera prueba de vuelo (prueba_estacionario de 3 s en interior)." if passed
                   else "Hay pasos en rojo: resuélvelos antes de volar.")
        page = report.build_html("Prueba de hardware sin vuelo", sections, notes=[verdict])
        item = media.add_bytes("mision", page.encode(), ".html", descripcion="Prueba de hardware", etiquetas=["prueba", "conservar"])
        result = {"apto_para_primer_vuelo": passed, "veredicto": verdict, "informe": str(media.path(item)),
                  "pasos": [{"nombre": s.nombre, "ok": s.ok, "detalle": s.detalle} for s in self.steps]}
        self.say(f"\n{verdict}\nInforme: {result['informe']}")
        if passed:
            self.say("Siguiente, en Claude Code:\n"
                     "  1. «¿Qué ves?»\n"
                     "  2. «Haz una prueba de estacionario de 3 segundos» (te pedirá la confirmación de seguridad)\n"
                     "  3. «Haz una panorámica de 4 vistas»\n"
                     "  (los vuelos reales requieren AI_DRONE_FLIGHT_ENABLED=1 en ~/.config/ai-drone/env)")
        return result


def main(settings: Settings, drone: DroneLink, *, assume_yes: bool, hub_client=None) -> int:
    ask = (lambda prompt: (print(prompt + "(auto)"), "")[1]) if assume_yes else input
    result = HardwareTest(settings, drone, ask=ask, hub_client=hub_client).run()
    print(json.dumps({k: v for k, v in result.items() if k != "pasos"}, ensure_ascii=False))
    return 0 if result["apto_para_primer_vuelo"] else 1
