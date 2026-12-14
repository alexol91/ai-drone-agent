"""Registro de auditoría append-only: quién pidió qué al dron y qué pasó.

Una línea JSON por orden. Es la caja negra del producto: permite reconstruir
un incidente y demostrar que cada despegue tuvo confirmación humana.
"""
from __future__ import annotations

from datetime import datetime, timezone
import fcntl
import functools
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable

_lock = threading.Lock()
_MAX_FIELD = 500


_SECRET = re.compile(r"([?&]t=)[\w-]+|(token[\"']?\s*[:=]\s*[\"']?)[\w:-]{8,}", re.IGNORECASE)


def _redact(text: str) -> str:
    """Los enlaces del panel llevan el token: nunca se guardan en claro en la auditoría."""
    return _SECRET.sub(lambda m: (m.group(1) or m.group(2)) + "***", text)


def _short(value: Any) -> Any:
    if isinstance(value, dict):
        value = {k: v for k, v in value.items() if k != "ctx"}
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    text = _redact(text)
    return text if len(text) <= _MAX_FIELD else text[:_MAX_FIELD] + "…"


class Journal:
    def __init__(self, path: Path, *, source: str = "mcp"):
        self.path = path
        self.source = os.environ.get("AI_DRONE_SOURCE", source)

    def _last_hash(self) -> str:
        if not self.path.exists():
            return "0" * 16
        with open(self.path, "rb") as stream:
            stream.seek(0, 2)
            size = stream.tell()
            stream.seek(max(0, size - 8192))
            lines = stream.read().splitlines()
        for raw in reversed(lines):
            try:
                return json.loads(raw)["hash"]
            except (ValueError, KeyError):
                continue
        return "0" * 16

    def write(self, event: str, **fields: Any) -> None:
        """Cada línea lleva el hash de la anterior: borrar o editar una rompe la cadena."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _lock, open(self.path.with_suffix(".lock"), "w") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)  # hub y MCP escriben desde procesos distintos
            entry = {"ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                     "origen": self.source, "evento": event, **fields, "prev": self._last_hash()}
            body = json.dumps(entry, ensure_ascii=False, default=str, sort_keys=True)
            entry["hash"] = hashlib.sha256(body.encode()).hexdigest()[:16]
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as stream:
                stream.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")

    def verify(self) -> dict:
        """Comprueba la cadena completa. Devuelve la primera línea rota, si la hay."""
        if not self.path.exists():
            return {"ok": True, "lineas": 0}
        previous = "0" * 16
        count = 0
        for number, raw in enumerate(self.path.read_text(encoding="utf-8").splitlines(), start=1):
            if not raw.strip():
                continue
            entry = json.loads(raw)
            stored = entry.pop("hash", None)
            body = json.dumps(entry, ensure_ascii=False, default=str, sort_keys=True)
            if entry.get("prev") != previous or hashlib.sha256(body.encode()).hexdigest()[:16] != stored:
                return {"ok": False, "lineas": count, "rota_en_linea": number}
            previous = stored
            count += 1
        return {"ok": True, "lineas": count}

    def tail(self, count: int = 50, event: str | None = None) -> list[dict]:
        if not self.path.exists():
            return []
        lines = self.path.read_text(encoding="utf-8").splitlines()
        items = [json.loads(line) for line in lines[-max(count * 5, count):] if line.strip()]
        if event:
            items = [i for i in items if i.get("evento") == event or i.get("herramienta") == event]
        return items[-count:]

    def tool(self, func: Callable) -> Callable:
        """Decorador: registra cada llamada a herramienta MCP (sync o async)."""

        def outcome(result: Any) -> dict:
            first = result[0] if isinstance(result, list) and result else result
            ok = None
            if isinstance(first, str):
                try:
                    parsed = json.loads(first)
                    ok = parsed.get("ok") if isinstance(parsed, dict) else True
                except ValueError:
                    ok = True
            return {"ok": ok, "resultado": _short(first) if isinstance(first, str) else type(first).__name__}

        if inspect.iscoroutinefunction(func):
            @functools.wraps(func)
            async def wrapper(*args, **kwargs):
                started = time.monotonic()
                try:
                    result = await func(*args, **kwargs)
                except Exception as error:
                    self.write("herramienta", herramienta=func.__name__, args=_short(kwargs), ok=False,
                               excepcion=repr(error))
                    raise
                self.write("herramienta", herramienta=func.__name__, args=_short(kwargs),
                           duracion_s=round(time.monotonic() - started, 2), **outcome(result))
                return result
        else:
            @functools.wraps(func)
            def wrapper(*args, **kwargs):
                started = time.monotonic()
                try:
                    result = func(*args, **kwargs)
                except Exception as error:
                    self.write("herramienta", herramienta=func.__name__, args=_short(kwargs), ok=False,
                               excepcion=repr(error))
                    raise
                self.write("herramienta", herramienta=func.__name__, args=_short(kwargs),
                           duracion_s=round(time.monotonic() - started, 2), **outcome(result))
                return result
        return wrapper
