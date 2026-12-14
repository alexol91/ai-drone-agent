"""Hub siempre activo en el host: directo MJPEG, app web (PWA), centinela, eventos y API local.

Seguridad:
- Token obligatorio en todo lo que lleva datos o actúa (cabecera X-Drone-Token, ?t= o, solo para
  lecturas GET, la cookie de sesión HttpOnly que la app pide con POST /api/session).
- Públicos y sin datos: /healthz y el «cascarón» de la app (/, app.js, app.css, manifest, sw.js, iconos).
  Tienen que serlo: iOS abre la app instalada en la start_url del manifest, sin el ?t= del enlace.
- Por defecto escucha solo en 127.0.0.1 (acceso con túnel ssh). --lan lo abre a la red local.
- La app puede ATERRIZAR pero nunca despegar: despegar exige la conversación con confirmación.
"""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
import hashlib
import hmac
from http.cookies import CookieError, SimpleCookie
import io
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time
from urllib.parse import parse_qs, urlsplit

from .config import Settings
from .drone import DroneError, DroneLink, summarize
from . import plans, vision
from .frames import FrameCache, encode_clip
from .home_map import HomeMap, MapError
from .scheduler import Scheduler
from .journal import Journal
from .media import MediaLibrary
from .notify import Notifier
from .patrol import PatrolStore
from .sentinel import EventLog, Sentinel, SentinelConfig

BOUNDARY = "aidroneframe"
SESSION_COOKIE = "drone_sesion"
SESSION_MAX_AGE = 30 * 24 * 3600

# Cascarón de la app: ficheros públicos (sin token) que no contienen datos de la casa ni del dron.
# ruta -> (fichero en assets/, tipo MIME, Cache-Control)
STATIC = {
    "/app.js": ("app.js", "text/javascript; charset=utf-8", "no-cache"),
    "/app.css": ("app.css", "text/css; charset=utf-8", "no-cache"),
    "/sw.js": ("sw.js", "text/javascript; charset=utf-8", "no-cache"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json; charset=utf-8", "no-cache"),
    "/icon-180.png": ("icon-180.png", "image/png", "public, max-age=86400"),
    "/icon-192.png": ("icon-192.png", "image/png", "public, max-age=86400"),
    "/icon-512.png": ("icon-512.png", "image/png", "public, max-age=86400"),
    # iOS también los pide por su nombre convencional aunque exista el <link rel="apple-touch-icon">.
    "/apple-touch-icon.png": ("icon-180.png", "image/png", "public, max-age=86400"),
    "/apple-touch-icon-precomposed.png": ("icon-180.png", "image/png", "public, max-age=86400"),
}
# Sin 'unsafe-eval' ni scripts en línea: todo el JS es /app.js. Los estilos en línea solo se permiten
# para mostrar los informes HTML de la galería dentro de un iframe sandbox (sin scripts).
APP_CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
           "img-src 'self' blob: data:; media-src 'self' blob:; connect-src 'self'; manifest-src 'self'; "
           "worker-src 'self'; frame-src blob:; object-src 'none'; base-uri 'none'; "
           "form-action 'none'; frame-ancestors 'none'")
# Un informe HTML abierto directamente desde /media/ no ejecuta scripts ni carga nada externo.
REPORT_CSP = "default-src 'none'; img-src data: 'self'; style-src 'unsafe-inline'; sandbox"


def load_static() -> dict[str, tuple[bytes, str, str]]:
    assets = files("ai_drone_agent").joinpath("assets")
    loaded = {path: (assets.joinpath(name).read_bytes(), kind, cache) for path, (name, kind, cache) in STATIC.items()}
    page = assets.joinpath("app.html").read_bytes()
    # La versión de la caché del service worker cambia cuando cambia cualquier fichero del cascarón.
    digest = hashlib.sha256(page)
    for path in sorted(loaded):
        digest.update(loaded[path][0])
    body, kind, cache = loaded["/sw.js"]
    loaded["/sw.js"] = (body.replace(b"__VERSION__", digest.hexdigest()[:12].encode()), kind, cache)
    loaded["/"] = (page, "text/html; charset=utf-8", "no-cache")
    return loaded


def load_token(settings: Settings, role: str = "operador") -> str:
    """operador: todo lo del panel. observador: ver directo, eventos y galería, y ATERRIZAR
    (aterrizar es una acción de seguridad que cualquiera que vea el dron debe poder pedir)."""
    path = settings.data_dir / ("hub.token" if role == "operador" else "hub-observador.token")
    token = path.read_text().strip() if path.exists() else ""
    if len(token) < 20:
        # Escritura atómica: nadie puede leer un fichero a medio escribir (un token vacío abriría el panel).
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(secrets.token_urlsafe(24))
        try:
            os.link(tmp, path)  # falla si otro proceso ganó la carrera: entonces vale el suyo
        except FileExistsError:
            if len(path.read_text().strip()) < 20:
                os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
        token = path.read_text().strip()
    if len(token) < 20:
        raise RuntimeError(f"token inválido en {path}")
    return token


class Hub:
    def __init__(self, settings: Settings, drone: DroneLink):
        self.settings = settings
        self.drone = drone
        self.token = load_token(settings)
        self.observer_token = load_token(settings, "observador")
        self.frames = FrameCache(drone)
        self.media = MediaLibrary(settings.data_dir)
        self.events = EventLog(settings.data_dir / "eventos.jsonl")
        self.journal = Journal(settings.data_dir / "auditoria.jsonl", source="hub")
        self.notifier = Notifier()
        self.sentinel = Sentinel(self._sentinel_frame, self._status_raw, self.media, self.events, self.notifier,
                                 clip_maker=self._event_clip)
        self.home = HomeMap(settings.map_path)
        self.patrols = PatrolStore(settings.data_dir)  # ubicación conocida del dron (la escribe el MCP)
        self._renders: dict[tuple, bytes] = {}         # planos y miniaturas ya dibujados
        self.scheduler = Scheduler(settings.data_dir / "agenda.json", {
            "comprobacion": self._task_check, "foto": self._task_photo, "timelapse": self._task_timelapse,
            "resumen": self._task_summary, "centinela": self._task_sentinel, "recordatorio": self._task_reminder,
        }, on_result=lambda task, result: self.journal.write("agenda", tarea=task.id, tipo=task.tipo,
                                                              ok=result.get("ok"), detalle=str(result)[:300]))
        self.viewers = 0
        self._lock = threading.Lock()

    def purge(self) -> dict:
        days = float(os.environ.get("AI_DRONE_RETENTION_DAYS", "0") or 0)
        if days <= 0:
            return {"aviso": "Retención desactivada (AI_DRONE_RETENTION_DAYS)."}
        result = self.media.purge(days)
        self.journal.write("retencion", dias=days, **result)
        return result

    def _retention_loop(self):
        while True:
            try:
                self.purge()
            except Exception as error:  # nunca tumbar el hub por la limpieza
                self.journal.write("retencion_error", error=str(error)[:200])
            time.sleep(3600)

    # ------------------------------------------------------- vídeo de eventos --
    EVENT_PRE_S, EVENT_POST_S = 10, 20

    def _event_clip(self, event_id: str, *, wait=time.sleep) -> dict | None:
        """10 s antes + 20 s después de la detección, desde el búfer circular del preview."""
        self.frames.demand(self.EVENT_POST_S + 5)
        wait(self.EVENT_POST_S)
        shots = self.frames.recent(self.EVENT_PRE_S + self.EVENT_POST_S)
        if len(shots) < 4:
            return {"error": "pocos frames en el búfer"}
        fps = max(1.0, len(shots) / (self.EVENT_PRE_S + self.EVENT_POST_S))
        info = encode_clip(shots, fps, self.media.folder("clip") / f"evento-{event_id}")
        item = self.media.register("clip", info["archivo"], descripcion=f"Vídeo del evento {event_id}",
                                   etiquetas=["evento", "centinela"], meta={"evento": event_id})
        if self.sentinel.config and self.sentinel.config.avisar:
            self.notifier.send_video(f"🎥 Vídeo del evento ({self.EVENT_PRE_S} s antes, {self.EVENT_POST_S} s después)",
                                     self.media.path(item))
        return {"id": item.id}

    # ------------------------------------------------------- agenda ----------
    def _ground(self) -> str | None:
        t = (self._status_raw().get("telemetry") or {})
        if t.get("flying") or t.get("motors_on"):
            return "pospuesto: el dron está volando"
        return None

    def _capture(self, tags: list[str], descripcion: str = "") -> tuple[bytes, object]:
        jpeg = self.frames.fresh(max_age=3, timeout=15).jpeg
        return jpeg, self.media.add_bytes("foto", jpeg, ".jpg", descripcion=descripcion, etiquetas=tags)

    def _task_check(self, params: dict) -> dict:
        if (reason := self._ground()):
            return {"ok": False, "error": reason}
        name = params.get("nombre", "")
        check = self.home.check(name)
        self.drone.gimbal_pitch(check.get("pitch_gimbal", 0))
        time.sleep(1.5)
        jpeg, item = self._capture([name, "comprobacion", "agenda"], check["pregunta"])
        answer, alert = None, None
        if vision.enabled():
            try:
                text = vision.ask_claude([jpeg], check["pregunta"] + ' Responde SOLO con JSON: {"respuesta": '
                                         '"<frase corta>", "alerta": <true si la situación es un problema o un '
                                         'riesgo (abierto, encendido, alguien), false si está en orden>}',
                                         max_tokens=300)
                data = json.loads(text[text.find("{"):text.rfind("}") + 1])
                answer, alert = str(data.get("respuesta", "")), bool(data.get("alerta"))
            except (vision.VisionUnavailable, ValueError) as error:
                answer = f"(sin respuesta automática: {error})"
        if answer:
            self.home.record_check_answer(name, answer, item.id)
            self.media.annotate(item.id, descripcion=answer)
        policy = params.get("avisar", "si_alerta")
        if policy == "siempre" or alert or (answer is None and policy != "nunca"):
            title = f"{'⚠️ ' if alert else ''}Comprobación: {name}"
            body = answer or f"{check['pregunta']} (míralo en la foto)"
            self.notifier.send(title, body, jpeg, priority="high" if alert else "default")
        return {"ok": True, "respuesta": answer, "alerta": alert, "medio": item.id}

    def _task_photo(self, params: dict) -> dict:
        jpeg, item = self._capture(["agenda", params.get("etiqueta", "foto")], params.get("descripcion", ""))
        if params.get("avisar", True):
            self.notifier.send("📷 Foto programada", params.get("descripcion") or item.id, jpeg)
        return {"ok": True, "medio": item.id}

    def _task_timelapse(self, params: dict) -> dict:
        name = params.get("nombre", "timelapse")
        if params.get("pitch_gimbal") is not None and not self._ground():
            self.drone.gimbal_pitch(params["pitch_gimbal"])
            time.sleep(1.5)
        _, item = self._capture(["timelapse", f"timelapse-{name}"], f"Timelapse {name}")
        return {"ok": True, "medio": item.id}

    def _task_summary(self, params: dict) -> dict:
        hours = float(params.get("horas", 24))
        since = (datetime.now() - timedelta(hours=hours)).isoformat(timespec="seconds")
        events = self.events.recent(100, since=since)
        relevant = [e for e in events if e.get("relevante")]
        checks = []
        for name, check in (self.home.load().get("comprobaciones") or {}).items():
            last = (check.get("historial") or [{}])[-1]
            if last.get("fecha", "") >= since[:16]:
                checks.append(f"{name}: {last.get('respuesta')}")
        missions = [p for p in (self.settings.missions_dir).glob("*/mision.json")
                    if json.loads(p.read_text()).get("started_at", "") >= since]
        lines = [f"Últimas {hours:.0f} h:",
                 f"• Centinela: {len(events)} eventos ({len(relevant)} relevantes)"
                 + (": " + "; ".join(f"{e['fecha'][11:16]} {e['tipo']}" for e in relevant[:5]) if relevant else ""),
                 f"• Vuelos: {len(missions)}"]
        if checks:
            lines.append("• Comprobaciones: " + " | ".join(checks[:6]))
        text = "\n".join(lines)
        image = None
        if relevant:
            try:
                image = self.media.path(self.media.get(relevant[0]["media_id"])).read_bytes()
            except KeyError:
                image = None
        self.notifier.send("🛸 Resumen del dron", text, image)
        return {"ok": True, "resumen": text}

    def _task_sentinel(self, params: dict) -> dict:
        if params.get("accion", "on") in ("on", "iniciar", "activar"):
            config = SentinelConfig(**{k: v for k, v in params.items() if k in SentinelConfig.__dataclass_fields__})
            return {"ok": True, **self.sentinel.start(config)}
        return {"ok": True, **self.sentinel.stop()}

    def _task_reminder(self, params: dict) -> dict:
        text = params.get("texto") or "Es la hora de la patrulla. Si estás en casa, coloca el dron y pídeselo a Claude."
        return {"ok": True, "avisos": self.notifier.send("⏰ Recordatorio del dron", text)}

    def _sentinel_frame(self) -> bytes:
        return self.frames.fresh(max_age=self.sentinel.config.intervalo_s + 2).jpeg

    def _status_raw(self) -> dict:
        try:
            return self.drone.status()
        except DroneError:
            return {}

    # ------------------------------------------------------- app: casa y medios --
    def _remember(self, key: tuple, make) -> bytes:
        with self._lock:
            if key in self._renders:
                return self._renders[key]
        data = make()
        with self._lock:
            while len(self._renders) >= 300:  # memoria acotada: fuera el más antiguo
                self._renders.pop(next(iter(self._renders)))
            self._renders[key] = data
        return data

    def _whereabouts(self) -> dict:
        try:
            where = self.patrols.where()
        except (OSError, ValueError, TypeError):
            return {"estacion": None, "fecha": None, "saltos": 0}
        return {"estacion": where.estacion, "fecha": where.fecha, "saltos": len(where.saltos)}

    def home_overview(self) -> dict:
        """Plantas con sus estaciones, la última observación de cada una y dónde está el dron."""
        data = self.home.load()
        stations = data["estaciones"]
        where = self._whereabouts()
        if where["estacion"] not in stations:
            where = {"estacion": None, "fecha": None, "saltos": 0}
        floors: dict[str, dict] = {}
        for floor_id, info in data["plantas"].items():
            try:
                self.home.plan_path(floor_id)
                has_plan = True
            except MapError:
                has_plan = False
            floors[floor_id] = {"id": floor_id, "nombre": (info or {}).get("nombre", floor_id), "plano": has_plan,
                                "notas": (info or {}).get("notas", ""), "estaciones": []}
        for name, info in stations.items():
            floor_id = str(info.get("planta") or "sin_planta")
            floor = floors.setdefault(floor_id, {"id": floor_id, "nombre": floor_id.replace("_", " ").capitalize(),
                                                 "plano": False, "notas": "", "estaciones": []})
            observations = info.get("observaciones") or []
            last = observations[-1] if observations else None
            floor["estaciones"].append({
                "nombre": name, "descripcion": info.get("descripcion", ""), "exterior": bool(info.get("exterior")),
                "en_plano": bool(info.get("plano_xy")), "dron_aqui": name == where["estacion"],
                "observaciones": len(observations),
                "ultima_observacion": ({"fecha": last.get("fecha"), "texto": last.get("texto", "")} if last else None),
            })
        where["planta"] = str(stations[where["estacion"]].get("planta")) if where["estacion"] else None
        return {"casa": data["casa"].get("nombre", ""), "plantas": list(floors.values()), "dron": where,
                "version": f"{self.home.path.stat().st_mtime_ns:x}-{where['estacion'] or ''}"}

    def plan_image(self, floor: str, source: str = "plano") -> bytes:
        """JPEG del plano de una planta con estaciones y dron. MapError si no hay planta o plano."""
        if source not in ("plano", "mapa_robot"):
            raise MapError("fuente debe ser 'plano' o 'mapa_robot'.")
        station = self._whereabouts()["estacion"]
        plan = self.home.plan_path(floor, source)
        key = ("plano", floor, source, station, self.home.path.stat().st_mtime_ns, plan.stat().st_mtime_ns)
        return self._remember(key, lambda: plans.floor_image(self.home, floor, drone_station=station, source=source))

    def thumbnail(self, item_id: str, path: Path, width: int) -> bytes:
        """Miniatura JPEG de una imagen de la galería: las listas del móvil no bajan los originales."""
        from PIL import Image
        width = max(64, min(int(width), 1280))

        def make() -> bytes:
            with Image.open(path) as image:
                image = image.convert("RGB")
                image.thumbnail((width, width * 4))
                out = io.BytesIO()
                image.save(out, format="JPEG", quality=78)
                return out.getvalue()
        return self._remember(("miniatura", item_id, width, path.stat().st_mtime_ns), make)

    def status(self) -> dict:
        try:
            drone = self.drone.summary()
        except DroneError as error:
            drone = {"error": str(error)}
        return {"dron": drone, "centinela": self.sentinel.status(), "espectadores": self.viewers,
                "avisos": self.notifier.config.channels, "hora": time.strftime("%Y-%m-%d %H:%M:%S")}


def build_handler(hub: Hub):
    static = load_static()

    class Handler(BaseHTTPRequestHandler):
        server_version = "ai-drone-hub/1"

        def log_message(self, *args):
            pass

        def _send(self, status, body: bytes, kind: str, extra: dict | None = None):
            self.send_response(status)
            headers = {"Content-Type": kind, "Content-Length": str(len(body)), "Cache-Control": "no-store",
                       "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
                       "X-Frame-Options": "DENY"}
            for key, value in {**headers, **(extra or {})}.items():
                self.send_header(key, value)
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _json(self, status, value):
            self._send(status, json.dumps(value, ensure_ascii=False, default=str).encode(),
                       "application/json; charset=utf-8")

        def _cookie_token(self) -> str:
            try:
                morsel = SimpleCookie(self.headers.get("Cookie") or "").get(SESSION_COOKIE)
            except CookieError:
                return ""
            return morsel.value if morsel else ""

        def _supplied(self) -> str:
            """Token presentado: cabecera, ?t= o cookie de sesión. La cookie solo vale para leer (GET):
            así una página ajena nunca puede accionar nada con ella, aunque fallara SameSite=Strict."""
            query = parse_qs(urlsplit(self.path).query)
            token = self.headers.get("X-Drone-Token") or (query.get("t") or [""])[0]
            if not token and self.command == "GET":
                token = self._cookie_token()
            return token

        def _role(self) -> str | None:
            try:
                supplied = self._supplied().encode("ascii")
            except UnicodeEncodeError:
                return None
            if len(supplied) < 20:
                return None
            if hmac.compare_digest(supplied, hub.token.encode()):
                return "operador"
            if hmac.compare_digest(supplied, hub.observer_token.encode()):
                return "observador"
            return None

        def _authorized(self, *, operator: bool = False) -> bool:
            role = self._role()
            if role is None:
                self._json(HTTPStatus.UNAUTHORIZED, {"error": "token requerido"})
                return False
            if operator and role != "operador":
                self._json(HTTPStatus.FORBIDDEN, {"error": "solo el operador puede hacer esto"})
                return False
            return True

        def _body(self) -> dict:
            size = int(self.headers.get("Content-Length") or 0)
            if size > 16384:
                raise ValueError("cuerpo demasiado grande")
            data = json.loads(self.rfile.read(size) or b"{}")
            if not isinstance(data, dict):
                raise ValueError("se esperaba un objeto JSON")
            return data

        def _number(self, query: dict, name: str, default: int) -> int:
            try:
                return int((query.get(name) or [default])[0])
            except ValueError:
                return default

        def _file(self, target: Path, kind: str, extra: dict | None = None):
            """Fichero de la galería con peticiones parciales: Safari en iOS no reproduce un <video>
            si el servidor no responde 206 a su cabecera Range."""
            size = target.stat().st_size
            headers = {"Accept-Ranges": "bytes", **(extra or {})}
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", (self.headers.get("Range") or "").strip())
            if not match or not (match[1] or match[2]):
                return self._send(HTTPStatus.OK, target.read_bytes(), kind, headers)
            if match[1]:
                start, end = int(match[1]), min(int(match[2]), size - 1) if match[2] else size - 1
            else:  # «bytes=-N»: los últimos N
                start, end = max(0, size - int(match[2])), size - 1
            if start >= size or start > end:
                return self._send(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE, b"", kind,
                                  {**headers, "Content-Range": f"bytes */{size}"})
            with open(target, "rb") as stream:
                stream.seek(start)
                chunk = stream.read(end - start + 1)
            return self._send(HTTPStatus.PARTIAL_CONTENT, chunk, kind,
                              {**headers, "Content-Range": f"bytes {start}-{end}/{size}"})

        def do_GET(self):
            path = urlsplit(self.path).path
            if path == "/healthz":
                return self._json(HTTPStatus.OK, {"ok": True})
            if path in static:  # cascarón de la app: público, sin datos; el token se comprueba en /api
                body, kind, cache = static[path]
                extra = {"Cache-Control": cache}
                if path == "/":
                    extra["Content-Security-Policy"] = APP_CSP
                return self._send(HTTPStatus.OK, body, kind, extra)
            if not self._authorized():
                return
            query = parse_qs(urlsplit(self.path).query)
            if path == "/api/status":
                return self._json(HTTPStatus.OK, {**hub.status(), "rol": self._role()})
            if path == "/api/session":
                # La app pregunta sin cabecera para saber si su cookie de sesión funciona.
                return self._json(HTTPStatus.OK, {"ok": True, "rol": self._role(),
                                                  "cookie": bool(self._cookie_token())})
            if path == "/api/events":
                return self._json(HTTPStatus.OK, hub.events.recent(30))
            if path == "/api/media":
                wanted = (query.get("formato") or [""])[0].lstrip(".")
                limit = max(1, min(self._number(query, "limite", 24), 100))
                items = hub.media.search(tipo=(query.get("tipo") or [None])[0], limite=200 if wanted else limit)
                if wanted:
                    items = [i for i in items if i.archivo.endswith("." + wanted)][:limit]
                return self._json(HTTPStatus.OK, [asdict(i) for i in items])
            if path == "/api/home":
                return self._json(HTTPStatus.OK, hub.home_overview())
            if path.startswith("/api/plan/"):
                try:
                    image = hub.plan_image(path.rsplit("/", 1)[-1], (query.get("fuente") or ["plano"])[0])
                except MapError as error:
                    return self._json(HTTPStatus.NOT_FOUND, {"error": str(error)})
                except OSError as error:  # imagen del plano ilegible
                    return self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"plano ilegible: {error}"})
                return self._send(HTTPStatus.OK, image, "image/jpeg")
            if path.startswith("/media/"):
                try:
                    item = hub.media.get(path.rsplit("/", 1)[-1])
                    target = hub.media.path(item)
                except KeyError:
                    return self._json(HTTPStatus.NOT_FOUND, {"error": "no existe"})
                if not target.is_file():
                    return self._json(HTTPStatus.NOT_FOUND, {"error": "no existe"})
                kind = {".jpg": "image/jpeg", ".mp4": "video/mp4", ".html": "text/html; charset=utf-8"}.get(
                    target.suffix, "application/octet-stream")
                if target.suffix == ".jpg" and query.get("w"):
                    try:
                        return self._send(HTTPStatus.OK, hub.thumbnail(item.id, target, self._number(query, "w", 320)),
                                          kind)
                    except OSError:
                        pass  # imagen dañada: se sirve tal cual
                return self._file(target, kind, {"Content-Security-Policy": REPORT_CSP}
                                  if target.suffix == ".html" else None)
            if path == "/frame.jpg":
                try:
                    return self._send(HTTPStatus.OK, hub.frames.fresh().jpeg, "image/jpeg")
                except DroneError as error:
                    return self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": str(error)})
            if path == "/stream.mjpg":
                return self._stream()
            self._json(HTTPStatus.NOT_FOUND, {"error": "no existe"})

        def _stream(self):
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", f"multipart/x-mixed-replace; boundary={BOUNDARY}")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            with hub._lock:
                hub.viewers += 1
            sequence = 0
            started = time.monotonic()
            try:
                while time.monotonic() - started < 3600:
                    cached = hub.frames.wait_next(sequence, timeout=5)
                    if cached is None:
                        continue
                    sequence = cached.sequence
                    data = cached.frame.jpeg
                    self.wfile.write(f"--{BOUNDARY}\r\nContent-Type: image/jpeg\r\nContent-Length: {len(data)}"
                                     f"\r\n\r\n".encode() + data + b"\r\n")
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                with hub._lock:
                    hub.viewers -= 1

        def do_POST(self):
            path = urlsplit(self.path).path
            # Aterrizar es una acción de seguridad y abrir sesión solo cambia cómo se presenta el token:
            # ambas valen para el observador. Todo lo demás es del operador.
            if not self._authorized(operator=path not in ("/api/land", "/api/session")):
                return
            try:
                body = self._body()
                if path == "/api/session":
                    # Cambia el token por una cookie HttpOnly para que <img> y <video> (que no pueden
                    # mandar cabeceras) funcionen sin llevar el token en la URL.
                    closing = body.get("accion") == "cerrar"
                    cookie = (f"{SESSION_COOKIE}={'' if closing else self._supplied()}; Path=/; HttpOnly; "
                              f"SameSite=Strict; Max-Age={0 if closing else SESSION_MAX_AGE}")
                    if (self.headers.get("X-Forwarded-Proto") or "").lower() == "https":
                        cookie += "; Secure"  # detrás de `tailscale serve` u otro proxy TLS
                    return self._send(HTTPStatus.OK, json.dumps({"ok": True, "rol": self._role()}).encode(),
                                      "application/json; charset=utf-8", {"Set-Cookie": cookie})
                if path == "/api/capture":
                    if hub._ground():
                        return self._json(HTTPStatus.CONFLICT, {
                            "error": "El dron está volando: desde la app solo se hacen fotos con el dron en tierra."})
                    description = str(body.get("descripcion") or "Foto desde la app")[:200]
                    _, item = hub._capture(["app", "manual"], description)
                    hub.journal.write("captura", via="app", medio=item.id)
                    return self._json(HTTPStatus.OK, {"ok": True, "medio": asdict(item)})
                if path == "/api/land":
                    hub.journal.write("aterrizar", via="panel", forzoso=bool(body.get("forzoso")))
                    result = hub.drone.land(force=bool(body.get("forzoso")))
                    return self._json(HTTPStatus.OK, {"ok": True, "estado": summarize(result.get("status") or {})})
                if path == "/api/sentinel":
                    action = body.pop("accion", "estado")
                    if action == "iniciar":
                        config = SentinelConfig(**{k: v for k, v in body.items()
                                                   if k in SentinelConfig.__dataclass_fields__})
                        hub.journal.write("centinela_iniciar", config=asdict(config))
                        return self._json(HTTPStatus.OK, hub.sentinel.start(config))
                    if action == "parar":
                        hub.journal.write("centinela_parar")
                        return self._json(HTTPStatus.OK, hub.sentinel.stop())
                    return self._json(HTTPStatus.OK, hub.sentinel.status())
                if path == "/api/agenda":
                    action = body.pop("accion", "listar")
                    if action == "crear":
                        task = hub.scheduler.add(body.get("tipo", ""), body.get("hora", ""), body.get("dias", "diario"),
                                                 body.get("parametros") or {}, body.get("descripcion", ""))
                        hub.journal.write("agenda_crear", tarea=task.id, tipo=task.tipo, hora=task.hora)
                        return self._json(HTTPStatus.OK, task.summary())
                    if action == "borrar":
                        hub.journal.write("agenda_borrar", tarea=body.get("id"))
                        return self._json(HTTPStatus.OK, {"borrada": hub.scheduler.remove(body.get("id", ""))})
                    if action in ("activar", "desactivar"):
                        task = hub.scheduler.set_active(body.get("id", ""), action == "activar")
                        return self._json(HTTPStatus.OK, task.summary())
                    if action == "ejecutar":
                        return self._json(HTTPStatus.OK, hub.scheduler.run_now(body.get("id", "")))
                    return self._json(HTTPStatus.OK, [t.summary() for t in hub.scheduler.tasks()])
                if path == "/api/purge":
                    return self._json(HTTPStatus.OK, hub.purge())
                if path == "/api/notify-test":
                    frame = None
                    if body.get("con_imagen"):
                        try:
                            frame = hub.frames.fresh().jpeg
                        except DroneError:
                            frame = None
                    return self._json(HTTPStatus.OK, hub.notifier.send(
                        "ai-drone-agent", body.get("texto") or "Prueba de aviso", frame))
            except (ValueError, TypeError, MapError) as error:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
            except KeyError as error:
                return self._json(HTTPStatus.NOT_FOUND, {"error": f"no existe {error}"})
            except DroneError as error:
                return self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": str(error)})
            self._json(HTTPStatus.NOT_FOUND, {"error": "no existe"})

    return Handler


def serve(settings: Settings, drone: DroneLink, *, host: str = "127.0.0.1", port: int = 8795):
    hub = Hub(settings, drone)
    threading.Thread(target=hub._retention_loop, daemon=True, name="retention").start()
    threading.Thread(target=hub.scheduler.loop, daemon=True, name="scheduler").start()
    server = ThreadingHTTPServer((host, port), build_handler(hub))
    server.daemon_threads = True
    shown = "IP-de-la-Pi" if host == "0.0.0.0" else host
    print(json.dumps({"evento": "hub_iniciado", "operador": f"http://{shown}:{port}/?t={hub.token}",
                      "observador": f"http://{shown}:{port}/?t={hub.observer_token}"}), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        hub.sentinel.stop()
        hub.scheduler.stop()
        server.server_close()


class HubClient:
    """Cliente del hub para el servidor MCP (mismo host, mismo token)."""

    def __init__(self, settings: Settings, url: str | None = None):
        self.settings = settings
        self.url = (url or os.environ.get("AI_DRONE_HUB_URL", "http://127.0.0.1:8795")).rstrip("/")

    def _request(self, method: str, path: str, body: dict | None = None, timeout: float = 10.0):
        import urllib.error
        import urllib.request
        token = load_token(self.settings)
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.url + path, data=data, method=method,
                                         headers={"X-Drone-Token": token, "Content-Type": "application/json"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=timeout) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as error:
            try:
                message = json.loads(error.read()).get("error")
            except ValueError:
                message = str(error)
            raise DroneError(f"hub: {message}") from None
        except OSError:
            raise DroneError("El hub no responde. Arráncalo en el host: systemctl --user start ai-drone-hub") from None

    def status(self):
        return self._request("GET", "/api/status")

    def sentinel(self, action: str, **config):
        return self._request("POST", "/api/sentinel", {"accion": action, **config})

    def events(self):
        return self._request("GET", "/api/events")

    def purge(self):
        return self._request("POST", "/api/purge", {})

    def agenda(self, action: str = "listar", **fields):
        return self._request("POST", "/api/agenda", {"accion": action, **fields}, timeout=60)

    def notify_test(self, texto: str, con_imagen: bool):
        return self._request("POST", "/api/notify-test", {"texto": texto, "con_imagen": con_imagen}, timeout=30)

    def panel_url(self, role: str = "operador") -> str:
        return f"{self.url}/?t={load_token(self.settings, role)}"
