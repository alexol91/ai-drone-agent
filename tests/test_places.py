"""Reconocimiento de estancias sin balizas: motor local y flujo completo por MCP."""
import io
import json
import os
import random
import sys

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp import types as mcp_types
from mcp.client.stdio import stdio_client
from PIL import Image, ImageDraw, ImageEnhance

from ai_drone_agent import places as places_module
from ai_drone_agent.places import PlaceIndex

pytestmark = pytest.mark.skipif(not places_module.available(), reason="requiere OpenCV (extra [deteccion])")


def room(seed, size=(900, 600)):
    rnd = random.Random(seed)
    image = Image.new("RGB", size, tuple(rnd.randint(150, 230) for _ in range(3)))
    draw = ImageDraw.Draw(image)
    for _ in range(60):
        x, y = rnd.randint(0, size[0]), rnd.randint(0, size[1])
        w, h = rnd.randint(20, 150), rnd.randint(20, 150)
        (draw.rectangle if rnd.random() < .6 else draw.ellipse)(
            [x, y, x + w, y + h], fill=tuple(rnd.randint(0, 255) for _ in range(3)), outline=(0, 0, 0))
    return image


def view(image, crop, light=1.0, angle=0):
    out = io.BytesIO()
    ImageEnhance.Brightness(image.crop(crop).rotate(angle).resize((640, 427))).enhance(light).save(out, "JPEG")
    return out.getvalue()


def test_recognizes_rooms_from_other_viewpoints(tmp_path):
    rooms = {name: room(i) for i, name in enumerate(["salon", "cocina", "estudio", "dormitorio"])}
    index = PlaceIndex(tmp_path)
    for name, image in rooms.items():
        index.add(name, view(image, (0, 0, 700, 467)))
        index.add(name, view(image, (200, 100, 900, 567)))
    for name, image in rooms.items():
        result = index.rank([view(image, (100, 60, 800, 527), light=0.7, angle=4)])
        assert result["candidatas"][0]["estacion"] == name and result["confianza"] == "alta"


def test_unknown_place_is_not_confident(tmp_path):
    index = PlaceIndex(tmp_path)
    index.add("salon", view(room(1), (0, 0, 700, 467)))
    index.add("cocina", view(room(2), (0, 0, 700, 467)))
    assert index.rank([view(room(99), (0, 0, 700, 467))])["confianza"] != "alta"


def test_drone_references_rotate_and_rename(tmp_path):
    index = PlaceIndex(tmp_path)
    for _ in range(places_module.DRONE_REFS_PER_STATION + 5):
        index.add("salon", view(room(1), (0, 0, 700, 467)), origin="dron")
    user = index.add("salon", view(room(1), (0, 0, 700, 467)))
    assert index.summary()["salon"] == {"usuario": 1, "dron": places_module.DRONE_REFS_PER_STATION}
    index.rename_station("salon", "salon_comedor")
    assert index.summary() == {"salon_comedor": {"usuario": 1, "dron": places_module.DRONE_REFS_PER_STATION}}
    assert index.remove(user.id)


async def yes(context, params):
    return mcp_types.ElicitResult(action="accept", content={"confirmo": True})


def test_localization_end_to_end_in_simulator(tmp_path):
    photo = tmp_path / "salon_movil.jpg"
    photo.write_bytes(view(room(7), (0, 0, 700, 467)))
    env = {**os.environ, "AI_DRONE_SIMULATE": "1", "AI_DRONE_HOME": str(tmp_path / "datos"), "AI_DRONE_SIM_SPEED": "0"}
    params = StdioServerParameters(command=sys.executable, args=["-m", "ai_drone_agent.server"], env=env)

    async def call(session, name, **arguments):
        result = await session.call_tool(name, arguments)
        return json.loads([c.text for c in result.content if c.type == "text"][0]), \
            [c for c in result.content if c.type == "image"]

    async def scenario():
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write, elicitation_callback=yes) as session:
                await session.initialize()
                await call(session, "conectar_dron")
                added, _ = await call(session, "referencia_desde_fichero", estacion="Salón", rutas=[str(photo)])
                assert added["ok"] and added["estacion"] == "salon"
                bad, _ = await call(session, "referencia_desde_fichero", estacion="garaje", rutas=[str(photo)])
                assert bad["ok"] is False
                # El dron aprende el salón y la cocina volando en ellos (escenas simuladas distintas)
                for station in ("salon", "cocina"):
                    await call(session, "explorar_estacion", estacion=station, operador_confirma=True)
                    await call(session, "confirmar_en_suelo", usuario_lo_ve_en_suelo=True)
                summary, images = await call(session, "referencias_ver")
                assert summary["por_estacion"]["cocina"]["dron"] >= 3 and images
                await call(session, "fijar_ubicacion", estacion=None)
                found, images = await call(session, "localizar_por_imagen")
                assert found["candidatas"][0]["estacion"] == "cocina", found
                assert found["confianza"] == "alta" and found["fijada"] == "cocina" and len(images) == 2
                where, _ = await call(session, "ubicacion_actual")
                assert where["estacion"] == "cocina"
    anyio.run(scenario)


def test_initial_inspection_then_discovery_auto_labels(tmp_path):
    """El dron aprende la casa en la inspección inicial y después se autoetiqueta al descubrir."""
    env = {**os.environ, "AI_DRONE_SIMULATE": "1", "AI_DRONE_HOME": str(tmp_path), "AI_DRONE_SIM_SPEED": "0"}
    env.pop("AI_DRONE_VISION", None)
    params = StdioServerParameters(command=sys.executable, args=["-m", "ai_drone_agent.server"], env=env)

    async def call(session, name, **arguments):
        result = await session.call_tool(name, arguments)
        return json.loads([c.text for c in result.content if c.type == "text"][0]), \
            [c for c in result.content if c.type == "image"]

    async def scenario():
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write, elicitation_callback=yes) as session:
                await session.initialize()
                await call(session, "conectar_dron")
                plan, _ = await call(session, "inspeccion_inicial", planta="baja")
                assert plan["ok"] and plan["estaciones"] == plan["estancias_sin_referencias"]
                for _ in plan["estaciones"]:
                    step, _ = await call(session, "patrulla_siguiente", operador_confirma=True)
                    assert step["ok"], step
                learned = step["patrulla"]["casa_aprendida"]
                assert set(plan["estaciones"]) <= set(learned["referencias_por_estancia"])
                # El dron se queda en la última estación; se «olvida» de dónde está y descubre
                last = plan["estaciones"][-1]
                await call(session, "fijar_ubicacion", estacion=None)
                found, images = await call(session, "descubrir_estancia", vistas=4, operador_confirma=True)
                assert found["autoetiquetado"]["estacion"] == last, found["autoetiquetado"]
                assert found["autoetiquetado"]["referencias_nuevas"] == 4 and images
                where, _ = await call(session, "ubicacion_actual")
                assert where["estacion"] == last
                history, _ = await call(session, "historial_misiones", cantidad=1)
                assert history[0]["estacion"] == last  # el vuelo queda etiquetado en el historial
                manual, _ = await call(session, "etiquetar_mision", mision_id=history[0]["mision"],
                                       estacion="Cocina", ficha="encimera y columna")
                assert manual["estacion"] == "cocina"
    anyio.run(scenario)
