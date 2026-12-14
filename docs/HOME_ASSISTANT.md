# Integración con Home Assistant

La integración es **de solo lectura más aterrizar**: Home Assistant puede ver la cámara, leer la
batería y el estado, recibir los eventos del centinela y encenderlo o apagarlo. **Nunca puede despegar.**

Sustituye `PI` por la IP de la Raspberry y `TOKEN` por el contenido de
`~/.local/share/ai-drone-agent/hub.token`. El hub debe arrancar con `--lan`.

```yaml
# configuration.yaml
camera:
  - platform: mjpeg
    name: Dron
    mjpeg_url: http://PI:8795/stream.mjpg?t=TOKEN
    still_image_url: http://PI:8795/frame.jpg?t=TOKEN

rest:
  - resource: http://PI:8795/api/status
    headers:
      X-Drone-Token: TOKEN
    scan_interval: 30
    sensor:
      - name: Dron batería
        unit_of_measurement: "%"
        value_template: "{{ value_json.dron.telemetria.bateria_pct }}"
      - name: Dron estado
        value_template: "{{ value_json.dron.estado }}"
      - name: Dron centinela
        value_template: "{{ value_json.centinela.estado }}"

rest_command:
  dron_centinela_on:
    url: http://PI:8795/api/sentinel
    method: POST
    headers: { X-Drone-Token: TOKEN }
    content_type: application/json
    payload: '{"accion": "iniciar", "intervalo_s": 3, "sensibilidad": 0.5}'
  dron_centinela_off:
    url: http://PI:8795/api/sentinel
    method: POST
    headers: { X-Drone-Token: TOKEN }
    content_type: application/json
    payload: '{"accion": "parar"}'
  dron_aterrizar:
    url: http://PI:8795/api/land
    method: POST
    headers: { X-Drone-Token: TOKEN }
    content_type: application/json
    payload: '{}'
```

Eventos del centinela → Home Assistant: pon `AI_DRONE_WEBHOOK_URL=http://HA:8123/api/webhook/dron` en
`~/.config/ai-drone/env` y crea una automatización con disparador *Webhook* `dron`. El cuerpo trae
`titulo`, `mensaje`, `prioridad` y `evento`.

Ejemplo: activar el centinela al salir todos de casa.

```yaml
automation:
  - alias: Centinela del dron al salir de casa
    trigger: { platform: state, entity_id: group.familia, to: not_home }
    action: { service: rest_command.dron_centinela_on }
```
