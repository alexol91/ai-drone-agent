---
description: Inspección inicial — el dron aprende a reconocer cada estancia
argument-hint: [planta: baja | primera | vacío = todas]
---
Con el MCP drone llama a inspeccion_inicial (planta "$ARGUMENTS" si la indico). Guíame estación a estación como en una patrulla: dime dónde colocar el dron y, cuando diga «listo», llama a patrulla_siguiente(operador_confirma=true). Al terminar dime qué estancias ya reconoce y cuáles faltan.
