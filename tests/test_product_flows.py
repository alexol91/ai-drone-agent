"""Flujos de producto completos por MCP (stdio) contra el simulador, con el hub como proceso aparte."""
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp import types as mcp_types
from mcp.client.stdio import stdio_client


async def human_says_yes(context, params):
    return mcp_types.ElicitResult(action="accept", content={"confirmo": True})


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def env(tmp_path):
    port = free_port()
    values = {**os.environ, "AI_DRONE_SIMULATE": "1", "AI_DRONE_HOME": str(tmp_path),
              "AI_DRONE_HUB_URL": f"http://127.0.0.1:{port}"}
    for key in ("AI_DRONE_NTFY_URL", "AI_DRONE_TELEGRAM_TOKEN", "AI_DRONE_WEBHOOK_URL", "AI_DRONE_VISION"):
        values.pop(key, None)
    hub = subprocess.Popen([sys.executable, "-m", "ai_drone_agent.cli", "hub", "--port", str(port)], env=values,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    for _ in range(50):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=1)
            break
        except OSError:
            time.sleep(0.1)
    yield values
    hub.terminate()
    hub.wait(timeout=5)


async def call(session, name, **arguments):
    result = await session.call_tool(name, arguments)
    texts = [c.text for c in result.content if c.type == "text"]
    images = [c for c in result.content if c.type == "image"]
    return json.loads(texts[0]), images


def test_catalog_end_to_end(env):
    async def scenario():
        params = StdioServerParameters(command=sys.executable, args=["-m", "ai_drone_agent.server"], env=env)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write, elicitation_callback=human_says_yes) as session:
                await session.initialize()
                prompts = {p.name for p in (await session.list_prompts()).prompts}
                assert {"patrulla", "vigilancia_nocturna", "resumen_del_dia"} <= prompts

                diag, _ = await call(session, "diagnostico")
                assert "flight-web" in diag["texto"]
                await call(session, "conectar_dron")
                checklist, _ = await call(session, "lista_previa")
                assert checklist["ok"] and len(checklist["confirmar_con_el_usuario"]) == 4

                # --- cámara en tierra
                shot, images = await call(session, "capturar", etiqueta="salon", descripcion="Sofá y mesa")
                assert shot["ok"] and len(images) == 1
                look, images = await call(session, "mirar", pregunta="¿hay alguien?", barrido_gimbal=True)
                assert look["angulos"] == [0, -15, -30] and len(images) == 1
                burst, images = await call(session, "rafaga", cantidad=3, intervalo_s=0.3)
                assert burst["capturas"] == 3 and images
                clip, _ = await call(session, "grabar_clip", segundos=2)
                assert clip["ok"] and clip["frames"] >= 10

                # --- comprobaciones con nombre
                assert (await call(session, "guardar_comprobacion", nombre="ventana_salon",
                                   pregunta="¿Está cerrada la ventana?", estacion="salon", pitch_gimbal=-10))[0]["ok"]
                check, images = await call(session, "ejecutar_comprobacion", nombre="ventana_salon")
                assert images and check["respuesta_anterior"] is None
                answered, _ = await call(session, "responder_comprobacion", nombre="ventana_salon",
                                         respuesta="Cerrada", medio_id=check["medio"])
                assert answered["ok"]

                # --- dos visitas a una estación, comparación e informe
                for _ in range(2):
                    visit, images = await call(session, "explorar_estacion", estacion="salon", operador_confirma=True)
                    assert visit["ok"] and images
                    await call(session, "confirmar_en_suelo", usuario_lo_ve_en_suelo=True)
                await call(session, "anotar_observacion", estacion="salon", texto="Llaves en la mesa baja",
                           mision_id=visit["mision"])
                diff, images = await call(session, "comparar_estacion", estacion="salon")
                assert diff["ok"] and len(diff["vistas"]) == 6 and images, diff
                found, _ = await call(session, "buscar_en_casa", texto="llaves")
                assert found["en_memoria"][0]["estacion"] == "salon"
                found, _ = await call(session, "buscar_en_casa", texto="cerrada")
                assert found["en_memoria"][0]["fuente"] == "comprobacion"
                doc, _ = await call(session, "informe", ruta="patrulla_casa", resumen="Todo en orden.")
                assert doc["ok"] and doc["secciones"] == 1
                html = open(doc["archivo"], encoding="utf-8").read()
                assert "Todo en orden." in html and "data:image/jpeg;base64" in html

                gallery, images = await call(session, "galeria", tipo="foto")
                assert len(gallery["elementos"]) >= 2 and images
                item, images = await call(session, "ver_medio", id=shot["id"])
                assert item["descripcion"] == "Sofá y mesa" and images

                # --- directo, centinela y avisos a través del hub
                live, _ = await call(session, "transmision")
                assert live["ok"] and "?t=" in live["url_en_el_host"] and live["url_observador"] != live["url_en_el_host"]
                framing, images = await call(session, "encuadre_centinela", ignorar_celdas=["B2-C2"])
                assert framing["ok"] and images
                bad, _ = await call(session, "centinela_iniciar", ignorar_celdas=["Z9"])
                assert bad["ok"] is False
                started, _ = await call(session, "centinela_iniciar", intervalo_s=1, horario="00:00-23:59",
                                        ignorar_celdas=["A1"])
                assert started["config"]["zonas_ignoradas"] == [[0.0, 0.0, 0.25, 0.25]]
                assert started["estado"] == "vigilando"
                assert (await call(session, "centinela_parar"))[0]["estado"] == "parado"
                events, _ = await call(session, "eventos_recientes")
                assert events["ok"]
                notice, _ = await call(session, "enviar_aviso", texto="hola")
                assert "aviso" in notice["canales"]

                # --- agenda por chat, ejecutada por el hub
                task, _ = await call(session, "agenda_programar", tipo="comprobacion", hora="23:30",
                                     dias="laborables", parametros={"nombre": "ventana_salon"})
                assert task["ok"] and task["tarea"]["hora"] == "23:30"
                bad, _ = await call(session, "agenda_programar", tipo="comprobacion", hora="23:30",
                                    parametros={"nombre": "no_existe"})
                assert bad["ok"] is False
                ran, _ = await call(session, "agenda_ejecutar_ahora", id=task["tarea"]["id"])
                assert ran["resultado"]["ok"], ran
                lapse, _ = await call(session, "agenda_programar", tipo="timelapse", hora="12:00",
                                      parametros={"nombre": "jardin"})
                for _ in range(2):
                    await call(session, "agenda_ejecutar_ahora", id=lapse["tarea"]["id"])
                video, _ = await call(session, "timelapse_video", nombre="jardin")
                assert video["ok"] and video["fotos"] == 2
                listed, _ = await call(session, "agenda_listar")
                assert len(listed["tareas"]) == 2
                assert (await call(session, "agenda_borrar", id=lapse["tarea"]["id"]))[0]["borrada"]

                # --- limpieza: sin confirmar solo informa
                dry, _ = await call(session, "limpiar_galeria", dias=1)
                assert dry["ok"] is False and "se_borrarian" in dry

                # --- auditoría íntegra y con los despegues registrados
                audit, _ = await call(session, "auditoria", cantidad=200)
                assert audit["integridad"]["ok"]
                assert any(e["evento"] == "despegue_autorizado" and e["confirmacion_humana"]
                           for e in audit["entradas"])
    anyio.run(scenario)
