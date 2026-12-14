"""Servidor MCP (stdio) de ai-drone-agent para DJI Neo 2."""
from __future__ import annotations

import asyncio
from dataclasses import asdict
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import threading
import time
from typing import Any

from mcp import types as mcp_types
from mcp.server.fastmcp import Context, FastMCP, Image
from pydantic import BaseModel, Field, StrictBool

from . import analysis, doctor, missions, plans, report, vision
from .config import Settings
from .drone import DroneError, DroneLink, summarize
from .frames import FrameCache, contact_sheet, record_clip
from .home_map import HomeMap, MapError
from .hub import HubClient
from .journal import Journal
from .media import MediaLibrary
from .missions import MissionRejected
from .notify import Notifier
from .patrol import PatrolState, PatrolStore
from .places import PlaceIndex
from . import places as places_module

INSTRUCTIONS = """\
Controlas un DJI Neo 2 real a través de dji-neo2-lan-client (protocolo LAN experimental). El usuario
te habla por texto o por voz; responde breve y en español.

QUÉ PUEDE HACER
- En tierra (sin riesgo): ver la cámara y describir lo que ve (ver_camara, mirar), capturar fotos al
  host (capturar, rafaga), grabar clips MP4 en el host (grabar_clip), mover el gimbal (-30° a 0°),
  directo en el navegador (transmision), modo centinela con avisos (centinela_*), comprobaciones
  con nombre ("¿está cerrada la ventana?").
- Volando, solo desde un punto fijo: despegar a ~1 m, girar 360° con capturas y aterrizar en el
  mismo sitio. Perfil instalado: ≤1,8 m de altura y ≤60 s de vuelo (~22 s de programa).
- Memoria de la casa: estaciones, rutas, observaciones, búsquedas, comparación entre visitas,
  informes HTML y avisos al móvil.

AUTOMÁTICO EN CADA VUELO: vídeo a la galería, ubicación (estación, planta, orientación, altura) y
análisis de las capturas (personas, cambios, puertas) guardado en la memoria con aviso al móvil si
hay personas. No hace falta pedirlo; resume al usuario lo que diga analisis_automatico.
AGENDA: agenda_programar para tareas periódicas en tierra (comprobaciones, fotos, timelapse, resumen,
centinela, recordatorios). Las patrullas no se programan solas: se programa un recordatorio.
PATRULLA: patrulla_iniciar(ruta) y después patrulla_siguiente repetido; el usuario solo coloca el
dron y confirma. ubicacion_actual dice dónde está el dron según el sistema.
SALTOS (experimental, si está activado): tú decides giro y avance mirando las imágenes para acercarte
a algo; son centímetros sin medir. Nunca para cruzar estancias, escaleras o puertas.

QUÉ NO PUEDE HACER (explícalo y ofrece la alternativa)
- Desplazarse por la casa, subir escaleras, rodear la casa, seguir a alguien, volar fuera de la
  vista o sin una persona presente. → Patrulla por estaciones (plan_patrulla): el usuario coloca el
  dron y tú haces la panorámica de cada estación.
- Hacer fotos o mover el gimbal en el aire. → Se fija antes de despegar; en vuelo se capturan
  frames del vídeo automáticamente.
- Descargar los originales de la tarjeta SD (hacer_foto los guarda solo en el dron).

SEGURIDAD, SIN EXCEPCIONES
- Antes de CADA vuelo, llama a lista_previa y lee los puntos al usuario. Después llama a la
  herramienta de vuelo con operador_confirma=true: el SERVIDOR pedirá la confirmación directamente
  al usuario; tú no puedes darla por él. Si la rechaza, no insistas.
- Si el usuario dice "para", "baja", "aterriza" o hay cualquier duda: aterrizar, sin preguntar.
- confirmar_aterrizaje: el dron está DETENIDO en el aire sobre el suelo esperando que alguien diga
  que la zona de debajo está despejada. confirmar_en_suelo: tras el vuelo, dron posado y motores
  parados. Ambas se las pregunta el servidor al usuario.
- Nunca despegar sobre un peldaño ni en exterior con viento o lluvia.

PLANOS: plano_ver enseña las plantas con las estaciones y el dron; úsalo para orientarte y explicar.
El plano NO localiza al dron por sí solo. Para saber en qué estancia está: localizar_por_imagen, que
compara con las fotos de referencia (las del usuario y las que el dron guarda tras cada vuelo).

APRENDER LA CASA: inspeccion_inicial recorre todas las estaciones y el dron guarda sus vistas
etiquetadas. descubrir_estancia: el dron, puesto en cualquier sitio, vuela y se autoetiqueta.

CONOCER LA CASA: tras cada exploración mira las imágenes y guarda lo relevante con
anotar_observacion; antes de responder "¿dónde está…?" usa buscar_en_casa y mapa_casa.
"""

settings = Settings.from_env()
mcp = FastMCP("ai-drone-agent", instructions=INSTRUCTIONS)
journal = Journal(settings.data_dir / "auditoria.jsonl", source="mcp")
media = MediaLibrary(settings.data_dir)
notifier = Notifier()
hub = HubClient(settings)
_mission_lock = threading.Lock()

if settings.simulate:
    from .simulator import SimClient, simulate_execute

    drone = DroneLink(settings.neo2_url, client_factory=SimClient)
else:
    drone = DroneLink(settings.neo2_url)

frames = FrameCache(drone)
home = HomeMap(settings.map_path)
patrols = PatrolStore(settings.data_dir)
places = PlaceIndex(settings.data_dir / "referencias")


def _resolve_station(text: str) -> str:
    """'Salón', 'dormitorio principal', 'salon' → slug de estación. MapError si no hay una única coincidencia."""
    import unicodedata
    def norm(value: str) -> str:
        value = unicodedata.normalize("NFKD", value.lower())
        return "".join(c for c in value if not unicodedata.combining(c)).replace("-", " ").replace("_", " ").strip()
    stations = home.load()["estaciones"]
    wanted = norm(text)
    if wanted.replace(" ", "_") in stations:
        return wanted.replace(" ", "_")
    matches = [name for name, info in stations.items()
               if wanted and (wanted in norm(name) or norm(name) in wanted or wanted in norm(info.get("descripcion", "")))]
    if len(matches) == 1:
        return matches[0]
    raise MapError(f"No sé a qué estación corresponde «{text}». Estaciones: {', '.join(stations)}.")


def tool(func):
    """Registra la herramienta en MCP y en el registro de auditoría."""
    return mcp.tool()(journal.tool(func))


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


def _error(message: str) -> str:
    return _json({"ok": False, "error": message})


def _ground_only() -> str | None:
    """Órdenes de cámara solo en tierra. Mira el bloqueo local Y la telemetría: otro proceso
    (p. ej. el asistente de voz) puede tener el dron volando."""
    message = "El dron está en vuelo: las órdenes de cámara se hacen antes del despegue o después del aterrizaje."
    if _mission_lock.locked():
        return message
    try:
        status = drone.status()
    except DroneError:
        return None  # la propia orden fallará con un error claro
    telemetry = status.get("telemetry") or {}
    if (telemetry.get("flying") or telemetry.get("motors_on")
            or status.get("state") in ("armed", "taking_off", "flying", "landing")):
        return message
    return None


def _jpeg(data: bytes) -> Image:
    return Image(data=data, format="jpeg")


# =========================================================== estado ========
@tool
def estado_dron() -> str:
    """Estado del dron: conexión, batería, altura, yaw, vídeo, gimbal, límites y modo (real/simulado/dry-run)."""
    try:
        data = drone.summary()
    except DroneError as error:
        return _error(str(error))
    data["modo_servidor"] = ("simulador" if settings.simulate else
                             "vuelo_real" if settings.flight_enabled else "dry_run (vuelos desactivados)")
    return _json(data)


@tool
def diagnostico() -> str:
    """Revisa la instalación (Bluetooth, flight-web, hub, batería, vídeo, disco, avisos) y dice cómo arreglar lo que falle."""
    checks = doctor.run_checks(settings, drone, hub_client=hub)
    return _json({"ok": all(c.ok is not False for c in checks), "texto": doctor.as_text(checks),
                  "comprobaciones": doctor.as_dicts(checks)})


@tool
def conectar_dron() -> str:
    """Abre la sesión con el dron (BLE + Wi-Fi + vídeo). Tarda unos segundos; después consulta estado_dron
    hasta ver conectado=true y video_en_directo=true."""
    try:
        return _json({"ok": True, **drone.connect()})
    except DroneError as error:
        return _error(str(error))


@tool
def desconectar_dron() -> str:
    """Cierra la sesión con el dron. Solo con el dron en tierra y motores parados."""
    try:
        drone.disconnect()
        return _json({"ok": True})
    except DroneError as error:
        return _error(str(error))


@tool
def reconectar_dron() -> str:
    """Rehace la conexión radio si se perdió (también tras un vuelo con enlace caído)."""
    try:
        drone.reconnect()
        return _json({"ok": True, "nota": "Consulta estado_dron en unos segundos."})
    except DroneError as error:
        return _error(str(error))


@tool
def lista_previa(ctx: Context | None = None) -> str:
    """Comprobación previa al vuelo: problemas técnicos detectados, la lista que el usuario debe confirmar
    y cómo se le pedirá la confirmación (el servidor se la pregunta directamente)."""
    try:
        status = drone.status()
    except DroneError as error:
        return _error(str(error))
    problems = missions.preflight_problems(status, settings.min_battery_percent)
    try:
        elicitation = bool(ctx and ctx.session.check_client_capability(
            mcp_types.ClientCapabilities(elicitation=mcp_types.ElicitationCapability())))
    except Exception:
        elicitation = False
    method = ("elicitation (el usuario responde en su pantalla)" if elicitation else
              "permiso del cliente (Claude Code pregunta antes de cada herramienta)"
              if settings.confirm_mode == "permiso_cliente" else
              "NO DISPONIBLE: este cliente no puede preguntar al usuario; no se podrá despegar")
    return _json({"ok": not problems, "problemas_tecnicos": problems, "confirmacion_humana": method,
                  "modo": "simulador" if settings.simulate else "vuelo_real" if settings.flight_enabled else "dry_run",
                  "confirmar_con_el_usuario": [
                      "El dron está en el suelo, sobre superficie plana (no un peldaño).",
                      "Hay 1,5 m libres alrededor y por encima.",
                      "No hay personas ni mascotas debajo ni al lado.",
                      "Lo estás viendo y puedes decir «aterriza» en cualquier momento."]})


# =========================================================== cámara ========
@tool
def ver_camara() -> list:
    """Imagen actual de la cámara del dron, para verla y describir lo que hay ("¿qué ves?")."""
    try:
        frame = drone.snapshot()
    except DroneError as error:
        return [_error(str(error))]
    return [_json({"ok": True, "yaw_grados": frame.yaw_deg, "altura_m": frame.altitude_m,
                   "antiguedad_s": round(frame.age_seconds, 2)}), _jpeg(frame.jpeg)]


@tool
async def mirar(pregunta: str = "", barrido_gimbal: bool = False) -> list:
    """Mira con intención: devuelve la imagen (o un barrido a 0°, -15° y -30° de inclinación, en tierra)
    para responder a una pregunta concreta ("¿hay alguien en el salón?", "¿está la puerta abierta?")."""
    if barrido_gimbal and (problem := _ground_only()):
        return [_error(problem)]
    images, angles = [], [0, -15, -30] if barrido_gimbal else [None]
    try:
        for angle in angles:
            if angle is not None:
                await asyncio.to_thread(drone.gimbal_pitch, angle)
                await asyncio.sleep(1.2)
            images.append((await asyncio.to_thread(drone.snapshot)).jpeg)
        if barrido_gimbal:
            await asyncio.to_thread(drone.gimbal_pitch, 0)
    except DroneError as error:
        return [_error(str(error))]
    out = [_json({"ok": True, "pregunta": pregunta or "describe la escena", "angulos": angles,
                  "nota": "Responde a la pregunta mirando las imágenes; si no se distingue, dilo."})]
    if len(images) > 1:
        out.append(_jpeg(contact_sheet(images, columns=3)))
    out.extend(_jpeg(i) for i in images[-1:] if len(images) == 1)
    return out


@tool
def capturar(etiqueta: str = "", descripcion: str = "") -> list:
    """Foto guardada en el host (galería), a partir del vídeo del dron. Es la foto que el usuario puede
    ver, compartir y recibir en el móvil. Úsala para "hazme una foto"."""
    try:
        frame = drone.snapshot()
    except DroneError as error:
        return [_error(str(error))]
    item = media.add_bytes("foto", frame.jpeg, ".jpg", descripcion=descripcion,
                           etiquetas=[e.strip() for e in etiqueta.split(",")],
                           meta={"yaw": frame.yaw_deg, "altura": frame.altitude_m})
    return [_json({"ok": True, "id": item.id, "archivo": str(media.path(item))}), _jpeg(frame.jpeg)]


@tool
def hacer_foto() -> str:
    """Foto a resolución completa en la tarjeta SD del dron (no se puede descargar desde aquí;
    para una foto utilizable usa capturar). Solo en tierra."""
    if problem := _ground_only():
        return _error(problem)
    try:
        return _json({"ok": True, "respuesta": drone.photo(),
                      "nota": "Guardada en la SD del dron; descárgala con DJI Fly."})
    except DroneError as error:
        return _error(str(error))


@tool
async def rafaga(cantidad: int = 5, intervalo_s: float = 1.0) -> list:
    """Varias capturas seguidas (2-12) para ver qué cambia en unos segundos. Devuelve un mosaico."""
    if not 2 <= cantidad <= 12 or not 0.3 <= intervalo_s <= 30:
        return [_error("cantidad 2-12 e intervalo_s 0,3-30.")]
    shots = []
    try:
        for index in range(cantidad):
            shots.append((await asyncio.to_thread(frames.fresh, intervalo_s + 1)).jpeg)
            if index < cantidad - 1:
                await asyncio.sleep(intervalo_s)
    except DroneError as error:
        return [_error(str(error))]
    sheet = contact_sheet(shots, columns=4)
    item = media.add_bytes("rafaga", sheet, ".jpg", descripcion=f"Ráfaga de {cantidad} cada {intervalo_s}s")
    return [_json({"ok": True, "id": item.id, "capturas": len(shots)}), _jpeg(sheet)]


@tool
async def grabar_clip(segundos: int = 10, descripcion: str = "") -> str:
    """Graba un clip de vídeo MP4 en el host (galería) a partir del directo. 2-60 s. Sirve en tierra
    y también durante un vuelo (solo lectura)."""
    if not 2 <= segundos <= 60:
        return _error("segundos entre 2 y 60.")
    target = media.folder("clip")
    try:
        result = await asyncio.to_thread(record_clip, lambda: frames.fresh(max_age=3).jpeg,
                                         float(segundos), 8.0, target / f"clip-{datetime.now():%H%M%S}")
    except DroneError as error:
        return _error(str(error))
    item = media.register("clip", result["archivo"], descripcion=descripcion,
                          meta={k: v for k, v in result.items() if k != "archivo"})
    return _json({"ok": True, "id": item.id, "archivo": str(result["archivo"]), **{k: v for k, v in result.items()
                                                                                    if k != "archivo"}})


@tool
def grabar_video(accion: str) -> str:
    """Inicia ('iniciar') o para ('parar') la grabación en la tarjeta SD del dron (calidad completa,
    se descarga con DJI Fly). Para un clip utilizable desde aquí, usa grabar_clip."""
    if accion not in ("iniciar", "parar"):
        return _error("accion debe ser 'iniciar' o 'parar'.")
    if problem := _ground_only():
        return _error(problem)
    try:
        return _json({"ok": True, "respuesta": drone.record(accion == "iniciar")})
    except DroneError as error:
        return _error(str(error))


@tool
def mover_gimbal(grados: float | None = None, centrar: bool = False) -> str:
    """Inclina la cámara: grados entre -30 (mirar abajo) y 0 (horizonte), o centrar=true. Solo en tierra."""
    if problem := _ground_only():
        return _error(problem)
    try:
        if centrar:
            return _json({"ok": True, "respuesta": drone.gimbal_recenter()})
        if grados is None or not -30 <= grados <= 0:
            return _error("grados debe estar entre -30 y 0.")
        return _json({"ok": True, "respuesta": drone.gimbal_pitch(grados)})
    except DroneError as error:
        return _error(str(error))


# =========================================================== directo / centinela / avisos ==
@tool
def transmision() -> str:
    """Enlace al panel en directo (vídeo, batería, botón ATERRIZAR, centinela y galería) para abrirlo
    en el navegador o el móvil."""
    try:
        hub.status()
    except DroneError as error:
        return _error(str(error))
    url = hub.panel_url()
    return _json({"ok": True, "url_en_el_host": url,
                  "url_observador": hub.panel_url("observador"),
                  "roles": "operador: todo el panel · observador (para la familia): ver directo, eventos y "
                           "galería, y ATERRIZAR; no puede tocar el centinela. Ninguno puede despegar.",
                  "desde_el_mac": "ssh -N -L 8795:127.0.0.1:8795 <host>  y abre la misma URL",
                  "desde_el_movil": "arranca el hub con --lan y cambia 127.0.0.1 por la IP del host",
                  "nota": "La URL lleva el token de acceso: no la compartas."})


@tool
def encuadre_centinela(ignorar_celdas: list[str] | None = None) -> list:
    """Imagen actual con una rejilla A1..D4 (columnas A-D, filas 1-4) para elegir qué zonas debe
    ignorar el centinela (tele, pantalla, ventana con árboles). Las celdas ignoradas salen sombreadas."""
    try:
        zones = [vision.cells_to_zone(c) for c in ignorar_celdas or []]
        frame = drone.snapshot()
    except (ValueError, DroneError) as error:
        return [_error(str(error))]
    return [_json({"ok": True, "celdas_ignoradas": ignorar_celdas or [],
                   "siguiente": "centinela_iniciar(..., ignorar_celdas=[...]) con las celdas elegidas"}),
            _jpeg(vision.grid_overlay(frame.jpeg, zones))]


@tool
def centinela_iniciar(intervalo_s: float = 3.0, sensibilidad: float = 0.5, horario: str | None = None,
                      avisar: bool = True, ignorar_celdas: list[str] | None = None) -> str:
    """Activa el modo centinela: el dron POSADO vigila con su cámara y avisa al móvil si detecta cambios
    (personas, mascotas, puertas…). No vuela nunca. horario opcional "22:00-07:00". ignorar_celdas
    (p. ej. ["B2-C2"]) excluye zonas de la rejilla de encuadre_centinela."""
    try:
        zones = [list(vision.cells_to_zone(c)) for c in ignorar_celdas or []]
        return _json({"ok": True, **hub.sentinel("iniciar", intervalo_s=intervalo_s, sensibilidad=sensibilidad,
                                                 horario=horario, avisar=avisar, zonas_ignoradas=zones)})
    except (ValueError, DroneError) as error:
        return _error(str(error))


@tool
def centinela_parar() -> str:
    """Desactiva el modo centinela."""
    try:
        return _json({"ok": True, **hub.sentinel("parar")})
    except DroneError as error:
        return _error(str(error))


@tool
def centinela_estado() -> str:
    """Estado del centinela y estadísticas (frames, eventos, avisos)."""
    try:
        return _json({"ok": True, **hub.sentinel("estado")})
    except DroneError as error:
        return _error(str(error))


@tool
def eventos_recientes(cantidad: int = 10, con_imagenes: bool = True) -> list:
    """Eventos detectados por el centinela ("¿ha pasado algo esta noche?"), con sus imágenes marcadas."""
    try:
        events = hub.events()[:max(1, min(cantidad, 30))]
    except DroneError as error:
        return [_error(str(error))]
    out: list = [_json({"ok": True, "eventos": events})]
    if con_imagenes:
        shots = []
        for event in events[:9]:
            try:
                shots.append(media.path(media.get(event["media_id"])).read_bytes())
            except KeyError:
                continue
        if shots:
            out.append(_jpeg(contact_sheet(shots, columns=3)))
    return out


@tool
def enviar_aviso(texto: str, adjuntar_imagen: bool = True, titulo: str = "Dron") -> str:
    """Envía un aviso al móvil del usuario (ntfy / Telegram / webhook) con la imagen actual opcional."""
    image = None
    if adjuntar_imagen:
        try:
            image = drone.snapshot().jpeg
        except DroneError:
            image = None
    return _json({"ok": True, "canales": notifier.send(titulo, texto, image)})


# =========================================================== vuelo =========
def _images(record: missions.MissionRecord, limit: int = 8) -> list:
    out = []
    for frame in record.frames[:limit]:
        path = record.folder / frame["archivo"]
        if path.exists():
            out.append(_jpeg(path.read_bytes()))
    return out


def _start_flight_video(record: missions.MissionRecord) -> tuple[threading.Event, threading.Thread, dict]:
    """Vídeo del vuelo en la galería (solo lectura del preview), en paralelo a la misión."""
    stop, out = threading.Event(), {}

    def run():
        try:
            budget = missions.MotionProgram.from_dict(record.program).budget_seconds
            out.update(record_clip(lambda: frames.fresh(max_age=3).jpeg, budget + 60, 8.0,
                                   media.folder("clip") / f"vuelo-{record.mission_id}", stop))
        except DroneError as error:
            out["error"] = str(error)

    thread = threading.Thread(target=run, daemon=True, name="flight-video")
    thread.start()
    return stop, thread, out


def _after_flight(record: missions.MissionRecord, station: str | None, hop: dict | None) -> dict:
    """Ubicación + análisis automático + memoria + aviso. Nunca lanza: el vuelo ya ocurrió."""
    try:
        status = drone.status()
    except DroneError:
        status = {}
    info = {}
    if station:
        try:
            info = home.station(station)
        except MapError:
            info = {}
        patrols.at_station(station)
    elif hop is None:
        patrols.at_station(None)  # vuelo fuera del mapa: ubicación desconocida
    if hop is not None:
        t = status.get("telemetry") or {}
        patrols.add_hop({**hop, "mision": record.mission_id, "orientacion_final": t.get("yaw_deg"),
                         "distancia": "no medida"})
    estimate = None
    if station and record.frames:
        for frame in record.frames:  # el dron aprende cómo se ve cada estación desde su propia cámara
            try:
                places.add(station, (record.folder / frame["archivo"]).read_bytes(), origin="dron",
                           yaw=frame.get("yaw_grados"), note=record.mission_id)
            except OSError:
                pass
    elif record.frames and places_module.available() and places.references():
        try:  # vuelo fuera de una estación conocida: ¿dónde estaba?
            shots = [(record.folder / f["archivo"]).read_bytes() for f in record.frames]
            estimate = places.rank(shots)
            if estimate["confianza"] == "alta" and hop is None:
                patrols.at_station(estimate["candidatas"][0]["estacion"])
        except Exception:
            estimate = None
    where = analysis.location(status, station=station or patrols.where().estacion, station_info=info,
                              hops=patrols.where().saltos if hop is not None else None)
    if estimate:
        where["estimacion_por_imagen"] = estimate
    if not settings.auto_analysis or not record.frames:
        return {"ubicacion": where}
    previous = None
    if station:
        visits = [v for v in report.missions_for_station(settings.missions_dir, station)
                  if v["mission_id"] != record.mission_id]
        previous = visits[-1] if visits else None
    notes = info.get("observaciones") or []
    try:
        result = analysis.analyze_mission(record, where, previous_note=notes[-1]["texto"] if notes else None,
                                          previous_mission=previous)
    except Exception as error:  # el análisis es un extra: nunca tumba el informe del vuelo
        return {"ubicacion": where, "error": f"análisis no disponible: {error}"}
    if station and result.get("resumen"):
        try:
            home.add_observation(station, "[auto] " + result["resumen"], record.mission_id)
        except MapError:
            pass
    if result.get("personas_detectadas"):
        views = result.get("vistas_con_personas") or [1]
        index = max(0, min(len(record.frames) - 1, views[0] - 1))
        jpeg = (record.folder / record.frames[index]["archivo"]).read_bytes()
        result["aviso"] = notifier.send(f"🛸 Personas en {station or 'el vuelo'}", result["resumen"],
                                        analysis.mark_people(jpeg), priority="high",
                                        extra={"mision": record.mission_id, "ubicacion": where})
        journal.write("personas_detectadas", mision=record.mission_id, estacion=station, vistas=views)
    return result


def _fly(kind: str, program: dict, *, operador_confirma: bool, confirmed_by: str = "desconocido",
         station: str | None = None, hop: dict | None = None,
         pitch: float | None = None, notes: list[str] | None = None, grabar_en_sd: bool = False) -> list:
    """Ruta común de todos los vuelos: admisión, dry-run, ajustes en tierra, misión, informe."""
    if operador_confirma is not True:
        return [_error("Falta la confirmación explícita del usuario. Llama a lista_previa, léesela y repite "
                       "con operador_confirma=true solo tras su «sí».")]
    try:
        status = drone.status()
        missions.validate(program, status)
    except (DroneError, MissionRejected) as error:
        return [_error(str(error))]
    problems = missions.preflight_problems(status, settings.min_battery_percent)
    dry_run = not settings.flight_enabled and not settings.simulate
    if problems and not dry_run:
        return [_json({"ok": False, "no_despega": problems})]
    record = missions.new_record(settings.missions_dir, kind, station, program, dry_run)
    record.notes.extend(notes or [])
    if dry_run:
        record.notes.append("DRY-RUN: el programa es válido pero los vuelos están desactivados "
                            "(AI_DRONE_FLIGHT_ENABLED=1 en el host para volar de verdad).")
        record.result = {"volado": False, "problemas_que_impedirian_despegar": problems}
        record.save()
        journal.write("vuelo_dry_run", mision=record.mission_id, programa=program)
        return [_json({"ok": True, "dry_run": True, "mision": record.mission_id, "programa": program,
                       "notas": record.notes, "problemas_preflight": problems})]
    if not _mission_lock.acquire(blocking=False):
        return [_error("Ya hay una misión en curso.")]
    journal.write("despegue_autorizado", mision=record.mission_id, tipo=kind, estacion=station,
                  confirmacion_humana=confirmed_by, bateria=(status.get("telemetry") or {}).get("battery_percent"))
    recording = False
    video = None
    try:
        if pitch is not None:
            try:
                drone.gimbal_pitch(pitch)
            except DroneError as error:
                record.notes.append(f"No se pudo ajustar el gimbal ({error}); se vuela con el actual.")
        if grabar_en_sd:
            try:
                drone.record(True)
                recording = True
            except DroneError as error:
                record.notes.append(f"No se pudo iniciar la grabación en SD ({error}).")
        if settings.auto_video:
            video = _start_flight_video(record)
        if settings.simulate:
            # AI_DRONE_SIM_SPEED: fracción de la duración real (0 = instantáneo, 1 = tiempo real)
            simulate_execute(record, operator_confirmed=True,
                             speed=float(os.environ.get("AI_DRONE_SIM_SPEED", "0.15")))
        else:
            missions.execute(drone.new_mission_client, drone.new_client, record, operator_confirmed=True)
    except Exception as error:  # el ejecutor ya intentó aterrizar; se informa sin ocultar nada
        record.result = {"failure": f"excepcion: {error}"}
        record.save()
    finally:
        _mission_lock.release()
    video_info = None
    if video is not None:
        stop, thread, out = video
        stop.set()
        thread.join(timeout=150)
        if out.get("archivo"):
            item = media.register("clip", out["archivo"], descripcion=f"Vuelo {kind}",
                                  etiquetas=[station or kind, "vuelo"], meta={"mision": record.mission_id,
                                                                            "frames": out.get("frames")})
            video_info = {"id": item.id, "archivo": str(out["archivo"]), "frames": out.get("frames")}
        elif out.get("error"):
            record.notes.append(f"Vídeo del vuelo no disponible: {out['error']}")
    if recording:
        try:
            drone.record(False)
        except DroneError as error:
            record.notes.append(f"Para la grabación a mano: {error}")
    result = record.result or {}
    journal.write("vuelo_terminado", mision=record.mission_id, fallo=result.get("failure"),
                  capturas=len(record.frames))
    for frame in record.frames:
        media.register("mision", record.folder / frame["archivo"], etiquetas=[station or kind],
                       meta={"mision": record.mission_id, "yaw": frame.get("yaw_grados")})
    automatic = _after_flight(record, station, hop)
    record.result = {**result, "analisis": automatic, "video": video_info}
    record.save()
    follow_up = []
    if result.get("needs_landing_confirmation"):
        follow_up.append("El controlador pide confirmar el aterrizaje: pregunta al usuario si lo ve posado y, "
                         "si dice que sí, llama a confirmar_aterrizaje.")
    if result.get("needs_operator_ground_confirmation"):
        follow_up.append("Pide al usuario que confirme dron en el suelo con motores parados y llama a "
                         "confirmar_en_suelo (necesario antes del siguiente vuelo).")
    if result.get("failure"):
        follow_up.append("La misión terminó con fallo: que el usuario compruebe visualmente el dron.")
    if station:
        follow_up.append("El análisis automático ya se guardó en la memoria ([auto]). Si ves algo más en las "
                         f"imágenes, añádelo con anotar_observacion('{station}', ..., mision_id='{record.mission_id}').")
    summary = {"ok": not result.get("failure"), "mision": record.mission_id, "resultado": result,
               "analisis_automatico": automatic, "video": video_info,
               "capturas": record.frames, "notas": record.notes, "siguiente": follow_up}
    return [_json(summary), *_images(record)]


def _ground_if_needed():
    """La persona acaba de declarar (en la confirmación) que el dron está posado y con motores parados:
    se registra ante el controlador si lo pide, con la telemetría confirmándolo."""
    status = drone.status()
    t = status.get("telemetry") or {}
    if status.get("possible_airborne") and t.get("motors_on") is False and t.get("flying") is False:
        drone.confirm_ground()


class _Confirmacion(BaseModel):
    confirmo: bool = Field(description="Márcalo solo si lo has comprobado tú, ahora, con el dron a la vista.")


CHECKLIST = ("• El dron está en el suelo, en superficie plana (no un peldaño).\n"
             "• Hay 1,5 m libres alrededor y por encima.\n"
             "• No hay personas ni mascotas debajo ni al lado.\n"
             "• Lo estás viendo y podrás decir «aterriza».")


async def _human_confirms(ctx: Context | None, message: str) -> tuple[str | None, str]:
    """Pregunta AL HUMANO, no al modelo (MCP elicitation). Devuelve (error, método)."""
    if ctx is not None:
        try:
            supported = ctx.session.check_client_capability(
                mcp_types.ClientCapabilities(elicitation=mcp_types.ElicitationCapability()))
        except Exception:
            supported = False
        if supported:
            try:
                result = await ctx.elicit(message=message, schema=_Confirmacion)
            except Exception as error:
                return f"No se pudo pedir la confirmación al usuario: {error}", "elicitation"
            if result.action == "accept" and result.data.confirmo is True:
                return None, "elicitation"
            return ("El usuario NO ha confirmado. No lo intentes de nuevo sin una petición nueva suya.",
                    "elicitation")
    if settings.confirm_mode == "permiso_cliente":
        # El cliente (Claude Code) pide permiso al humano antes de cada llamada a herramienta:
        # las herramientas de vuelo NUNCA deben estar en la lista de permitidas automáticamente.
        return None, "permiso_cliente"
    return ("Este cliente no puede preguntar al usuario directamente (MCP elicitation), así que no se "
            "despega. Usa un cliente compatible o, en Claude Code sin autoaprobación de herramientas, "
            "AI_DRONE_CONFIRMACION=permiso_cliente."), "ninguno"


async def _confirmed_flight(ctx, kind: str, program_factory, operador_confirma: bool, *,
                            message: str | None = None, before_flight=None, **options) -> list:
    if operador_confirma is not True:
        return [_error("Llama primero a lista_previa, léesela al usuario y repite con operador_confirma=true.")]
    try:
        program, notes = program_factory()
    except (DroneError, MissionRejected, MapError) as error:
        return [_error(str(error))]
    dry_run = not settings.flight_enabled and not settings.simulate
    method = "no_requerida_dry_run"
    if not dry_run:
        refusal, method = await _human_confirms(ctx, message or f"¿Autorizas el despegue ({kind})?\n{CHECKLIST}")
        if refusal:
            journal.write("despegue_rechazado", tipo=kind, metodo=method, motivo=refusal)
            return [_error(refusal)]
        if before_flight is not None:
            try:
                await asyncio.to_thread(before_flight)
            except DroneError as error:
                return [_error(str(error))]
    return await asyncio.to_thread(_fly, kind, program, operador_confirma=True, confirmed_by=method,
                                   notes=notes, **options)


@tool
async def prueba_estacionario(segundos: float = 3.0, operador_confirma: StrictBool = False,
                              ctx: Context | None = None) -> list:
    """Primer vuelo de prueba: despega, se mantiene quieto `segundos` (1-15) y aterriza.
    El servidor pedirá la confirmación de seguridad directamente al usuario."""
    if not 1 <= segundos <= 15:
        return [_error("segundos entre 1 y 15.")]
    return await _confirmed_flight(ctx, "estacionario", lambda: (missions.hover_program(segundos), []),
                                   operador_confirma)


@tool
async def panoramica(vistas: int = 4, pitch_gimbal: float = 0.0, grabar_en_sd: StrictBool = False,
                     operador_confirma: StrictBool = False, ctx: Context | None = None) -> list:
    """Despega aquí, gira 360° parando en `vistas` direcciones para capturar, y aterriza en el mismo sitio.
    pitch_gimbal (-30..0) se fija en tierra. grabar_en_sd graba el vuelo completo en la SD."""
    if not -30 <= pitch_gimbal <= 0:
        return [_error("pitch_gimbal entre -30 y 0.")]

    def build():
        program, used, notes = missions.fit_panorama(drone.status(), vistas, settings.yaw_channel)
        return program, notes
    return await _confirmed_flight(ctx, f"panorámica de {vistas} vistas", build, operador_confirma,
                                   pitch=pitch_gimbal, grabar_en_sd=grabar_en_sd)


@tool
async def explorar_estacion(estacion: str, grabar_en_sd: StrictBool = False, operador_confirma: StrictBool = False,
                            ctx: Context | None = None) -> list:
    """Misión de una estación del mapa de la casa (el dron ya colocado según su donde_colocar).
    Devuelve las imágenes para analizarlas y compararlas con la visita anterior."""
    try:
        spec = home.station(estacion).get("mision") or {}
    except MapError as error:
        return [_error(str(error))]

    def build():
        program, used, notes = missions.fit_panorama(drone.status(), int(spec.get("vistas", 4)),
                                                     settings.yaw_channel)
        return program, notes
    return await _confirmed_flight(ctx, f"estación {estacion}", build, operador_confirma, station=estacion,
                                   pitch=spec.get("pitch_gimbal"), grabar_en_sd=grabar_en_sd)


@tool
async def ejecutar_programa(programa: dict, operador_confirma: StrictBool = False,
                            ctx: Context | None = None) -> list:
    """Programa de movimiento a medida (formato neo2-control v1). Pasos: hold{seconds},
    rotate{degrees,channel,timeout_seconds}, translate{seconds,right,forward,up} (canales normalizados,
    no metros). Siempre termina aterrizando. Se valida contra el perfil activo antes de despegar."""
    return await _confirmed_flight(ctx, "programa a medida", lambda: (programa, []), operador_confirma)


@tool
async def aterrizar(forzoso: StrictBool = False) -> str:
    """ATERRIZA YA. Úsalo sin preguntar ante cualquier duda o si el usuario dice para/baja/aterriza.
    forzoso=true envía FORCE_LANDING (no probado en vuelo: solo si el normal no baja el dron)."""
    try:
        result = await asyncio.to_thread(drone.land, force=forzoso)
    except DroneError as error:
        return _error(f"{error} — si el dron sigue en el aire, usa la app DJI Fly o el botón del dron.")
    try:
        state = drone.summary()
    except DroneError as error:
        state = {"error": str(error)}
    return _json({"ok": True, "respuesta": {k: v for k, v in result.items() if k != "status"}, "estado": state})


@tool
async def confirmar_aterrizaje(zona_despejada: StrictBool = False, ctx: Context | None = None) -> str:
    """Úsalo cuando el resultado de un vuelo diga que el controlador pide confirmar el aterrizaje: el dron
    está DETENIDO EN EL AIRE sobre el suelo (protección de aterrizaje) y espera que una persona confirme
    que la zona de debajo está despejada para terminar de bajar. El servidor se lo pregunta al usuario."""
    if zona_despejada is not True:
        return _error("Pregunta al usuario si la zona bajo el dron está despejada y repite con zona_despejada=true.")
    refusal, method = await _human_confirms(
        ctx, "El dron está detenido sobre el suelo esperando para terminar de aterrizar. "
             "¿Está despejada la zona justo debajo (sin personas, mascotas ni objetos)?")
    if refusal:
        return _error(refusal + " Si quieres que baje igualmente, usa aterrizar.")
    try:
        drone.confirm_landing()
        journal.write("aterrizaje_confirmado", metodo=method)
        return _json({"ok": True})
    except DroneError as error:
        return _error(str(error))


@tool
async def confirmar_en_suelo(usuario_lo_ve_en_suelo: StrictBool = False, ctx: Context | None = None) -> str:
    """Declaración humana tras un vuelo: dron en el suelo y motores parados. Desbloquea el siguiente vuelo
    (y reinicia un fallo del controlador si lo hubiera). El servidor se lo pregunta al usuario."""
    if usuario_lo_ve_en_suelo is not True:
        return _error("Pregunta al usuario si ve el dron en el suelo con motores parados.")
    refusal, method = await _human_confirms(ctx, "¿Ves el dron posado en el suelo con los motores parados?")
    if refusal:
        return _error(refusal)
    try:
        drone.confirm_ground()
        journal.write("suelo_confirmado", metodo=method)
        return _json({"ok": True, "estado": drone.summary()})
    except DroneError as error:
        return _error(str(error))


# =========================================================== planos ==========
def _floor_image(floor: str, *, route: str | None = None, drone_station: str | None = None, grid: bool = False,
                 source: str = "plano") -> bytes:
    # MapError si la planta no tiene plano: quien llama omite la imagen.
    return plans.floor_image(home, floor, route=route, drone_station=drone_station, grid=grid, source=source)


@tool
def plano_ver(planta: str | None = None, ruta: str | None = None, rejilla: StrictBool = False,
              fuente: str = "plano") -> list:
    """Plano de una planta (o de todas) con las estaciones, la posición conocida del dron y, si se pide, el
    orden de una ruta. rejilla=true añade una rejilla en % para colocar estaciones con estacion_en_plano.
    fuente: 'plano' (arquitectura) o 'mapa_robot' (mapa de la Roborock)."""
    floors = home.floors()
    if not floors:
        return [_error("No hay planos. Regístralos con plano_registrar.")]
    selected = [planta] if planta else list(floors)
    where = patrols.where().estacion
    out: list = [_json({"ok": True, "plantas": {k: v.get("nombre") for k, v in floors.items()},
                        "dron_en": where, "nota": "Los números son el orden de la ruta: el dron NO vuela entre "
                                                  "estaciones; las coordenadas van en % del plano (x, y)."})]
    try:
        for floor in selected:
            out.append(_jpeg(_floor_image(floor, route=ruta, drone_station=where, grid=rejilla, source=fuente)))
    except MapError as error:
        return [_error(str(error))]
    return out


@tool
def estacion_en_plano(estacion: str, x: float, y: float) -> list:
    """Coloca (o mueve) una estación sobre el plano de su planta, en % (x, y). Devuelve el plano para revisar."""
    try:
        info = home.place_station(estacion, plans.validate_xy(x, y))
        return [_json({"ok": True, "estacion": estacion, "plano_xy": info["plano_xy"]}),
                _jpeg(_floor_image(info["planta"], drone_station=None))]
    except (MapError, ValueError) as error:
        return [_error(str(error))]


@tool
def renombrar_estacion(actual: str, nuevo: str) -> str:
    """Renombra una estación y actualiza rutas y comprobaciones que la usan."""
    try:
        result = home.rename_station(actual, nuevo)
    except MapError as error:
        return _error(str(error))
    # El historial también: sin esto, comparar visitas e informes perderían las misiones anteriores.
    updated = 0
    for path in settings.missions_dir.glob("*/mision.json"):
        data = json.loads(path.read_text())
        if data.get("station") == actual:
            data["station"] = nuevo
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str))
            updated += 1
    if patrols.where().estacion == actual:
        patrols.at_station(nuevo)
    places.rename_station(actual, nuevo)
    journal.write("estacion_renombrada", antes=actual, ahora=nuevo, misiones=updated)
    return _json({"ok": True, **result, "misiones_actualizadas": updated})


@tool
def plano_registrar(planta: str, nombre: str, imagen: str | None = None, mapa_robot: str | None = None) -> str:
    """Registra una planta y su(s) imagen(es) (ruta de fichero en el host): plano de arquitectura y/o
    mapa de la Roborock. Las copia junto al mapa de la casa."""
    import shutil as _shutil
    copied = {}
    try:
        for kind, source in (("plano", imagen), ("mapa_robot", mapa_robot)):
            if not source:
                continue
            src = Path(source).expanduser()
            if not src.is_file() or src.suffix.lower() not in (".jpg", ".jpeg", ".png"):
                return _error(f"No encuentro la imagen {src} (jpg o png).")
            target_dir = settings.map_path.parent / "planos"
            target_dir.mkdir(parents=True, exist_ok=True)
            target = target_dir / f"{planta}_{'arquitectura' if kind == 'plano' else 'roborock'}{src.suffix.lower()}"
            _shutil.copyfile(src, target)
            copied[kind] = f"planos/{target.name}"
        return _json({"ok": True, "planta": home.set_floor(planta, nombre=nombre, **copied)})
    except MapError as error:
        return _error(str(error))


@tool
async def localizar_por_imagen(barrido_gimbal: StrictBool = False, fijar_si_seguro: StrictBool = True) -> list:
    """¿En qué estancia está el dron? Compara lo que ve con las fotos de referencia de cada estación
    (tuyas y del propio dron) con reconocimiento local, sin balizas ni enviar fotos fuera. Devuelve las
    estancias candidatas con su confianza y las imágenes para que lo confirmes. Con confianza alta fija
    la ubicación sola. barrido_gimbal=true mira también hacia abajo (más pistas, solo en tierra)."""
    if barrido_gimbal and (problem := _ground_only()):
        return [_error(problem)]
    shots = []
    try:
        for angle in ([0, -20] if barrido_gimbal else [None]):
            if angle is not None:
                await asyncio.to_thread(drone.gimbal_pitch, angle)
                await asyncio.sleep(1.2)
            shots.append((await asyncio.to_thread(drone.snapshot)).jpeg)
        if barrido_gimbal:
            await asyncio.to_thread(drone.gimbal_pitch, 0)
    except DroneError as error:
        return [_error(str(error))]
    refs = places.references()
    if not refs:
        return [_error("No hay fotos de referencia. Añádelas con referencia_desde_fichero / referencia_desde_camara "
                       "(o mándalas al bot de Telegram con el nombre de la estancia), o vuela alguna estación.")]
    if not places_module.available():
        sample = [(f"{r.estacion}", places.image(r)) for r in refs[:12]]
        return [_json({"ok": True, "metodo": "visual (sin OpenCV)", "instruccion": "Compara tú la primera imagen "
                       "con las referencias y dilo con tu confianza; fija con fijar_ubicacion."}),
                _jpeg(shots[0]), _jpeg(plans.labeled_sheet(sample))]
    result = await asyncio.to_thread(places.rank, shots)
    fixed = None
    if fijar_si_seguro and result["confianza"] == "alta":
        fixed = result["candidatas"][0]["estacion"]
        patrols.at_station(fixed)
        journal.write("ubicacion_fijada", estacion=fixed, metodo="reconocimiento_local")
    by_id = {r.id: r for r in refs}
    sheet = [(f"{c['estacion']} · {c['puntuacion']:.0f}", places.image(by_id[c["referencia"]]))
             for c in result["candidatas"] if c["referencia"] in by_id]
    advice = ("Ubicación fijada." if fixed else
              "Confianza insuficiente: mira las imágenes; si lo ves claro, fíjala con fijar_ubicacion, si no, "
              "pregunta al usuario. Más fotos de referencia de esa estancia mejoran el resultado.")
    return [_json({"ok": True, "metodo": "reconocimiento local (ORB + RANSAC)", **result, "fijada": fixed,
                   "siguiente": advice}),
            _jpeg(shots[0]), _jpeg(plans.labeled_sheet(sheet))]


@tool
def referencia_desde_fichero(estacion: str, rutas: list[str], nota: str = "") -> str:
    """Añade fotos de referencia de una estancia desde ficheros del host (p. ej. fotos del móvil copiadas
    o adjuntas). Consejo: 4-8 fotos por estancia, a ~1 m de altura, mirando en distintas direcciones."""
    try:
        station = _resolve_station(estacion)
    except MapError as error:
        return _error(str(error))
    added, failed = [], []
    for raw in rutas[:20]:
        path = Path(raw).expanduser()
        try:
            if path.suffix.lower() not in (".jpg", ".jpeg", ".png", ".heic", ".webp"):
                raise ValueError("formato no soportado")
            added.append(places.add(station, path.read_bytes(), origin="usuario", note=nota).id)
        except Exception as error:  # una foto mala no invalida las demás
            failed.append(f"{path.name}: {error}")
    journal.write("referencias_anadidas", estacion=station, cantidad=len(added))
    return _json({"ok": bool(added), "estacion": station, "anadidas": len(added), "fallidas": failed,
                  "total_estacion": len(places.references(station))})


@tool
async def referencia_desde_camara(estacion: str, nota: str = "") -> list:
    """Guarda lo que ve ahora el dron como referencia de una estancia (con su orientación)."""
    try:
        station = _resolve_station(estacion)
        frame = await asyncio.to_thread(drone.snapshot)
    except (MapError, DroneError) as error:
        return [_error(str(error))]
    ref = places.add(station, frame.jpeg, origin="dron", yaw=frame.yaw_deg, note=nota or "manual")
    return [_json({"ok": True, "estacion": station, "referencia": ref.id,
                   "total_estacion": len(places.references(station))}), _jpeg(frame.jpeg)]


@tool
def referencias_ver(estacion: str | None = None) -> list:
    """Fotos de referencia guardadas: resumen por estancia (tuyas / del dron) y mosaico."""
    summary = places.summary()
    stations = home.load()["estaciones"]
    missing = [s for s in stations if s not in summary]
    out: list = [_json({"ok": True, "por_estacion": summary, "sin_referencias": missing,
                        "reconocimiento_local": places_module.available()})]
    try:
        refs = places.references(_resolve_station(estacion)) if estacion else places.references()
    except MapError as error:
        return [_error(str(error))]
    if refs:
        out.append(_jpeg(plans.labeled_sheet([(f"{r.estacion} · {r.origen} · {r.id}", places.image(r))
                                              for r in refs[-12:]])))
    return out


@tool
def referencia_borrar(id: str) -> str:
    """Elimina una foto de referencia (por ejemplo, una borrosa o de otra estancia)."""
    return _json({"ok": places.remove(id)})


@tool
def fijar_ubicacion(estacion: str | None) -> str:
    """Fija dónde está el dron ahora (tras confirmarlo con el usuario o con localizar_por_imagen).
    estacion=None si no está en ninguna estación conocida."""
    if estacion is not None:
        try:
            home.station(estacion)
        except MapError as error:
            return _error(str(error))
    patrols.at_station(estacion)
    journal.write("ubicacion_fijada", estacion=estacion)
    return _json({"ok": True, "estacion": estacion})


# =========================================================== aprender la casa ==
def _label_mission(mission_id: str, station: str, reason: str, ficha: str = "") -> dict:
    """Etiqueta un vuelo con su estación: historial, referencias del dron, ubicación y ficha."""
    data = report.load_mission(settings.missions_dir, mission_id)
    folder = data.pop("_folder")
    data["station"] = station
    data.setdefault("result", {})
    if isinstance(data["result"], dict):
        data["result"]["etiquetado"] = {"estacion": station, "motivo": reason}
    (folder / "mision.json").write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    added = 0
    for frame in data.get("frames", []):
        path = folder / frame["archivo"]
        if path.exists():
            places.add(station, path.read_bytes(), origin="dron", yaw=frame.get("yaw_grados"), note=mission_id)
            added += 1
    patrols.at_station(station)
    if ficha:
        home.add_observation(station, "[ficha] " + ficha, mission_id)
    journal.write("mision_etiquetada", mision=mission_id, estacion=station, motivo=reason, referencias=added)
    return {"estacion": station, "motivo": reason, "referencias_nuevas": added}


@tool
async def descubrir_estancia(vistas: int = 6, operador_confirma: StrictBool = False,
                             ctx: Context | None = None) -> list:
    """El dron está en algún sitio de la casa que no se le ha dicho: despega, gira 360° capturando, aterriza
    y SE AUTOETIQUETA. Primero compara con sus referencias; si no basta, Claude identifica la estancia con
    las descripciones del mapa. Con confianza alta guarda las vistas como referencias de esa estancia; si no,
    te devuelve las imágenes para que decidas tú (etiquetar_mision) o preguntes al usuario."""
    def build():
        program, used, notes = missions.fit_panorama(drone.status(), vistas, settings.yaw_channel)
        return program, notes
    out = await _confirmed_flight(ctx, "descubrimiento de estancia", build, operador_confirma,
                                  before_flight=_ground_if_needed)
    try:
        flight = json.loads(out[0])
    except (ValueError, TypeError):
        return out
    if not flight.get("ok") or flight.get("dry_run") or not flight.get("capturas"):
        return out
    record = report.load_mission(settings.missions_dir, flight["mision"])
    frames = [(record["_folder"] / f["archivo"]).read_bytes() for f in record["frames"]]
    local = None
    if places_module.available() and places.references():
        local = await asyncio.to_thread(places.rank, frames)
    claude = None
    if vision.enabled():
        try:
            claude = await asyncio.to_thread(analysis.classify_room, frames, home.load()["estaciones"])
        except vision.VisionUnavailable as error:
            claude = {"error": str(error)}
    station, reason = analysis.decide_room(local, claude)
    decision: dict = {"referencias": local, "claude": claude, "motivo": reason}
    if station:
        decision.update(_label_mission(flight["mision"], station, reason, (claude or {}).get("ficha", "")))
    else:
        rooms = {n: f"{i.get('planta')}: {i.get('descripcion', '')}" for n, i in home.load()["estaciones"].items()}
        decision.update(estacion=None, estancias_posibles=rooms,
                        siguiente="Mira las capturas y las estancias posibles. Si lo ves claro, llama a "
                                  f"etiquetar_mision('{flight['mision']}', <estación>, ficha=...); si no, "
                                  "pregunta al usuario dónde está el dron. Si es una estancia nueva, créala con "
                                  "guardar_estacion y colócala con estacion_en_plano.")
    flight["autoetiquetado"] = decision
    return [_json(flight), *out[1:]]


@tool
def etiquetar_mision(mision_id: str, estacion: str, ficha: str = "") -> str:
    """Etiqueta un vuelo con la estancia donde se hizo (lo decides tú mirando las imágenes o lo dice el
    usuario): sus vistas pasan a ser referencias para reconocerla. ficha: objetos fijos que se ven."""
    try:
        station = _resolve_station(estacion)
        return _json({"ok": True, **_label_mission(mision_id, station, "etiquetado manual", ficha)})
    except (MapError, KeyError) as error:
        return _error(f"No se pudo etiquetar: {error}")


@tool
def inspeccion_inicial(planta: str | None = None, incluir_exterior: StrictBool = False) -> str:
    """«Aprende la casa»: prepara una patrulla por todas las estaciones del mapa (por plantas). En cada una
    el dron guarda sus vistas como referencias etiquetadas y una ficha de lo que ve. Después ya reconoce las
    estancias sin fotos del usuario. Se recorre con patrulla_siguiente, como cualquier patrulla."""
    data = home.load()
    floor_order = list(data["plantas"]) or sorted({i.get("planta") for i in data["estaciones"].values()})
    stations = []
    for floor in floor_order:
        if planta and floor != planta:
            continue
        for name, info in data["estaciones"].items():
            if info.get("planta") == floor and (incluir_exterior or not info.get("exterior")):
                stations.append(name)
    if not stations:
        return _error("No hay estaciones que inspeccionar con esos filtros.")
    try:
        home.set_route("inspeccion_inicial", stations)
    except MapError as error:
        return _error(str(error))
    started = json.loads(patrulla_iniciar("inspeccion_inicial"))
    pending = [s for s in stations if not places.references(s)]
    return _json({**started, "objetivo": "aprender a reconocer cada estancia con la cámara del dron",
                  "estancias_sin_referencias": pending})


# =========================================================== agenda ==========
@tool
def agenda_programar(tipo: str, hora: str, dias: str | list[str] = "diario", parametros: dict | None = None,
                     descripcion: str = "") -> str:
    """Programa una tarea periódica (la ejecuta el hub aunque Claude esté cerrado). NUNCA despega.
    tipo: comprobacion {nombre, avisar: si_alerta|siempre|nunca} · foto {etiqueta, descripcion, avisar} ·
    timelapse {nombre, pitch_gimbal} · resumen {horas} · centinela {accion: on|off, intervalo_s, sensibilidad,
    zonas_ignoradas} · recordatorio {texto}. hora "HH:MM"; dias: diario | laborables | finde | "lun,mie,vie".
    Para patrullas usa un recordatorio: el vuelo lo inicia siempre una persona en casa."""
    try:
        if tipo == "comprobacion":
            home.check((parametros or {}).get("nombre", ""))
        return _json({"ok": True, "tarea": hub.agenda("crear", tipo=tipo, hora=hora, dias=dias,
                                                      parametros=parametros or {}, descripcion=descripcion)})
    except (MapError, DroneError) as error:
        return _error(str(error))


@tool
def agenda_listar() -> str:
    """Tareas programadas, con su última ejecución y resultado."""
    try:
        return _json({"ok": True, "tareas": hub.agenda("listar")})
    except DroneError as error:
        return _error(str(error))


@tool
def agenda_borrar(id: str) -> str:
    """Elimina una tarea programada."""
    try:
        return _json({"ok": True, **hub.agenda("borrar", id=id)})
    except DroneError as error:
        return _error(str(error))


@tool
def agenda_activar(id: str, activa: StrictBool = True) -> str:
    """Pausa (activa=false) o reanuda una tarea programada sin borrarla."""
    try:
        return _json({"ok": True, "tarea": hub.agenda("activar" if activa else "desactivar", id=id)})
    except DroneError as error:
        return _error(str(error))


@tool
async def agenda_ejecutar_ahora(id: str) -> str:
    """Ejecuta ya una tarea programada (para probarla)."""
    try:
        return _json({"ok": True, "resultado": await asyncio.to_thread(hub.agenda, "ejecutar", id=id)})
    except DroneError as error:
        return _error(str(error))


@tool
async def timelapse_video(nombre: str, fps: int = 6) -> str:
    """Monta el vídeo de un timelapse programado con todas sus fotos, en orden."""
    items = sorted([i for i in media.all() if f"timelapse-{nombre}" in i.etiquetas], key=lambda i: i.fecha)
    if len(items) < 2:
        return _error(f"El timelapse '{nombre}' tiene {len(items)} foto(s); hacen falta al menos 2.")
    from .frames import encode_clip
    shots = [media.path(i).read_bytes() for i in items]
    info = await asyncio.to_thread(encode_clip, shots, max(1, min(fps, 30)),
                                   media.folder("clip") / f"timelapse-{nombre}-{datetime.now():%Y%m%d}")
    item = media.register("clip", info["archivo"], descripcion=f"Timelapse {nombre}", etiquetas=["timelapse", nombre],
                          meta={"fotos": len(shots), "desde": items[0].fecha, "hasta": items[-1].fecha})
    return _json({"ok": True, "id": item.id, "archivo": str(info["archivo"]), "fotos": len(shots)})


# =========================================================== patrulla / ubicación / saltos ==
@tool
def ubicacion_actual() -> list:
    """Dónde está el dron según el sistema: estación del mapa, planta, orientación, altura, GPS (en
    exterior) y saltos experimentales desde la estación. En interior no hay coordenadas."""
    try:
        status = drone.status()
    except DroneError as error:
        return [_error(str(error))]
    where = patrols.where()
    info = {}
    if where.estacion:
        try:
            info = home.station(where.estacion)
        except MapError:
            info = {}
    state = patrols.load()
    text = _json({"ok": True, **analysis.location(status, station=where.estacion, station_info=info,
                                                  hops=where.saltos or None),
                  "desde": where.fecha,
                  "patrulla": None if state is None else {"ruta": state.ruta, "estacion": state.actual,
                                                          "paso": f"{state.indice + 1}/{len(state.estaciones)}"}})
    if info.get("planta") and info.get("plano_xy"):
        try:
            return [text, _jpeg(_floor_image(info["planta"], drone_station=where.estacion))]
        except MapError:
            pass
    return [text]


@tool
def patrulla_iniciar(ruta: str = "patrulla_casa") -> str:
    """Empieza una patrulla encadenada. Después solo hay que repetir patrulla_siguiente: el usuario mueve
    el dron a la estación indicada y confirma; el sistema vuela, analiza, anota, avisa y avanza."""
    try:
        plan = home.route(ruta)
    except MapError as error:
        return _error(str(error))
    previous = patrols.load()
    state = PatrolState(ruta, [p["estacion"] for p in plan])
    patrols.save(state)
    journal.write("patrulla_iniciada", ruta=ruta, estaciones=state.estaciones)
    first = plan[0]
    return _json({"ok": True, "ruta": ruta, "estaciones": state.estaciones,
                  "sustituye_patrulla_anterior": bool(previous and not previous.terminada),
                  "primera": {"estacion": first["estacion"], "donde_colocar": first["donde_colocar"]},
                  "siguiente": "Pide al usuario que coloque el dron ahí y llama a patrulla_siguiente(operador_confirma=true)."})


@tool
def patrulla_estado() -> str:
    """Progreso de la patrulla en curso: estación actual, hechas, hallazgos."""
    state = patrols.load()
    if state is None:
        return _error("No hay ninguna patrulla. Empieza con patrulla_iniciar.")
    return _json({"ok": True, "ruta": state.ruta, "terminada": state.terminada, "actual": state.actual,
                  "hechas": state.estaciones[:state.indice], "pendientes": state.estaciones[state.indice:],
                  "hallazgos": state.hallazgos})


@tool
def patrulla_cancelar() -> str:
    """Abandona la patrulla en curso (lo ya volado y anotado se conserva)."""
    state = patrols.load()
    patrols.clear()
    journal.write("patrulla_cancelada", ruta=state.ruta if state else None)
    return _json({"ok": True, "cancelada": state.ruta if state else None})


@tool
async def patrulla_siguiente(operador_confirma: StrictBool = False, ctx: Context | None = None) -> list:
    """Vuela la estación actual de la patrulla (el dron ya colocado), analiza solo, avisa si hay personas y
    avanza a la siguiente. El servidor confirma con el usuario colocación y seguridad en una sola pregunta.
    Al terminar la ruta genera el informe y lo envía al móvil."""
    state = patrols.load()
    if state is None or state.terminada:
        return [_error("No hay patrulla en curso. Empieza con patrulla_iniciar.")]
    station = state.actual
    try:
        info = home.station(station)
    except MapError as error:
        return [_error(str(error))]
    spec = info.get("mision") or {}
    step = f"{state.indice + 1}/{len(state.estaciones)}"
    message = (f"Patrulla «{state.ruta}», estación {step}: {station}.\n"
               f"Coloca el dron así: {info.get('donde_colocar')}\n"
               f"¿Está ya ahí, posado y con los motores parados, y autorizas el despegue?\n{CHECKLIST}")

    def build():
        program, used, notes = missions.fit_panorama(drone.status(), int(spec.get("vistas", 4)),
                                                     settings.yaw_channel)
        return program, notes

    out = await _confirmed_flight(ctx, f"patrulla {state.ruta} · {station}", build, operador_confirma,
                                  message=message, before_flight=_ground_if_needed, station=station,
                                  pitch=spec.get("pitch_gimbal"))
    try:
        flight = json.loads(out[0])
    except (ValueError, TypeError):
        return out
    if not flight.get("ok") or flight.get("dry_run"):
        return out  # no avanza: se puede reintentar la misma estación
    found = flight.get("analisis_automatico") or {}
    state.misiones.append(flight["mision"])
    state.hallazgos.append({"estacion": station, "resumen": found.get("resumen"),
                            "personas": bool(found.get("personas_detectadas"))})
    state.indice += 1
    extra: dict = {"patrulla": {"ruta": state.ruta, "hecho": step}}
    if state.actual is None:
        state.terminada = True
        people = [h["estacion"] for h in state.hallazgos if h["personas"]]
        summary = (f"Patrulla {state.ruta} completada: {len(state.hallazgos)} estaciones. "
                   + (f"Personas en: {', '.join(people)}." if people else "Sin personas detectadas."))
        selected = [report.load_mission(settings.missions_dir, m) for m in state.misiones]
        extra["patrulla"].update(terminada=True, resumen=summary,
                                 informe=_build_report(selected, f"Patrulla {state.ruta}", summary, True))
        journal.write("patrulla_terminada", ruta=state.ruta, misiones=state.misiones)
        if state.ruta == "inspeccion_inicial":
            learned = places.summary()
            extra["patrulla"]["casa_aprendida"] = {
                "referencias_por_estancia": learned,
                "sin_referencias": [s for s in home.load()["estaciones"] if s not in learned],
                "siguiente": "Ya puede reconocer estas estancias: prueba descubrir_estancia o localizar_por_imagen."}
    else:
        nxt = home.station(state.actual)
        extra["patrulla"].update(siguiente={"estacion": state.actual, "donde_colocar": nxt.get("donde_colocar")},
                                 instruccion="Confirma el suelo si hace falta, pide al usuario que mueva el dron "
                                             "y vuelve a llamar a patrulla_siguiente(operador_confirma=true).")
    patrols.save(state)
    flight.update(extra)
    return [_json(flight), *out[1:]]


@tool
async def salto(giro_grados: float = 0.0, avance: str = "corto", operador_confirma: StrictBool = False,
                ctx: Context | None = None) -> list:
    """EXPERIMENTAL. Navegación por saltos decidida por ti mirando las imágenes: el dron despega, gira
    `giro_grados` (+ derecha, - izquierda), avanza un poco ('corto'|'medio'|'largo': centímetros, NO metros,
    sin medir), captura y aterriza donde quede. Úsalo para acercarte a algo que quieras ver mejor, nunca
    para cruzar estancias, subir escaleras ni pasar puertas. Exige AI_DRONE_NAV_EXPERIMENTAL=1 y flight-web
    con --translation-trial. Cada salto pide confirmación al usuario."""
    if not settings.experimental_nav:
        return [_error("La navegación por saltos está desactivada (AI_DRONE_NAV_EXPERIMENTAL=1 en el host).")]
    try:
        status = drone.status()
    except DroneError as error:
        return [_error(str(error))]
    if status.get("translation_trial") is not True:
        return [_error("flight-web no está en el perfil de traslación. Arráncalo con "
                       "--yaw-trial --translation-trial --yaw-channel-limit 600 (sin --acquisition-trial).")]
    limits = status.get("limits") or {}

    def build():
        program = missions.hop_program(giro_grados, avance, yaw_channel=settings.yaw_channel,
                                       max_channel=int(limits.get("maximum_channel") or 400))
        return program, ["Salto experimental: la distancia recorrida no se mide."]

    message = (f"Salto experimental: girar {giro_grados:+.0f}° y avanzar «{avance}» (unos centímetros, sin "
               f"medir). Comprueba que hay 1,5 m libres en esa dirección.\n¿Autorizas el despegue?\n{CHECKLIST}")
    return await _confirmed_flight(ctx, f"salto {avance}", build, operador_confirma, message=message,
                                   hop={"giro": giro_grados, "avance": avance})


# =========================================================== casa ==========
@tool
def mapa_casa() -> str:
    """Todo lo que sabes de la casa: estaciones, cómo colocar el dron, rutas, comprobaciones y observaciones."""
    return _json(home.load())


@tool
def guardar_estacion(nombre: str, planta: str, donde_colocar: str, descripcion: str = "",
                     vistas: int = 4, pitch_gimbal: float = 0.0, exterior: bool = False) -> str:
    """Crea o actualiza una estación (punto de despegue fijo). Conserva sus observaciones previas."""
    try:
        return _json({"ok": True, "estacion": home.upsert_station(
            nombre, planta=planta, donde_colocar=donde_colocar, descripcion=descripcion,
            vistas=vistas, pitch_gimbal=pitch_gimbal, exterior=exterior)})
    except MapError as error:
        return _error(str(error))


@tool
def anotar_observacion(estacion: str, texto: str, mision_id: str | None = None) -> str:
    """Guarda en la memoria de la casa lo visto en una estación (objetos, puertas, cambios…)."""
    try:
        return _json({"ok": True, "guardado": home.add_observation(estacion, texto, mision_id)})
    except MapError as error:
        return _error(str(error))


@tool
def buscar_en_casa(texto: str) -> str:
    """Busca en la memoria de la casa y la galería ("¿dónde vimos las llaves?", "¿cuándo estuvo abierta la ventana?")."""
    try:
        hits = home.search(texto)
    except MapError as error:
        return _error(str(error))
    found = [asdict(i) for i in media.search(texto=texto, limite=10)]
    return _json({"ok": True, "en_memoria": hits[:20], "en_galeria": found})


@tool
def definir_ruta(nombre: str, estaciones: list[str]) -> str:
    """Crea o sustituye una ruta de patrulla como lista ordenada de estaciones."""
    try:
        return _json({"ok": True, "ruta": home.set_route(nombre, estaciones)})
    except MapError as error:
        return _error(str(error))


@tool
def plan_patrulla(ruta: str = "patrulla_casa") -> list:
    """Plan de una patrulla por estaciones (p. ej. 'patrulla_casa', 'jardin'). Guía estación a estación."""
    try:
        plan = home.route(ruta)
    except MapError as error:
        return [_error(str(error))]
    images = []
    for floor in dict.fromkeys(p["planta"] for p in plan if p.get("plano_xy")):
        try:
            images.append(_jpeg(_floor_image(floor, route=ruta)))
        except MapError:
            pass
    return [_json({"ok": True, "ruta": ruta, "estaciones": plan,
                  "procedimiento": [
                      "Por cada estación: pide al usuario que coloque el dron según donde_colocar.",
                      "lista_previa → confirmación explícita → explorar_estacion(estacion, operador_confirma=true).",
                      "Tras aterrizar: confirmar_en_suelo con el «sí» del usuario.",
                      "comparar_estacion para ver cambios respecto a la visita anterior; anota lo relevante.",
                      "Vigila la batería: si baja del mínimo, para la patrulla.",
                      "Al final: informe(ruta=...) y, si el usuario quiere, enviar_aviso con el resumen."]}),
            *images]


@tool
def guardar_comprobacion(nombre: str, pregunta: str, estacion: str | None = None, pitch_gimbal: float = 0.0,
                         instrucciones: str = "") -> str:
    """Guarda una comprobación repetible en tierra, p. ej. nombre='ventana_salon',
    pregunta='¿Está cerrada la ventana del salón?', instrucciones='dron en la estantería mirando a la ventana'."""
    try:
        return _json({"ok": True, "comprobacion": home.save_check(
            nombre, estacion=estacion, pregunta=pregunta, pitch_gimbal=pitch_gimbal, instrucciones=instrucciones)})
    except MapError as error:
        return _error(str(error))


@tool
def ejecutar_comprobacion(nombre: str) -> list:
    """Ejecuta una comprobación guardada (en tierra): orienta el gimbal, captura y devuelve la imagen con
    la pregunta y la respuesta anterior. Después llama a responder_comprobacion con tu conclusión."""
    if problem := _ground_only():
        return [_error(problem)]
    try:
        check = home.check(nombre)
        drone.gimbal_pitch(check.get("pitch_gimbal", 0))
        time.sleep(1.0)
        frame = drone.snapshot()
    except (MapError, DroneError) as error:
        return [_error(str(error))]
    item = media.add_bytes("foto", frame.jpeg, ".jpg", descripcion=check["pregunta"], etiquetas=[nombre, "comprobacion"])
    previous = (check.get("historial") or [{}])[-1]
    return [_json({"ok": True, "pregunta": check["pregunta"], "medio": item.id,
                   "respuesta_anterior": previous.get("respuesta"), "fecha_anterior": previous.get("fecha"),
                   "siguiente": f"responder_comprobacion('{nombre}', <respuesta>, '{item.id}')"}),
            _jpeg(frame.jpeg)]


@tool
def responder_comprobacion(nombre: str, respuesta: str, medio_id: str | None = None, avisar: bool = False) -> str:
    """Registra la conclusión de una comprobación y, si avisar=true, la envía al móvil con la imagen."""
    try:
        entry = home.record_check_answer(nombre, respuesta, medio_id)
    except (MapError, KeyError) as error:
        return _error(str(error))
    sent = None
    if avisar:
        image = None
        if medio_id:
            try:
                image = media.path(media.get(medio_id)).read_bytes()
            except KeyError:
                image = None
        sent = notifier.send(f"Comprobación: {nombre}", respuesta, image)
    if medio_id:
        try:
            media.annotate(medio_id, descripcion=respuesta)
        except KeyError:
            pass
    return _json({"ok": True, "registrado": entry, "avisos": sent})


# =========================================================== historial / informes ==
@tool
def historial_misiones(cantidad: int = 10) -> str:
    """Últimas misiones registradas con su resultado."""
    folders = sorted(settings.missions_dir.glob("*/mision.json"), reverse=True)[:max(1, min(cantidad, 50))]
    items = []
    for path in folders:
        data = json.loads(path.read_text())
        items.append({"mision": data["mission_id"], "tipo": data["kind"], "estacion": data["station"],
                      "fecha": data["started_at"], "dry_run": data["dry_run"],
                      "capturas": len(data["frames"]), "fallo": (data.get("result") or {}).get("failure")})
    return _json(items)


@tool
def ver_mision(mision_id: str, max_imagenes: int = 6) -> list:
    """Recupera una misión pasada con sus imágenes."""
    try:
        data = report.load_mission(settings.missions_dir, mision_id)
    except KeyError:
        return [_error("Misión no encontrada.")]
    folder = data.pop("_folder")
    images = [_jpeg((folder / f["archivo"]).read_bytes())
              for f in data["frames"][:max(0, min(max_imagenes, 12))] if (folder / f["archivo"]).exists()]
    return [_json(data), *images]


@tool
def comparar_estacion(estacion: str, sensibilidad: float = 0.5) -> list:
    """Compara la última visita a una estación con la anterior: puntuación de cambio por vista y un
    mosaico antes/después (zona cambiada en rojo). Tú decides si el cambio importa."""
    visits = report.missions_for_station(settings.missions_dir, estacion)
    if len(visits) < 2:
        return [_error(f"Hacen falta dos visitas con imágenes a '{estacion}' (hay {len(visits)}).")]
    old, new = visits[-2], visits[-1]
    pairs = report.compare_visits(old, new, sensitivity=sensibilidad)
    sheet = contact_sheet([img for p in pairs[:6] for img in (p["antes"], p["ahora"])], columns=2)
    summary = [{k: v for k, v in p.items() if k not in ("antes", "ahora")} for p in pairs]
    return [_json({"ok": True, "antes": old["mission_id"], "ahora": new["mission_id"], "vistas": summary,
                   "nota": "Mosaico: columna izquierda = antes, derecha = ahora. El yaw no está calibrado "
                           "y el dron no se coloca siempre igual: juzga el contenido, no solo la puntuación."}),
            _jpeg(sheet)]


@tool
def informe(ruta: str | None = None, misiones: list[str] | None = None, desde: str | None = None,
            titulo: str = "Informe del dron", resumen: str = "", enviar: bool = False) -> str:
    """Genera un informe HTML con imágenes (de una ruta, de misiones concretas o desde una fecha ISO),
    lo guarda en la galería y opcionalmente avisa al móvil. Pasa en `resumen` tus conclusiones."""
    try:
        if misiones:
            selected = [report.load_mission(settings.missions_dir, m) for m in misiones]
        else:
            stations = [s["estacion"] for s in home.route(ruta)] if ruta else None
            selected = []
            for path in sorted(settings.missions_dir.glob("*/mision.json")):
                data = json.loads(path.read_text())
                if data.get("dry_run") or (desde and data["started_at"] < desde):
                    continue
                if stations is not None and data.get("station") not in stations:
                    continue
                data["_folder"] = path.parent
                selected.append(data)
            if stations is not None:  # última visita por estación, en orden de ruta
                latest = {m["station"]: m for m in selected}
                selected = [latest[s] for s in stations if s in latest]
    except (KeyError, MapError) as error:
        return _error(f"No se pudo reunir el informe: {error}")
    if not selected:
        return _error("No hay misiones voladas que encajen.")
    return _json(_build_report(selected, titulo, resumen, enviar))


def _build_report(selected: list[dict], titulo: str, resumen: str, enviar: bool) -> dict:
    stations_info = home.load()["estaciones"]
    sections = [report.mission_section(m, stations_info.get(m.get("station") or "", {}).get("observaciones"))
                for m in selected]
    floors_used = dict.fromkeys(stations_info.get(m.get("station") or "", {}).get("planta") for m in selected)
    plan_images = []
    for floor in floors_used:
        if floor:
            try:
                plan_images.append(_floor_image(floor))
            except MapError:
                pass
    if plan_images:
        sections.insert(0, {"titulo": "Plano de las estaciones", "imagenes": plan_images})
    page = report.build_html(titulo, sections, notes=[resumen] if resumen else None)
    item = media.add_bytes("mision", page.encode(), ".html", descripcion=titulo, etiquetas=["informe"])
    sent = notifier.send(titulo, resumen or f"{len(sections)} misiones en el informe.") if enviar else None
    return {"ok": True, "id": item.id, "archivo": str(media.path(item)), "secciones": len(sections), "avisos": sent}


@tool
def galeria(tipo: str | None = None, texto: str | None = None, cantidad: int = 9) -> list:
    """Fotos, clips, alertas e informes guardados. tipo: foto|clip|alerta|mision|rafaga. Devuelve un mosaico."""
    items = media.search(tipo=tipo, texto=texto, limite=cantidad)
    images = [media.path(i).read_bytes() for i in items if i.archivo.endswith(".jpg")][:9]
    out: list = [_json({"ok": True, "elementos": [asdict(i) for i in items]})]
    if images:
        out.append(_jpeg(contact_sheet(images, columns=3)))
    return out


@tool
def ver_medio(id: str) -> list:
    """Abre un elemento de la galería (imagen a tamaño completo o ruta del clip/informe)."""
    try:
        item = media.get(id)
        path = media.path(item)
    except KeyError:
        return [_error("No existe ese elemento.")]
    out: list = [_json({"ok": True, **asdict(item), "ruta": str(path)})]
    if path.suffix == ".jpg":
        out.append(_jpeg(path.read_bytes()))
    return out


@tool
def anotar_medio(id: str, descripcion: str | None = None, etiquetas: list[str] | None = None) -> str:
    """Describe o etiqueta un elemento de la galería para encontrarlo después."""
    try:
        return _json({"ok": True, "medio": asdict(media.annotate(id, descripcion, etiquetas or []))})
    except KeyError:
        return _error("No existe ese elemento.")


@tool
def limpiar_galeria(dias: int, confirmar: bool = False) -> str:
    """Borra fotos, clips y alertas de más de `dias` días, salvo los etiquetados 'conservar'
    (anotar_medio(id, etiquetas=['conservar'])). Irreversible: confirmar=true solo si el usuario lo pidió."""
    if dias < 1:
        return _error("dias debe ser al menos 1.")
    if confirmar is not True:
        limit = (datetime.now() - timedelta(days=dias)).isoformat(timespec="seconds")
        candidates = [i for i in media.all() if i.fecha < limit and "conservar" not in i.etiquetas]
        return _json({"ok": False, "se_borrarian": len(candidates),
                      "nota": "Pide confirmación al usuario y repite con confirmar=true."})
    result = media.purge(dias)
    journal.write("limpieza_galeria", dias=dias, **result)
    return _json({"ok": True, **result})


@tool
def auditoria(cantidad: int = 20, evento: str | None = None) -> str:
    """Registro de auditoría (quién pidió qué y qué pasó) y verificación de su integridad."""
    return _json({"integridad": journal.verify(), "entradas": journal.tail(max(1, min(cantidad, 200)), evento)})


# =========================================================== prompts =======
@mcp.prompt()
def patrulla(ruta: str = "patrulla_casa") -> str:
    """Patrulla guiada por estaciones."""
    return (f"Haz la patrulla '{ruta}'. Empieza con diagnostico y plan_patrulla. Guíame estación a estación, "
            "pidiendo mi confirmación de seguridad antes de cada despegue. Compara cada estación con la "
            "visita anterior, anota los cambios y termina con un informe y un resumen hablado de 3 frases.")


@mcp.prompt()
def vigilancia_nocturna(horario: str = "23:00-07:00") -> str:
    """Deja el dron posado vigilando de noche."""
    return (f"Comprueba con diagnostico que los avisos están configurados, enséñame la imagen actual para "
            f"validar el encuadre y activa el centinela con horario {horario}. Dime cómo pararlo.")


@mcp.prompt()
def resumen_del_dia() -> str:
    """¿Qué ha pasado hoy?"""
    return ("Revisa eventos_recientes del centinela, las misiones de hoy y la galería. Hazme un resumen "
            "corto de lo relevante con las imágenes clave.")


def main():
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    mcp.run()


if __name__ == "__main__":
    main()
