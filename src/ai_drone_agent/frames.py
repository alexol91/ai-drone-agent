"""Fuente de frames compartida: un único lector del preview de flight-web.

Varios consumidores (directo, centinela, clips) leen del mismo caché en vez de
abrir cada uno su cliente. El sondeo solo corre mientras alguien lo pide.
"""
from __future__ import annotations

from collections import deque
import io
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .drone import DroneError, DroneLink, Frame


@dataclass
class CachedFrame:
    frame: Frame
    received_at: float
    sequence: int


class FrameCache:
    def __init__(self, drone: DroneLink, *, fps: float = 4.0, idle_seconds: float = 6.0,
                 clock: Callable[[], float] = time.monotonic):
        self.drone = drone
        self.interval = 1.0 / fps
        self.idle_seconds = idle_seconds
        self.clock = clock
        self.latest: CachedFrame | None = None
        self.error: str | None = None
        self._demand_until = 0.0
        self._cond = threading.Condition()
        self._thread: threading.Thread | None = None
        self._client = None
        self._sequence = 0
        # Búfer circular de los últimos segundos (vídeo de eventos con lo ocurrido ANTES de detectarlo).
        self.history: deque[tuple[float, bytes]] = deque(maxlen=int(fps * 40))

    def demand(self, seconds: float | None = None):
        with self._cond:
            self._demand_until = max(self._demand_until, self.clock() + (seconds or self.idle_seconds))
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, daemon=True, name="frame-cache")
                self._thread.start()

    def _run(self):
        while True:
            with self._cond:
                if self.clock() > self._demand_until:
                    self._thread = None
                    return
            try:
                if self._client is None:
                    self._client = self.drone.new_client()
                frame = self.drone.snapshot(self._client)
                with self._cond:
                    if self.latest is None or frame.jpeg != self.latest.frame.jpeg:
                        self._sequence += 1
                        self.latest = CachedFrame(frame, self.clock(), self._sequence)
                    self.history.append((self.clock(), frame.jpeg))
                    self.error = None
                    self._cond.notify_all()
            except DroneError as error:
                self._client = None  # nueva conexión → nuevo cliente fijado
                with self._cond:
                    self.error = str(error)
                    self._cond.notify_all()
                time.sleep(1.0)
            time.sleep(self.interval)

    def recent(self, seconds: float) -> list[bytes]:
        """Frames de los últimos `seconds` segundos (uno por sondeo, a la cadencia del caché)."""
        limit = self.clock() - seconds
        with self._cond:
            return [jpeg for stamp, jpeg in self.history if stamp >= limit]

    def wait_next(self, after_sequence: int, timeout: float = 3.0) -> CachedFrame | None:
        self.demand()
        deadline = self.clock() + timeout
        with self._cond:
            while (self.latest is None or self.latest.sequence <= after_sequence) and self.clock() < deadline:
                self._cond.wait(timeout=max(0.05, deadline - self.clock()))
            if self.latest and self.latest.sequence > after_sequence:
                return self.latest
            return None

    def fresh(self, max_age: float = 2.0, timeout: float = 4.0) -> Frame:
        self.demand()
        deadline = self.clock() + timeout
        with self._cond:
            while self.clock() < deadline:
                if self.latest and self.clock() - self.latest.received_at <= max_age:
                    return self.latest.frame
                self._cond.wait(timeout=0.2)
        raise DroneError(self.error or "No llegan imágenes de la cámara.")


def record_clip(latest: Callable[[], bytes], seconds: float, fps: float, output: Path,
                stop: threading.Event | None = None) -> dict:
    """Graba un clip MP4 muestreando el último frame a ritmo fijo (la duración real se respeta
    aunque la escena no cambie). `stop` lo corta antes (p. ej. al aterrizar). Si el preview se
    corta un momento, se repite el último frame en vez de abortar. Sin ffmpeg, guarda MJPEG."""
    frames: list[bytes] = []
    period = 1.0 / fps
    started = time.monotonic()
    tick = started
    last: bytes | None = None
    while tick - started < seconds and not (stop and stop.is_set()):
        try:
            last = latest()
        except DroneError:
            pass  # hueco del preview: se mantiene el último frame
        if last is not None:
            frames.append(last)
        tick += period
        time.sleep(max(0.0, tick - time.monotonic()))
    if not frames:
        raise DroneError("No se recibió ningún frame durante la grabación.")
    return encode_clip(frames, fps, output)


def encode_clip(frames: list[bytes], fps: float, output: Path) -> dict:
    """JPEGs → MP4 (ffmpeg, H.264) o MJPEG si no hay ffmpeg."""
    if not frames:
        raise DroneError("Clip vacío.")
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        with tempfile.TemporaryDirectory() as tmp:
            for index, data in enumerate(frames):
                Path(tmp, f"f{index:05d}.jpg").write_bytes(data)
            result = subprocess.run(
                [ffmpeg, "-loglevel", "error", "-y", "-framerate", f"{fps:.2f}", "-i", f"{tmp}/f%05d.jpg",
                 "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                 "-movflags", "+faststart", str(output.with_suffix(".mp4"))],
                capture_output=True, text=True, timeout=300)
            if result.returncode == 0:
                return {"archivo": output.with_suffix(".mp4"), "frames": len(frames), "fps": round(fps, 1),
                        "formato": "mp4"}
    path = output.with_suffix(".mjpeg")
    with open(path, "wb") as stream:
        for data in frames:
            stream.write(data)
    return {"archivo": path, "frames": len(frames), "fps": round(fps, 1),
            "formato": "mjpeg (instala ffmpeg para MP4)"}


def contact_sheet(jpegs: list[bytes], columns: int = 3, width: int = 1200) -> bytes:
    """Mosaico de varias imágenes en una sola (ahorra tokens al enseñárselas a Claude)."""
    from PIL import Image
    images = [Image.open(io.BytesIO(j)).convert("RGB") for j in jpegs]
    if not images:
        raise ValueError("sin imágenes")
    columns = max(1, min(columns, len(images)))
    cell_w = width // columns
    cell_h = int(cell_w * images[0].size[1] / images[0].size[0])
    rows = (len(images) + columns - 1) // columns
    sheet = Image.new("RGB", (cell_w * columns, cell_h * rows), (20, 20, 20))
    for index, image in enumerate(images):
        image = image.resize((cell_w - 4, cell_h - 4))
        sheet.paste(image, ((index % columns) * cell_w + 2, (index // columns) * cell_h + 2))
    out = io.BytesIO()
    sheet.save(out, format="JPEG", quality=80)
    return out.getvalue()
