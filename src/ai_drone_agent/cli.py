"""CLI `ai-drone`: mcp | hub | doctor | voz | auditoria."""
from __future__ import annotations

import argparse
import json
import sys


def main(argv: list[str] | None = None):
    parser = argparse.ArgumentParser(prog="ai-drone", description="DJI Neo 2 con Claude")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("mcp", help="servidor MCP por stdio (lo lanza Claude Code)")
    hub = commands.add_parser("hub", help="panel en directo, centinela y API local (servicio siempre activo)")
    hub.add_argument("--port", type=int, default=8795)
    hub.add_argument("--lan", action="store_true", help="escuchar en la red local (por defecto solo 127.0.0.1)")
    doctor = commands.add_parser("doctor", help="diagnóstico de la instalación")
    doctor.add_argument("--interface", help="interfaz Wi-Fi dedicada al dron (p. ej. wlan1)")
    doctor.add_argument("--json", action="store_true")
    commands.add_parser("voz", help="asistente por voz o texto (usa la API de Claude)", add_help=False)
    commands.add_parser("telegram", help="bot de Telegram con Claude (servicio en la Pi)")
    test = commands.add_parser("prueba", help="prueba guiada de hardware SIN VUELO, con informe")
    test.add_argument("--si", action="store_true", help="no preguntar (acepta todos los pasos)")
    clean = commands.add_parser("limpiar", help="borra medios antiguos (salvo etiqueta 'conservar')")
    clean.add_argument("--dias", type=float, required=True)
    clean.add_argument("--confirmar", action="store_true", help="sin esto solo informa")
    refs = commands.add_parser("referencias", help="fotos de referencia por estancia (reconocer dónde está el dron)")
    refs.add_argument("estacion")
    refs.add_argument("fotos", nargs="+")
    audit = commands.add_parser("auditoria", help="verifica y muestra el registro de auditoría")
    audit.add_argument("--ultimas", type=int, default=20)
    args, rest = parser.parse_known_args(argv)

    if args.command == "mcp":
        from .server import main as serve_mcp
        serve_mcp()
    elif args.command == "telegram":
        from .telegram_bot import main as telegram_main
        telegram_main()
    elif args.command == "voz":
        from .voice import main as voice_main
        voice_main(rest)
    else:
        from .config import Settings
        from .drone import DroneLink
        settings = Settings.from_env()
        if settings.simulate:
            from .simulator import SimClient
            drone = DroneLink(settings.neo2_url, client_factory=SimClient)
            if args.command == "hub":
                drone.connect()  # demo: el dron simulado está encendido y posado
        else:
            drone = DroneLink(settings.neo2_url)
        if args.command == "hub":
            from .hub import serve
            serve(settings, drone, host="0.0.0.0" if args.lan else "127.0.0.1", port=args.port)
        elif args.command == "doctor":
            from . import doctor as doc
            from .hub import HubClient
            checks = doc.run_checks(settings, drone, hub_client=HubClient(settings), interface=args.interface)
            print(json.dumps(doc.as_dicts(checks), ensure_ascii=False, indent=2) if args.json else doc.as_text(checks))
            sys.exit(0 if all(c.ok is not False for c in checks) else 1)
        elif args.command == "prueba":
            from .hub import HubClient
            from .hwtest import main as hw_main
            sys.exit(hw_main(settings, drone, assume_yes=args.si, hub_client=HubClient(settings)))
        elif args.command == "limpiar":
            from .media import MediaLibrary
            library = MediaLibrary(settings.data_dir)
            if not args.confirmar:
                print(f"Modo informativo: añade --confirmar para borrar los medios de más de {args.dias:g} días.")
                return
            print(json.dumps(library.purge(args.dias), ensure_ascii=False))
        elif args.command == "referencias":
            from pathlib import Path
            from .places import PlaceIndex
            from .home_map import HomeMap
            HomeMap(settings.map_path).station(args.estacion)  # MapError si no existe
            index = PlaceIndex(settings.data_dir / "referencias")
            added = [index.add(args.estacion, Path(f).expanduser().read_bytes(), origin="usuario").id for f in args.fotos]
            print(json.dumps({"estacion": args.estacion, "anadidas": len(added),
                              "total": len(index.references(args.estacion))}, ensure_ascii=False))
        elif args.command == "auditoria":
            from .journal import Journal
            journal = Journal(settings.data_dir / "auditoria.jsonl")
            print(json.dumps({"integridad": journal.verify(), "ultimas": journal.tail(args.ultimas)},
                             ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
