"""Planos de la casa: estaciones, rutas y posición del dron dibujadas sobre cada planta.

Coordenadas en porcentaje del plano (x, y de 0 a 100, origen arriba a la izquierda): es lo más fácil
de leer y dictar para Claude y para una persona («pon la estación del salón en 51, 57»).
El plano es una referencia para planificar y explicar; el dron NO se localiza con él por sí solo.
"""
from __future__ import annotations

import io
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

COLORS = {"estacion": (220, 40, 40), "dron": (20, 120, 255), "ruta": (255, 140, 0), "rejilla": (255, 0, 0)}


def _font(size: int):
    for name in ("DejaVuSans-Bold.ttf", "Arial Bold.ttf", "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
                 "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def to_px(xy, size) -> tuple[float, float]:
    return xy[0] / 100 * size[0], xy[1] / 100 * size[1]


def validate_xy(x: float, y: float) -> list[float]:
    if not (0 <= x <= 100 and 0 <= y <= 100):
        raise ValueError("x e y son porcentajes del plano, entre 0 y 100.")
    return [round(float(x), 1), round(float(y), 1)]


def render(image_path: Path, *, markers: list[dict] = (), route: list[list[float]] | None = None,
           drone: list[float] | None = None, grid: bool = False, title: str = "", max_side: int = 1400) -> bytes:
    """markers: [{"xy": [x, y], "label": "1 salón"}]. Devuelve JPEG."""
    image = Image.open(image_path).convert("RGB")
    draw = ImageDraw.Draw(image)
    w, h = image.size
    scale = max(w, h) / 1400
    label_font, small = _font(int(26 * scale)), _font(int(18 * scale))
    if grid:
        for i in range(1, 10):
            x, y = w * i / 10, h * i / 10
            draw.line([(x, 0), (x, h)], fill=COLORS["rejilla"], width=max(1, int(scale)))
            draw.line([(0, y), (w, y)], fill=COLORS["rejilla"], width=max(1, int(scale)))
            draw.text((x + 4, 4), str(i * 10), fill=COLORS["rejilla"], font=small)
            draw.text((4, y + 4), str(i * 10), fill=COLORS["rejilla"], font=small)
    if route and len(route) > 1:
        points = [to_px(p, (w, h)) for p in route]
        draw.line(points, fill=COLORS["ruta"], width=int(6 * scale), joint="curve")
    radius = int(18 * scale)
    for marker in markers:
        cx, cy = to_px(marker["xy"], (w, h))
        draw.ellipse([cx - radius, cy - radius, cx + radius, cy + radius], fill=COLORS["estacion"],
                     outline=(255, 255, 255), width=max(2, int(3 * scale)))
        label = str(marker.get("label", ""))
        if label:
            box = draw.textbbox((0, 0), label, font=label_font)
            tx, ty = cx + radius + 6, cy - (box[3] - box[1]) / 2
            draw.rectangle([tx - 4, ty - 4, tx + box[2] - box[0] + 4, ty + box[3] - box[1] + 6], fill=(255, 255, 255))
            draw.text((tx, ty), label, fill=(20, 20, 20), font=label_font)
    if drone:
        cx, cy = to_px(drone, (w, h))
        r = int(26 * scale)
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], outline=COLORS["dron"], width=int(7 * scale))
        draw.text((cx - r, cy + r + 4), "DRON", fill=COLORS["dron"], font=label_font)
    if title:
        draw.rectangle([0, 0, w, int(44 * scale)], fill=(255, 255, 255))
        draw.text((10, 8), title, fill=(20, 20, 20), font=label_font)
    image.thumbnail((max_side, max_side))
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=85)
    return out.getvalue()


def floor_image(home, floor: str, *, route: str | None = None, drone_station: str | None = None,
                grid: bool = False, source: str = "plano", max_side: int = 1400) -> bytes:
    """Plano de una planta del mapa de la casa (HomeMap) con sus estaciones, el orden de una ruta y el
    dron sobre su estación conocida. Lo usan el servidor MCP y el hub. MapError si la planta no tiene plano."""
    data = home.load()
    plan = home.plan_path(floor, source)
    order = {name: i for i, name in enumerate(data["rutas"].get(route, []), start=1)} if route else {}
    markers = []
    for name, info in data["estaciones"].items():
        if info.get("planta") != floor or not info.get("plano_xy"):
            continue
        if route and name not in order:
            continue
        markers.append({"xy": info["plano_xy"], "label": f"{order[name]}. {name}" if order else name})
    drone = None
    if drone_station and data["estaciones"].get(drone_station, {}).get("planta") == floor:
        drone = data["estaciones"][drone_station].get("plano_xy")
    title = data["plantas"][floor].get("nombre", floor) + (f" · ruta {route}" if route else "")
    return render(plan, markers=markers, drone=drone, grid=grid, title=title, max_side=max_side)


def labeled_sheet(items: list[tuple[str, bytes]], columns: int = 3, width: int = 1200) -> bytes:
    """Mosaico con una etiqueta por imagen (para comparar vistas de referencia)."""
    images = [(label, Image.open(io.BytesIO(data)).convert("RGB")) for label, data in items]
    if not images:
        raise ValueError("sin imágenes")
    columns = max(1, min(columns, len(images)))
    cell_w = width // columns
    cell_h = int(cell_w * images[0][1].size[1] / images[0][1].size[0]) + 28
    rows = (len(images) + columns - 1) // columns
    sheet = Image.new("RGB", (cell_w * columns, cell_h * rows), (20, 20, 20))
    draw = ImageDraw.Draw(sheet)
    font = _font(18)
    for index, (label, image) in enumerate(images):
        x, y = (index % columns) * cell_w, (index // columns) * cell_h
        sheet.paste(image.resize((cell_w - 4, cell_h - 32)), (x + 2, y + 28))
        draw.text((x + 6, y + 4), label, fill=(255, 220, 120), font=font)
    out = io.BytesIO()
    sheet.save(out, format="JPEG", quality=80)
    return out.getvalue()
