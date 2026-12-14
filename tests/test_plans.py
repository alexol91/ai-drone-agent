"""Planos: render, colocación, renombrado, ubicación sobre el plano y localización por imagen."""
import json
import os
import sys

import anyio
import pytest
import yaml
from mcp import ClientSession, StdioServerParameters
from mcp import types as mcp_types
from mcp.client.stdio import stdio_client
from PIL import Image

from ai_drone_agent import plans
from ai_drone_agent.home_map import HomeMap, MapError


def make_house(tmp_path):
    (tmp_path / "planos").mkdir()
    Image.new("RGB", (600, 900), (240, 240, 230)).save(tmp_path / "planos" / "baja.jpg")
    Image.new("RGB", (600, 900), (20, 20, 20)).save(tmp_path / "planos" / "primera.png")
    data = {
        "casa": {"nombre": "Test"},
        "plantas": {"baja": {"nombre": "Planta baja", "plano": "planos/baja.jpg"}},
        "estaciones": {
            "salon": {"planta": "baja", "donde_colocar": "centro", "mision": {"vistas": 3}, "plano_xy": [50, 40],
                      "observaciones": []},
            "cocina": {"planta": "baja", "donde_colocar": "cocina", "mision": {"vistas": 3}, "observaciones": []},
        },
        "rutas": {"ronda": ["salon", "cocina"]},
        "comprobaciones": {"luz": {"estacion": "cocina", "pregunta": "¿luz?", "pitch_gimbal": 0, "historial": []}},
    }
    (tmp_path / "casa.yaml").write_text(yaml.safe_dump(data, allow_unicode=True))
    return tmp_path / "casa.yaml"


def test_render_and_sheet():
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "p.jpg"
        Image.new("RGB", (400, 600), (255, 255, 255)).save(path)
        out = plans.render(path, markers=[{"xy": [50, 50], "label": "1. salón"}], drone=[50, 50], grid=True,
                           title="Planta baja")
        assert out[:2] == b"\xff\xd8"
    sheet = plans.labeled_sheet([("salón", out), ("cocina", out)])
    assert sheet[:2] == b"\xff\xd8"
    with pytest.raises(ValueError):
        plans.validate_xy(120, 5)


def test_home_map_floors_place_and_rename(tmp_path):
    home = HomeMap(make_house(tmp_path))
    assert home.plan_path("baja").name == "baja.jpg"
    with pytest.raises(MapError):
        home.plan_path("sotano")
    home.place_station("cocina", [30, 70])
    home.upsert_station("cocina", planta="baja", donde_colocar="nuevo sitio")  # no pierde la posición
    assert home.station("cocina")["plano_xy"] == [30, 70]
    home.rename_station("cocina", "cocina_abierta")
    data = home.load()
    assert data["rutas"]["ronda"] == ["salon", "cocina_abierta"]
    assert data["comprobaciones"]["luz"]["estacion"] == "cocina_abierta"
    with pytest.raises(MapError):
        home.rename_station("salon", "cocina_abierta")


async def yes(context, params):
    return mcp_types.ElicitResult(action="accept", content={"confirmo": True})


def test_plans_through_mcp(tmp_path):
    house = make_house(tmp_path)
    env = {**os.environ, "AI_DRONE_SIMULATE": "1", "AI_DRONE_HOME": str(tmp_path / "datos"),
           "AI_DRONE_MAP": str(house), "AI_DRONE_SIM_SPEED": "0"}
    params = StdioServerParameters(command=sys.executable, args=["-m", "ai_drone_agent.server"], env=env)

    async def call(session, name, **arguments):
        result = await session.call_tool(name, arguments)
        texts = [c.text for c in result.content if c.type == "text"]
        return json.loads(texts[0]), [c for c in result.content if c.type == "image"]

    async def scenario():
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write, elicitation_callback=yes) as session:
                await session.initialize()
                view, images = await call(session, "plano_ver", rejilla=True)
                assert view["ok"] and len(images) == 1
                placed, images = await call(session, "estacion_en_plano", estacion="cocina", x=30, y=70)
                assert placed["plano_xy"] == [30.0, 70.0] and images
                bad, _ = await call(session, "estacion_en_plano", estacion="cocina", x=130, y=70)
                assert bad["ok"] is False
                route, images = await call(session, "plan_patrulla", ruta="ronda")
                assert route["estaciones"][1]["plano_xy"] == [30.0, 70.0] and len(images) == 1
                registered, _ = await call(session, "plano_registrar", planta="primera", nombre="Primera planta",
                                           mapa_robot=str(tmp_path / "planos" / "primera.png"))
                assert registered["planta"]["mapa_robot"] == "planos/primera_roborock.png"
                assert len((await call(session, "plano_ver"))[1]) == 2

                await call(session, "conectar_dron")
                lost, _ = await call(session, "localizar_por_imagen")
                assert lost["ok"] is False  # aún sin referencias
                await call(session, "explorar_estacion", estacion="salon", operador_confirma=True)
                await call(session, "confirmar_en_suelo", usuario_lo_ve_en_suelo=True)
                where, images = await call(session, "ubicacion_actual")
                assert where["estacion"] == "salon" and len(images) == 1  # plano con el dron marcado
                found, images = await call(session, "localizar_por_imagen")
                assert found["candidatas"][0]["estacion"] == "salon" and len(images) == 2
                fixed, _ = await call(session, "fijar_ubicacion", estacion=None)
                assert fixed["ok"]
                where, images = await call(session, "ubicacion_actual")
                assert where["estacion"] is None and not images
                renamed, _ = await call(session, "renombrar_estacion", actual="salon", nuevo="salon_comedor")
                assert renamed["ahora"] == "salon_comedor"
                report, _ = await call(session, "informe", misiones=[(await call(session, "historial_misiones"))[0][0]["mision"]])
                html = open(report["archivo"], encoding="utf-8").read()
                assert "Plano de las estaciones" in html
    anyio.run(scenario)
