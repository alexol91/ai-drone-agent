# Hoja de ruta de producto

Tesis: con el protocolo actual, el Neo 2 es una **cámara inteligente con gimbal que puede elevarse
1 m y girar 360° cuando hay una persona delante**. El valor vendible está en tierra (centinela,
descripción, avisos, informes); el vuelo es el extra diferencial. Catálogo definido con un análisis
de producto y priorizado por valor/esfuerzo.

## Fase 1 — Cámara conversacional fiable ✅ implementada

| Funcionalidad | Herramientas MCP |
| --- | --- |
| Diagnóstico con arreglos | `diagnostico`, `ai-drone doctor` |
| Auditoría encadenada por hash | `auditoria`, `ai-drone auditoria` |
| Foto entregable (host, no SD) | `capturar`, `galeria`, `ver_medio`, `anotar_medio` |
| Describir y preguntar | `ver_camara`, `mirar(pregunta, barrido_gimbal)` |
| Ráfaga | `rafaga` |
| Ritual previo al vuelo | `lista_previa` |

## Fase 2 — Centinela, directo y avisos ✅ implementada

| Funcionalidad | Pieza |
| --- | --- |
| Modo centinela (dron posado, nunca vuela) con horario, confirmación en dos lecturas, enfriamiento e imagen antes/después | `hub` + `centinela_*`, `eventos_recientes` |
| Clasificación opcional con Claude (persona/mascota/luz…) | `vision.classify_change`, `AI_DRONE_VISION=1` |
| Avisos ntfy / Telegram / webhook | `enviar_aviso`, `notify.py` |
| Directo MJPEG + app móvil con ATERRIZAR | `transmision`, `ai-drone hub` |
| Clips MP4 en el host | `grabar_clip` |

## Fase 3 — Patrulla asistida, memoria e informes ✅ software · ⏳ vuelo sin validar en hardware

| Funcionalidad | Herramientas |
| --- | --- |
| Patrulla por estaciones con mapa de la casa | `plan_patrulla`, `explorar_estacion`, `guardar_estacion`, `definir_ruta` |
| Cambios entre visitas (emparejado por yaw) | `comparar_estacion` |
| Informe HTML autocontenido | `informe` |
| Memoria buscable | `anotar_observacion`, `buscar_en_casa` |
| Comprobaciones con nombre e historial | `guardar_comprobacion`, `ejecutar_comprobacion`, `responder_comprobacion` |
| Home Assistant (REST + MJPEG + webhook) | `docs/HOME_ASSISTANT.md` |
| Simulador como demo de ventas | `AI_DRONE_SIMULATE=1 AI_DRONE_SIM_EVENTS=1` |

## Fase 4 — Voz y empaquetado ✅ voz · 📋 comercial

| Funcionalidad | Estado |
| --- | --- |
| Asistente de voz (Whisper local, Claude, TTS local) con parada local y confirmación por frase exacta | ✅ `ai-drone voz` |
| Atajos de Claude Code `/dron:*` | ✅ `claude-code/commands/dron` |
| Roles observador / operador en el hub (observador: ver y aterrizar) | ✅ |
| Prueba guiada de hardware sin vuelo, con informe | ✅ `ai-drone prueba` |
| Demo comercial sin dron | ✅ `scripts/demo.sh` |
| Planes: Gratis (núcleo local) · Pro (centinela con clasificación, informes, integraciones) · Kit (Pi preinstalada + adaptador + protectores) | 📋 decisión de negocio |
| Retención configurable con etiqueta `conservar` | ✅ `AI_DRONE_RETENTION_DAYS`, `limpiar_galeria` |
| Zonas ignoradas del centinela sobre rejilla A1–D4 | ✅ `encuadre_centinela`, `ignorar_celdas` |
| Zonas de privacidad que se tapan en todas las imágenes guardadas/enviadas | 📋 siguiente iteración |
| Cuentas por usuario (en vez de token por rol) | 📋 para multi-vivienda |

## Fase 5 — Hacia la autonomía ✅ base · 🔬 investigación

| Funcionalidad | Estado |
| --- | --- |
| Patrulla encadenada (una confirmación por estación, informe y aviso finales) | ✅ `patrulla_iniciar` / `patrulla_siguiente` |
| Vídeo automático de cada vuelo en la galería | ✅ |
| Análisis automático por capas (cambios local · personas OpenCV local · Claude) con ubicación | ✅ |
| Ubicación conocida (estación, planta, orientación, altura, GPS en exterior, saltos) | ✅ `ubicacion_actual` |
| Saltos decididos por Claude (perfil de traslación, centímetros sin medir) | 🧪 `salto`, `AI_DRONE_NAV_EXPERIMENTAL=1` |
| Reconocer la estancia por imagen, sin balizas (referencias del usuario y del dron, ORB + RANSAC local) | ✅ `localizar_por_imagen`, `referencia_*`, fotos por Telegram |
| Planos de arquitectura con estaciones, rutas y posición del dron | ✅ `plano_ver`, `estacion_en_plano` |
| Inspección inicial y autoetiquetado de estancias (referencias + Claude con el mapa) | ✅ `inspeccion_inicial`, `descubrir_estancia`, `etiquetar_mision` |
| Piloto local con odometría visual + obstáculos calibrados, y Claude como navegante de alto nivel | 🔬 requiere: medir cuánto se mueve el dron por salto, odometría visual en la Pi, decodificar unidades de `24/08` (sensor de proximidad contra el mapa de la Roborock) |

Para recorrer la casa de verdad hacen falta dos capas: **Claude decide a dónde** («a la puerta de la
cocina») y **un piloto local rápido** en la Pi sabe dónde está el dron y esquiva obstáculos. Claude no
puede pilotar directamente: el control va a 20 Hz y una respuesta de Claude tarda segundos.

## Fase 6 — Uso diario desde el móvil ✅

| Funcionalidad | Estado |
| --- | --- |
| Agenda en el hub (comprobaciones, fotos, timelapse, resumen, centinela, recordatorios; sin vuelos) | ✅ `agenda_*`, `timelapse_video` |
| Bot de Telegram con Claude (texto y notas de voz, imágenes, sin despegues) | ✅ `ai-drone telegram` |
| Vídeo de cada evento del centinela (10 s antes + 20 s después) | ✅ |
| App instalable en el iPhone (PWA): directo, eventos, galería, plano de la casa, centinela, agenda y ATERRIZAR; sin despegue | ✅ `ai-drone hub` (`/`), README «App en el iPhone» · ⏳ sin probar en un iPhone real |

## Próximas pruebas con hardware (por prioridad)

1. `ai-drone prueba` con el dron real (conexión, vídeo, captura, gimbal, cadencia); calidad del preview.
2. Autonomía del dron posado y conectado; ¿funciona alimentado por USB? (condiciona el centinela).
3. `prueba_estacionario` 3 s en interior → `panoramica` 4 vistas → `explorar_estacion`.
4. `FrameRecorder`: que capture en cada pausa contra el `flight-web` real.
5. STT del asistente de voz con el ruido de las hélices.
6. Saltos: medir con cinta métrica cuánto avanza cada «corto/medio/largo» (base de cualquier navegación).
7. Reconocimiento de estancias con fotos reales: 4-8 fotos del móvil por estancia y comprobar aciertos
   con el dron en cada estación y en puntos intermedios.

## Descartado (y por qué)

- **Patrulla autónoma/programada o despegue ante alarma:** cada despegue exige una persona; la
  referencia documenta aterrizajes rechazados y pérdidas de enlace.
- **Rodear la casa, cambiar de habitación, subir escaleras, volver a base, seguir a alguien:** sin
  posicionamiento; traslación validada en centímetros.
- **Foto, zoom o gimbal en vuelo:** ventanas de operador de un solo uso (se fija antes de despegar).
- **Vigilancia aérea continua:** ≤60 s por vuelo.
- **Evitación de obstáculos:** los mensajes `24/08` no tienen unidades ni escala conocidas.
- **Mapa 3D en vivo:** experimental y offline en la referencia.
- **Descarga de originales de la SD:** el protocolo no está implementado.
- **Exterior:** sin validar y con implicaciones regulatorias.
