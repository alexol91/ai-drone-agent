"""Informes HTML autocontenidos (imágenes embebidas) de misiones y patrullas, y comparación entre visitas."""
from __future__ import annotations

import base64
from datetime import datetime
import html
import json
from pathlib import Path

from . import vision


def load_mission(missions_dir: Path, mission_id: str) -> dict:
    folder = (missions_dir / mission_id).resolve()
    if folder.parent != missions_dir.resolve() or not (folder / "mision.json").exists():
        raise KeyError(mission_id)
    data = json.loads((folder / "mision.json").read_text())
    data["_folder"] = folder
    return data


def missions_for_station(missions_dir: Path, station: str) -> list[dict]:
    out = []
    for path in sorted(missions_dir.glob("*/mision.json")):
        data = json.loads(path.read_text())
        if data.get("station") == station and data.get("frames") and not data.get("dry_run"):
            data["_folder"] = path.parent
            out.append(data)
    return out


def _angle(a: float | None, b: float | None) -> float:
    if a is None or b is None:
        return 999.0
    return abs((a - b + 180) % 360 - 180)


def compare_visits(old: dict, new: dict, *, sensitivity: float = 0.5) -> list[dict]:
    """Empareja vistas por yaw (o por orden si falta) y puntúa el cambio de cada par.

    El yaw es telemetría sin calibración óptica y el dron no se coloca siempre
    igual: la puntuación orienta, el juicio final es de Claude mirando los pares.
    """
    pairs = []
    old_frames = old["frames"]
    for index, frame in enumerate(new["frames"]):
        best = min(old_frames, key=lambda f: _angle(f.get("yaw_grados"), frame.get("yaw_grados")),
                   default=None)
        if best is None or _angle(best.get("yaw_grados"), frame.get("yaw_grados")) > 30:
            best = old_frames[index] if index < len(old_frames) else None
        if best is None:
            continue
        before = (old["_folder"] / best["archivo"]).read_bytes()
        after = (new["_folder"] / frame["archivo"]).read_bytes()
        change = vision.compare(before, after, sensitivity=sensitivity)
        pairs.append({"vista": index + 1, "yaw_antes": best.get("yaw_grados"), "yaw_ahora": frame.get("yaw_grados"),
                      "cambio": change.score, "cambio_relevante": change.changed,
                      "antes": before, "ahora": vision.highlight(after, change.box if change.changed else None)})
    return pairs


def _img(data: bytes) -> str:
    return f'<img src="data:image/jpeg;base64,{base64.b64encode(vision.thumbnail(data, 640)).decode()}">'


def build_html(title: str, sections: list[dict], *, notes: list[str] | None = None) -> str:
    """sections: [{titulo, texto, imagenes: [bytes], datos: {..}}]"""
    parts = [f"""<!doctype html><html lang="es"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{html.escape(title)}</title><style>
body{{font:15px/1.45 system-ui,sans-serif;max-width:980px;margin:24px auto;padding:0 16px;color:#1b2430}}
h1{{font-size:24px}} h2{{font-size:18px;margin-top:28px;border-bottom:1px solid #dde3ea;padding-bottom:4px}}
.imgs{{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:8px}} img{{width:100%;border-radius:6px}}
.meta{{color:#5b6b7c;font-size:13px}} table{{border-collapse:collapse;font-size:13px}} td{{padding:2px 10px 2px 0}}
</style><h1>{html.escape(title)}</h1><p class="meta">Generado {datetime.now():%d/%m/%Y %H:%M} · ai-drone-agent</p>"""]
    for note in notes or []:
        parts.append(f"<p>{html.escape(note)}</p>")
    for section in sections:
        parts.append(f"<h2>{html.escape(section['titulo'])}</h2>")
        if section.get("texto"):
            parts.append(f"<p>{html.escape(section['texto'])}</p>")
        if section.get("datos"):
            rows = "".join(f"<tr><td>{html.escape(str(k))}</td><td>{html.escape(str(v))}</td></tr>"
                           for k, v in section["datos"].items())
            parts.append(f"<table>{rows}</table>")
        if section.get("imagenes"):
            parts.append('<div class="imgs">' + "".join(_img(i) for i in section["imagenes"]) + "</div>")
    parts.append("</html>")
    return "".join(parts)


def mission_section(mission: dict, observations: list[dict] | None = None) -> dict:
    result = mission.get("result") or {}
    folder = mission["_folder"]
    images = [(folder / f["archivo"]).read_bytes() for f in mission.get("frames", []) if (folder / f["archivo"]).exists()]
    last_note = next((o["texto"] for o in reversed(observations or []) if o.get("mision") == mission["mission_id"]), "")
    return {"titulo": f"{mission.get('station') or mission['kind']} · {mission['started_at'].replace('T', ' ')}",
            "texto": last_note,
            "datos": {"Resultado": "correcto" if not result.get("failure") else f"fallo: {result['failure']}",
                      "Capturas": len(images), "Simulado": "sí" if result.get("simulado") else "no"},
            "imagenes": images}
