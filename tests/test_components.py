"""Visión, centinela, avisos, medios, auditoría, hub y agente de voz — sin hardware ni red."""
from datetime import datetime
import io
import json
import threading
import types
import urllib.error
import urllib.request

import pytest
from PIL import Image, ImageDraw

from ai_drone_agent import vision
from ai_drone_agent.config import Settings
from ai_drone_agent.drone import DroneLink
from ai_drone_agent.media import MediaLibrary
from ai_drone_agent.notify import Notifier, NotifyConfig
from ai_drone_agent.sentinel import EventLog, Sentinel, SentinelConfig, in_window


def jpeg(color=(40, 70, 110), box=None, light=0):
    image = Image.new("RGB", (640, 360), tuple(min(255, c + light) for c in color))
    if box:
        ImageDraw.Draw(image).rectangle(box, fill=(220, 40, 40))
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=80)
    return out.getvalue()


# ------------------------------------------------------------------ visión --
def test_compare_detects_objects_but_ignores_global_light():
    base = jpeg()
    assert not vision.compare(base, jpeg()).changed
    assert not vision.compare(base, jpeg(light=40)).changed
    person = vision.compare(base, jpeg(box=(300, 100, 420, 340)))
    assert person.changed and person.box is not None
    x0, y0, x1, y1 = person.box
    assert 250 < x0 < 320 and 400 < x1 < 470


def test_sensitivity_controls_small_changes():
    small = jpeg(box=(10, 10, 40, 30))
    assert vision.compare(jpeg(), small, sensitivity=1.0).changed
    assert not vision.compare(jpeg(), small, sensitivity=0.0).changed


def test_ask_claude_requires_opt_in(monkeypatch):
    monkeypatch.delenv("AI_DRONE_VISION", raising=False)
    with pytest.raises(vision.VisionUnavailable):
        vision.ask_claude([jpeg()], "¿qué ves?")


def test_ask_claude_request_shape_and_refusal():
    calls = []

    class Fake:
        class beta:
            class messages:
                @staticmethod
                def create(**kwargs):
                    calls.append(kwargs)
                    block = types.SimpleNamespace(type="text", text="Un salón vacío.")
                    return types.SimpleNamespace(stop_reason="end_turn", content=[block])

    assert vision.ask_claude([jpeg()], "¿qué ves?", client=Fake) == "Un salón vacío."
    sent = calls[0]
    assert sent["model"] == "claude-opus-5-5" and sent["fallbacks"] == "default"
    assert sent["messages"][0]["content"][0]["type"] == "image"
    assert "thinking" not in sent and "temperature" not in sent


# --------------------------------------------------------------- centinela --
class Recorder:
    def __init__(self):
        self.sent = []

    def send(self, *args, **kwargs):
        self.sent.append((args, kwargs))
        return {"ntfy": "ok"}


def make_sentinel(tmp_path, frames, status=None):
    feed = iter(frames)
    notifier = Recorder()
    sentinel = Sentinel(lambda: next(feed), lambda: status or {"telemetry": {"flying": False}},
                        MediaLibrary(tmp_path), EventLog(tmp_path / "ev.jsonl"), notifier,
                        classify=lambda a, b: {"tipo": "persona", "relevante": True, "resumen": "Alguien en la puerta"})
    sentinel.config = SentinelConfig(enfriamiento_s=0, clasificar_con_claude=False)
    return sentinel, notifier


def test_sentinel_needs_two_consecutive_changes_and_notifies(tmp_path):
    calm, person = jpeg(), jpeg(box=(300, 100, 420, 340))
    sentinel, notifier = make_sentinel(tmp_path, [calm, calm, person, calm, person, person, person])
    for _ in range(4):
        sentinel.step()
    assert sentinel.stats["eventos"] == 0  # un cambio aislado no dispara
    sentinel.step()
    sentinel.step()
    assert sentinel.stats["eventos"] == 1 and len(notifier.sent) == 1
    event = sentinel.events.recent()[0]
    assert event["relevante"] and (tmp_path / sentinel.media.get(event["media_id"]).archivo).exists()


def test_sentinel_pauses_while_flying(tmp_path):
    sentinel, _ = make_sentinel(tmp_path, [jpeg()], status={"telemetry": {"flying": True}})
    sentinel.step()
    assert sentinel.state == "pausado_en_vuelo" and sentinel.stats["frames"] == 0


def test_schedule_window_crosses_midnight():
    assert in_window("22:00-07:00", datetime(2026, 1, 1, 23, 30))
    assert in_window("22:00-07:00", datetime(2026, 1, 1, 3, 0))
    assert not in_window("22:00-07:00", datetime(2026, 1, 1, 12, 0))
    with pytest.raises(ValueError):
        SentinelConfig(horario="noche").validate()


# ------------------------------------------------------------------ avisos --
def test_notifier_channels_and_failures_are_isolated():
    posts = []

    def post(url, data, headers, timeout=10):
        posts.append((url, headers.get("Content-Type", ""), len(data)))
        if "webhook" in url:
            raise urllib.error.URLError("caído")
        return 200

    cfg = NotifyConfig("https://ntfy.sh/tema", "TOKEN", "123", "http://ha/webhook", True)
    result = Notifier(cfg, post=post).send("Título", "Mensaje", jpeg())
    assert result["ntfy"].startswith("ok") and result["telegram"].startswith("ok")
    assert result["webhook"].startswith("error")
    assert any("sendPhoto" in url and kind.startswith("multipart") for url, kind, _ in posts)


def test_notifier_without_channels_sends_nothing():
    result = Notifier(NotifyConfig(None, None, None, None, True), post=lambda *a, **k: 1 / 0).send("t", "m")
    assert "aviso" in result


# ------------------------------------------------------------------ medios --
def test_media_search_annotate_and_path_safety(tmp_path):
    library = MediaLibrary(tmp_path)
    item = library.add_bytes("foto", jpeg(), ".jpg", descripcion="Salón", etiquetas=["salon"])
    library.annotate(item.id, "Llaves sobre la mesa", ["llaves"])
    assert library.search(texto="llaves")[0].id == item.id
    assert len(library.all()) == 1  # la anotación no duplica
    with pytest.raises(KeyError):
        library.get("../../etc/passwd")


# ------------------------------------------------------------------- hub ----
@pytest.fixture
def running_hub(tmp_path, monkeypatch):
    from http.server import ThreadingHTTPServer
    from ai_drone_agent import hub as hub_module
    from ai_drone_agent.simulator import SimClient, SimWorld
    monkeypatch.setenv("AI_DRONE_HOME", str(tmp_path))
    settings = Settings.from_env()
    world = SimWorld()
    drone = DroneLink("http://sim", client_factory=lambda: SimClient(world))
    drone.connect()
    hub = hub_module.Hub(settings, drone)
    server = ThreadingHTTPServer(("127.0.0.1", 0), hub_module.build_handler(hub))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield hub, f"http://127.0.0.1:{server.server_port}", world
    hub.sentinel.stop()
    server.shutdown()


def get(url, token=None, data=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Drone-Token"] = token
    request = urllib.request.Request(url, data=None if data is None else json.dumps(data).encode(), headers=headers)
    return urllib.request.urlopen(request, timeout=10)


def test_hub_requires_token_and_serves_status_frame_and_stream(running_hub):
    hub, url, _ = running_hub
    assert json.loads(get(url + "/healthz").read())["ok"]
    with pytest.raises(urllib.error.HTTPError) as error:
        get(url + "/api/status")
    assert error.value.code == 401
    status = json.loads(get(url + "/api/status", hub.token).read())
    assert status["dron"]["conectado"] is True
    assert get(url + "/frame.jpg", hub.token).read()[:2] == b"\xff\xd8"
    stream = get(url + f"/stream.mjpg?t={hub.token}")
    assert stream.headers["Content-Type"].startswith("multipart/x-mixed-replace")
    assert b"image/jpeg" in stream.read(400)
    stream.close()
    page = get(url + f"/?t={hub.token}").read().decode()
    assert "ATERRIZAR" in page and "despegar" in page


def test_hub_sentinel_and_land(running_hub):
    hub, url, world = running_hub
    started = json.loads(get(url + "/api/sentinel", hub.token, {"accion": "iniciar", "intervalo_s": 1}).read())
    assert started["estado"] == "vigilando"
    assert json.loads(get(url + "/api/sentinel", hub.token, {"accion": "parar"}).read())["estado"] == "parado"
    world.altitude, world.state = 1.0, "flying"
    landed = json.loads(get(url + "/api/land", hub.token, {}).read())
    assert landed["ok"] and world.altitude == 0.0
    assert hub.journal.verify()["ok"]


# ---------------------------------------------------------------- voz -------
def _voice_agent(answers=()):
    import asyncio
    from ai_drone_agent import voice
    agent = voice.DroneAgent.__new__(voice.DroneAgent)
    agent.speaker = types.SimpleNamespace(say=lambda text: None)
    agent.inbox = voice.Inbox()
    return agent, voice


def test_voice_elicitation_requires_exact_phrase_and_ignores_stale_input():
    import asyncio

    async def scenario():
        agent, voice = _voice_agent()
        params = types.SimpleNamespace(message="¿Autorizas el despegue (estacionario)?")

        async def answer(text, stale=None):
            if stale:
                await agent.inbox.queue.put(stale)  # dicho ANTES de la pregunta: no cuenta
            task = asyncio.create_task(agent.elicit(None, params))
            await asyncio.sleep(0)
            await agent.inbox.queue.put(text)
            return await task

        assert (await answer("sí")).action == "decline"
        assert (await answer("Confirmo despegue.", stale="confirmo despegue")).action == "accept"
        assert (await answer(voice.STOP)).action == "cancel"
        ground = types.SimpleNamespace(message="¿Ves el dron posado en el suelo?")
        task = asyncio.create_task(agent.elicit(None, ground))
        await asyncio.sleep(0)
        await agent.inbox.queue.put("lo confirmo")
        assert (await task).action == "accept"
    asyncio.run(scenario())


def test_voice_stop_word_lands_even_during_a_long_turn():
    import asyncio
    from ai_drone_agent import voice
    calls = []

    class Session:
        async def call_tool(self, name, arguments):
            calls.append(name)
            if name == "panoramica":
                await asyncio.sleep(0.3)  # vuelo en curso
                calls.append("fin_panoramica")
            text = '{"ok": true}'
            return types.SimpleNamespace(isError=False, content=[types.SimpleNamespace(type="text", text=text)])

    class Listener:
        def __init__(self):
            self.lines = ["haz una panorámica", "¡aterriza!"]

        async def listen(self, prompt="tú"):
            await asyncio.sleep(0.05)
            if self.lines:
                return self.lines.pop(0)
            raise EOFError

    responses = [types.SimpleNamespace(stop_reason="tool_use", content=[
        types.SimpleNamespace(type="tool_use", id="t1", name="panoramica", input={"operador_confirma": True})]),
        types.SimpleNamespace(stop_reason="end_turn", content=[types.SimpleNamespace(type="text", text="Hecho.")])]

    class Messages:
        async def create(self, **kwargs):
            return responses.pop(0)

    async def scenario():
        inbox = voice.Inbox()
        agent = voice.DroneAgent(Session(), [], "", types.SimpleNamespace(say=lambda t: None), inbox,
                                 client=types.SimpleNamespace(beta=types.SimpleNamespace(messages=Messages())))
        listening = asyncio.create_task(voice.reader(Listener(), inbox, [agent], None))
        first = await inbox.get()
        await agent.turn(first)
        await listening
        await asyncio.sleep(0.05)
        return calls

    calls = asyncio.run(scenario())
    # «aterriza» se ejecutó mientras la panorámica seguía en curso, no al terminar
    assert calls.index("panoramica") < calls.index("aterrizar") < calls.index("fin_panoramica"), calls


def test_voice_api_error_mid_turn_restores_history():
    import asyncio
    import anthropic
    from ai_drone_agent import voice
    said = []

    class Messages:
        def __init__(self):
            self.n = 0

        async def create(self, **kwargs):
            self.n += 1
            if self.n == 1:
                return types.SimpleNamespace(stop_reason="tool_use", content=[
                    types.SimpleNamespace(type="tool_use", id="t1", name="capturar", input={})])
            raise anthropic.APIConnectionError(request=__import__("httpx2").Request("POST", "https://x"))

    class Session:
        async def call_tool(self, name, arguments):
            return types.SimpleNamespace(isError=False, content=[types.SimpleNamespace(type="text", text="{}")])

    agent = voice.DroneAgent(Session(), [], "", types.SimpleNamespace(say=said.append), None,
                             client=types.SimpleNamespace(beta=types.SimpleNamespace(messages=Messages())))
    asyncio.run(agent.turn("haz una foto"))
    assert agent.messages == []  # sin tool_use huérfanos: el siguiente turno funciona
    assert "capturar" in said[-1]


def test_voice_loop_executes_tools_and_feeds_images_back():
    import asyncio
    from ai_drone_agent import voice

    responses = [
        types.SimpleNamespace(stop_reason="tool_use", content=[
            types.SimpleNamespace(type="tool_use", id="t1", name="ver_camara", input={})]),
        types.SimpleNamespace(stop_reason="end_turn", content=[
            types.SimpleNamespace(type="text", text="Veo el salón vacío.")]),
    ]
    sent = []

    class Messages:
        async def create(self, **kwargs):
            sent.append(kwargs)
            return responses.pop(0)

    client = types.SimpleNamespace(beta=types.SimpleNamespace(messages=Messages()))

    class Session:
        async def call_tool(self, name, arguments):
            return types.SimpleNamespace(isError=False, content=[
                types.SimpleNamespace(type="text", text='{"ok": true}'),
                types.SimpleNamespace(type="image", mimeType="image/jpeg", data="AAAA")])

    said = []
    speaker = types.SimpleNamespace(say=said.append)
    tool = types.SimpleNamespace(name="ver_camara", description="cámara", inputSchema={"type": "object"})
    agent = voice.DroneAgent(Session(), [tool], "", speaker, None, client=client)  # inbox por defecto
    asyncio.run(agent.turn("¿qué ves?"))
    assert said[-1] == "Veo el salón vacío."
    result = sent[1]["messages"][2]["content"][0]  # [user, assistant(tool_use), user(resultados), ...]
    assert result["type"] == "tool_result" and result["content"][1]["type"] == "image"
    assert sent[0]["output_config"] == {"effort": voice.EFFORT} and sent[0]["fallbacks"] == "default"


# ------------------------------------------------------- auditoría / doctor --
def test_journal_detects_tampering_and_deleted_lines(tmp_path):
    from ai_drone_agent.journal import Journal
    journal = Journal(tmp_path / "a.jsonl")
    for index in range(4):
        journal.write("orden", n=index)
    assert journal.verify() == {"ok": True, "lineas": 4}
    lines = (tmp_path / "a.jsonl").read_text().splitlines()
    (tmp_path / "a.jsonl").write_text("\n".join(lines[:1] + lines[2:]) + "\n")  # borrar una línea
    assert journal.verify()["ok"] is False


def test_doctor_reports_unreachable_flight_web_with_fix(tmp_path, monkeypatch):
    from ai_drone_agent import doctor
    monkeypatch.setenv("AI_DRONE_HOME", str(tmp_path))
    settings = Settings.from_env()
    checks = doctor.run_checks(settings, DroneLink("http://127.0.0.1:9"))
    flight = next(c for c in checks if c.nombre == "flight-web")
    assert flight.ok is False and ("systemctl" in flight.arreglo or "scripts/mac.sh" in flight.arreglo)
    assert "❌ flight-web" in doctor.as_text(checks)


def test_cli_doctor_in_simulator_passes(tmp_path):
    import subprocess, sys, os
    env = {**os.environ, "AI_DRONE_SIMULATE": "1", "AI_DRONE_HOME": str(tmp_path),
           "AI_DRONE_HUB_URL": "http://127.0.0.1:9"}
    out = subprocess.run([sys.executable, "-m", "ai_drone_agent.cli", "doctor", "--json"], env=env,
                         capture_output=True, text=True, timeout=60)
    checks = {c["nombre"]: c for c in json.loads(out.stdout)}
    assert checks["flight-web"]["ok"] is True and checks["Hub (directo/centinela)"]["ok"] is False
    assert out.returncode == 1  # el hub caído se señala como fallo


# ------------------------------------------------ zonas, retención, roles --
def test_ignored_zone_suppresses_change_there_only():
    tv = jpeg(box=(300, 100, 420, 340))
    zone = vision.cells_to_zone("C1-C4")  # x 0.5..0.75 → 320..480 px
    assert vision.compare(jpeg(), tv).changed
    assert not vision.compare(jpeg(), tv, ignore=[(0.45, 0.0, 0.7, 1.0)]).changed
    assert zone == (0.5, 0.0, 0.75, 1.0)
    with pytest.raises(ValueError):
        vision.cells_to_zone("E9")
    with pytest.raises(ValueError):
        SentinelConfig(zonas_ignoradas=[[0.5, 0.5, 0.2, 0.9]]).validate()


def test_grid_overlay_returns_jpeg():
    assert vision.grid_overlay(jpeg(), [vision.cells_to_zone("B2")])[:2] == b"\xff\xd8"


def test_media_purge_keeps_tagged_items(tmp_path):
    from datetime import timedelta
    library = MediaLibrary(tmp_path)
    old = library.add_bytes("foto", jpeg(), ".jpg")
    kept = library.add_bytes("foto", jpeg(), ".jpg", etiquetas=["conservar"])
    fresh_now = datetime.now() + timedelta(days=10)
    result = library.purge(5, now=fresh_now)
    assert result["borrados"] == 1 and result["conservados"] == 1
    ids = {i.id for i in library.all()}
    assert kept.id in ids and old.id not in ids


def test_hub_observer_can_watch_and_land_but_not_control(running_hub):
    hub, url, world = running_hub
    status = json.loads(get(url + "/api/status", hub.observer_token).read())
    assert status["rol"] == "observador"
    with pytest.raises(urllib.error.HTTPError) as error:
        get(url + "/api/sentinel", hub.observer_token, {"accion": "iniciar"})
    assert error.value.code == 403
    world.altitude, world.state = 1.0, "flying"
    assert json.loads(get(url + "/api/land", hub.observer_token, {}).read())["ok"]


def test_hardware_test_in_simulator(tmp_path, monkeypatch):
    from ai_drone_agent.hwtest import HardwareTest
    from ai_drone_agent.simulator import SimClient, SimWorld
    monkeypatch.setenv("AI_DRONE_HOME", str(tmp_path))
    world = SimWorld()
    drone = DroneLink("http://sim", client_factory=lambda: SimClient(world))
    lines = []
    test = HardwareTest(Settings.from_env(), drone, ask=lambda p: "", say=lines.append, sleep=lambda s: None)
    result = test.run()
    assert result["apto_para_primer_vuelo"], result["pasos"]
    assert world.pitch == 0  # el gimbal vuelve a su sitio
    assert world.altitude == 0  # nunca despega
    assert {p["nombre"] for p in result["pasos"]} >= {"Gimbal", "Validación de panorámica (sin volar)"}


def test_hardware_test_stops_when_drone_never_connects(tmp_path, monkeypatch):
    from ai_drone_agent.hwtest import HardwareTest
    from ai_drone_agent.simulator import SimClient, SimWorld
    monkeypatch.setenv("AI_DRONE_HOME", str(tmp_path))

    class DeadWorld(SimWorld):
        def status(self):
            data = super().status()
            data["connection"]["video"]["live"] = False
            return data

    world = DeadWorld()
    drone = DroneLink("http://sim", client_factory=lambda: SimClient(world))
    test = HardwareTest(Settings.from_env(), drone, ask=lambda p: "", say=lambda t: None,
                        sleep=lambda s: None, connect_timeout=0.2)
    result = test.run()
    assert not result["apto_para_primer_vuelo"]
    assert result["pasos"][-1]["nombre"] == "Conexión y vídeo" and result["pasos"][-1]["ok"] is False


# ------------------------------------------- regresiones de la revisión --
def test_missions_use_the_buffered_reference_client(monkeypatch):
    """Hallazgo 2: el cliente nativo no admite program_start ni da sellos de entrega."""
    from ai_drone_agent import drone as drone_module
    built = []
    monkeypatch.setattr(drone_module, "BufferedFlightOperatorClient", lambda url: built.append(url) or "buffered")
    link = drone_module.DroneLink("http://127.0.0.1:8794")
    assert link.new_mission_client() == "buffered" and built == ["http://127.0.0.1:8794"]


def test_execute_flies_with_mission_client_and_reads_with_another(tmp_path):
    from ai_drone_agent import missions
    from tests.test_missions import FakeOwner, status
    owner = FakeOwner(status())
    readers = []

    class Reader:
        def status(self):
            return owner.status()

        def pin_connection(self, s):
            readers.append("pin")

        def read_frame(self):
            raise ValueError("sin frame")

    program = missions.panorama_program(2, channel=400)
    record = missions.new_record(tmp_path, "t", None, program, False)
    import neo2_control.program_mission as pm
    original = pm.run_program_mission
    try:
        missions.run_program_mission = lambda client, prog, **kw: original(
            client, prog, clock=lambda: owner.now, wait=owner.wait, **kw)
        missions.execute(lambda: owner, Reader, record, operator_confirmed=True)
    finally:
        missions.run_program_mission = original
    actions = [a for a, _ in owner.calls]
    assert "program_start" in actions and record.result["failure"] is None


def test_hub_regenerates_empty_token_and_never_accepts_empty(tmp_path, monkeypatch):
    """Hallazgo 5: un hub.token vacío dejaba el panel abierto sin token."""
    from ai_drone_agent import hub as hub_module
    monkeypatch.setenv("AI_DRONE_HOME", str(tmp_path))
    settings = Settings.from_env()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    (settings.data_dir / "hub.token").write_text("")
    token = hub_module.load_token(settings)
    assert len(token) >= 20 and (settings.data_dir / "hub.token").read_text().strip() == token


def test_hub_rejects_request_without_token(running_hub):
    hub, url, _ = running_hub
    for path in ("/api/status", "/api/status?t=", "/frame.jpg"):
        with pytest.raises(urllib.error.HTTPError) as error:
            get(url + path)
        assert error.value.code == 401


def test_confirm_ground_resets_fault_even_without_status_in_reply():
    """Hallazgo 8: el intent nativo no devuelve `status`; hay que releerlo."""
    states = ["fault", "ready"]
    sent = []

    class Client:
        def status(self):
            return {"state": states[0]}

        def intent(self, action, parameters=None):
            sent.append(action)
            if action == "prepare":
                return {"confirmation_token": "x"}
            if action == "reset":
                states.pop(0)
            return {"accepted": True, "state": "fault"}

    DroneLink("http://sim", client_factory=Client).confirm_ground()
    assert sent == ["prepare", "confirm_ground", "reset"]


def test_journal_redacts_panel_tokens_and_is_private(tmp_path):
    """Hallazgo 11: la URL del panel con su token acababa en la auditoría."""
    import os
    import stat
    from ai_drone_agent.journal import Journal
    journal = Journal(tmp_path / "a.jsonl")

    @journal.tool
    def transmision():
        return '{"ok": true, "url": "http://127.0.0.1:8795/?t=SECRETO_SUPER_LARGO_123456"}'

    transmision()
    content = (tmp_path / "a.jsonl").read_text()
    assert "SECRETO" not in content and "t=***" in content
    assert stat.S_IMODE(os.stat(tmp_path / "a.jsonl").st_mode) == 0o600
    assert journal.verify()["ok"]
