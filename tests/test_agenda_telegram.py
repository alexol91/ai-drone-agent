"""Agenda, vídeo de eventos y bot de Telegram — sin red ni hardware."""
import asyncio
from datetime import datetime
import json
import types

import pytest

from ai_drone_agent.scheduler import Scheduler, Task, parse_days
from tests.test_components import get, jpeg, running_hub  # noqa: F401  (fixture)


# ------------------------------------------------------------------ agenda --
def test_parse_days_variants():
    assert parse_days("diario") == list(range(7))
    assert parse_days("laborables") == [0, 1, 2, 3, 4]
    assert parse_days("lun, miércoles,vie") == [0, 2, 4]
    assert parse_days(["sab", "dom"]) == [5, 6]
    with pytest.raises(ValueError):
        parse_days("lunes y martes")


def test_task_fires_once_per_slot_with_catch_up_window():
    task = Task("t1", "foto", "23:30", [0, 1, 2, 3, 4, 5, 6])
    monday = datetime(2026, 12, 14, 23, 30, 10)
    assert task.due(datetime(2026, 12, 14, 23, 29)) is None
    key = task.due(monday)
    assert key == "2026-12-14 23:30"
    assert task.due(datetime(2026, 12, 14, 23, 34)) == key  # recuperación tras un reinicio
    assert task.due(datetime(2026, 12, 14, 23, 36)) is None  # fuera de margen
    task.ultima = key
    assert task.due(monday) is None  # no se repite


def test_scheduler_runs_persists_and_isolates_failures(tmp_path):
    clock = [datetime(2026, 12, 14, 8, 0, 5)]
    calls = []

    def boom(params):
        raise RuntimeError("cámara apagada")

    scheduler = Scheduler(tmp_path / "agenda.json", {"foto": lambda p: calls.append(p) or {"ok": True},
                                                     "resumen": boom}, now=lambda: clock[0])
    photo = scheduler.add("foto", "08:00", "diario", {"etiqueta": "jardin"})
    broken = scheduler.add("resumen", "08:00", "diario")
    assert sorted(scheduler.tick()) == sorted([photo.id, broken.id])
    assert scheduler.tick() == []  # mismo minuto: nada
    stored = {t.id: t for t in scheduler.tasks()}
    assert stored[photo.id].ultimo_resultado["ok"] is True
    assert "cámara apagada" in stored[broken.id].ultimo_resultado["error"]
    scheduler.set_active(photo.id, False)
    clock[0] = datetime(2026, 12, 15, 8, 0, 5)
    assert scheduler.tick() == [broken.id]  # la pausada no corre
    assert calls == [{"etiqueta": "jardin"}]
    with pytest.raises(ValueError):
        scheduler.add("despegar", "08:00", "diario")  # no existe ningún tipo que vuele


# --------------------------------------------------------- agenda en el hub --
def test_hub_agenda_runs_ground_tasks(running_hub):  # noqa: F811
    hub, url, world = running_hub
    token = hub.token
    created = json.loads(get(url + "/api/agenda", token, {"accion": "crear", "tipo": "comprobacion", "hora": "23:30",
                                                          "dias": "laborables",
                                                          "parametros": {"nombre": "ventana_salon"}}).read())
    assert created["dias"] == ["lun", "mar", "mie", "jue", "vie"]
    result = json.loads(get(url + "/api/agenda", token, {"accion": "ejecutar", "id": created["id"]}).read())
    assert result["ok"] and result["medio"]
    assert world.pitch == 0  # orientó el gimbal según la comprobación (pitch 0 en el ejemplo)
    for tipo, params in [("foto", {"avisar": False}), ("timelapse", {"nombre": "jardin"}),
                         ("resumen", {"horas": 24}), ("recordatorio", {}),
                         ("centinela", {"accion": "on", "intervalo_s": 5}), ("centinela", {"accion": "off"})]:
        task = json.loads(get(url + "/api/agenda", token, {"accion": "crear", "tipo": tipo, "hora": "07:00",
                                                           "parametros": params}).read())
        outcome = json.loads(get(url + "/api/agenda", token, {"accion": "ejecutar", "id": task["id"]}).read())
        assert outcome["ok"], (tipo, outcome)
    listed = json.loads(get(url + "/api/agenda", token, {"accion": "listar"}).read())
    assert len(listed) == 7 and all(t["ultimo_resultado"] for t in listed)
    import urllib.error
    with pytest.raises(urllib.error.HTTPError) as error:
        get(url + "/api/agenda", token, {"accion": "crear", "tipo": "despegar", "hora": "07:00"})
    assert error.value.code == 400
    with pytest.raises(urllib.error.HTTPError) as error:
        get(url + "/api/agenda", hub.observer_token, {"accion": "listar"})
    assert error.value.code == 403


def test_scheduled_check_does_not_move_gimbal_while_flying(running_hub):  # noqa: F811
    hub, _, world = running_hub
    world.altitude, world.state = 1.0, "flying"
    result = hub._task_check({"nombre": "ventana_salon"})
    assert result["ok"] is False and "volando" in result["error"]


# ------------------------------------------------------- vídeo de eventos --
def test_event_clip_uses_pre_and_post_buffer(running_hub):  # noqa: F811
    hub, _, _ = running_hub
    now = hub.frames.clock()
    for index in range(40):
        hub.frames.history.append((now - 30 + index * 0.75, jpeg(light=index)))
    info = hub._event_clip("alerta-x", wait=lambda s: None)
    item = hub.media.get(info["id"])
    assert item.tipo == "clip" and item.meta["evento"] == "alerta-x"
    assert hub.media.path(item).stat().st_size > 0


def test_sentinel_attaches_video_to_event(tmp_path):
    from tests.test_components import make_sentinel
    calm, person = jpeg(), jpeg(box=(300, 100, 420, 340))
    sentinel, _ = make_sentinel(tmp_path, [calm, person, person])
    made = []
    sentinel.clip_maker = lambda event_id: made.append(event_id) or {"id": "clip-1"}
    for _ in range(3):
        sentinel.step()
    import time
    for _ in range(50):
        if sentinel.events.recent() and sentinel.events.recent()[0].get("video"):
            break
        time.sleep(0.02)
    event = sentinel.events.recent()[0]
    assert made == [event["id"]] and event["video"] == "clip-1"


# --------------------------------------------------------------- Telegram --
class FakeAPI:
    def __init__(self):
        self.sent, self.photos = [], []

    def send_message(self, chat_id, text):
        self.sent.append((chat_id, text))

    def send_photo(self, chat_id, data, caption=""):
        self.photos.append((chat_id, data))

    def call(self, method, timeout=60, **params):
        return True

    def download(self, file_id):
        return b"ogg"


def make_bot(responses, tool_calls):
    from ai_drone_agent.telegram_bot import Bot

    class Session:
        async def call_tool(self, name, arguments):
            tool_calls.append(name)
            content = [types.SimpleNamespace(type="text", text='{"ok": true}')]
            if name == "capturar":
                import base64
                content.append(types.SimpleNamespace(type="image", mimeType="image/jpeg",
                                                     data=base64.b64encode(b"JPEG").decode()))
            return types.SimpleNamespace(isError=False, content=content)

    class Messages:
        async def create(self, **kwargs):
            assert "Telegram" in kwargs["system"]
            return responses.pop(0)

    client = types.SimpleNamespace(beta=types.SimpleNamespace(messages=Messages()))
    api = FakeAPI()
    return Bot(api, Session(), [], "", chats={42}, client=client), api


def test_telegram_turn_sends_text_and_tool_images():
    calls = []
    responses = [
        types.SimpleNamespace(stop_reason="tool_use", content=[
            types.SimpleNamespace(type="tool_use", id="t1", name="capturar", input={})]),
        types.SimpleNamespace(stop_reason="end_turn", content=[types.SimpleNamespace(type="text", text="Aquí la tienes.")]),
    ]
    bot, api = make_bot(responses, calls)

    async def scenario():
        worker = asyncio.create_task(bot.worker())
        await bot.handle_update({"message": {"chat": {"id": 42}, "text": "hazme una foto del salón"}})
        for _ in range(100):
            if api.photos:
                break
            await asyncio.sleep(0.01)
        worker.cancel()
    asyncio.run(scenario())
    assert calls == ["capturar"] and api.photos == [(42, b"JPEG")]
    assert (42, "Aquí la tienes.") in api.sent


def test_telegram_rejects_strangers_lands_instantly_and_never_flies():
    calls = []
    bot, api = make_bot([], calls)

    async def scenario():
        await bot.handle_update({"message": {"chat": {"id": 999}, "text": "¿qué ves?"}})
        await bot.handle_update({"message": {"chat": {"id": 42}, "text": "¡Aterriza!"}})
        await asyncio.sleep(0.05)
        return await bot.elicit(None, types.SimpleNamespace(message="¿Autorizas el despegue?"))
    result = asyncio.run(scenario())
    assert (999, "No autorizado.") in api.sent
    assert calls == ["aterrizar"] and bot.queue.empty()  # sin pasar por Claude
    assert result.action == "decline" and any("Telegram" in text for _, text in api.sent)


def test_telegram_photos_become_room_references(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_DRONE_HOME", str(tmp_path))
    from ai_drone_agent.telegram_bot import Bot
    calls = []

    class Session:
        async def call_tool(self, name, arguments):
            calls.append((name, arguments))
            ok = arguments["estacion"] != "garaje"
            text = json.dumps({"ok": ok, "estacion": "salon", "anadidas": len(arguments["rutas"]),
                               "total_estacion": 3, "error": None if ok else "No sé a qué estación"})
            return types.SimpleNamespace(isError=False, content=[types.SimpleNamespace(type="text", text=text)])

    api = FakeAPI()
    bot = Bot(api, Session(), [], "", chats={42}, client=types.SimpleNamespace())
    photo = {"chat": {"id": 42}, "photo": [{"file_id": "small", "file_unique_id": "a"},
                                           {"file_id": "big", "file_unique_id": "b"}]}

    async def scenario():
        await bot.handle_update({"message": {**photo, "caption": "salón"}})          # con pie de foto
        await bot.handle_update({"message": dict(photo)})                             # sin pie: pregunta
        await bot.handle_update({"message": {"chat": {"id": 42}, "text": "garaje"}})  # estancia que no existe
        await bot.handle_update({"message": {"chat": {"id": 42}, "text": "salon"}})
    asyncio.run(scenario())
    assert [c[1]["estacion"] for c in calls] == ["salón", "garaje", "salon"]
    assert calls[0][1]["rutas"][0].endswith("b.jpg")  # la foto de mayor resolución
    assert any("¿De qué estancia" in t for _, t in api.sent) and any("No he podido" in t for _, t in api.sent)
    assert not bot.pending_photos and bot.queue.empty()  # nada se coló como mensaje para Claude
