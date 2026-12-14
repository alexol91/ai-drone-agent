"""Agente conversacional por voz o texto para el dron (fuera de Claude Code).

    ai-drone voz            # texto (escribe y pulsa Enter)
    ai-drone voz --voz      # micrófono: Enter para hablar, Enter para terminar

Este proceso lanza el servidor MCP (local o por ssh), expone sus herramientas a Claude con la
Messages API y ejecuta las llamadas. Las protecciones viven en código, no en el modelo:
  1. La entrada se escucha SIEMPRE, también durante un vuelo. Una orden de parada («aterriza»,
     «para ya», «detén el dron», «stop»…) llama a `aterrizar` al momento, sin pasar por la API.
  2. El servidor MCP pide la confirmación de cada despegue y de cada declaración de suelo
     directamente al humano (MCP elicitation). Aquí se responde solo con la frase exacta
     («confirmo despegue» / «lo confirmo»); un «sí» suelto o el silencio cancelan.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import unicodedata

MODEL = os.environ.get("AI_DRONE_AGENT_MODEL", "claude-opus-5-5")
EFFORT = os.environ.get("AI_DRONE_AGENT_EFFORT", "low")  # voz: prioriza latencia; la seguridad está en código
TAKEOFF_PHRASE = "confirmo despegue"
CONFIRM_PHRASE = "lo confirmo"
CONFIRM_TIMEOUT_S = 60
MAX_MESSAGES = 60
FILLERS = {"no", "oye", "dron", "ey", "eh", "venga", "vale"}
STOP_ANY = ("aterriz", "stop", "emergencia", "detente", "deten", "detenlo", "socorro")
STOP_SHORT = {"para", "baja", "bajalo", "alto", "quieto"}
STOP_TAILS = {"", "ya", "el dron", "para", "para para", "ahora", "ya mismo", "ahora mismo", "dron", "ya ya"}
STOP, EXIT = object(), object()

VOICE_SYSTEM = """\
Eres el asistente de voz del dron de la casa. Tus respuestas se leen en voz alta: frases cortas,
sin markdown, sin listas largas, sin emojis; números redondeados. Si describes una imagen, di lo
importante en una o dos frases y ofrece más detalle solo si te lo piden.
Para despegar: llama primero a lista_previa, resume en voz alta los cuatro puntos de seguridad y
después llama a la herramienta de vuelo con operador_confirma=true; el sistema pedirá al usuario
la frase de confirmación por su cuenta.
"""


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.lower())
    text = "".join(c for c in text if not unicodedata.combining(c))
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", text).split())


def is_stop_command(text: str) -> bool:
    """Orden de parada inequívoca. «para»/«baja» solo cuentan solos o con coletillas cortas
    («para ya», «baja el dron»), nunca «para mamá» o «baja la cámara»."""
    words = normalize(text).split()
    while words and words[0] in FILLERS:
        words.pop(0)
    if not words:
        return False
    first, rest = words[0], " ".join(words[1:])
    if first.startswith(STOP_ANY):
        return len(words) <= 10
    return first in STOP_SHORT and rest in STOP_TAILS


class Speaker:
    def __init__(self, enabled: bool):
        self.command = None
        if enabled:
            if platform.system() == "Darwin" and shutil.which("say"):
                voice = os.environ.get("AI_DRONE_TTS_VOICE", "Monica")
                self.command = ["say", "-v", voice]
            elif shutil.which("espeak-ng"):
                self.command = ["espeak-ng", "-v", "es"]

    def say(self, text: str):
        print(f"\n🛸 {text}\n", flush=True)
        if self.command and text.strip():
            try:
                subprocess.run(self.command + [text[:1500]], timeout=120, check=False)
            except (OSError, subprocess.SubprocessError):
                pass


class Listener:
    """Texto por teclado o voz con faster-whisper (extra [voz])."""

    def __init__(self, use_voice: bool):
        self.model = None
        if use_voice:
            try:
                from faster_whisper import WhisperModel  # noqa: F401
                import sounddevice  # noqa: F401
            except ImportError:
                print("⚠️  Falta el extra de voz: pip install 'ai-drone-agent[voz]'. Sigo en modo texto.")
                return
            from faster_whisper import WhisperModel
            size = os.environ.get("AI_DRONE_STT_MODEL", "small")
            print(f"Cargando reconocimiento de voz ({size})…", flush=True)
            self.model = WhisperModel(size, compute_type="int8")

    async def listen(self, prompt: str = "tú") -> str:
        if self.model is None:
            return (await asyncio.to_thread(input, f"{prompt} > ")).strip()
        await asyncio.to_thread(input, "🎙  Pulsa Enter y habla (Enter para terminar)… ")
        audio = await asyncio.to_thread(self._record)
        segments, _ = await asyncio.to_thread(self.model.transcribe, audio, language="es", vad_filter=True)
        text = " ".join(s.text for s in segments).strip()
        print(f"{prompt} (voz) > {text}")
        return text

    @staticmethod
    def _record():
        import numpy as np
        import sounddevice as sd
        chunks = []
        with sd.InputStream(samplerate=16000, channels=1, dtype="float32",
                            callback=lambda data, *_: chunks.append(data.copy())):
            input()
        return np.concatenate(chunks).flatten() if chunks else np.zeros(1600, dtype="float32")


def mcp_content_to_blocks(content) -> list[dict]:
    blocks = []
    for item in content:
        if item.type == "text":
            blocks.append({"type": "text", "text": item.text})
        elif item.type == "image":
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": item.mimeType,
                                                        "data": item.data}})
    return blocks or [{"type": "text", "text": "(sin contenido)"}]


def tool_definitions(tools) -> list[dict]:
    return [{"name": t.name, "description": (t.description or "")[:1024], "input_schema": t.inputSchema}
            for t in tools]


class Inbox:
    """Cola de frases del usuario que no son órdenes de parada."""

    def __init__(self):
        self.queue: asyncio.Queue = asyncio.Queue()

    def drain(self):
        while not self.queue.empty():
            self.queue.get_nowait()

    async def get(self, timeout: float | None = None):
        return await asyncio.wait_for(self.queue.get(), timeout) if timeout else await self.queue.get()


class DroneAgent:
    def __init__(self, session, tools, instructions: str, speaker, inbox: Inbox | None = None, client=None):
        import anthropic
        self.session = session
        self.tools = tool_definitions(tools)
        self.system = VOICE_SYSTEM + "\n" + (instructions or "")
        self.speaker = speaker
        self.inbox = inbox or Inbox()
        self.client = client or anthropic.AsyncAnthropic()
        self.messages: list[dict] = []

    async def call_tool(self, name: str, arguments: dict) -> tuple[list[dict], bool]:
        result = await self.session.call_tool(name, arguments)
        return mcp_content_to_blocks(result.content), bool(result.isError)

    # -- confirmación humana pedida por el servidor (MCP elicitation) ------
    async def elicit(self, context, params):
        from mcp import types
        message = getattr(params, "message", "") or ""
        phrase = TAKEOFF_PHRASE if "despegue" in message.lower() else CONFIRM_PHRASE
        self.speaker.say(f"{message} Para confirmar di exactamente: {phrase}. Cualquier otra cosa cancela.")
        self.inbox.drain()  # nada dicho antes de la pregunta cuenta como respuesta
        try:
            answer = await self.inbox.get(timeout=CONFIRM_TIMEOUT_S)
        except asyncio.TimeoutError:
            self.speaker.say("Sin respuesta: cancelado.")
            return types.ElicitResult(action="cancel")
        if answer is STOP or answer is EXIT:
            return types.ElicitResult(action="cancel")
        if normalize(answer) == normalize(phrase):
            return types.ElicitResult(action="accept", content={"confirmo": True})
        self.speaker.say("No es la frase de confirmación: cancelado.")
        return types.ElicitResult(action="decline")

    async def turn(self, text: str):
        if len(self.messages) > MAX_MESSAGES:
            # Empezar de cero en vez de recortar: el historial con razonamiento no se edita.
            self.messages = []
            self.speaker.say("He empezado una conversación nueva para ir más rápido.")
        start = len(self.messages)
        executed: list[str] = []
        self.messages.append({"role": "user", "content": text})
        import anthropic
        for _ in range(12):  # tope de iteraciones de herramientas por turno
            try:
                response = await self.client.beta.messages.create(
                    model=MODEL, max_tokens=16000, system=self.system, tools=self.tools,
                    messages=self.messages, output_config={"effort": EFFORT},
                    cache_control={"type": "ephemeral"},
                    betas=["server-side-fallback-2026-07-01"], fallbacks="default")
            except (anthropic.APIStatusError, anthropic.APIConnectionError) as error:
                # Se vuelve al estado anterior al turno: nunca queda un tool_use sin su resultado.
                del self.messages[start:]
                reason = ("saturada" if isinstance(error, anthropic.RateLimitError) else
                          f"error {error.status_code}" if isinstance(error, anthropic.APIStatusError) else "sin conexión")
                done = f" Ya había hecho: {', '.join(executed)}; pregunta el estado del dron." if executed else ""
                self.speaker.say(f"La API de Claude está {reason}.{done} Para aterrizar di «aterriza».")
                return
            self.messages.append({"role": "assistant", "content": response.content})
            spoken = " ".join(b.text for b in response.content if b.type == "text").strip()
            if response.stop_reason == "refusal":
                self.speaker.say(spoken or "No puedo ayudar con eso.")
                return
            uses = [b for b in response.content if b.type == "tool_use"]
            if response.stop_reason != "tool_use" or not uses:
                if spoken:
                    self.speaker.say(spoken)
                return
            if spoken:
                self.speaker.say(spoken)
            results = []
            for use in uses:
                arguments = dict(use.input) if isinstance(use.input, dict) else {}
                print(f"   ⚙️  {use.name}({', '.join(f'{k}={v}' for k, v in arguments.items())})", flush=True)
                try:
                    blocks, is_error = await self.call_tool(use.name, arguments)
                except Exception as error:  # el MCP se cayó: informar al modelo
                    blocks, is_error = [{"type": "text", "text": f"Error del servidor MCP: {error}"}], True
                executed.append(use.name)
                results.append({"type": "tool_result", "tool_use_id": use.id, "content": blocks,
                                "is_error": is_error})
            self.messages.append({"role": "user", "content": results})
        self.speaker.say("He parado: demasiados pasos seguidos. Dime cómo seguimos.")

    async def emergency_land(self):
        self.speaker.say("Aterrizando.")
        try:
            blocks, is_error = await self.call_tool("aterrizar", {})
            text = blocks[0].get("text", "") if blocks else ""
            try:
                ok = json.loads(text).get("ok") is True and not is_error
            except ValueError:
                ok = False
        except Exception as error:
            ok, text = False, str(error)
        if not ok:
            self.speaker.say("¡El aterrizaje NO se ha podido enviar! Usa DJI Fly o el botón del dron. "
                             f"Motivo: {text[:200]}")
        else:
            self.speaker.say("Orden de aterrizaje enviada. Comprueba que baja.")


async def reader(listener, inbox: Inbox, agent_ref: list, speaker):
    """Escucha siempre. Las paradas se ejecutan al momento, aunque haya un turno o un vuelo en curso."""
    while True:
        try:
            text = await listener.listen()
        except (EOFError, KeyboardInterrupt):
            await inbox.queue.put(EXIT)
            return
        if not text:
            continue
        if is_stop_command(text):
            if agent_ref:
                asyncio.create_task(agent_ref[0].emergency_land())
            await inbox.queue.put(STOP)  # despierta y cancela cualquier confirmación pendiente
            continue
        if normalize(text) in ("salir", "adios", "terminar"):
            await inbox.queue.put(EXIT)
            return
        await inbox.queue.put(text)


def server_parameters():
    from mcp import StdioServerParameters
    command = os.environ.get("AI_DRONE_MCP_CMD")
    if command:
        parts = shlex.split(command)
        return StdioServerParameters(command=parts[0], args=parts[1:], env=dict(os.environ))
    return StdioServerParameters(command=sys.executable, args=["-m", "ai_drone_agent.server"], env=dict(os.environ))


async def run(use_voice: bool, speak: bool):
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client
    speaker, listener, inbox = Speaker(speak), Listener(use_voice), Inbox()
    agent_ref: list = []

    async def elicitation(context, params):
        return await agent_ref[0].elicit(context, params)

    async with stdio_client(server_parameters()) as (read, write):
        async with ClientSession(read, write, elicitation_callback=elicitation) as session:
            init = await session.initialize()
            tools = (await session.list_tools()).tools
            agent_ref.append(DroneAgent(session, tools, init.instructions or "", speaker, inbox))
            speaker.say("Dron listo. ¿Qué hago? Di «aterriza» en cualquier momento para bajarlo.")
            listening = asyncio.create_task(reader(listener, inbox, agent_ref, speaker))
            try:
                while True:
                    text = await inbox.get()
                    if text is EXIT:
                        break
                    if text is STOP:
                        continue
                    await agent_ref[0].turn(text)
            finally:
                listening.cancel()
    speaker.say("Hasta luego.")


def main(argv: list[str] | None = None):
    parser = argparse.ArgumentParser(prog="ai-drone voz", description="Controla el dron hablando o escribiendo.")
    parser.add_argument("--voz", action="store_true", help="entrada por micrófono (extra [voz])")
    parser.add_argument("--mudo", action="store_true", help="no leer las respuestas en voz alta")
    args = parser.parse_args(argv)
    try:
        asyncio.run(run(args.voz, not args.mudo))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
