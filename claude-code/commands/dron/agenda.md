---
description: Programa o revisa tareas periódicas del dron (sin vuelos)
argument-hint: [qué programar, p. ej. «comprueba la puerta del jardín a las 23:30 entre semana»]
---
Con el MCP drone: si "$ARGUMENTS" está vacío, llama a agenda_listar y resúmeme las tareas en una línea cada una. Si pide algo, tradúcelo a agenda_programar (si es una comprobación que no existe, créala antes con guardar_comprobacion y pregúntame dónde colocar el dron). Ejecútala una vez con agenda_ejecutar_ahora para comprobar que funciona y dime el resultado. Recuerda que los vuelos no se programan: para patrullas usa un recordatorio.
