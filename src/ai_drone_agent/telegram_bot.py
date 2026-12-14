"""Bot de Telegram con Claude: el dron desde el móvil, también fuera de casa.

    ai-drone telegram      # en la Pi, como servicio (deploy/ai-drone-telegram.service.in)

- Solo atiende a los chats de AI_DRONE_TELEGRAM_CHAT_ID (lista separada por comas).
- Texto o notas de voz (estas, con el extra [voz]: Whisper local).
- Las imágenes que devuelven las herramientas (foto, cámara, eventos…) se reenvían al chat.
- «aterriza» / «para ya» / «stop» aterrizan al instante, sin pasar por Claude.
- NINGÚN despegue desde Telegram: no hay forma de saber que la persona está delante del dron.
  El servidor MCP pide la confirmación por elicitation y este cliente la rechaza siempre.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import tempfile
import urllib.error
import urllib.request

from .notify import _multipart
from .voice import DroneAgent, is_stop_command, mcp_content_to_blocks, server_parameters, tool_definitions

HELP = ("Hola, soy el dron de casa. Mándame fotos de cada habitación con su nombre como pie de foto («salón») y "
        "aprenderé a reconocer dónde está el dron. Pídeme cosas como «¿qué ves?», «hazme una foto», «¿ha pasado algo esta "
        "noche?», «activa el centinela», «programa una comprobación de la puerta a las 23:30» o «dame el "
        "resumen». Desde aquí no puedo despegar: los vuelos se autorizan en casa. «aterriza» funciona siempre.\n"
        "/nuevo empieza una conversación nueva.")
IMAGE_TOOLS = {"ver_camara", "mirar", "capturar", "rafaga", "eventos_recientes", "galeria", "ver_medio",
               "comparar_estacion", "ejecutar_comprobacion", "encuadre_centinela", "ver_mision"}
TELEGRAM_SYSTEM = ("\nCANAL: Telegram, el usuario puede estar fuera de casa. Respuestas breves; las imágenes "
                   "que obtengas con herramientas se le envían solas. No intentes despegar: será rechazado.")


class TelegramAPI:
    def __init__(self, token: str, *, opener=None):
        self.base = f"https://api.telegram.org/bot{token}"
        self.file_base = f"https://api.telegram.org/file/bot{token}"
        from .notify import ssl_context
        self.opener = opener or urllib.request.build_opener(urllib.request.HTTPSHandler(context=ssl_context()))

    def call(self, method: str, timeout: float = 60, **params) -> dict:
        request = urllib.request.Request(f"{self.base}/{method}", data=json.dumps(params).encode(),
                                         headers={"Content-Type": "application/json"})
        with self.opener.open(request, timeout=timeout) as response:
            data = json.loads(response.read())
        if not data.get("ok"):
            raise RuntimeError(data.get("description", "telegram error"))
        return data["result"]

    def send_message(self, chat_id: int, text: str):
        for start in range(0, max(len(text), 1), 4000):
            self.call("sendMessage", chat_id=chat_id, text=text[start:start + 4000])

    def send_photo(self, chat_id: int, jpeg: bytes, caption: str = ""):
        body, kind = _multipart({"chat_id": str(chat_id), "caption": caption[:1000]}, "photo", "dron.jpg", jpeg)
        request = urllib.request.Request(f"{self.base}/sendPhoto", data=body, headers={"Content-Type": kind})
        with self.opener.open(request, timeout=60) as response:
            response.read()

    def download(self, file_id: str) -> bytes:
        path = self.call("getFile", file_id=file_id)["file_path"]
        with self.opener.open(f"{self.file_base}/{path}", timeout=60) as response:
            return response.read()


class ChatSpeaker:
    def __init__(self, api: TelegramAPI, chat_id: int):
        self.api, self.chat_id = api, chat_id

    def say(self, text: str):
        if text.strip():
            self.api.send_message(self.chat_id, text)


class TelegramAgent(DroneAgent):
    """DroneAgent que además recoge las imágenes de las herramientas para reenviarlas al chat."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.system += TELEGRAM_SYSTEM
        self.pending_images: list[bytes] = []

    async def call_tool(self, name: str, arguments: dict):
        result = await self.session.call_tool(name, arguments)
        if name in IMAGE_TOOLS:
            for item in result.content:
                if item.type == "image" and len(self.pending_images) < 4:
                    self.pending_images.append(base64.b64decode(item.data))
        return mcp_content_to_blocks(result.content), bool(result.isError)


def allowed_chats() -> set[int]:
    raw = os.environ.get("AI_DRONE_TELEGRAM_CHAT_ID", "")
    return {int(c) for c in raw.replace(" ", "").split(",") if c.lstrip("-").isdigit()}


def transcribe_voice(data: bytes) -> str | None:
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        return None
    global _whisper
    try:
        _whisper
    except NameError:
        _whisper = WhisperModel(os.environ.get("AI_DRONE_STT_MODEL", "small"), compute_type="int8")
    with tempfile.NamedTemporaryFile(suffix=".ogg") as tmp:
        tmp.write(data)
        tmp.flush()
        segments, _ = _whisper.transcribe(tmp.name, language="es", vad_filter=True)
        return " ".join(s.text for s in segments).strip()


class Bot:
    def __init__(self, api: TelegramAPI, session, tools, instructions: str, *, chats: set[int], client=None):
        self.api, self.session, self.tools, self.instructions = api, session, tools, instructions
        self.chats = chats
        self.client = client
        self.agents: dict[int, TelegramAgent] = {}
        self.pending_photos: dict[int, list[str]] = {}  # fotos sin estancia, esperando el nombre
        self.queue: asyncio.Queue = asyncio.Queue()

    def agent(self, chat_id: int) -> TelegramAgent:
        if chat_id not in self.agents:
            self.agents[chat_id] = TelegramAgent(self.session, self.tools, self.instructions,
                                                 ChatSpeaker(self.api, chat_id), None, client=self.client)
        return self.agents[chat_id]

    async def elicit(self, context, params):
        """Toda confirmación de vuelo pedida desde Telegram se rechaza (no hay presencia verificable)."""
        from mcp import types
        for chat_id in self.chats:
            await asyncio.to_thread(self.api.send_message, chat_id,
                                    "✋ Los despegues no se autorizan desde Telegram. Hazlo en casa, con el dron a la "
                                    "vista (Claude Code o el asistente de voz).")
        return types.ElicitResult(action="decline")

    async def handle_update(self, update: dict):
        message = update.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        if chat_id is None:
            return
        if chat_id not in self.chats:
            await asyncio.to_thread(self.api.send_message, chat_id, "No autorizado.")
            return
        text = (message.get("text") or "").strip()
        if message.get("photo"):
            await self.handle_photo(chat_id, message)
            return
        if text == "/cancelar":
            self.pending_photos.pop(chat_id, None)
            await asyncio.to_thread(self.api.send_message, chat_id, "Vale, descarto las fotos pendientes.")
            return
        if chat_id in self.pending_photos and text and not text.startswith("/") and not is_stop_command(text):
            await self.save_references(chat_id, text)
            return
        if not text and message.get("voice"):
            data = await asyncio.to_thread(self.api.download, message["voice"]["file_id"])
            text = await asyncio.to_thread(transcribe_voice, data) or ""
            if not text:
                await asyncio.to_thread(self.api.send_message, chat_id,
                                        "No puedo transcribir notas de voz (falta el extra [voz]). Escríbemelo.")
                return
            await asyncio.to_thread(self.api.send_message, chat_id, f"🎙 «{text}»")
        if not text:
            return
        if text in ("/start", "/ayuda", "/help"):
            await asyncio.to_thread(self.api.send_message, chat_id, HELP)
            return
        if text == "/nuevo":
            self.agents.pop(chat_id, None)
            await asyncio.to_thread(self.api.send_message, chat_id, "Conversación nueva.")
            return
        if is_stop_command(text):  # inmediato, sin esperar turnos pendientes
            asyncio.create_task(self.agent(chat_id).emergency_land())
            return
        await self.queue.put((chat_id, text))

    async def handle_photo(self, chat_id: int, message: dict):
        """Foto de una estancia → referencia para reconocer dónde está el dron."""
        from .config import Settings
        best = message["photo"][-1]  # la de mayor resolución
        data = await asyncio.to_thread(self.api.download, best["file_id"])
        inbox = Settings.from_env().data_dir / "telegram"
        inbox.mkdir(parents=True, exist_ok=True)
        path = inbox / f"{best.get('file_unique_id', best['file_id'][-12:])}.jpg"
        path.write_bytes(data)
        self.pending_photos.setdefault(chat_id, []).append(str(path))
        caption = (message.get("caption") or "").strip()
        if caption:
            await self.save_references(chat_id, caption)
        elif len(self.pending_photos[chat_id]) == 1:
            await asyncio.to_thread(self.api.send_message, chat_id,
                                    "📸 ¿De qué estancia es? Escríbeme el nombre (p. ej. «salón»). /cancelar para descartar.")

    async def save_references(self, chat_id: int, room: str):
        paths = self.pending_photos.get(chat_id, [])
        result = await self.session.call_tool("referencia_desde_fichero", {"estacion": room, "rutas": paths,
                                                                           "nota": "telegram"})
        try:
            data = json.loads(result.content[0].text)
        except (ValueError, IndexError, AttributeError):
            data = {"ok": False, "error": "respuesta inválida"}
        if data.get("ok"):
            self.pending_photos.pop(chat_id, None)
            text = (f"✅ {data['anadidas']} foto(s) guardadas para «{data['estacion']}» "
                    f"({data['total_estacion']} en total). Con 4-8 por estancia, desde distintos ángulos, reconoce mejor.")
        else:
            text = f"No he podido guardarlas: {data.get('error')}. Dime otra estancia o /cancelar."
        await asyncio.to_thread(self.api.send_message, chat_id, text)

    async def worker(self):
        while True:
            chat_id, text = await self.queue.get()
            agent = self.agent(chat_id)
            try:
                await asyncio.to_thread(self.api.call, "sendChatAction", chat_id=chat_id, action="typing")
                await agent.turn(text)
                for jpeg in agent.pending_images:
                    await asyncio.to_thread(self.api.send_photo, chat_id, jpeg)
            except Exception as error:  # el bot no se cae por un mensaje
                await asyncio.to_thread(self.api.send_message, chat_id, f"Error: {error}")
            finally:
                agent.pending_images = []

    async def poll(self):
        offset = None
        while True:
            try:
                updates = await asyncio.to_thread(self.api.call, "getUpdates", 70, timeout=50,
                                                  **({"offset": offset} if offset else {}))
            except (urllib.error.URLError, OSError, RuntimeError):
                await asyncio.sleep(5)
                continue
            for update in updates:
                offset = update["update_id"] + 1
                await self.handle_update(update)


async def run():
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client
    token = os.environ.get("AI_DRONE_TELEGRAM_TOKEN")
    chats = allowed_chats()
    if not token or not chats:
        raise SystemExit("Configura AI_DRONE_TELEGRAM_TOKEN y AI_DRONE_TELEGRAM_CHAT_ID en ~/.config/ai-drone/env")
    api = TelegramAPI(token)
    holder: list[Bot] = []

    async def elicitation(context, params):
        return await holder[0].elicit(context, params)

    async with stdio_client(server_parameters()) as (read, write):
        async with ClientSession(read, write, elicitation_callback=elicitation) as session:
            init = await session.initialize()
            tools = (await session.list_tools()).tools
            bot = Bot(api, session, tools, init.instructions or "", chats=chats)
            holder.append(bot)
            for chat_id in chats:
                await asyncio.to_thread(api.send_message, chat_id, "🛸 Dron conectado a Telegram. /ayuda")
            await asyncio.gather(bot.poll(), bot.worker())


def main():
    os.environ.setdefault("AI_DRONE_SOURCE", "telegram")
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
