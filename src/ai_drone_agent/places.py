"""Reconocimiento de lugares: ¿en qué estancia está el dron? Sin balizas.

Referencias por estación: fotos del usuario (móvil) y vistas del propio dron (se añaden solas tras
cada vuelo en una estación conocida). Para una imagen nueva:
  1. ORB (OpenCV) extrae puntos característicos y se emparejan con cada referencia (test de ratio).
  2. RANSAC sobre la matriz fundamental deja solo las coincidencias geométricamente coherentes:
     tolera cambios de punto de vista y de altura, y descarta parecidos casuales (dos paredes blancas).
  3. Puntuación por estación = las dos mejores referencias; confianza por margen sobre la segunda.
Todo local: ninguna foto sale de casa. Claude puede confirmar con las imágenes si se le pide.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
import io
import json
from pathlib import Path
import secrets
import threading

from PIL import Image

MAX_SIDE = 640
DRONE_REFS_PER_STATION = 24


def available() -> bool:
    try:
        import cv2  # noqa: F401
        return hasattr(cv2, "ORB_create")
    except ImportError:
        return False


@dataclass
class Reference:
    id: str
    estacion: str
    archivo: str          # relativo a la carpeta de referencias
    origen: str           # "usuario" | "dron"
    fecha: str
    yaw: float | None = None
    nota: str = ""


def _normalize(jpeg: bytes) -> bytes:
    image = Image.open(io.BytesIO(jpeg)).convert("RGB")
    image.thumbnail((MAX_SIDE, MAX_SIDE))
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=88)
    return out.getvalue()


class PlaceIndex:
    def __init__(self, root: Path):
        self.root = root
        self.meta = root / "referencias.json"
        self.lock = threading.Lock()
        self._cache: dict[str, tuple] = {}   # id -> (keypoints_xy, descriptors)
        self._orb = None

    # -- referencias -------------------------------------------------------
    def references(self, station: str | None = None) -> list[Reference]:
        if not self.meta.exists():
            return []
        refs = [Reference(**r) for r in json.loads(self.meta.read_text(encoding="utf-8"))]
        refs = [r for r in refs if (self.root / r.archivo).exists()]
        return [r for r in refs if station is None or r.estacion == station]

    def _save(self, refs: list[Reference]):
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.meta.with_suffix(".tmp")
        tmp.write_text(json.dumps([asdict(r) for r in refs], ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.meta)

    def add(self, station: str, jpeg: bytes, *, origin: str = "usuario", yaw: float | None = None,
            note: str = "") -> Reference:
        data = _normalize(jpeg)
        ref = Reference(f"r{secrets.token_hex(4)}", station, f"{station}/{origin}-{secrets.token_hex(4)}.jpg",
                        origin, datetime.now().isoformat(timespec="seconds"), yaw, note[:200])
        path = self.root / ref.archivo
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        with self.lock:
            refs = self.references()
            refs.append(ref)
            # Las vistas del dron se renuevan: se conservan las más recientes por estación.
            drone = [r for r in refs if r.estacion == station and r.origen == "dron"]
            for old in drone[:-DRONE_REFS_PER_STATION]:
                (self.root / old.archivo).unlink(missing_ok=True)
                refs.remove(old)
                self._cache.pop(old.id, None)
            self._save(refs)
        return ref

    def remove(self, ref_id: str) -> bool:
        with self.lock:
            refs = self.references()
            kept = [r for r in refs if r.id != ref_id]
            for ref in refs:
                if ref.id == ref_id:
                    (self.root / ref.archivo).unlink(missing_ok=True)
            self._save(kept)
            self._cache.pop(ref_id, None)
            return len(kept) != len(refs)

    def rename_station(self, old: str, new: str) -> int:
        with self.lock:
            refs = self.references()
            count = 0
            for ref in refs:
                if ref.estacion == old:
                    ref.estacion = new
                    count += 1
            self._save(refs)
            return count

    def image(self, ref: Reference) -> bytes:
        return (self.root / ref.archivo).read_bytes()

    def summary(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for ref in self.references():
            entry = out.setdefault(ref.estacion, {"usuario": 0, "dron": 0})
            entry[ref.origen] = entry.get(ref.origen, 0) + 1
        return out

    # -- reconocimiento ----------------------------------------------------
    def _features(self, jpeg: bytes):
        import cv2
        import numpy as np
        if self._orb is None:
            self._orb = cv2.ORB_create(nfeatures=1200, fastThreshold=12)
        image = cv2.imdecode(np.frombuffer(_normalize(jpeg), np.uint8), cv2.IMREAD_GRAYSCALE)
        image = cv2.equalizeHist(image)  # robustez a cambios de luz
        keypoints, descriptors = self._orb.detectAndCompute(image, None)
        points = np.float32([k.pt for k in keypoints]) if keypoints else np.zeros((0, 2), np.float32)
        return points, descriptors

    def _ref_features(self, ref: Reference):
        if ref.id not in self._cache:
            self._cache[ref.id] = self._features(self.image(ref))
        return self._cache[ref.id]

    @staticmethod
    def _inliers(query, reference) -> int:
        import cv2
        import numpy as np
        q_points, q_desc = query
        r_points, r_desc = reference
        if q_desc is None or r_desc is None or len(q_desc) < 8 or len(r_desc) < 8:
            return 0
        matcher = cv2.BFMatcher(cv2.NORM_HAMMING)
        good = []
        for pair in matcher.knnMatch(q_desc, r_desc, k=2):
            if len(pair) == 2 and pair[0].distance < 0.78 * pair[1].distance:
                good.append(pair[0])
        if len(good) < 8:
            return 0
        src = np.float32([q_points[m.queryIdx] for m in good])
        dst = np.float32([r_points[m.trainIdx] for m in good])
        _, mask = cv2.findFundamentalMat(src, dst, cv2.FM_RANSAC, 3.0, 0.99)
        return int(mask.sum()) if mask is not None else 0

    def rank(self, queries: list[bytes], *, top: int = 3) -> dict:
        """Ordena las estaciones por parecido con una o varias imágenes (p. ej. las vistas de un giro)."""
        if not available():
            raise RuntimeError("Falta OpenCV: instala el extra [deteccion] para reconocer estancias en local.")
        refs = self.references()
        if not refs:
            return {"candidatas": [], "confianza": "sin_referencias"}
        per_ref: dict[str, int] = {}
        for jpeg in queries:
            query = self._features(jpeg)
            for ref in refs:
                per_ref[ref.id] = max(per_ref.get(ref.id, 0), self._inliers(query, self._ref_features(ref)))
        by_station: dict[str, list[tuple[int, Reference]]] = {}
        for ref in refs:
            by_station.setdefault(ref.estacion, []).append((per_ref.get(ref.id, 0), ref))
        ranking = []
        for station, scored in by_station.items():
            scored.sort(key=lambda item: item[0], reverse=True)
            best = scored[0]
            score = best[0] + (scored[1][0] * 0.5 if len(scored) > 1 else 0)
            ranking.append({"estacion": station, "puntuacion": round(score, 1), "coincidencias": best[0],
                            "referencia": best[1].id, "origen": best[1].origen, "yaw_referencia": best[1].yaw})
        ranking.sort(key=lambda item: item["puntuacion"], reverse=True)
        first = ranking[0]["puntuacion"]
        second = ranking[1]["puntuacion"] if len(ranking) > 1 else 0
        confidence = ("alta" if first >= 30 and first >= 1.6 * max(second, 1) else
                      "media" if first >= 15 and first >= 1.25 * max(second, 1) else "baja")
        return {"candidatas": ranking[:top], "confianza": confidence}
