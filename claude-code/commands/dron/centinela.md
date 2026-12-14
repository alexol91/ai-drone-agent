---
description: Activa o desactiva el modo centinela (dron posado vigilando)
argument-hint: [on HH:MM-HH:MM | off | estado]
---
Con el MCP drone: si "$ARGUMENTS" empieza por "off" llama a centinela_parar; si es "estado" a centinela_estado; en otro caso enséñame la imagen actual para validar el encuadre y llama a centinela_iniciar (con el horario indicado, si lo hay). Dime si los avisos al móvil están configurados.
