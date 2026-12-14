"""Biblioteca de medios: fotos, capturas de misión, clips y alertas con índice consultable."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
import json
from pathlib import Path
import re
import secrets
import threading
from typing import Iterable

KINDS = ("preview", "foto", "clip", "alerta", "mision", "rafaga")
_lock = threading.Lock()


@dataclass
class MediaItem:
    id: str
    tipo: str
    archivo: str  # relativo a la raíz de la biblioteca
    fecha: str
    descripcion: str = ""
    etiquetas: list[str] = field(default_factory=list)
    meta: dict = field(default_factory=dict)


class MediaLibrary:
    def __init__(self, root: Path):
        """root = directorio de datos; los medios nuevos van a root/medios, pero se pueden
        registrar ficheros de cualquier parte de root (p. ej. capturas de misiones)."""
        self.root = root
        self.index = root / "medios" / "indice.jsonl"

    def folder(self, kind: str) -> Path:
        folder = self.root / "medios" / kind / datetime.now().strftime("%Y-%m-%d")
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def add_bytes(self, kind: str, data: bytes, suffix: str, *, descripcion: str = "",
                  etiquetas: Iterable[str] = (), meta: dict | None = None) -> MediaItem:
        if kind not in KINDS:
            raise ValueError(f"tipo de medio desconocido: {kind}")
        stamp = datetime.now().strftime("%H%M%S")
        item_id = f"{kind}-{datetime.now():%Y%m%d}-{stamp}-{secrets.token_hex(2)}"
        path = self.folder(kind) / f"{item_id}{suffix}"
        path.write_bytes(data)
        return self.register(kind, path, descripcion=descripcion, etiquetas=etiquetas, meta=meta, item_id=item_id)

    def register(self, kind: str, path: Path, *, descripcion: str = "", etiquetas: Iterable[str] = (),
                 meta: dict | None = None, item_id: str | None = None) -> MediaItem:
        item = MediaItem(item_id or f"{kind}-{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}",
                         kind, str(path.resolve().relative_to(self.root.resolve())),
                         datetime.now().isoformat(timespec="seconds"), descripcion,
                         [e for e in etiquetas if e], meta or {})
        with _lock:
            self.index.parent.mkdir(parents=True, exist_ok=True)
            with open(self.index, "a", encoding="utf-8") as stream:
                stream.write(json.dumps(asdict(item), ensure_ascii=False, default=str) + "\n")
        return item

    def all(self) -> list[MediaItem]:
        if not self.index.exists():
            return []
        items: dict[str, MediaItem] = {}
        for line in self.index.read_text(encoding="utf-8").splitlines():
            if line.strip():
                data = json.loads(line)
                items[data["id"]] = MediaItem(**data)  # la última versión gana (anotaciones)
        return [i for i in items.values() if (self.root / i.archivo).exists()]

    def search(self, *, tipo: str | None = None, texto: str | None = None, desde: str | None = None,
               limite: int = 20) -> list[MediaItem]:
        items = self.all()
        if tipo:
            items = [i for i in items if i.tipo == tipo]
        if desde:
            items = [i for i in items if i.fecha >= desde]
        if texto:
            needle = texto.lower()
            items = [i for i in items if needle in (i.descripcion + " " + " ".join(i.etiquetas)).lower()]
        return sorted(items, key=lambda i: i.fecha, reverse=True)[:max(1, min(limite, 200))]

    def get(self, item_id: str) -> MediaItem:
        if not re.fullmatch(r"[a-z]+-[0-9A-Za-z_-]+", item_id or ""):
            raise KeyError(item_id)
        for item in self.all():
            if item.id == item_id:
                return item
        raise KeyError(item_id)

    def path(self, item: MediaItem) -> Path:
        path = (self.root / item.archivo).resolve()
        if self.root.resolve() not in path.parents:
            raise KeyError(item.id)
        return path

    def annotate(self, item_id: str, descripcion: str | None = None, etiquetas: Iterable[str] = ()) -> MediaItem:
        item = self.get(item_id)
        if descripcion is not None:
            item.descripcion = descripcion[:2000]
        item.etiquetas = sorted(set(item.etiquetas) | {e.strip().lower() for e in etiquetas if e.strip()})
        with _lock, open(self.index, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(asdict(item), ensure_ascii=False, default=str) + "\n")
        return item


    def purge(self, days: float, *, keep_tag: str = "conservar", now: datetime | None = None) -> dict:
        """Borra los medios más antiguos que `days` salvo los etiquetados `conservar`."""
        if days <= 0:
            raise ValueError("days debe ser positivo")
        from datetime import timedelta
        limit = ((now or datetime.now()) - timedelta(days=days)).isoformat(timespec="seconds")
        removed, kept, freed = 0, 0, 0
        for item in self.all():
            if item.fecha >= limit:
                continue
            if keep_tag in item.etiquetas:
                kept += 1
                continue
            path = self.path(item)
            freed += path.stat().st_size
            path.unlink(missing_ok=True)
            removed += 1
        return {"borrados": removed, "conservados": kept, "liberado_mb": round(freed / 1e6, 1)}
