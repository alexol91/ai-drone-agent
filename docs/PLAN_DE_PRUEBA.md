# Plan de la sesión de prueba

Cuatro etapas, de menos a más riesgo. No se pasa a la siguiente si la anterior tiene algo en rojo.

## A · Demo en el Mac, sin dron (10 min)

1. `~/lab/ai-drone-agent/scripts/demo.sh` → se abre el panel. Comprueba vídeo simulado, batería y
   botón ATERRIZAR.
2. Pega en otra terminal el `claude mcp add drone-sim …` que imprime el script y abre Claude Code.
3. Pide: «conecta el dron», «¿qué ves?», «hazme una foto del salón», «enséñame la rejilla del
   centinela e ignora C1-C4», «vigila el salón», espera ~40 s, «¿ha pasado algo?», «patrulla la
   planta baja» (te pedirá confirmación en cada estación), «hazme el informe».
4. Opcional: `/dron:foto`, `/dron:directo`, `/dron:resumen`.

Qué apuntar: respuestas confusas de Claude, herramientas que fallen, tiempos lentos.

## B · Preparar el Mac (10 min) — o la Raspberry Pi (30 min)

**Mac:** cable Ethernet por encima de Wi-Fi, permiso de Bluetooth para la terminal y
`scripts/mac.sh doctor` todo en verde salvo «Conexión con el dron». Después `scripts/mac.sh buscar`,
`scripts/mac.sh arrancar <UUID>` y `scripts/mac.sh claude`. En la etapa C, `ai-drone prueba` se ejecuta
en el Mac con `AI_DRONE_HOME=~/.local/share/ai-drone-agent-mac`.

**Raspberry Pi:**

1. `rsync` del proyecto y `deploy/install_linux.sh <MAC_BLE> wlan1` (ver README).
2. `systemctl --user enable --now neo2-flight-web` y `ai-drone doctor --interface wlan1`.
3. Todo en verde salvo «Conexión con el dron» (aún apagado).

## C · Dron real en tierra, sin volar (15 min)

1. Dron encendido, posado en el suelo, hélices quietas.
2. En la Pi: `ai-drone prueba`. Si dice **apto para el primer vuelo**, sigue.
3. Desde el Mac: `claude mcp add drone -- ssh -T pi@raspberrypi.local ~/ai-drone-agent/mcp.sh`.
4. En Claude Code: «¿qué ves?», «baja la cámara a -20», «graba 10 segundos», «dame el directo».
5. «Pásame la lista previa» y mira `confirmacion_humana`. Si dice **elicitation**, Claude Code te
   preguntará en pantalla antes de cada despegue. Si dice **NO DISPONIBLE**, añade
   `AI_DRONE_CONFIRMACION=permiso_cliente` a `~/.config/ai-drone/env` y no marques nunca «permitir
   siempre» en las herramientas de vuelo.
6. Centinela real 10 minutos: pasa por delante y comprueba el aviso. Apunta la batería al empezar
   y al terminar (autonomía posado).

## D · Primeros vuelos, en interior (20 min)

Requisitos: habitación despejada, protectores de hélice, nadie debajo, móvil con DJI Fly a mano.

1. Activa `AI_DRONE_FLIGHT_ENABLED=1` en `~/.config/ai-drone/env`.
2. «Haz una prueba de estacionario de 3 segundos» → confirma la lista → observa: ¿despega, se
   mantiene y aterriza? ¿Pide confirmar el aterrizaje o el suelo?
3. «Haz una panorámica de 4 vistas» → ¿gira entero? ¿llegan 4 capturas?
4. Una estación del mapa: «explora el salón».
5. En cualquier momento: «aterriza» (o el botón del panel).

Qué apuntar: tiempos de despegue y aterrizaje, si el giro se completa, número de capturas, avisos o
fallos del controlador (`auditoria` y el informe de cada misión los guardan).
