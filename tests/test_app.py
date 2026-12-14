"""App web instalable (PWA) del hub: cascarón público, sesión por cookie, captura, casa y planos."""
import io
import json
import urllib.error
import urllib.request

import pytest
import yaml
from PIL import Image

from tests.test_components import get, jpeg, running_hub  # noqa: F401  (fixture)


def fetch(url, *, token=None, cookie=None, data=None, headers=None):
    extra = dict(headers or {})
    if token:
        extra["X-Drone-Token"] = token
    if cookie:
        extra["Cookie"] = cookie
    body = None
    if data is not None:
        body, extra["Content-Type"] = json.dumps(data).encode(), "application/json"
    return urllib.request.urlopen(urllib.request.Request(url, data=body, headers=extra), timeout=10)


def status_of(call):
    with pytest.raises(urllib.error.HTTPError) as error:
        call()
    return error.value.code


# ------------------------------------------------------------- cascarón ----
def test_shell_is_public_installable_and_has_no_secrets(running_hub):  # noqa: F811
    hub, url, _ = running_hub
    response = fetch(url + "/")  # iOS abre la app instalada en la start_url, sin ?t=
    page = response.read().decode()
    csp = response.headers["Content-Security-Policy"]
    assert "script-src 'self'" in csp and "unsafe-eval" not in csp
    assert "'unsafe-inline'" not in csp.split("script-src")[1].split(";")[0]
    assert response.headers["X-Frame-Options"] == "DENY"
    for needle in ("ATERRIZAR", "despegar", 'rel="manifest"', "apple-mobile-web-app-capable",
                   "apple-mobile-web-app-status-bar-style", 'rel="apple-touch-icon"', "theme-color",
                   "viewport-fit=cover", "/app.js"):
        assert needle in page, needle
    assert "<script>" not in page  # nada de JS en línea: la CSP lo bloquearía
    script = fetch(url + "/app.js").read().decode()
    style = fetch(url + "/app.css").read().decode()
    assert "safe-area-inset" in style and "X-Drone-Token" in script and "localStorage" in script
    for body in (page, script, style):
        assert hub.token not in body and hub.observer_token not in body
        assert "http://" not in body.replace("http://…", "") and "https://" not in body  # sin CDNs
    assert "takeoff" not in script and "/api/despeg" not in script  # la app no puede despegar


def test_manifest_is_valid_and_icons_have_declared_size(running_hub):  # noqa: F811
    hub, url, _ = running_hub
    response = fetch(url + "/manifest.webmanifest")
    assert response.headers["Content-Type"].startswith("application/manifest+json")
    raw = response.read().decode()
    manifest = json.loads(raw)
    assert manifest["display"] == "standalone" and manifest["name"] and manifest["short_name"]
    assert manifest["start_url"] == "/" and "?" not in manifest["start_url"]
    assert manifest["theme_color"].startswith("#") and manifest["background_color"].startswith("#")
    assert hub.token not in raw and hub.observer_token not in raw and "t=" not in raw
    sizes = {icon["sizes"] for icon in manifest["icons"]}
    assert {"180x180", "192x192", "512x512"} <= sizes
    for icon in manifest["icons"]:
        answer = fetch(url + icon["src"])
        assert answer.headers["Content-Type"] == "image/png"
        image = Image.open(io.BytesIO(answer.read()))
        assert image.format == "PNG" and "x".join(map(str, image.size)) == icon["sizes"]
    touch = Image.open(io.BytesIO(fetch(url + "/apple-touch-icon.png").read()))
    assert touch.size == (180, 180) and touch.mode == "RGB"  # opaco: iOS pone negro en la transparencia


def test_service_worker_never_caches_data(running_hub):  # noqa: F811
    _, url, _ = running_hub
    response = fetch(url + "/sw.js")
    assert "javascript" in response.headers["Content-Type"] and response.headers["Cache-Control"] == "no-cache"
    code = response.read().decode()
    assert "__VERSION__" not in code  # el hub pone el hash del cascarón
    shell = json.loads(code.split("const SHELL = ")[1].split(";")[0].replace("'", '"'))
    never = json.loads(code.split("const NEVER = ")[1].split(";")[0].replace("'", '"'))
    assert {"/api/", "/media/", "/frame.jpg", "/stream.mjpg"} <= set(never)
    assert "/" in shell and "/app.js" in shell
    assert not any(path.startswith(prefix) for path in shell for prefix in never)
    assert "cache.put(url.pathname" in code and "cache.put(request" not in code  # clave sin ?t=


def test_data_still_requires_token(running_hub):  # noqa: F811
    _, url, _ = running_hub
    for path in ("/api/status", "/api/home", "/api/plan/baja", "/api/media", "/api/events", "/api/session",
                 "/frame.jpg", "/stream.mjpg", "/media/foto-x"):
        assert status_of(lambda: fetch(url + path)) == 401, path
    for path in ("/api/capture", "/api/session", "/api/land"):
        assert status_of(lambda: fetch(url + path, data={})) == 401, path


# --------------------------------------------------------------- sesión ----
def test_session_cookie_reads_but_never_acts(running_hub):  # noqa: F811
    hub, url, world = running_hub
    response = fetch(url + "/api/session", token=hub.token, data={})
    header = response.headers["Set-Cookie"]
    assert "HttpOnly" in header and "SameSite=Strict" in header and "Path=/" in header and "Secure" not in header
    assert json.loads(response.read())["rol"] == "operador"
    cookie = header.split(";")[0]
    assert json.loads(fetch(url + "/api/session", cookie=cookie).read()) == {"ok": True, "rol": "operador",
                                                                              "cookie": True}
    assert fetch(url + "/frame.jpg", cookie=cookie).read()[:2] == b"\xff\xd8"  # <img> sin token en la URL
    # La cookie no sirve para accionar nada (anti-CSRF): los POST exigen la cabecera.
    assert status_of(lambda: fetch(url + "/api/capture", cookie=cookie, data={})) == 401
    assert status_of(lambda: fetch(url + "/api/land", cookie=cookie, data={})) == 401
    assert status_of(lambda: fetch(url + "/api/status", cookie="drone_sesion=" + "x" * 32)) == 401
    # Observador: también puede abrir sesión y conserva su rol.
    observer = fetch(url + "/api/session", token=hub.observer_token, data={})
    observer_cookie = observer.headers["Set-Cookie"].split(";")[0]
    assert json.loads(fetch(url + "/api/status", cookie=observer_cookie).read())["rol"] == "observador"
    # Detrás de un proxy https (tailscale serve) la cookie sale Secure; cerrar sesión la caduca.
    secure = fetch(url + "/api/session", token=hub.token, data={}, headers={"X-Forwarded-Proto": "https"})
    assert "Secure" in secure.headers["Set-Cookie"]
    closed = fetch(url + "/api/session", token=hub.token, data={"accion": "cerrar"}).headers["Set-Cookie"]
    assert "Max-Age=0" in closed and hub.token not in closed


# -------------------------------------------------------------- captura ----
def test_capture_goes_to_gallery_only_for_operator_on_the_ground(running_hub):  # noqa: F811
    hub, url, world = running_hub
    assert status_of(lambda: fetch(url + "/api/capture", token=hub.observer_token, data={})) == 403
    assert hub.media.search(tipo="foto") == []
    result = json.loads(fetch(url + "/api/capture", token=hub.token, data={"descripcion": "prueba"}).read())
    item = result["medio"]
    assert result["ok"] and item["tipo"] == "foto" and item["descripcion"] == "prueba" and "app" in item["etiquetas"]
    listed = json.loads(fetch(url + "/api/media?tipo=foto&formato=jpg&limite=5", token=hub.token).read())
    assert [i["id"] for i in listed] == [item["id"]]
    assert json.loads(fetch(url + "/api/media?formato=html", token=hub.token).read()) == []
    full = fetch(url + f"/media/{item['id']}", token=hub.token).read()
    thumb = fetch(url + f"/media/{item['id']}?w=160", token=hub.token).read()
    assert Image.open(io.BytesIO(thumb)).size[0] == 160 and len(thumb) < len(full)
    assert hub.journal.verify()["ok"]
    # En vuelo se niega y no guarda nada.
    world.altitude, world.state = 1.0, "flying"
    assert hub._ground()
    with pytest.raises(urllib.error.HTTPError) as error:
        fetch(url + "/api/capture", token=hub.token, data={})
    assert error.value.code == 409 and "volando" in json.loads(error.value.read())["error"]
    assert len(hub.media.search(tipo="foto")) == 1


def test_media_supports_range_requests_for_ios_video(running_hub):  # noqa: F811
    hub, url, _ = running_hub
    item = hub.media.add_bytes("clip", bytes(range(256)) * 4, ".mp4", descripcion="clip")
    target = url + f"/media/{item.id}"
    whole = fetch(target, token=hub.token)
    assert whole.headers["Accept-Ranges"] == "bytes" and len(whole.read()) == 1024
    part = fetch(target, token=hub.token, headers={"Range": "bytes=0-1"})
    assert part.status == 206 and part.headers["Content-Range"] == "bytes 0-1/1024" and part.read() == b"\x00\x01"
    tail = fetch(target, token=hub.token, headers={"Range": "bytes=1000-"})
    assert tail.status == 206 and tail.headers["Content-Range"] == "bytes 1000-1023/1024" and len(tail.read()) == 24
    last = fetch(target, token=hub.token, headers={"Range": "bytes=-4"})
    assert last.read() == bytes([252, 253, 254, 255])
    assert status_of(lambda: fetch(target, token=hub.token, headers={"Range": "bytes=5000-"})) == 416
    report = hub.media.add_bytes("mision", b"<h1>informe</h1>", ".html", descripcion="Informe")
    answer = fetch(url + f"/media/{report.id}", token=hub.token)
    assert "sandbox" in answer.headers["Content-Security-Policy"]


# ------------------------------------------------------------------ casa ----
def house(hub, tmp_path):
    (tmp_path / "planos").mkdir()
    Image.new("RGB", (800, 600), (240, 240, 230)).save(tmp_path / "planos" / "baja.jpg")
    data = {
        "casa": {"nombre": "Test"},
        "plantas": {"baja": {"nombre": "Planta baja", "plano": "planos/baja.jpg"},
                    "primera": {"nombre": "Primera planta"}},
        "estaciones": {
            "salon": {"planta": "baja", "descripcion": "Salón", "donde_colocar": "centro", "plano_xy": [50, 40],
                      "observaciones": [{"fecha": "2026-12-01T10:00", "texto": "antigua"},
                                        {"fecha": "2026-12-12T22:10", "texto": "Ventana cerrada"}]},
            "cocina": {"planta": "baja", "donde_colocar": "cocina", "observaciones": []},
            "estudio": {"planta": "primera", "donde_colocar": "mesa", "exterior": True},
            "trastero": {"planta": "sotano", "donde_colocar": "suelo"},
        },
        "rutas": {},
    }
    hub.home.path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")


def test_home_lists_floors_stations_last_observation_and_drone(running_hub, tmp_path):  # noqa: F811
    hub, url, _ = running_hub
    house(hub, tmp_path)
    home = json.loads(fetch(url + "/api/home", token=hub.observer_token).read())  # el observador puede verlo
    floors = {floor["id"]: floor for floor in home["plantas"]}
    assert home["casa"] == "Test" and list(floors) == ["baja", "primera", "sotano"]
    assert floors["baja"]["plano"] is True and floors["primera"]["plano"] is False and floors["sotano"]["plano"] is False
    stations = {s["nombre"]: s for s in floors["baja"]["estaciones"]}
    assert stations["salon"]["ultima_observacion"] == {"fecha": "2026-12-12T22:10", "texto": "Ventana cerrada"}
    assert stations["salon"]["observaciones"] == 2 and stations["salon"]["en_plano"] is True
    assert stations["cocina"]["ultima_observacion"] is None and stations["cocina"]["en_plano"] is False
    assert floors["primera"]["estaciones"][0]["exterior"] is True
    assert home["dron"] == {"estacion": None, "fecha": None, "saltos": 0, "planta": None}
    hub.patrols.at_station("salon")
    located = json.loads(fetch(url + "/api/home", token=hub.token).read())
    assert located["dron"]["estacion"] == "salon" and located["dron"]["planta"] == "baja"
    assert located["version"] != home["version"]  # la app recarga el plano
    here = {s["nombre"]: s["dron_aqui"] for f in located["plantas"] for s in f["estaciones"]}
    assert here == {"salon": True, "cocina": False, "estudio": False, "trastero": False}


def test_plan_image_draws_stations_and_drone(running_hub, tmp_path):  # noqa: F811
    hub, url, _ = running_hub
    house(hub, tmp_path)

    def plan():
        answer = fetch(url + "/api/plan/baja", token=hub.observer_token)
        assert answer.headers["Content-Type"] == "image/jpeg" and answer.headers["Cache-Control"] == "no-store"
        return Image.open(io.BytesIO(answer.read())).convert("RGB")

    def close_to(image, xy, color):  # hay algún píxel de ese color cerca del punto
        x0, y0 = xy
        return any(all(abs(a - b) < 60 for a, b in zip(image.getpixel((x, y)), color))
                   for x in range(x0 - 20, x0 + 21, 2) for y in range(y0 - 20, y0 + 21, 2))

    before = plan()
    assert before.size == (800, 600)
    assert close_to(before, (400, 240), (220, 40, 40))        # estación «salon» en 50 %, 40 %
    assert not close_to(before, (400, 240), (20, 120, 255))   # sin dron: ubicación desconocida
    hub.patrols.at_station("salon")
    assert close_to(plan(), (400, 240), (20, 120, 255))       # aro azul del dron sobre su estación
    with pytest.raises(urllib.error.HTTPError) as error:
        fetch(url + "/api/plan/primera", token=hub.token)     # planta sin imagen
    assert error.value.code == 404 and "plano" in json.loads(error.value.read())["error"]
    assert status_of(lambda: fetch(url + "/api/plan/no_existe", token=hub.token)) == 404
    assert status_of(lambda: fetch(url + "/api/plan/baja?fuente=otra", token=hub.token)) == 404


def test_hub_client_still_works_with_header_token(running_hub):  # noqa: F811
    from ai_drone_agent.hub import HubClient
    hub, url, _ = running_hub
    client = HubClient(hub.settings, url)
    assert client.status()["rol"] == "operador" and client.events() == []
    assert client.panel_url().startswith(url + "/?t=")
