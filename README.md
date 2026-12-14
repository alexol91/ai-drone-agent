# ai-drone-agent — tu DJI Neo 2 manejado por Claude, por texto o por voz

Convierte un **DJI Neo 2** (firmware de serie) en una cámara doméstica inteligente que puede despegar,
girar 360° y volver a posarse cuando tú se lo pides. Se maneja desde **Claude Code** (escribiendo o
con el dictado por voz), desde un **asistente de voz propio** o desde un **panel web en el móvil**.

Construido sobre [smichea/dji-neo2-lan-client](https://github.com/smichea/dji-neo2-lan-client)
(commit `a80e3e1`): no reimplementa el protocolo DJI; usa su cliente de operador, su supervisor y su
ejecutor de misiones, con todas sus protecciones.

## Qué le puedes pedir

| Dices… | Qué pasa |
| --- | --- |
| «¿Qué ves?», «¿hay alguien en el salón?» | Claude mira la cámara (o hace un barrido de inclinación) y te lo describe |
| «Hazme una foto del jardín» | Foto a la galería del host, con descripción y etiquetas buscables |
| «Graba 20 segundos» | Clip MP4 en la galería (también durante un vuelo) |
| «Ponme el directo» | Enlace a la app (instalable en el iPhone): vídeo en vivo, batería, eventos, galería, plano de la casa, centinela, agenda y **botón ATERRIZAR** |
| «Vigila el salón esta noche, pero ignora la tele» | **Centinela**: el dron posado detecta cambios (salvo en las zonas que marques sobre una rejilla A1–D4), los clasifica con Claude (opcional) y te avisa al móvil con la imagen antes/después |
| «¿Ha pasado algo esta noche?» | Eventos del centinela con sus imágenes |
| «¿Está cerrada la ventana del salón?» | **Comprobación con nombre**: orienta la cámara, mira, responde y guarda el historial |
| «Haz una panorámica» | Despega a ~1 m, gira 360° con 4-6 capturas y aterriza en el mismo sitio |
| «Patrulla la casa» / «revisa el jardín» | **Patrulla encadenada**: tú solo mueves el dron a cada estación y confirmas; él vuela, graba el vídeo, analiza las capturas, anota los cambios, te avisa si ve personas y al final te manda el informe |
| «¿Dónde está el dron?» | Ubicación conocida: estación del mapa, planta, orientación, altura (y GPS en exterior) |
| «Acércate a la ventana» (experimental) | **Saltos**: Claude elige giro y avance mirando las imágenes; el dron se desplaza unos centímetros y se posa. Cada salto se confirma |
| «¿Dónde vimos las llaves?» | Busca en la memoria de la casa y en la galería |
| «Hazme el informe de la patrulla y mándamelo» | Informe HTML con imágenes, enviado por ntfy / Telegram |
| «¡Aterriza!» | Aterriza al momento (en voz, sin pasar siquiera por el modelo) |
| «Cada noche a las 23:30 mira si la puerta del jardín está cerrada» | **Agenda**: comprobaciones, fotos, timelapse, resumen diario, centinela por horario y recordatorios de patrulla. La ejecuta el hub aunque Claude esté cerrado. Nunca despega |
| (desde el móvil, fuera de casa) «¿qué ves?», nota de voz incluida | **Bot de Telegram con Claude**: responde con texto e imágenes. Desde Telegram no se despega; «aterriza» funciona siempre |

**Automático en cada vuelo, sin pedirlo:** vídeo a la galería, ubicación y análisis de las capturas
en tres capas (cambios frente a la visita anterior; personas con OpenCV en local; y Claude con visión
si lo activas), guardado en la memoria de la casa y con aviso al móvil si aparecen personas.

**Lo que no hace, y por qué:** desplazarse por la casa, subir escaleras, rodear la casa o seguir a
alguien. El protocolo no da posicionamiento y las traslaciones solo están validadas en centímetros.
Tampoco despega nunca solo: cada despegue exige a una persona presente que lo confirme.

## Arquitectura

```
                 ┌──────────── Raspberry Pi (o PC Linux) junto al dron ─────────────┐
Claude Code ─ssh─┤ ai-drone mcp   (≈45 herramientas, 3 prompts, auditoría)        │
asistente voz ───┤        │                                                         │
                 │        ├──▶ neo2ctl flight-web (127.0.0.1:8794) ─BLE/Wi-Fi─▶ Neo 2 │
móvil/navegador ─┤ ai-drone hub (127.0.0.1:8795): directo MJPEG, panel, centinela    │
Home Assistant ──┤        └──▶ avisos: ntfy · Telegram · webhook                     │
                 └───────────────────────────────────────────────────────────────────┘
```

- **MCP** (`ai-drone mcp`): lo que usa Claude. Corre en la Pi porque el ejecutor de misiones compara
  relojes monotónicos con `flight-web`; Claude Code lo lanza por `ssh`.
- **Hub** (`ai-drone hub`, servicio siempre activo): directo, panel web, centinela y eventos. Puede
  aterrizar el dron, **nunca despegarlo**.
- **Voz** (`ai-drone voz`, en el Mac o en la Pi): asistente con la API de Claude y el mismo MCP.

## En el Mac, sin Raspberry Pi

Usa el **port a macOS** de la librería ([fork `alexol91/dji-neo2-lan-client`, rama `macos`](https://github.com/alexol91/dji-neo2-lan-client/tree/macos)):
Bluetooth por CoreBluetooth y la Wi-Fi del propio Mac para el dron. Requisitos:

1. **Internet por cable Ethernet** (o el iPhone por USB), por encima de Wi-Fi en *Ajustes → Red → ⋯ →
   Definir orden de los servicios*. La Wi-Fi del Mac queda para el dron; si internet va por Wi-Fi, el
   sistema se niega a conectar para no dejarte sin Claude.
2. **Permiso de Bluetooth** para tu terminal (*Privacidad y seguridad → Bluetooth*).
3. `brew install ffmpeg` y el Neo 2 activado con DJI Fly.

```sh
scripts/mac.sh doctor                  # comprueba Bluetooth, Ethernet, Wi-Fi y servicios
scripts/mac.sh buscar                  # identificador Bluetooth del dron (en macOS es un UUID)
scripts/mac.sh arrancar <UUID>         # control de vuelo + hub
scripts/mac.sh claude                  # comando para conectar Claude Code (sin ssh)
AI_DRONE_HOME=~/.local/share/ai-drone-agent-mac .venv/bin/ai-drone prueba   # prueba sin vuelo
```

Al conectar, el Mac se une a la Wi-Fi del dron solo mientras dura la sesión; al terminar la olvida y
vuelve a tu red. Limitaciones del port: la contraseña de la Wi-Fi del dron es visible para otros
procesos locales durante la unión (unos segundos) y macOS no deja verificar el BSSID sin permiso de
ubicación. Nadie ha volado todavía un Neo 2 con este port: empieza por `ai-drone prueba`.

## Instalación

Hardware: Raspberry Pi 4/5 (o PC Linux) con Bluetooth y **un segundo adaptador Wi-Fi USB** dedicado
al dron. El Neo 2, activado antes con DJI Fly.

```sh
rsync -a --exclude .venv ~/lab/ai-drone-agent/ pi@raspberrypi.local:~/ai-drone-agent/
ssh pi@raspberrypi.local
~/ai-drone-agent/deploy/install_linux.sh <MAC_BLE_DEL_DRON> wlan1
systemctl --user enable --now neo2-flight-web
~/ai-drone-agent/.venv/bin/ai-drone doctor --interface wlan1
```

La MAC BLE se obtiene con `~/ai-drone-agent/.venv/bin/neo2ctl ble-scan --duration 10 --json` (tras la
primera instalación). Toda la configuración vive en `~/.config/ai-drone/env` (ver
`deploy/env.example`): vuelos reales, batería mínima, avisos y visión con Claude.

### Claude Code (en el Mac)

```sh
claude mcp add drone -- ssh -T pi@raspberrypi.local ~/ai-drone-agent/mcp.sh
cp -R ~/lab/ai-drone-agent/claude-code/commands/dron ~/.claude/commands/   # atajos /dron:*
```

Atajos: `/dron:foto`, `/dron:que-ves`, `/dron:grabar`, `/dron:directo`, `/dron:patrulla`,
`/dron:jardin`, `/dron:centinela`, `/dron:resumen`, `/dron:estado`, `/dron:aterriza`. Con el dictado
por voz de Claude Code, todo esto también se pide hablando. Prompts MCP: `patrulla`,
`vigilancia_nocturna`, `resumen_del_dia`.

Los vuelos empiezan en **dry-run** (se valida todo contra el dron real, pero no despega). Cuando
hayas probado conexión, cámara y gimbal, pon `AI_DRONE_FLIGHT_ENABLED=1` en `~/.config/ai-drone/env`.

### Asistente de voz

```sh
pip install -e '.[voz]'                       # Whisper local + micrófono
export AI_DRONE_MCP_CMD="ssh -T pi@raspberrypi.local ~/ai-drone-agent/mcp.sh"
ai-drone voz --voz                            # o sin --voz para escribir
```

Usa `claude-opus-5-5` con esfuerzo `low` para responder rápido (`AI_DRONE_AGENT_EFFORT` lo cambia), con
*fallbacks* del servidor activados ante rechazos. Credenciales: `ANTHROPIC_API_KEY` o `ant auth login`.
Lee las respuestas con `say` (macOS) o `espeak-ng` (Linux).

### Directo en el navegador

`/dron:directo` o `transmision` te dan la URL con su token. Desde el Mac:
`ssh -N -L 8795:127.0.0.1:8795 pi@raspberrypi.local` y abre la URL. Desde el móvil en casa: añade
`--lan` en `deploy/ai-drone-hub.service.in` (la URL lleva token; no la compartas).

### App en el iPhone

El hub sirve en `/` una app web instalable (PWA), en español y pensada para el móvil: **Directo**
(vídeo, batería, altura, estado y «Foto» a la galería), **Eventos** del centinela con su vídeo,
**Galería** (fotos, clips e informes, con filtro), **Casa** (plano de cada planta con las estaciones,
el dron y la última observación de cada estación) y **Más** (centinela, agenda, estado y rol). El botón
**ATERRIZAR** está en todas las pestañas. No puede despegar: ese endpoint no existe.

**Instalarla:** abre en **Safari** el enlace que te da Claude (`…/?t=…`) → **Compartir** → **Añadir a
pantalla de inicio**. La app guarda el token en el teléfono, lo quita de la barra de direcciones y a
partir de ahí lo manda solo por cabecera; el icono instalado y el manifest no lo contienen. iOS da a
la app instalada un almacenamiento separado del de Safari, así que al abrirla por primera vez puede
pedirte el enlace: pégalo una vez y queda guardado. «Más → Cerrar sesión» lo borra. El enlace de
**observador** instala la misma app con los controles de operador ocultos (ver y aterrizar).

| | http en la red local (`--lan`) | https |
| --- | --- | --- |
| Directo, eventos, galería, vídeos, plano, centinela, agenda, ATERRIZAR | ✅ | ✅ |
| Instalarla en la pantalla de inicio, a pantalla completa | ✅ | ✅ |
| Service worker: la app abre al instante aunque la red vaya lenta | ❌ (el navegador lo exige seguro) | ✅ |
| Usarla fuera de casa | ❌ | ✅ con Tailscale |
| Tráfico cifrado (token incluido) | ❌ solo en tu Wi-Fi | ✅ |

Para tener https **sin abrir puertos** en el router, usa [Tailscale](https://tailscale.com) en la Pi y
en el iPhone y publica el hub solo dentro de tu red privada (el hub sigue escuchando en `127.0.0.1`,
sin `--lan`):

```sh
tailscale serve --bg 8795          # https://<nombre-de-la-pi>.<tu-tailnet>.ts.net → 127.0.0.1:8795
```

Abre `https://<nombre-de-la-pi>.<tu-tailnet>.ts.net/?t=<token>` en Safari e instálala desde ahí (si ya
la tenías instalada por http, bórrala y vuelve a añadirla: la app instalada queda ligada a la dirección
desde la que se añadió). No uses `tailscale funnel`: eso sí la expone a internet.

Los **avisos push no llegan por esta app**: siguen llegando por Telegram o ntfy (`enviar_aviso`),
que funcionan con el teléfono bloqueado y sin tener la app abierta. Los datos nunca se guardan en
caché: el service worker solo conserva el cascarón (HTML, JS, CSS e iconos), jamás `/api/`, `/media/`,
`/frame.jpg` ni `/stream.mjpg`. Los iconos se regeneran con `python scripts/make_icons.py`.

### Planos de la casa

`private/casa.yaml` (fuera de git) describe tu casa: plantas con su plano de arquitectura y/o mapa de
la Roborock, estaciones colocadas sobre el plano en % (x, y), rutas y comprobaciones. Claude lo usa
con `plano_ver` (estaciones, orden de la ruta y dron), `estacion_en_plano` («mueve la cocina a 36, 72»),
`renombrar_estacion`, `plano_registrar` (añadir planos) y, para saber dónde está el dron,
`localizar_por_imagen` + `fijar_ubicacion`. Los informes incluyen el plano. El plano orienta y explica;
**no localiza al dron por sí solo**.

### Saber en qué estancia está el dron (sin balizas)

El dron reconoce la estancia **comparando lo que ve con fotos de referencia**:
- **Tuyas**: mándalas al bot de Telegram con el nombre como pie de foto («salón»), o
  `referencia_desde_fichero` / `ai-drone referencias salon foto1.jpg foto2.jpg`. Lo ideal: 4-8 por
  estancia, a ~1 m de altura, mirando en distintas direcciones.
- **Del propio dron**: tras cada vuelo en una estación conocida guarda sus vistas (con orientación).

- **Inspección inicial** (`/dron:aprende`): el dron recorre todas las estaciones y guarda sus vistas
  etiquetadas, con una ficha de cada estancia. No hacen falta tus fotos.
- **Descubrimiento** (`descubrir_estancia`): pones el dron en cualquier sitio sin decir dónde; vuela, gira
  y **se autoetiqueta** (referencias y, si hace falta, Claude con las descripciones del mapa). Si no está
  seguro, te propone la estancia y pregunta.

`localizar_por_imagen` (o `/dron:donde`) empareja puntos característicos con OpenCV (ORB + RANSAC), en
local y sin enviar fotos fuera; con confianza alta fija la ubicación sola y, si no, Claude mira las
candidatas y te pregunta. Los vuelos fuera de una estación intentan ubicarse solos con sus capturas.

### Agenda, Telegram y vídeo de eventos

- **Agenda:** pídela por chat (`/dron:agenda` o «programa…»). Tipos: `comprobacion`, `foto`, `timelapse`
  (y `timelapse_video` para montarlo), `resumen`, `centinela`, `recordatorio`. Recupera tareas
  perdidas si el hub se reinició (5 min de margen) y nunca mueve el gimbal con el dron volando.
- **Telegram:** crea un bot con @BotFather, pon `AI_DRONE_TELEGRAM_TOKEN`, `AI_DRONE_TELEGRAM_CHAT_ID`
  y `ANTHROPIC_API_KEY` en el env y `systemctl --user enable --now ai-drone-telegram`. Notas de voz
  con el extra `[voz]`.
- **Vídeo de eventos:** cada detección del centinela genera un clip con 10 s antes y 20 s después
  (búfer circular), enlazado al evento y enviado por Telegram/ntfy.

### Avisos

En `~/.config/ai-drone/env`: `AI_DRONE_NTFY_URL` (lo más simple: app ntfy y un tema secreto largo),
`AI_DRONE_TELEGRAM_TOKEN` + `AI_DRONE_TELEGRAM_CHAT_ID`, o `AI_DRONE_WEBHOOK_URL`. Home Assistant:
[docs/HOME_ASSISTANT.md](docs/HOME_ASSISTANT.md).

### Probar sin dron (demo en el Mac)

```sh
~/lab/ai-drone-agent/scripts/demo.sh     # hub simulado + «intruso» cada 40 s; imprime el comando de Claude Code
```

### Primera prueba con el dron real (sin volar)

```sh
ai-drone prueba        # en la Pi: conexión, vídeo, captura, gimbal, cadencia y validación de la panorámica
```

Deja un informe HTML con imágenes y dice si está **apto para el primer vuelo**. Ningún paso despega.

### Roles y privacidad

- `transmision` devuelve dos enlaces: **operador** (toda la app) y **observador** (para la familia:
  directo, eventos, galería y ATERRIZAR; no toca el centinela). Ninguno puede despegar.
- `AI_DRONE_RETENTION_DAYS=30` borra cada hora los medios de más de 30 días salvo los etiquetados
  `conservar`. A mano: `limpiar_galeria` (pide confirmación) o `ai-drone limpiar --dias 30 --confirmar`.

## Seguridad y privacidad

- **Despegue:** la confirmación la pide **el servidor directamente a la persona** (MCP elicitation),
  no el modelo: en Claude Code aparece un formulario; en el asistente de voz hay que decir la frase
  exacta «confirmo despegue» (un «sí» o el silencio cancelan). Si el cliente no puede preguntar, no se
  despega, salvo que configures `AI_DRONE_CONFIRMACION=permiso_cliente` y nunca autoapruebes las
  herramientas de vuelo. `lista_previa` dice qué método está activo.
- **Parada:** el asistente de voz escucha siempre, también durante el vuelo: «aterriza», «para ya»,
  «detén el dron», «stop» aterrizan al instante sin pasar por el modelo, y si el aterrizaje no se
  puede enviar lo dice. La app tiene un botón ATERRIZAR en todas las pestañas. Último recurso: DJI Fly o el botón del dron.
- **En vuelo no se manda ninguna orden de cámara:** las ventanas de operador son de un solo uso y una
  mutación en paralelo podría invalidar el keepalive. Gimbal y grabación en SD se fijan en tierra; en
  el aire se capturan frames del vídeo (solo lectura).
- **Auditoría encadenada por hash** (`auditoria`, `ai-drone auditoria`): cada orden, cada despegue
  con su confirmación humana, cada aterrizaje desde el panel. Alterar una línea rompe la cadena.
- **Privacidad:** las imágenes se quedan en la Pi. Solo salen si activas avisos (opt-in por canal,
  `AI_DRONE_NOTIFY_IMAGES=0` para avisos sin foto) o la clasificación con Claude (`AI_DRONE_VISION=1`).
  En Claude Code, las imágenes que pides ver sí viajan a Claude como parte de la conversación.
- El hub escucha solo en `127.0.0.1` salvo `--lan`, y exige token en todo lo que lleva datos o actúa.
  Solo son públicos `/healthz` y el cascarón de la app (HTML, JS, CSS, manifest, iconos), que no
  contiene datos. La app cambia el token por una cookie `HttpOnly; SameSite=Strict` para que imágenes
  y vídeos no lo lleven en la URL; esa cookie solo sirve para leer: toda acción exige la cabecera.

## Estado de validación

Una revisión de seguridad independiente encontró 12 fallos (3 graves: despegue sin la frase de
confirmación por conversión de tipos, misiones reales que no habrían ejecutado el programa por usar
el cliente equivocado, y asistente de voz sordo durante el vuelo). Están corregidos y cada uno tiene
su test de regresión.

- **Probado (80 tests):**
  - Las panorámicas pasan la admisión del ejecutor real de neo2-control.
  - Sesión MCP completa por stdio con el hub como proceso aparte.
  - Centinela con un intruso simulado: un evento, sin falsos positivos por el reloj en pantalla.
  - Detección de cambios con zonas ignoradas, avisos, cadena de auditoría, roles del hub, retención,
    prueba de hardware guiada y agente de voz (puerta de confirmación y paso de imágenes).
- **Sin probar con hardware:** vuelo real, `FrameRecorder` contra un `flight-web` real, centinela
  durante horas (batería posado; prueba prioritaria: ¿funciona alimentado por USB?), STT con ruido de
  hélices y exterior.
- Riesgos de producto: protocolo obtenido por ingeniería inversa (una actualización de firmware puede
  romperlo; probado con 01.00.0500) y términos de uso de DJI. Ver [ROADMAP.md](ROADMAP.md).
