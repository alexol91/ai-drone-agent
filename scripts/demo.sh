#!/usr/bin/env bash
# Demo completa en el Mac, SIN dron: hub simulado con «intruso» cada 40 s + MCP simulado para Claude Code.
# Uso: scripts/demo.sh        (Ctrl-C para parar)
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BIN="$ROOT/.venv/bin"
export AI_DRONE_SIMULATE=1 AI_DRONE_SIM_EVENTS=1
export AI_DRONE_HOME="${AI_DRONE_HOME:-$HOME/.local/share/ai-drone-agent-demo}"
PORT="${PORT:-8795}"
# Si existe el mapa privado de la casa (con planos), la demo lo usa.
if [ -f "$ROOT/private/casa.yaml" ]; then export AI_DRONE_MAP="$ROOT/private/casa.yaml"; fi
MAPENV=""; [ -n "${AI_DRONE_MAP:-}" ] && MAPENV="-e AI_DRONE_MAP=$AI_DRONE_MAP "

[ -x "$BIN/ai-drone" ] || { echo "Falta el entorno: cd $ROOT && uv venv -p 3.12 .venv && uv pip install -p .venv/bin/python -e '.[test]'"; exit 1; }

# LAN=1 ./scripts/demo.sh  → accesible desde el iPhone en la misma Wi-Fi
HOST_ARGS=(); PUBLIC=127.0.0.1
if [ "${LAN:-0}" = "1" ]; then
  HOST_ARGS=(--lan)
  PUBLIC=$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null || hostname -I 2>/dev/null | awk '{print $1}')
fi
"$BIN/ai-drone" hub --port "$PORT" "${HOST_ARGS[@]}" &
HUB=$!
trap 'kill $HUB 2>/dev/null' EXIT
for _ in $(seq 50); do curl -sf "http://127.0.0.1:$PORT/healthz" >/dev/null && break; sleep 0.1; done

TOKEN=$(cat "$AI_DRONE_HOME/hub.token")
OBS=$(cat "$AI_DRONE_HOME/hub-observador.token")
cat <<MSG

  Demo de ai-drone-agent en marcha (dron SIMULADO).

  App operador:   http://$PUBLIC:$PORT/?t=$TOKEN
  App observador: http://$PUBLIC:$PORT/?t=$OBS
  (iPhone: ábrela en Safari → Compartir → «Añadir a pantalla de inicio»; requiere LAN=1)

  Conecta Claude Code al dron simulado (una vez):
    claude mcp add drone-sim -e AI_DRONE_SIMULATE=1 -e AI_DRONE_HOME=$AI_DRONE_HOME ${MAPENV}\\
      -e AI_DRONE_HUB_URL=http://127.0.0.1:$PORT -- $BIN/ai-drone mcp

  Prueba en Claude Code: «conecta el dron», «¿qué ves?», «hazme una foto», «vigila el salón»,
  «patrulla la planta baja», «¿ha pasado algo?», «dame el directo».
  Prueba guiada sin vuelo:  AI_DRONE_HOME=$AI_DRONE_HOME $BIN/ai-drone prueba

  Ctrl-C para parar.
MSG
command -v open >/dev/null && open "http://127.0.0.1:$PORT/?t=$TOKEN"
wait $HUB
