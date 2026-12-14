#!/usr/bin/env bash
# El dron REAL desde el Mac (port macOS de neo2-control). Sin Raspberry Pi.
#
#   scripts/mac.sh doctor             diagnóstico (Bluetooth, Ethernet, Wi-Fi, servicios)
#   scripts/mac.sh buscar             busca el dron por Bluetooth y muestra su identificador
#   scripts/mac.sh arrancar <UUID>    arranca el control de vuelo (flight-web) y el hub
#   scripts/mac.sh parar              para ambos (el control de vuelo no se mata con el dron en el aire)
#   scripts/mac.sh estado             muestra si están en marcha y los enlaces
#   scripts/mac.sh claude             imprime el comando para conectar Claude Code
#
# Requisitos: internet por Ethernet (la Wi-Fi del Mac se usa para el dron), permiso de Bluetooth
# para la terminal y el Neo 2 activado con DJI Fly.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BIN="$ROOT/.venv/bin"
export AI_DRONE_HOME="${AI_DRONE_HOME:-$HOME/.local/share/ai-drone-agent-mac}"
STATE="$AI_DRONE_HOME/private"
WIFI="${WIFI:-en0}"
HUB_PORT="${HUB_PORT:-8796}"
mkdir -p "$STATE" && chmod 700 "$STATE"
ENVFILE="$HOME/.config/ai-drone/env"
[ -f "$ENVFILE" ] && { set -a; . "$ENVFILE"; set +a; }
[ -f "$ROOT/private/casa.yaml" ] && export AI_DRONE_MAP="${AI_DRONE_MAP:-$ROOT/private/casa.yaml}"
export AI_DRONE_HUB_URL="http://127.0.0.1:$HUB_PORT"

running() { [ -f "$STATE/$1.pid" ] && kill -0 "$(cat "$STATE/$1.pid")" 2>/dev/null; }

case "${1:-estado}" in
  doctor)
    exec "$BIN/ai-drone" doctor --interface "$WIFI" ;;
  buscar)
    echo "Buscando durante 10 s (enciende el dron y déjalo cerca)…"
    "$BIN/neo2ctl" ble-scan --duration 10 --json | "$BIN/python" -c '
import json, sys
data = json.load(sys.stdin)
items = data if isinstance(data, list) else data.get("devices", [])
dji = [d for d in items if d.get("candidate")]  # neo2-control marca los DJI/Neo
for d in (dji or items)[:10]:
    print(d.get("address"), " ", d.get("name") or "(sin nombre)", "  RSSI", d.get("rssi"))
print("\nUsa el identificador del dron con: scripts/mac.sh arrancar <identificador>" if dji else
      "\nNo veo ningún dispositivo DJI: ¿dron encendido y permiso de Bluetooth concedido?")' ;;
  arrancar)
    UUID="${2:?Indica el identificador del dron (scripts/mac.sh buscar)}"
    if running flight-web; then echo "El control de vuelo ya está en marcha."; else
      ( cd "$AI_DRONE_HOME" && nohup "$BIN/neo2ctl" flight-web --interface "$WIFI" --ble-address "$UUID" \
          --yaw-trial --acquisition-trial --yaw-channel-limit 400 --duration 43200 \
          --wlm-identity-file "$STATE/client-wlm-identity.json" --ble-identity-file "$STATE/client-ble-identity.json" \
          --capture-directory "$STATE/flight-sessions" --port 8794 > "$STATE/flight-web.log" 2>&1 & echo $! > "$STATE/flight-web.pid" )
    fi
    if running hub; then echo "El hub ya está en marcha."; else
      ( nohup "$BIN/ai-drone" hub --port "$HUB_PORT" ${LAN:+--lan} > "$STATE/hub.log" 2>&1 & echo $! > "$STATE/hub.pid" )
    fi
    sleep 4; "$0" estado ;;
  parar)
    if running hub; then kill "$(cat "$STATE/hub.pid")"; rm -f "$STATE/hub.pid"; echo "Hub parado."; fi
    if running flight-web; then
      # SIGTERM: flight-web cierra limpio y NO abandona un dron que pudiera estar en el aire.
      kill -TERM "$(cat "$STATE/flight-web.pid")"; rm -f "$STATE/flight-web.pid"; echo "Control de vuelo parándose (puede tardar si el dron vuela)."
    fi ;;
  estado)
    for s in flight-web hub; do if running "$s"; then echo "✅ $s en marcha (log: $STATE/$s.log)"; else echo "⏸  $s parado"; fi; done
    if running hub; then
      echo "Panel: http://127.0.0.1:$HUB_PORT/?t=$(cat "$AI_DRONE_HOME/hub.token")"
    fi ;;
  claude)
    echo "claude mcp add -s user drone -e AI_DRONE_HOME=$AI_DRONE_HOME ${AI_DRONE_MAP:+-e AI_DRONE_MAP=$AI_DRONE_MAP }-e AI_DRONE_HUB_URL=$AI_DRONE_HUB_URL -- $BIN/ai-drone mcp" ;;
  *) sed -n '2,12p' "$0"; exit 1 ;;
esac
