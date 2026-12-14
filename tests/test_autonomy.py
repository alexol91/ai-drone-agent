"""Patrulla encadenada, ubicación, análisis automático, vídeo de vuelo y saltos experimentales."""
import json
import os
import sys
import types

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp import types as mcp_types
from mcp.client.stdio import stdio_client

from ai_drone_agent import analysis, missions
from tests.test_components import jpeg


async def human_says_yes(context, params):
    asked.append(params.message)
    return mcp_types.ElicitResult(action="accept", content={"confirmo": True})

asked: list[str] = []


def params(tmp_path, **extra):
    env = {**os.environ, "AI_DRONE_SIMULATE": "1", "AI_DRONE_HOME": str(tmp_path), **extra}
    for key in ("AI_DRONE_VISION", "AI_DRONE_NTFY_URL", "AI_DRONE_TELEGRAM_TOKEN", "AI_DRONE_WEBHOOK_URL"):
        env.pop(key, None)
    return StdioServerParameters(command=sys.executable, args=["-m", "ai_drone_agent.server"], env=env)


async def call(session, name, **arguments):
    result = await session.call_tool(name, arguments)
    texts = [c.text for c in result.content if c.type == "text"]
    try:
        return json.loads(texts[0]), [c for c in result.content if c.type == "image"]
    except ValueError:
        raise AssertionError(f"{name}: {texts[0][:500]}")


# ------------------------------------------------------------------ unidades --
def test_location_is_honest_about_precision():
    status = {"telemetry": {"yaw_deg": 45.0, "altitude_m": 0.0, "position_valid": False, "distance_m": 3.0}}
    where = analysis.location(status, station="salon", station_info={"planta": "baja"})
    assert where["estacion"] == "salon" and where["planta"] == "baja" and where["orientacion_grados"] == 45.0
    assert where["distancia_al_despegue_m"] is None  # sin GPS válido no se da distancia
    assert "sin coordenadas" in where["precision"]
    lost = analysis.location(status, hops=[{"giro": 30, "avance": "corto"}])
    assert "desconocida" in lost["precision"] and "1 salto" in lost["precision"]


def test_analysis_combines_local_and_claude_layers(tmp_path, monkeypatch):
    program = missions.panorama_program(3, channel=400)
    record = missions.new_record(tmp_path, "t", "salon", program, False)
    record.folder.mkdir(parents=True)
    for index in range(3):
        name = f"vista-{index + 1:02d}.jpg"
        (record.folder / name).write_bytes(jpeg())
        record.frames.append({"archivo": name, "yaw_grados": index * 120.0})
    monkeypatch.setattr(analysis, "local_people_available", lambda: True)
    monkeypatch.setattr(analysis, "detect_people_local", lambda data: [])

    class Fake:
        class beta:
            class messages:
                @staticmethod
                def create(**kwargs):
                    prompt = kwargs["messages"][0]["content"][-1]["text"]
                    assert '"estacion": "salon"' in prompt and "puerta cerrada" in prompt
                    text = ('{"personas": 1, "vistas_con_personas": [2], "mascotas": 0, '
                            '"cambios_relevantes": [], "puertas_ventanas": "cerradas", "resumen": "Una persona."}')
                    return types.SimpleNamespace(stop_reason="end_turn",
                                                 content=[types.SimpleNamespace(type="text", text=text)])

    result = analysis.analyze_mission(record, {"estacion": "salon"}, previous_note="puerta cerrada",
                                      previous_mission=None, client=Fake)
    assert result["capas"] == ["personas_opencv", "claude"]
    assert result["personas_detectadas"] and result["vistas_con_personas"] == [2]
    assert result["resumen"] == "Una persona."


def test_local_only_summary_without_api(tmp_path, monkeypatch):
    record = missions.new_record(tmp_path, "t", None, missions.panorama_program(1, channel=400), False)
    record.folder.mkdir(parents=True)
    (record.folder / "vista-01.jpg").write_bytes(jpeg())
    record.frames.append({"archivo": "vista-01.jpg"})
    monkeypatch.setattr(analysis, "local_people_available", lambda: True)
    monkeypatch.setattr(analysis, "detect_people_local", lambda data: [(10, 10, 50, 120)])
    result = analysis.analyze_mission(record, {}, previous_note=None, previous_mission=None)
    assert result["personas_detectadas"] and "Posibles personas" in result["resumen"]


def test_hop_program_is_bounded():
    program = missions.hop_program(90, "largo", yaw_channel=400, max_channel=600)
    translate = [s for s in program["steps"] if s["kind"] == "translate"][0]
    assert translate["forward"] == 600 and translate["seconds"] <= 2.0 and program["finish"] == "land"
    assert missions.MotionProgram.from_dict(program).budget_seconds < 12


# ------------------------------------------------------------ flujo completo --
def test_chained_patrol_with_auto_analysis_video_and_location(tmp_path):
    asked.clear()

    async def scenario():
        async with stdio_client(params(tmp_path)) as (read, write):
            async with ClientSession(read, write, elicitation_callback=human_says_yes) as session:
                await session.initialize()
                await call(session, "conectar_dron")
                start, _ = await call(session, "patrulla_iniciar", ruta="planta_baja")
                assert start["primera"]["estacion"] == "recibidor"
                for expected in ["recibidor", "salon", "cocina", "pie_escalera"]:
                    step, images = await call(session, "patrulla_siguiente", operador_confirma=True)
                    assert step["ok"], step
                    assert step["analisis_automatico"]["ubicacion"]["estacion"] == expected
                    assert images
                    where, _ = await call(session, "ubicacion_actual")
                    assert where["estacion"] == expected
                assert step["patrulla"]["terminada"] and step["patrulla"]["informe"]["secciones"] == 4
                assert "video" in step  # el vídeo del vuelo se intenta siempre
                state, _ = await call(session, "patrulla_estado")
                assert state["terminada"] and len(state["hallazgos"]) == 4
                house, _ = await call(session, "mapa_casa")
                assert house["estaciones"]["cocina"]["observaciones"][-1]["texto"].startswith("[auto]")
                again, _ = await call(session, "patrulla_siguiente", operador_confirma=True)
                assert again["ok"] is False
    anyio.run(scenario)
    # Una única pregunta por estación, con colocación + seguridad, y con la palabra «despegue»
    assert len(asked) == 4 and all("despegue" in m and "Coloca el dron" in m for m in asked)


def test_hops_are_gated_and_tracked(tmp_path):
    async def scenario():
        async with stdio_client(params(tmp_path)) as (read, write):
            async with ClientSession(read, write, elicitation_callback=human_says_yes) as session:
                await session.initialize()
                await call(session, "conectar_dron")
                off, _ = await call(session, "salto", giro_grados=30, operador_confirma=True)
                assert off["ok"] is False and "desactivada" in off["error"]
        async with stdio_client(params(tmp_path, AI_DRONE_NAV_EXPERIMENTAL="1")) as (read, write):
            async with ClientSession(read, write, elicitation_callback=human_says_yes) as session:
                await session.initialize()
                await call(session, "conectar_dron")
                profile, _ = await call(session, "salto", giro_grados=30, operador_confirma=True)
                assert profile["ok"] is False and "translation-trial" in profile["error"]
        env = {"AI_DRONE_NAV_EXPERIMENTAL": "1", "AI_DRONE_SIM_PERFIL": "traslacion"}
        async with stdio_client(params(tmp_path, **env)) as (read, write):
            async with ClientSession(read, write, elicitation_callback=human_says_yes) as session:
                await session.initialize()
                await call(session, "conectar_dron")
                await call(session, "explorar_estacion", estacion="salon", operador_confirma=True)
                await call(session, "confirmar_en_suelo", usuario_lo_ve_en_suelo=True)
                hop, images = await call(session, "salto", giro_grados=-45, avance="medio", operador_confirma=True)
                assert hop["ok"] and images
                where, _ = await call(session, "ubicacion_actual")
                assert where["estacion"] == "salon" and where["saltos_desde_la_estacion"][0]["giro"] == -45
                assert where["saltos_desde_la_estacion"][0]["distancia"] == "no medida"
                bad, _ = await call(session, "salto", avance="kilometro", operador_confirma=True)
                assert bad["ok"] is False
    anyio.run(scenario)


def test_classify_room_only_accepts_known_rooms():
    rooms = {"cocina": {"planta": "baja", "descripcion": "encimera y columna"}, "salon": {"planta": "baja"}}

    def fake(answer):
        class Fake:
            class beta:
                class messages:
                    @staticmethod
                    def create(**kwargs):
                        assert "cocina (baja): encimera y columna" in kwargs["messages"][0]["content"][-1]["text"]
                        return types.SimpleNamespace(stop_reason="end_turn",
                                                     content=[types.SimpleNamespace(type="text", text=answer)])
        return Fake

    ok = analysis.classify_room([jpeg()], rooms, client=fake(
        '{"estacion": "cocina", "confianza": "alta", "razon": "fregadero", "ficha": "encimera blanca"}'))
    assert ok["estacion"] == "cocina" and ok["ficha"] == "encimera blanca"
    invented = analysis.classify_room([jpeg()], rooms, client=fake('{"estacion": "garaje", "confianza": "alta"}'))
    assert invented["estacion"] is None  # nunca etiqueta con una estancia que no existe
