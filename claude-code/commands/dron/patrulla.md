---
description: Patrulla encadenada de la casa por estaciones
argument-hint: [ruta: patrulla_casa | planta_baja | jardin]
---
Con el MCP drone: llama a patrulla_iniciar con la ruta "$ARGUMENTS" (patrulla_casa si está vacío) y dime dónde colocar el dron. Cada vez que te diga «listo», llama a patrulla_siguiente(operador_confirma=true): el servidor me pedirá la confirmación. Tras cada estación resúmeme en una frase el analisis_automatico (personas, cambios) y dime dónde va la siguiente. Si el resultado pide confirmar el suelo, pregúntamelo. Al terminar, resumen final en 3 frases.
