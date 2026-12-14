"""Notificaciones salientes: ntfy, Telegram y webhook genérico (Home Assistant, n8n…).

Solo stdlib. Se configura por entorno y nada sale de la casa si no se configura.
Las imágenes son de dentro de una vivienda: cada canal es opt-in explícito.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
import secrets
import urllib.error
import urllib.request


@dataclass(frozen=True)
class NotifyConfig:
    ntfy_url: str | None          # p. ej. https://ntfy.sh/mi-tema-secreto
    telegram_token: str | None
    telegram_chat_id: str | None
    webhook_url: str | None       # p. ej. http://homeassistant.local:8123/api/webhook/dron
    send_images: bool

    @classmethod
    def from_env(cls) -> "NotifyConfig":
        get = lambda name: os.environ.get(name) or None  # noqa: E731
        return cls(get("AI_DRONE_NTFY_URL"), get("AI_DRONE_TELEGRAM_TOKEN"), get("AI_DRONE_TELEGRAM_CHAT_ID"),
                   get("AI_DRONE_WEBHOOK_URL"), os.environ.get("AI_DRONE_NOTIFY_IMAGES", "1") == "1")

    @property
    def channels(self) -> list[str]:
        out = []
        if self.ntfy_url:
            out.append("ntfy")
        if self.telegram_token and self.telegram_chat_id:
            out.append("telegram")
        if self.webhook_url:
            out.append("webhook")
        return out


def ssl_context():
    """Certificados de certifi si están: el Python de python.org en macOS no trae los del sistema y
    fallaría con CERTIFICATE_VERIFY_FAILED al hablar con ntfy.sh o Telegram."""
    import ssl
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def _post(url: str, data: bytes, headers: dict[str, str], timeout: float = 10.0) -> int:
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=timeout, context=ssl_context()) as response:
        return response.status


def _multipart(fields: dict[str, str], file_field: str, filename: str, payload: bytes,
               content_type: str = "image/jpeg") -> tuple[bytes, str]:
    boundary = "----aidrone" + secrets.token_hex(8)
    parts = []
    for key, value in fields.items():
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{value}\r\n".encode())
    parts.append((f"--{boundary}\r\nContent-Disposition: form-data; name=\"{file_field}\"; "
                  f"filename=\"{filename}\"\r\nContent-Type: {content_type}\r\n\r\n").encode() + payload + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class Notifier:
    def __init__(self, config: NotifyConfig | None = None, *, post=_post):
        self.config = config or NotifyConfig.from_env()
        self._post = post

    def send(self, title: str, message: str, image: bytes | None = None, *, priority: str = "default",
             extra: dict | None = None) -> dict[str, str]:
        cfg = self.config
        image = image if cfg.send_images else None
        results: dict[str, str] = {}
        if not cfg.channels:
            return {"aviso": "Sin canales configurados (AI_DRONE_NTFY_URL / AI_DRONE_TELEGRAM_* / AI_DRONE_WEBHOOK_URL)."}
        if cfg.ntfy_url:
            results["ntfy"] = self._try(lambda: self._ntfy(title, message, image, priority))
        if cfg.telegram_token and cfg.telegram_chat_id:
            results["telegram"] = self._try(lambda: self._telegram(title, message, image))
        if cfg.webhook_url:
            body = json.dumps({"titulo": title, "mensaje": message, "prioridad": priority,
                               "con_imagen": image is not None, **(extra or {})}, ensure_ascii=False).encode()
            results["webhook"] = self._try(lambda: self._post(cfg.webhook_url, body,
                                                              {"Content-Type": "application/json"}))
        return results

    def send_video(self, caption: str, path) -> dict[str, str]:
        """Clip de un evento al móvil (Telegram como vídeo, ntfy como adjunto). Límite ~45 MB."""
        cfg = self.config
        if not cfg.send_images:
            return {"aviso": "Envío de imágenes/vídeo desactivado (AI_DRONE_NOTIFY_IMAGES=0)."}
        data = open(path, "rb").read()
        if len(data) > 45_000_000:
            return {"aviso": "Vídeo demasiado grande para enviarlo; está en la galería."}
        results: dict[str, str] = {}
        name = getattr(path, "name", "evento.mp4")
        if cfg.telegram_token and cfg.telegram_chat_id:
            def telegram():
                body, kind = _multipart({"chat_id": cfg.telegram_chat_id.split(",")[0].strip(),
                                         "caption": caption[:1000]}, "video", name, data, "video/mp4")
                return self._post(f"https://api.telegram.org/bot{cfg.telegram_token}/sendVideo", body,
                                  {"Content-Type": kind}, 60)
            results["telegram"] = self._try(telegram)
        if cfg.ntfy_url:
            results["ntfy"] = self._try(lambda: self._post(cfg.ntfy_url, data, {
                "Filename": name, "Message": caption.encode("utf-8").decode("latin-1", "ignore")[:3000]}, 60))
        return results or {"aviso": "Sin canal para vídeo (Telegram o ntfy)."}

    @staticmethod
    def _try(action) -> str:
        try:
            return f"ok ({action()})"
        except (urllib.error.URLError, OSError, ValueError) as error:
            return f"error: {error}"

    def _ntfy(self, title, message, image, priority):
        headers = {"Title": title.encode("utf-8").decode("latin-1", "ignore"), "Priority": priority,
                   "Tags": "helicopter"}
        if image:
            headers.update({"Filename": "dron.jpg", "Message": message.replace("\n", " ")[:3000]
                            .encode("utf-8").decode("latin-1", "ignore")})
            return self._post(self.config.ntfy_url, image, headers)
        return self._post(self.config.ntfy_url, message.encode("utf-8"), headers)

    def _telegram(self, title, message, image):
        base = f"https://api.telegram.org/bot{self.config.telegram_token}"
        text = f"*{title}*\n{message}"[:1000]
        if image:
            body, kind = _multipart({"chat_id": self.config.telegram_chat_id.split(",")[0].strip(), "caption": text,
                                     "parse_mode": "Markdown"}, "photo", "dron.jpg", image)
            return self._post(base + "/sendPhoto", body, {"Content-Type": kind})
        body = json.dumps({"chat_id": self.config.telegram_chat_id.split(",")[0].strip(), "text": text,
                           "parse_mode": "Markdown"}).encode()
        return self._post(base + "/sendMessage", body, {"Content-Type": "application/json"})
