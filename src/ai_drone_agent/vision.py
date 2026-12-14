"""Visión: detección de cambios local (Pillow) y descripción con la API de Claude.

La detección local es barata y corre siempre; Claude solo se llama cuando hay
un cambio que clasificar o una pregunta concreta, y solo si está activado
(AI_DRONE_VISION=1). En Claude Code no hace falta: Claude ya ve las imágenes.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
import io
import json
import os
import re

from PIL import Image, ImageChops, ImageFilter

MODEL = os.environ.get("AI_DRONE_VISION_MODEL", "claude-opus-5-5")
_SIZE = (160, 90)


@dataclass(frozen=True)
class ChangeResult:
    score: float          # fracción de píxeles que cambian (0..1)
    changed: bool
    brightness_shift: float  # cambio global de luz (para descartar encender/apagar luces)
    box: tuple[int, int, int, int] | None  # zona de cambio en coordenadas de la imagen original


def _prepare(jpeg: bytes) -> tuple[Image.Image, tuple[int, int]]:
    image = Image.open(io.BytesIO(jpeg)).convert("RGB")
    size = image.size
    return image.resize(_SIZE).filter(ImageFilter.GaussianBlur(1.2)), size


def _means(image: Image.Image) -> list[float]:
    from PIL import ImageStat
    return ImageStat.Stat(image).mean


Zone = tuple[float, float, float, float]  # x0, y0, x1, y1 en fracciones 0..1 de la imagen


def validate_zones(zones) -> list[Zone]:
    out = []
    for zone in zones or []:
        if (not isinstance(zone, (list, tuple)) or len(zone) != 4
                or not all(isinstance(v, (int, float)) and 0 <= v <= 1 for v in zone)
                or zone[0] >= zone[2] or zone[1] >= zone[3]):
            raise ValueError("cada zona es [x0, y0, x1, y1] en fracciones 0..1 con x0<x1 e y0<y1")
        out.append(tuple(float(v) for v in zone))
    return out


GRID_COLS, GRID_ROWS = "ABCD", 4


def grid_overlay(jpeg: bytes, zones: list[Zone] | None = None) -> bytes:
    """Rejilla A1..D4 sobre la imagen (columnas A-D, filas 1-4) y zonas ignoradas sombreadas."""
    from PIL import ImageDraw
    image = Image.open(io.BytesIO(jpeg)).convert("RGB")
    w, h = image.size
    overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    for x0, y0, x1, y1 in zones or []:
        draw.rectangle([x0 * w, y0 * h, x1 * w, y1 * h], fill=(0, 0, 0, 150))
    for i in range(1, 4):
        draw.line([(w * i / 4, 0), (w * i / 4, h)], fill=(255, 255, 0, 200), width=2)
        draw.line([(0, h * i / 4), (w, h * i / 4)], fill=(255, 255, 0, 200), width=2)
    for c, col in enumerate(GRID_COLS):
        for r in range(GRID_ROWS):
            draw.text((c * w / 4 + 6, r * h / 4 + 4), f"{col}{r + 1}", fill=(255, 255, 0, 255))
    out = io.BytesIO()
    Image.alpha_composite(image.convert("RGBA"), overlay).convert("RGB").save(out, format="JPEG", quality=85)
    return out.getvalue()


def cells_to_zone(text: str) -> Zone:
    """'B2' o 'B2-C3' → zona en fracciones."""
    match = re.fullmatch(r"\s*([A-Da-d])([1-4])\s*(?:-\s*([A-Da-d])([1-4]))?\s*", text)
    if not match:
        raise ValueError(f"Celda inválida '{text}': usa A1..D4 o un rango como B2-C3.")
    c0, r0 = GRID_COLS.index(match[1].upper()), int(match[2]) - 1
    c1, r1 = (GRID_COLS.index(match[3].upper()), int(match[4]) - 1) if match[3] else (c0, r0)
    c0, c1, r0, r1 = min(c0, c1), max(c0, c1), min(r0, r1), max(r0, r1)
    return (c0 / 4, r0 / 4, (c1 + 1) / 4, (r1 + 1) / 4)


def compare(before: bytes, after: bytes, *, sensitivity: float = 0.5, ignore: list[Zone] | None = None) -> ChangeResult:
    """Cambio robusto a ruido de compresión y a cambios suaves de luz (en color: un objeto rojo
    sobre fondo azul de luminancia parecida también cuenta).

    sensitivity 0..1: 1 = detecta cambios pequeños, 0 = solo cambios grandes.
    """
    a, size = _prepare(before)
    b, _ = _prepare(after)
    shifts = [mb - ma for ma, mb in zip(_means(a), _means(b))]
    # Compensa el cambio global de brillo de cada canal antes de comparar.
    b = Image.merge("RGB", [band.point(lambda v, s=shift: max(0, min(255, int(v - s))))
                            for band, shift in zip(b.split(), shifts)])
    channels = ImageChops.difference(a, b).split()
    strongest = ImageChops.lighter(ImageChops.lighter(channels[0], channels[1]), channels[2])
    mask = strongest.point(lambda v: 255 if v > 30 else 0)
    if ignore:  # zonas que no cuentan (tele, ventana con árboles, pantalla…)
        from PIL import ImageDraw
        draw = ImageDraw.Draw(mask)
        for x0, y0, x1, y1 in ignore:
            draw.rectangle([x0 * _SIZE[0], y0 * _SIZE[1], x1 * _SIZE[0], y1 * _SIZE[1]], fill=0)
    histogram = mask.histogram()
    changed_pixels = histogram[255]
    score = changed_pixels / (_SIZE[0] * _SIZE[1])
    threshold = 0.002 + (1.0 - max(0.0, min(1.0, sensitivity))) * 0.06
    box = mask.getbbox()
    if box:
        sx, sy = size[0] / _SIZE[0], size[1] / _SIZE[1]
        box = (int(box[0] * sx), int(box[1] * sy), int(box[2] * sx), int(box[3] * sy))
    return ChangeResult(round(score, 4), score >= threshold, round(sum(shifts) / 3, 1), box)


def raw_difference(before: bytes, after: bytes) -> float:
    """Diferencia media 0..1 sin compensar luz: sirve para saber si la cámara se ha movido."""
    from PIL import ImageStat
    a, _ = _prepare(before)
    b, _ = _prepare(after)
    return round(sum(ImageStat.Stat(ImageChops.difference(a, b)).mean) / (3 * 255), 4)


def highlight(after: bytes, box: tuple[int, int, int, int] | None) -> bytes:
    """Devuelve el JPEG con la zona de cambio recuadrada."""
    image = Image.open(io.BytesIO(after)).convert("RGB")
    if box:
        from PIL import ImageDraw
        ImageDraw.Draw(image).rectangle(box, outline=(255, 40, 40), width=max(2, image.size[0] // 200))
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=85)
    return out.getvalue()


def before_after(before: bytes, after: bytes, box: tuple[int, int, int, int] | None) -> bytes:
    """Antes | después en una sola imagen, con la zona de cambio marcada en ambas.
    Así se entiende tanto lo que aparece como lo que desaparece."""
    from PIL import ImageDraw
    left = Image.open(io.BytesIO(highlight(before, box))).convert("RGB")
    right = Image.open(io.BytesIO(highlight(after, box))).convert("RGB").resize(left.size)
    gap = 8
    canvas = Image.new("RGB", (left.size[0] * 2 + gap, left.size[1] + 28), (15, 18, 22))
    canvas.paste(left, (0, 28))
    canvas.paste(right, (left.size[0] + gap, 28))
    draw = ImageDraw.Draw(canvas)
    draw.text((8, 8), "ANTES", fill=(220, 220, 220))
    draw.text((left.size[0] + gap + 8, 8), "AHORA", fill=(255, 120, 120))
    out = io.BytesIO()
    canvas.save(out, format="JPEG", quality=82)
    return out.getvalue()


def thumbnail(jpeg: bytes, width: int = 480) -> bytes:
    image = Image.open(io.BytesIO(jpeg)).convert("RGB")
    image.thumbnail((width, width))
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=75)
    return out.getvalue()


def enabled() -> bool:
    return os.environ.get("AI_DRONE_VISION", "0") == "1"


class VisionUnavailable(RuntimeError):
    pass


def ask_claude(images: list[bytes], question: str, *, max_tokens: int = 1024, effort: str = "low",
               client=None) -> str:
    """Pregunta a Claude por una o varias imágenes. Devuelve texto en español."""
    if client is None:
        if not enabled():
            raise VisionUnavailable("Visión por API desactivada (AI_DRONE_VISION=1 para activarla).")
        import anthropic
        client = anthropic.Anthropic()
    import anthropic
    content: list[dict] = [{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                        "data": base64.standard_b64encode(thumbnail(img, 1024)).decode()}}
                           for img in images[:6]]
    content.append({"type": "text", "text": question})
    try:
        response = client.beta.messages.create(
            model=MODEL,
            max_tokens=max_tokens,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": effort},
            system=("Eres la vista de un dron doméstico. Responde en español, breve y concreto. "
                    "Describe solo lo que se ve; si algo no se distingue, dilo."),
            messages=[{"role": "user", "content": content}],
        )
    except anthropic.APIStatusError as error:
        raise VisionUnavailable(f"API de Claude: {error.status_code} {error.message}") from None
    except anthropic.APIConnectionError:
        raise VisionUnavailable("Sin conexión con la API de Claude.") from None
    if response.stop_reason == "refusal":
        return "(La API no ha querido analizar esta imagen.)"
    return "".join(b.text for b in response.content if b.type == "text").strip()


CLASSIFY_PROMPT = (
    "Compara las dos imágenes (antes, después) de una cámara fija en una vivienda. "
    "Responde SOLO con JSON: {\"tipo\": \"persona|mascota|objeto|luz|nada|otro\", "
    "\"relevante\": true|false, \"resumen\": \"una frase\"}. "
    "Es relevante si aparece o desaparece una persona, un animal, se abre una puerta/ventana o falta un objeto."
)


def classify_change(before: bytes, after: bytes, client=None) -> dict:
    text = ask_claude([before, after], CLASSIFY_PROMPT, max_tokens=400, client=client)
    start, end = text.find("{"), text.rfind("}")
    try:
        data = json.loads(text[start:end + 1])
        if isinstance(data, dict):
            return data
    except ValueError:
        pass
    return {"tipo": "otro", "relevante": True, "resumen": text[:200]}
