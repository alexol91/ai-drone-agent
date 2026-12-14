#!/usr/bin/env python3
"""Genera los iconos de la app (PWA) con Pillow: silueta de dron sobre fondo oscuro.

Uso (reproducible, sin azar ni fuentes):
    .venv/bin/python scripts/make_icons.py

Escribe icon-180.png (apple-touch-icon), icon-192.png e icon-512.png en src/ai_drone_agent/assets/.
El dibujo ocupa el 70 % central, así que el mismo PNG sirve como icono «maskable»; el fondo va a
sangre y sin transparencia porque iOS aplica su propia máscara redondeada.
"""
from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageDraw

ASSETS = Path(__file__).resolve().parent.parent / "src" / "ai_drone_agent" / "assets"
SIZES = (180, 192, 512)
CANVAS = 2048  # se dibuja grande y se reduce: bordes suaves sin depender de antialiasing de Pillow

BG_TOP, BG_BOTTOM = (24, 32, 44), (10, 13, 18)
BODY, ROTOR, ACCENT = (238, 243, 248), (147, 161, 176), (62, 207, 142)


def draw_icon(size: int = CANVAS) -> Image.Image:
    image = Image.new("RGB", (size, size), BG_BOTTOM)
    draw = ImageDraw.Draw(image)
    for y in range(size):  # degradado vertical sutil
        k = y / (size - 1)
        draw.line([(0, y), (size, y)], fill=tuple(round(a + (b - a) * k) for a, b in zip(BG_TOP, BG_BOTTOM)))

    c = size / 2
    reach = size * 0.235          # del centro al eje de cada rotor
    ring = size * 0.118           # radio exterior del aro protector
    rotors = [(c + reach * math.cos(math.radians(a)), c + reach * math.sin(math.radians(a)))
              for a in (45, 135, 225, 315)]

    for x, y in rotors:           # brazos en X
        draw.line([(c, c), (x, y)], fill=BODY, width=round(size * 0.052))
    for x, y in rotors:           # aros protectores, hélice y eje
        draw.ellipse([x - ring, y - ring, x + ring, y + ring], fill=BG_BOTTOM, outline=BODY,
                     width=round(size * 0.030))
        blade = ring * 0.66
        draw.line([(x - blade, y), (x + blade, y)], fill=ROTOR, width=round(size * 0.018))
        hub = size * 0.026
        draw.ellipse([x - hub, y - hub, x + hub, y + hub], fill=BODY)

    half_w, half_h = size * 0.098, size * 0.128   # cuerpo
    draw.rounded_rectangle([c - half_w, c - half_h, c + half_w, c + half_h], radius=size * 0.055, fill=BODY)
    lens = size * 0.040                            # cámara, hacia el morro
    cy = c - half_h * 0.42
    draw.ellipse([c - lens, cy - lens, c + lens, cy + lens], fill=BG_BOTTOM)
    dot = lens * 0.52
    draw.ellipse([c - dot, cy - dot, c + dot, cy + dot], fill=ACCENT)
    return image


def main():
    master = draw_icon()
    for size in SIZES:
        target = ASSETS / f"icon-{size}.png"
        master.resize((size, size), Image.LANCZOS).save(target, format="PNG", optimize=True)
        print(f"{target.relative_to(ASSETS.parent.parent.parent)}  {size}x{size}  {target.stat().st_size} bytes")


if __name__ == "__main__":
    main()
