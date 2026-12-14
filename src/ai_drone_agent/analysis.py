"""Ubicación y análisis automático de cada vuelo, sin que nadie lo pida.

Tras cada misión se construye la «ubicación» (lo que el sistema sabe de dónde está el dron) y se
analizan las capturas en tres capas, de más privada a más capaz:
  1. Cambios respecto a la visita anterior (local, siempre).
  2. Personas con el detector HOG de OpenCV (local, si está instalado el extra [deteccion]).
  3. Claude con visión (si AI_DRONE_VISION=1): personas, cambios, puertas/ventanas y un resumen,
     con la ubicación como contexto.
El resultado se guarda en la memoria de la casa y, si hay personas, se avisa al móvil.
"""
from __future__ import annotations

import io
import json
from typing import Any

from . import report, vision


def location(status: dict[str, Any], *, station: str | None = None, station_info: dict | None = None,
             hops: list[dict] | None = None) -> dict:
    """Ubicación conocida del dron. En interior no hay coordenadas: es la estación + orientación."""
    t = status.get("telemetry") or {}
    info = station_info or {}
    out = {
        "estacion": station, "planta": info.get("planta"), "descripcion_lugar": info.get("descripcion"),
        "exterior": info.get("exterior"),
        "orientacion_grados": t.get("yaw_deg"), "altura_m": t.get("altitude_m"),
        "gps_valido": t.get("position_valid"),
        "distancia_al_despegue_m": t.get("distance_m") if t.get("position_valid") else None,
        "precision": ("estación conocida del mapa + orientación de la brújula; sin coordenadas en interior"
                      if station else "desconocida: el dron no está en una estación del mapa"),
    }
    if hops:
        out["saltos_desde_la_estacion"] = hops
        out["precision"] += f"; {len(hops)} salto(s) experimentales sin distancia medida"
    return out


# ------------------------------------------------------------- personas (local) --
_hog = None


def local_people_available() -> bool:
    try:
        import cv2  # noqa: F401
        return True
    except ImportError:
        return False


def detect_people_local(jpeg: bytes) -> list[tuple[int, int, int, int]]:
    """Personas de pie con HOG (OpenCV). Rápido en una Pi; falla con personas sentadas o de espaldas."""
    global _hog
    import cv2
    import numpy as np
    if _hog is None:
        _hog = cv2.HOGDescriptor()
        _hog.setSVMDetector(cv2.HOGDescriptor_getDefaultPeopleDetector())
    image = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        return []
    scale = 640 / max(image.shape[1], 1)
    if scale < 1:
        image = cv2.resize(image, None, fx=scale, fy=scale)
    boxes, weights = _hog.detectMultiScale(image, winStride=(8, 8), padding=(8, 8), scale=1.05)
    factor = 1 / scale if scale < 1 else 1
    return [tuple(int(v * factor) for v in box) for box, weight in zip(boxes, weights) if float(weight) > 0.6]


# ------------------------------------------------------------- Claude ---------
ANALYSIS_PROMPT = """\
Eres el sistema de vigilancia de una vivienda. Recibes las capturas de una vuelta de 360° del dron,
en orden (vista 1, 2, …), y su ubicación:
{location}
Lo último que se anotó en este lugar: {previous}

Responde SOLO con JSON:
{{"personas": <número total de personas visibles>,
  "vistas_con_personas": [<números de vista>],
  "mascotas": <número>,
  "cambios_relevantes": ["<cambio respecto a lo anotado>", …],
  "puertas_ventanas": "<estado de puertas y ventanas visibles, o 'no se ven'>",
  "resumen": "<una o dos frases para leer en voz alta>"}}
Si algo no se distingue, dilo en el resumen; no inventes."""


def analyze_with_claude(frames: list[bytes], where: dict, previous: str | None, client=None) -> dict:
    question = ANALYSIS_PROMPT.format(location=json.dumps(where, ensure_ascii=False),
                                      previous=previous or "nada todavía")
    text = vision.ask_claude(frames, question, max_tokens=1200, effort="low", client=client)
    start, end = text.find("{"), text.rfind("}")
    try:
        data = json.loads(text[start:end + 1])
        if isinstance(data, dict):
            return data
    except ValueError:
        pass
    return {"resumen": text[:400]}


# ------------------------------------------------------------- orquestación ---
def analyze_mission(record, where: dict, *, previous_note: str | None, previous_mission: dict | None,
                    client=None) -> dict:
    folder = record.folder
    frames = [(folder / f["archivo"]).read_bytes() for f in record.frames if (folder / f["archivo"]).exists()]
    result: dict[str, Any] = {"ubicacion": where, "capas": []}
    if not frames:
        result["resumen"] = "Sin capturas que analizar."
        return result
    # 1. cambios frente a la visita anterior
    if previous_mission and previous_mission.get("frames"):
        current = {"frames": record.frames, "_folder": folder}
        pairs = report.compare_visits(previous_mission, current)
        result["cambios_por_vista"] = [{"vista": p["vista"], "cambio": p["cambio"], "relevante": p["cambio_relevante"]}
                                       for p in pairs]
        result["capas"].append("cambios_locales")
    # 2. personas en local
    if local_people_available():
        hits = {}
        for index, jpeg in enumerate(frames, start=1):
            boxes = detect_people_local(jpeg)
            if boxes:
                hits[index] = boxes
        result["personas_locales"] = {"vistas": sorted(hits), "total_cajas": sum(len(b) for b in hits.values())}
        result["capas"].append("personas_opencv")
    # 3. Claude
    if vision.enabled() or client is not None:
        try:
            result["claude"] = analyze_with_claude(frames, where, previous_note, client=client)
            result["capas"].append("claude")
        except vision.VisionUnavailable as error:
            result["claude_error"] = str(error)
    claude = result.get("claude") or {}
    people_views = set(claude.get("vistas_con_personas") or []) | set(
        (result.get("personas_locales") or {}).get("vistas") or [])
    result["personas_detectadas"] = bool(people_views) or bool(claude.get("personas"))
    result["vistas_con_personas"] = sorted(v for v in people_views if isinstance(v, int))
    result["resumen"] = claude.get("resumen") or _local_summary(result)
    return result


def _local_summary(result: dict) -> str:
    parts = []
    if result.get("personas_locales", {}).get("vistas"):
        parts.append(f"Posibles personas en las vistas {result['personas_locales']['vistas']}.")
    changed = [c["vista"] for c in result.get("cambios_por_vista", []) if c["relevante"]]
    if changed:
        parts.append(f"Cambios respecto a la visita anterior en las vistas {changed}.")
    if not parts:
        parts.append("Sin personas detectadas en local ni cambios relevantes." if result["capas"] else
                     "Sin análisis automático (activa AI_DRONE_VISION=1 o instala el extra [deteccion]).")
    return " ".join(parts)


def mark_people(jpeg: bytes) -> bytes:
    """Recuadra personas detectadas en local (si hay OpenCV); si no, devuelve la imagen tal cual."""
    if not local_people_available():
        return jpeg
    from PIL import Image, ImageDraw
    boxes = detect_people_local(jpeg)
    if not boxes:
        return jpeg
    image = Image.open(io.BytesIO(jpeg)).convert("RGB")
    draw = ImageDraw.Draw(image)
    for x, y, w, h in boxes:
        draw.rectangle([x, y, x + w, y + h], outline=(255, 40, 40), width=3)
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=85)
    return out.getvalue()


# ------------------------------------------------------------- autoetiquetado --
ROOM_PROMPT = """\
Eres el sistema de un dron doméstico. Las imágenes son una vuelta de 360° desde un punto de la casa.
Estas son las estancias conocidas (nombre, planta, descripción):
{rooms}
¿En cuál está? Usa pistas concretas (muebles, ventanas, suelo, escalera). Responde SOLO con JSON:
{{"estacion": "<nombre exacto de la lista o null si no encaja ninguna>",
  "confianza": "alta|media|baja",
  "razon": "<pistas en una frase>",
  "ficha": "<objetos y elementos fijos que se ven, en una frase, para reconocerla en el futuro>"}}"""


def classify_room(frames: list[bytes], rooms: dict[str, dict], client=None) -> dict:
    """Claude decide la estancia comparando las imágenes con la descripción de cada estación del mapa."""
    listing = "\n".join(f"- {name} ({info.get('planta', '?')}): {info.get('descripcion', '')}"
                        for name, info in rooms.items())
    text = vision.ask_claude(frames, ROOM_PROMPT.format(rooms=listing), max_tokens=600, effort="low",
                             client=client)
    try:
        data = json.loads(text[text.find("{"):text.rfind("}") + 1])
    except ValueError:
        return {"estacion": None, "confianza": "baja", "razon": text[:200]}
    if data.get("estacion") not in rooms:
        data["estacion"] = None
    return data


def decide_room(local: dict | None, claude: dict | None) -> tuple[str | None, str]:
    """Combina reconocimiento local (referencias) y Claude. Devuelve (estación, motivo) o (None, motivo)."""
    local_top = (local or {}).get("candidatas", [{}])[0].get("estacion") if (local or {}).get("candidatas") else None
    local_conf = (local or {}).get("confianza")
    claude_room, claude_conf = (claude or {}).get("estacion"), (claude or {}).get("confianza")
    if local_top and local_conf == "alta":
        return local_top, "reconocida por sus referencias (confianza alta)"
    if claude_room and claude_conf == "alta" and (not local_top or local_top == claude_room or local_conf == "baja"):
        return claude_room, "identificada por Claude (confianza alta)"
    if local_top and claude_room == local_top and "media" in (local_conf, claude_conf):
        return local_top, "referencias y Claude coinciden"
    return None, "sin certeza suficiente: hay que preguntar"
