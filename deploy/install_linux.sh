#!/usr/bin/env bash
# Instala ai-drone-agent + neo2-control en el host Linux que habla con el Neo 2
# (Raspberry Pi 4/5 con Raspberry Pi OS 64-bit / Debian 12+ / Ubuntu 24.04+).
#
# Copia antes el proyecto al host:  rsync -a --exclude .venv ai-drone-agent/ pi:~/ai-drone-agent/
# Uso:  ./install_linux.sh <MAC_BLE_DEL_DRON> <INTERFAZ_WIFI_DEDICADA>
# Ej.:  ~/ai-drone-agent/deploy/install_linux.sh 60:60:1F:AA:BB:CC wlan1
set -euo pipefail

BLE_ADDRESS="${1:?Falta la MAC BLE del dron (sácala con: neo2ctl ble-scan --duration 10 --json)}"
INTERFACE="${2:?Falta la interfaz Wi-Fi dedicada al dron (p. ej. wlan1, un adaptador USB)}"
PREFIX="$(cd "$(dirname "$0")/.." && pwd)"

sudo apt-get update
sudo apt-get install -y git python3 python3-venv bluez network-manager ffmpeg

cd "$PREFIX"
python3 -m venv .venv
.venv/bin/pip install -U pip
.venv/bin/pip install -e '.[flight,test]'

mkdir -p "$PREFIX/private"
chmod 700 "$PREFIX/private"

UNIT_DIR="$HOME/.config/systemd/user"
mkdir -p "$UNIT_DIR"
for unit in neo2-flight-web ai-drone-hub ai-drone-telegram; do
  sed -e "s|@PREFIX@|$PREFIX|g" -e "s|@BLE_ADDRESS@|$BLE_ADDRESS|g" -e "s|@INTERFACE@|$INTERFACE|g" \
    "deploy/$unit.service.in" > "$UNIT_DIR/$unit.service"
done
mkdir -p "$HOME/.config/ai-drone"
if [ ! -f "$HOME/.config/ai-drone/env" ]; then
  install -m 600 deploy/env.example "$HOME/.config/ai-drone/env"
fi
# Lanzador del MCP para Claude Code (carga la misma configuración que el hub)
cat > "$PREFIX/mcp.sh" <<SH
#!/usr/bin/env bash
set -a; [ -f "\$HOME/.config/ai-drone/env" ] && . "\$HOME/.config/ai-drone/env"; set +a
exec "$PREFIX/.venv/bin/ai-drone" mcp
SH
chmod +x "$PREFIX/mcp.sh"
systemctl --user daemon-reload
systemctl --user enable --now ai-drone-hub
sudo loginctl enable-linger "$USER"

cat <<EOF

Instalado en $PREFIX.

1) Arranca el operador del dron (empieza desconectado; no vuela nada solo):
     systemctl --user enable --now neo2-flight-web
2) Diagnóstico:            $PREFIX/.venv/bin/ai-drone doctor --interface $INTERFACE
3) Configuración y avisos: nano ~/.config/ai-drone/env  (y: systemctl --user restart ai-drone-hub)
4) Telegram (opcional): pon AI_DRONE_TELEGRAM_TOKEN/CHAT_ID y ANTHROPIC_API_KEY en el env y
     systemctl --user enable --now ai-drone-telegram
5) Desde el Mac:           claude mcp add drone -- ssh -T $USER@$(hostname).local $PREFIX/mcp.sh
EOF
