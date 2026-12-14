"""Prueba de extremo a extremo: cliente MCP real ↔ servidor por stdio en modo simulador."""
import json
import os
import sys

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp import types as mcp_types
from mcp.client.stdio import stdio_client


async def human_says_yes(context, params):
    return mcp_types.ElicitResult(action="accept", content={"confirmo": True})


def params(tmp_path, **extra):
    env = {**os.environ, "AI_DRONE_SIMULATE": "1", "AI_DRONE_HOME": str(tmp_path), **extra}
    return StdioServerParameters(command=sys.executable, args=["-m", "ai_drone_agent.server"], env=env)


async def call(session, name, **arguments):
    result = await session.call_tool(name, arguments)
    texts = [c.text for c in result.content if c.type == "text"]
    images = [c for c in result.content if c.type == "image"]
    return json.loads(texts[0]), images


def test_full_station_patrol_in_simulator(tmp_path):
    async def scenario():
        async with stdio_client(params(tmp_path)) as (read, write):
            async with ClientSession(read, write, elicitation_callback=human_says_yes) as session:
                await session.initialize()
                state, _ = await call(session, "estado_dron")
                assert state["conectado"] is False and state["modo_servidor"] == "simulador"

                assert (await call(session, "conectar_dron"))[0]["ok"]
                frame, images = await call(session, "ver_camara")
                assert frame["ok"] and len(images) == 1 and images[0].mimeType == "image/jpeg"

                refused, _ = await call(session, "explorar_estacion", estacion="salon")
                assert refused["ok"] is False and "lista_previa" in refused["error"]

                plan, _ = await call(session, "plan_patrulla", ruta="patrulla_casa")
                assert plan["estaciones"][0]["estacion"] == "recibidor"

                report, images = await call(session, "explorar_estacion", estacion="salon",
                                            operador_confirma=True)
                assert report["ok"] and len(images) == 6 and len(report["capturas"]) == 6
                assert any("confirmar_en_suelo" in s for s in report["siguiente"])

                assert (await call(session, "confirmar_en_suelo", usuario_lo_ve_en_suelo=True))[0]["ok"]
                note, _ = await call(session, "anotar_observacion", estacion="salon",
                                     texto="Sofá gris, puerta al jardín cerrada.", mision_id=report["mision"])
                assert note["ok"]
                house, _ = await call(session, "mapa_casa")
                assert house["estaciones"]["salon"]["observaciones"][-1]["texto"].startswith("Sofá")

                history, _ = await call(session, "historial_misiones")
                assert history[0]["estacion"] == "salon"
                past, images = await call(session, "ver_mision", mision_id=report["mision"], max_imagenes=2)
                assert len(images) == 2

                landed, _ = await call(session, "aterrizar")
                assert landed["ok"]
                assert (await call(session, "mover_gimbal", grados=-45))[0]["ok"] is False
                assert (await call(session, "mover_gimbal", grados=-15))[0]["ok"]
                assert (await call(session, "ver_mision", mision_id="../../etc"))[0]["ok"] is False
    anyio.run(scenario)


def test_dry_run_without_flight_web_reports_cleanly(tmp_path):
    async def scenario():
        env = {"AI_DRONE_SIMULATE": "0", "NEO2_URL": "http://127.0.0.1:9"}
        async with stdio_client(params(tmp_path, **env)) as (read, write):
            async with ClientSession(read, write, elicitation_callback=human_says_yes) as session:
                await session.initialize()
                state, _ = await call(session, "estado_dron")
                assert state["ok"] is False and "flight-web" in state["error"]
    anyio.run(scenario)


def _flights(session):
    async def count():
        history, _ = await call(session, "historial_misiones")
        return len(history)
    return count()


def test_takeoff_requires_a_real_human_answer(tmp_path):
    """Regresiones de la revisión de seguridad: tipos laxos, clientes sin elicitation, «no» humano."""
    async def human_says_no(context, params):
        return mcp_types.ElicitResult(action="decline")

    async def scenario():
        async with stdio_client(params(tmp_path)) as (read, write):
            # 1) cliente SIN elicitation: no despega aunque el modelo ponga operador_confirma=true
            async with ClientSession(read, write) as session:
                await session.initialize()
                await call(session, "conectar_dron")
                refused, _ = await call(session, "prueba_estacionario", operador_confirma=True)
                assert refused["ok"] is False and "elicitation" in refused["error"]
                # 2) "true" como texto ya no se convierte en True
                result = await session.call_tool("prueba_estacionario", {"operador_confirma": "true"})
                assert result.isError
                assert await _flights(session) == 0
        async with stdio_client(params(tmp_path)) as (read, write):
            # 3) el humano dice que no
            async with ClientSession(read, write, elicitation_callback=human_says_no) as session:
                await session.initialize()
                refused, _ = await call(session, "prueba_estacionario", operador_confirma=True)
                assert refused["ok"] is False and "NO ha confirmado" in refused["error"]
                assert await _flights(session) == 0
                audit, _ = await call(session, "auditoria", cantidad=50, evento="despegue_rechazado")
                assert audit["entradas"] and audit["integridad"]["ok"]
        async with stdio_client(params(tmp_path, AI_DRONE_CONFIRMACION="permiso_cliente")) as (read, write):
            # 4) modo explícito «el cliente pide permiso al humano» (Claude Code sin autoaprobación)
            async with ClientSession(read, write) as session:
                await session.initialize()
                await call(session, "conectar_dron")
                flown, _ = await call(session, "prueba_estacionario", operador_confirma=True)
                assert flown["ok"] is True
                audit, _ = await call(session, "auditoria", cantidad=50, evento="despegue_autorizado")
                assert audit["entradas"][-1]["confirmacion_humana"] == "permiso_cliente"
    anyio.run(scenario)
