/* App del dron (PWA). Sin dependencias. Puede ATERRIZAR pero nunca despegar: no existe ese endpoint.
 *
 * Token: llega una vez en el enlace (?t=), se guarda en localStorage, se borra de la URL visible y a
 * partir de ahí viaja solo en la cabecera X-Drone-Token. Para <img>/<video> (que no mandan cabeceras)
 * se pide al hub una cookie HttpOnly; si el navegador no la acepta, se recurre a ?t= en esas URLs.
 */
(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const TOKEN_KEY = 'drone.token';
  const TOKEN_RE = /^[A-Za-z0-9_-]{20,200}$/;
  const BLANK = 'data:image/gif;base64,R0lGODlhAQABAAAAACH5BAEKAAEALAAAAAABAAEAAAICTAEAOw==';
  const TITLES = { directo: 'Directo', eventos: 'Eventos', galeria: 'Galería', casa: 'Casa', mas: 'Más' };

  // localStorage puede fallar (modo privado, almacenamiento bloqueado): entonces el token vive en memoria.
  const store = {
    get(key) { try { return localStorage.getItem(key); } catch (e) { return null; } },
    set(key, value) { try { localStorage.setItem(key, value); } catch (e) { /* en memoria */ } },
    del(key) { try { localStorage.removeItem(key); } catch (e) { /* nada */ } },
  };

  const state = {
    token: '', cookie: false, role: '', tab: 'directo', status: null, online: false,
    live: { wanted: false, running: false, mode: 'mjpeg', gen: 0, url: null },
    filter: 'todo', home: null, floor: null, sentinelFilled: false, sw: 'comprobando…', ticks: 0,
  };

  // ───────────────────────────── utilidades ─────────────────────────────
  function h(tag, props, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(props || {})) {
      if (value === null || value === undefined || value === false) continue;
      if (key === 'class') node.className = value;
      else if (key === 'text') node.textContent = value;
      else if (key.startsWith('on')) node.addEventListener(key.slice(2), value);
      else node.setAttribute(key, value === true ? '' : value);
    }
    for (const child of children.flat()) {
      if (child === null || child === undefined || child === false) continue;
      node.append(child.nodeType ? child : document.createTextNode(String(child)));
    }
    return node;
  }
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const fmt = (value, unit, digits = 0) =>
    (value === null || value === undefined || Number.isNaN(Number(value))) ? '–' : Number(value).toFixed(digits) + unit;
  function when(text) {  // «2026-12-13T22:10:05» → «13/12 22:10»
    const m = /^(\d{4})-(\d\d)-(\d\d)[T ](\d\d:\d\d)/.exec(text || '');
    return m ? `${m[3]}/${m[2]} ${m[4]}` : (text || '');
  }
  let toastTimer = 0;
  function toast(text, bad = false, ms = 3500) {
    const box = $('toast');
    box.textContent = text;
    box.classList.toggle('bad', bad);
    box.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { box.hidden = true; }, ms);
  }

  class AuthError extends Error {}
  const authHeaders = () => ({ 'X-Drone-Token': state.token });

  async function api(path, body) {
    let response;
    try {
      response = await fetch(path, {
        method: body ? 'POST' : 'GET', cache: 'no-store', credentials: 'same-origin',
        headers: body ? { ...authHeaders(), 'Content-Type': 'application/json' } : authHeaders(),
        body: body ? JSON.stringify(body) : undefined,
      });
    } catch (e) {
      throw new Error('El hub no responde');
    }
    if (response.status === 401) {
      showLogin('Este enlace ya no es válido. Pega el enlace actual para entrar.');
      throw new AuthError('Sesión no válida');
    }
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || `Error ${response.status}`);
    return data;
  }

  // URL para <img>/<video>: con cookie de sesión va limpia; sin ella lleva ?t= (último recurso).
  function src(path) {
    if (state.cookie) return path;
    return path + (path.includes('?') ? '&' : '?') + 't=' + encodeURIComponent(state.token);
  }

  function confirmSheet({ title, text = '', ok, danger = false }) {
    return new Promise((resolve) => {
      $('sheet-title').textContent = title;
      $('sheet-text').textContent = text;
      $('sheet-text').hidden = !text;
      const okButton = $('sheet-ok');
      okButton.textContent = ok;
      okButton.className = 'btn ' + (danger ? 'danger' : 'primary');
      const done = (answer) => {
        $('sheet').hidden = true;
        okButton.onclick = $('sheet-cancel').onclick = $('sheet').onclick = null;
        resolve(answer);
      };
      okButton.onclick = () => done(true);
      $('sheet-cancel').onclick = () => done(false);
      $('sheet').onclick = (event) => { if (event.target === $('sheet')) done(false); };
      $('sheet').hidden = false;
    });
  }

  // ───────────────────────────── token y sesión ─────────────────────────────
  function takeTokenFromUrl() {
    const params = new URLSearchParams(location.search);
    const fromLink = params.get('t');
    if (fromLink === null) return;
    if (TOKEN_RE.test(fromLink)) {
      state.token = fromLink;
      store.set(TOKEN_KEY, fromLink);
    }
    params.delete('t');  // fuera de la barra de direcciones, del historial y de lo que se comparte
    const rest = params.toString();
    try { history.replaceState(null, '', location.pathname + (rest ? '?' + rest : '')); } catch (e) { /* nada */ }
  }

  function parseToken(text) {
    const raw = (text || '').trim();
    const match = /[?&]t=([A-Za-z0-9_-]+)/.exec(raw);
    const candidate = match ? match[1] : raw;
    return TOKEN_RE.test(candidate) ? candidate : '';
  }

  function showLogin(message) {
    stopLive();
    if (message) $('login-msg').textContent = message;
    $('login').hidden = false;
  }

  async function openSession() {
    // Cambia el token por una cookie HttpOnly y comprueba, sin cabecera, que el navegador la devuelve.
    state.cookie = false;
    try {
      await api('/api/session', {});
      const check = await fetch('/api/session', { cache: 'no-store', credentials: 'same-origin' });
      state.cookie = check.ok;
    } catch (e) {
      if (e instanceof AuthError) throw e;
    }
  }

  async function start() {
    $('login').hidden = true;
    try {
      await openSession();
    } catch (e) {
      return;  // token rechazado: ya se muestra la entrada
    }
    await refreshStatus();
    enterTab(state.tab);
  }

  $('login-go').onclick = () => {
    const token = parseToken($('login-input').value);
    if (!token) {
      $('login-msg').textContent = 'No reconozco ese enlace. Tiene que acabar en ?t= seguido del token.';
      return;
    }
    state.token = token;
    store.set(TOKEN_KEY, token);
    $('login-input').value = '';
    start();
  };

  $('logout').onclick = async () => {
    const sure = await confirmSheet({
      title: '¿Cerrar sesión en este dispositivo?',
      text: 'Se borra el token guardado. Para volver a entrar hará falta el enlace.', ok: 'Cerrar sesión', danger: true,
    });
    if (!sure) return;
    try { await api('/api/session', { accion: 'cerrar' }); } catch (e) { /* se borra igualmente en local */ }
    store.del(TOKEN_KEY);
    state.token = ''; state.cookie = false; state.role = '';
    document.body.dataset.rol = '';
    showLogin('Sesión cerrada. Pega el enlace para volver a entrar.');
  };

  // ───────────────────────────── estado ─────────────────────────────
  async function refreshStatus() {
    let status;
    try {
      status = await api('/api/status');
    } catch (e) {
      if (!(e instanceof AuthError)) setConn('Hub sin respuesta', 'bad');
      state.online = false;
      return;
    }
    if (!state.online && !state.cookie) openSession().catch(() => {});  // el hub ha vuelto: reintenta la cookie
    state.online = true;
    state.status = status;
    state.role = status.rol || '';
    document.body.dataset.rol = state.role;
    const drone = status.dron || {};
    const t = drone.telemetria || {};
    if (drone.error) setConn('Sin flight-web', 'warn');
    else if (drone.conectado) setConn(drone.simulado ? 'Simulador' : 'Conectado', 'ok');
    else setConn('Dron desconectado', 'warn');
    $('bat').textContent = fmt(t.bateria_pct, ' %');
    $('bat').classList.toggle('low', typeof t.bateria_pct === 'number' && t.bateria_pct < 20);
    $('alt').textContent = fmt(t.altura_m, ' m', 1);
    $('state').textContent = drone.estado || '–';
    const flying = Boolean(t.volando || t.motores);
    $('photo').disabled = flying || !drone.conectado;
    $('photo').title = flying ? 'Solo con el dron en tierra' : '';
    renderSentinel(status.centinela || {});
    if (state.tab === 'mas') renderSystem();
  }

  function setConn(text, kind) {
    $('conn').textContent = text;
    $('conn').className = 'pill ' + kind;
  }

  // ───────────────────────────── directo ─────────────────────────────
  // Solo se pide vídeo si el usuario lo ha activado, la pestaña Directo está delante y la app visible.
  function syncLive() {
    const should = state.live.wanted && state.tab === 'directo' && !document.hidden && $('login').hidden;
    if (should && !state.live.running) startLive();
    else if (!should && state.live.running) stopLive();
    $('watch').textContent = state.live.wanted ? 'Parar directo' : 'Ver en directo';
    $('live-overlay').hidden = state.live.running;
    $('live-badge').hidden = !state.live.running;
    $('live-hint').textContent = state.live.wanted ? 'Directo en pausa' : 'Toca para ver en directo';
  }

  function startLive() {
    const live = state.live;
    live.running = true;
    live.gen += 1;
    if (live.mode === 'mjpeg') {
      $('live-note').textContent = '';
      $('live').src = src('/stream.mjpg?n=' + Date.now());
    } else {
      pollFrames(live.gen);
    }
  }

  function stopLive() {
    const live = state.live;
    if (!live.running) return;
    live.running = false;
    live.gen += 1;
    $('live').src = BLANK;  // corta la conexión del MJPEG (quitar el atributo no siempre lo hace en Safari)
    if (live.url) { URL.revokeObjectURL(live.url); live.url = null; }
  }

  $('live').addEventListener('error', () => {
    const live = state.live;
    if (!live.running || live.mode !== 'mjpeg') return;
    // Sin MJPEG (algunos navegadores o proxies lo cortan): fotogramas sueltos por fetch, con cabecera.
    live.mode = 'fotogramas';
    $('live-note').textContent = 'Modo compatible: fotogramas sueltos (el vídeo continuo no está disponible aquí).';
    live.gen += 1;
    pollFrames(live.gen);
  });

  async function pollFrames(gen) {
    const live = state.live;
    while (live.running && live.gen === gen) {
      try {
        const response = await fetch('/frame.jpg', { headers: authHeaders(), cache: 'no-store', credentials: 'same-origin' });
        if (response.status === 401) { showLogin('Este enlace ya no es válido. Pega el enlace actual para entrar.'); return; }
        if (!response.ok) throw new Error('sin imagen');
        const blob = await response.blob();
        if (!live.running || live.gen !== gen) return;
        const previous = live.url;
        live.url = URL.createObjectURL(blob);
        $('live').src = live.url;
        if (previous) URL.revokeObjectURL(previous);
        await sleep(350);
      } catch (e) {
        $('live-note').textContent = 'No llegan imágenes de la cámara. Reintentando…';
        await sleep(2000);
      }
    }
  }

  const toggleLive = () => { state.live.wanted = !state.live.wanted; syncLive(); };
  $('watch').onclick = toggleLive;
  $('live-overlay').onclick = toggleLive;
  document.addEventListener('visibilitychange', () => { syncLive(); if (!document.hidden) tick(true); });
  window.addEventListener('pagehide', stopLive);

  $('photo').onclick = async () => {
    $('photo').disabled = true;
    try {
      await api('/api/capture', {});
      toast('Foto guardada en la galería');
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message, true, 5000);
    }
    $('photo').disabled = false;
  };

  $('land').onclick = async () => {
    const sure = await confirmSheet({
      title: '¿Aterrizar el dron ahora?', text: 'Bajará en el punto en el que esté.', ok: 'ATERRIZAR', danger: true,
    });
    if (!sure) return;
    $('land').disabled = true;
    try {
      await api('/api/land', {});
      toast('Aterrizaje pedido. Comprueba el dron.', false, 5000);
    } catch (e) {
      if (!(e instanceof AuthError)) {
        toast(`No se pudo aterrizar: ${e.message}. Si sigue en el aire, usa DJI Fly o el botón del dron.`, true, 9000);
      }
    }
    $('land').disabled = false;
    refreshStatus();
  };

  // ───────────────────────────── visor ─────────────────────────────
  let viewerUrl = null;
  function closeViewer() {
    const body = $('viewer-body');
    const video = body.querySelector('video');
    if (video) { video.pause(); video.removeAttribute('src'); video.load(); }  // deja de descargar
    body.replaceChildren();
    if (viewerUrl) { URL.revokeObjectURL(viewerUrl); viewerUrl = null; }
    $('viewer').hidden = true;
  }
  $('viewer-close').onclick = closeViewer;

  async function openViewer({ kind, url, title = '', caption = '' }) {
    closeViewer();
    $('viewer-title').textContent = title;
    $('viewer-caption').textContent = caption;
    $('viewer-caption').hidden = !caption;
    const body = $('viewer-body');
    $('viewer').hidden = false;
    if (kind === 'video') {
      body.append(h('video', { src: src(url), controls: true, playsinline: true, 'webkit-playsinline': true, preload: 'metadata' }));
    } else if (kind === 'informe') {
      body.append(h('p', { class: 'dim', text: 'Cargando informe…' }));
      try {
        const response = await fetch(url, { headers: authHeaders(), cache: 'no-store', credentials: 'same-origin' });
        if (!response.ok) throw new Error(`Error ${response.status}`);
        // iframe sandbox sin permisos: el informe se ve, pero no ejecuta scripts ni navega la app.
        viewerUrl = URL.createObjectURL(new Blob([await response.text()], { type: 'text/html' }));
        if ($('viewer').hidden) return;
        body.replaceChildren(h('iframe', { src: viewerUrl, sandbox: '', title: title || 'Informe' }));
      } catch (e) {
        body.replaceChildren(h('p', { class: 'dim', text: 'No se pudo abrir el informe: ' + e.message }));
      }
    } else {
      const image = h('img', { src: src(url), alt: title });
      image.onclick = () => image.classList.toggle('zoom');  // toque = ampliar y desplazar
      body.append(image);
    }
  }

  const mediaKind = (file) => file.endsWith('.mp4') ? 'video' : file.endsWith('.html') ? 'informe' : 'imagen';
  const mediaUrl = (id) => '/media/' + encodeURIComponent(id);

  // ───────────────────────────── eventos ─────────────────────────────
  async function loadEvents() {
    let events;
    try { events = await api('/api/events'); } catch (e) { return; }
    const list = $('events');
    $('events-info').textContent = events.length ? `${events.length} eventos recientes` : 'Eventos del centinela';
    if (!events.length) {
      list.replaceChildren(h('li', { class: 'empty', text: 'Sin eventos. Activa el centinela en «Más».' }));
      return;
    }
    list.replaceChildren(...events.map((event) => {
      const title = `${event.tipo} · ${when(event.fecha)}`;
      const actions = [];
      if (event.video) {
        actions.push(h('button', {
          class: 'btn small-btn primary', type: 'button', text: '▶ Ver vídeo',
          onclick: () => openViewer({ kind: 'video', url: mediaUrl(event.video), title, caption: event.resumen }),
        }));
      } else if (event.video_error) {
        actions.push(h('span', { class: 'dim small', text: 'Vídeo no disponible' }));
      }
      const thumb = event.media_id
        ? h('button', {
            class: 'thumb', type: 'button', 'aria-label': 'Ver imagen del evento',
            onclick: () => openViewer({ kind: 'imagen', url: mediaUrl(event.media_id), title, caption: event.resumen }),
          }, h('img', { src: src(mediaUrl(event.media_id) + '?w=320'), alt: '', loading: 'lazy' }))
        : null;
      return h('li', { class: 'item' }, thumb, h('div', { class: 'body' },
        h('div', { class: 'head' }, h('span', { text: event.tipo }),
          event.relevante ? h('span', { class: 'badge red', text: 'RELEVANTE' }) : h('span', { class: 'badge', text: 'no relevante' })),
        h('span', { class: 'dim small', text: when(event.fecha) }),
        h('p', { class: 'small', text: event.resumen || '' }),
        actions.length ? h('div', { class: 'actions' }, actions) : null));
    }));
  }

  // ───────────────────────────── galería ─────────────────────────────
  const FILTERS = {
    todo: '', fotos: 'tipo=foto', alertas: 'tipo=alerta', clips: 'tipo=clip',
    misiones: 'tipo=mision&formato=jpg', informes: 'formato=html',
  };

  async function loadGallery() {
    let items;
    try { items = await api('/api/media?limite=60' + (FILTERS[state.filter] ? '&' + FILTERS[state.filter] : '')); } catch (e) { return; }
    $('gallery-empty').hidden = items.length > 0;
    $('gallery').replaceChildren(...items.map((item) => {
      const kind = mediaKind(item.archivo);
      const caption = [item.descripcion, (item.etiquetas || []).join(', ')].filter(Boolean).join(' · ');
      const open = () => openViewer({ kind, url: mediaUrl(item.id), title: `${item.tipo} · ${when(item.fecha)}`, caption });
      const inside = kind === 'imagen'
        ? h('img', { src: src(mediaUrl(item.id) + '?w=320'), alt: item.descripcion || item.tipo, loading: 'lazy' })
        : h('span', { class: 'glyph' }, h('b', { text: kind === 'video' ? '▶' : '📄' }),
            h('span', { text: (item.descripcion || (kind === 'video' ? 'Vídeo' : 'Informe')).slice(0, 40) }));
      return h('button', { class: 'tile', type: 'button', onclick: open, 'aria-label': `${item.tipo} ${when(item.fecha)}` },
        inside, h('span', { class: 'tag', text: `${item.tipo} · ${when(item.fecha)}` }));
    }));
  }

  for (const chip of $('filters').querySelectorAll('.chip')) {
    chip.onclick = () => {
      state.filter = chip.dataset.filter;
      for (const other of $('filters').querySelectorAll('.chip')) other.classList.toggle('on', other === chip);
      $('gallery').replaceChildren();
      loadGallery();
    };
  }

  // ───────────────────────────── casa ─────────────────────────────
  async function loadHome() {
    try { state.home = await api('/api/home'); } catch (e) { return; }
    const floors = state.home.plantas || [];
    if (!floors.some((f) => f.id === state.floor)) {
      const preferred = floors.find((f) => f.id === state.home.dron.planta) || floors.find((f) => f.plano) || floors[0];
      state.floor = preferred ? preferred.id : null;
    }
    renderHome();
  }

  function renderHome() {
    const home = state.home;
    const floors = home.plantas || [];
    $('floors').replaceChildren(...floors.map((floor) => h('button', {
      class: 'chip' + (floor.id === state.floor ? ' on' : ''), type: 'button', text: floor.nombre,
      onclick: () => { state.floor = floor.id; renderHome(); },
    })));
    const drone = home.dron || {};
    $('where').textContent = drone.estacion
      ? `Dron: última ubicación conocida en «${drone.estacion}»` + (drone.fecha ? ` (${when(drone.fecha)})` : '')
        + (drone.saltos ? ` + ${drone.saltos} salto(s): posición aproximada` : '')
      : 'Dron: ubicación desconocida (se anota al despegar desde una estación).';
    const floor = floors.find((f) => f.id === state.floor);
    if (!floor) {
      $('plan-box').hidden = true;
      $('plan-none').hidden = true;
      $('stations').replaceChildren(h('li', { class: 'empty', text: 'El mapa de la casa está vacío. Pídele a Claude que guarde estaciones.' }));
      return;
    }
    const planUrl = `/api/plan/${encodeURIComponent(floor.id)}?v=${encodeURIComponent(home.version || '')}`;
    $('plan-box').hidden = !floor.plano;
    $('plan-none').hidden = floor.plano;
    if (floor.plano) {
      const image = $('plan');
      if (image.dataset.url !== planUrl) { image.dataset.url = planUrl; image.src = src(planUrl); }
      image.onerror = () => { $('plan-box').hidden = true; $('plan-none').hidden = false; };
      $('plan-box').onclick = () => openViewer({ kind: 'imagen', url: planUrl, title: floor.nombre, caption: floor.notas || 'Toca la imagen para ampliarla.' });
    }
    const stations = floor.estaciones || [];
    $('stations').replaceChildren(...(stations.length ? stations.map((station) => {
      const last = station.ultima_observacion;
      return h('li', { class: 'item' }, h('div', { class: 'body' },
        h('div', { class: 'head' }, h('span', { text: station.nombre }),
          station.dron_aqui ? h('span', { class: 'badge blue', text: 'DRON AQUÍ' }) : null,
          station.exterior ? h('span', { class: 'badge', text: 'exterior' }) : null,
          station.en_plano ? null : h('span', { class: 'badge', text: 'sin colocar en el plano' })),
        station.descripcion ? h('p', { class: 'dim small', text: station.descripcion }) : null,
        last ? h('p', { class: 'small', text: `${when(last.fecha)} — ${last.texto}` })
             : h('p', { class: 'dim small', text: 'Sin observaciones todavía.' })));
    }) : [h('li', { class: 'empty', text: 'Esta planta no tiene estaciones.' })]));
  }

  // ───────────────────────────── más: centinela, agenda, sistema ─────────────────────────────
  function renderSentinel(sentinel) {
    const stats = sentinel.estadisticas || {};
    const config = sentinel.config;
    $('sstate').textContent = `${sentinel.estado || '–'}${sentinel.detalle ? ' · ' + sentinel.detalle : ''} · ${stats.eventos || 0} eventos`
      + (config && sentinel.estado !== 'parado' ? ` · cada ${config.intervalo_s} s${config.horario ? ', ' + config.horario : ''}` : '');
    if (config && !state.sentinelFilled) {  // una vez: no pisar lo que el usuario está escribiendo
      state.sentinelFilled = true;
      $('interval').value = config.intervalo_s;
      $('sens').value = config.sensibilidad;
      $('sens-value').textContent = config.sensibilidad;
      $('window').value = config.horario || '';
    }
  }
  $('sens').oninput = () => { $('sens-value').textContent = $('sens').value; };

  $('sstart').onclick = async () => {
    try {
      await api('/api/sentinel', {
        accion: 'iniciar', intervalo_s: Number($('interval').value), sensibilidad: Number($('sens').value),
        horario: $('window').value.trim() || null,
      });
      toast('Centinela activado');
    } catch (e) { if (!(e instanceof AuthError)) toast(e.message, true); }
    refreshStatus();
  };
  $('sstop').onclick = async () => {
    try { await api('/api/sentinel', { accion: 'parar' }); toast('Centinela parado'); }
    catch (e) { if (!(e instanceof AuthError)) toast(e.message, true); }
    refreshStatus();
  };

  async function agendaAction(body, okText) {
    try {
      const result = await api('/api/agenda', body);
      if (body.accion === 'ejecutar') {
        const detail = result.error || result.respuesta || result.resumen || result.aviso || '';
        toast((result.ok ? 'Tarea ejecutada' : 'La tarea no se completó') + (detail ? ': ' + detail : ''), !result.ok, 6000);
      } else {
        toast(okText);
      }
    } catch (e) { if (!(e instanceof AuthError)) toast(e.message, true, 5000); }
    loadAgenda();
  }

  async function loadAgenda() {
    if (state.role !== 'operador') return;
    let tasks;
    try { tasks = await api('/api/agenda', { accion: 'listar' }); } catch (e) { return; }
    if (!tasks.length) {
      $('agenda').replaceChildren(h('li', { class: 'empty', text: 'No hay tareas programadas.' }));
      return;
    }
    $('agenda').replaceChildren(...tasks.map((task) => {
      const days = Array.isArray(task.dias) ? task.dias.join(', ') : task.dias;
      const last = task.ultimo_resultado;
      const detail = task.descripcion || Object.entries(task.parametros || {}).map(([k, v]) => `${k}: ${v}`).join(' · ');
      return h('li', { class: 'item' }, h('div', { class: 'body' },
        h('div', { class: 'head' }, h('span', { text: `${task.hora} · ${task.tipo}` }),
          task.activa ? h('span', { class: 'badge green', text: 'activa' }) : h('span', { class: 'badge amber', text: 'en pausa' })),
        h('span', { class: 'dim small', text: days }),
        detail ? h('p', { class: 'small', text: detail }) : null,
        task.ultima ? h('p', { class: 'dim small', text: `Última: ${when(task.ultima)}` + (last ? (last.ok ? ' · bien' : ` · ${last.error || 'con error'}`) : '') }) : null,
        h('div', { class: 'actions' },
          h('button', {
            class: 'btn small-btn', type: 'button', text: task.activa ? 'Pausar' : 'Activar',
            onclick: () => agendaAction({ accion: task.activa ? 'desactivar' : 'activar', id: task.id }, task.activa ? 'Tarea en pausa' : 'Tarea activada'),
          }),
          h('button', {
            class: 'btn small-btn', type: 'button', text: 'Ejecutar ahora',
            onclick: (event) => { event.currentTarget.disabled = true; toast('Ejecutando…'); agendaAction({ accion: 'ejecutar', id: task.id }); },
          }),
          h('button', {
            class: 'btn small-btn', type: 'button', text: 'Borrar',
            onclick: async () => {
              const sure = await confirmSheet({ title: '¿Borrar esta tarea?', text: `${task.hora} · ${task.tipo}`, ok: 'Borrar', danger: true });
              if (sure) agendaAction({ accion: 'borrar', id: task.id }, 'Tarea borrada');
            },
          }))));
    }));
  }

  function renderSystem() {
    const status = state.status || {};
    const drone = status.dron || {};
    const installed = window.matchMedia('(display-mode: standalone)').matches || navigator.standalone === true;
    const rows = [
      ['Rol', state.role === 'operador' ? 'Operador (control completo, sin despegue)' : state.role === 'observador' ? 'Observador (ver y aterrizar)' : '–'],
      ['Dron', drone.error ? drone.error : drone.conectado ? (drone.simulado ? 'Conectado (simulador)' : 'Conectado') : 'Desconectado'],
      ['Estado', drone.estado || '–'],
      ['Centinela', (status.centinela || {}).estado || '–'],
      ['Viendo el directo', String(status.espectadores ?? '–')],
      ['Avisos', (status.avisos || []).length ? status.avisos.join(', ') : 'sin canales configurados'],
      ['Hora del hub', status.hora || '–'],
      ['App instalada', installed ? 'Sí' : 'No (Compartir → Añadir a pantalla de inicio)'],
      ['Arranque rápido', state.sw],
      ['Imágenes y vídeo', state.cookie ? 'Cookie de sesión (sin token en las URLs)' : 'Token en la URL (el navegador no aceptó la cookie)'],
    ];
    $('system').replaceChildren(...rows.flatMap(([key, value]) => [h('dt', { text: key }), h('dd', { text: value })]));
  }

  $('notify').onclick = async () => {
    try {
      const result = await api('/api/notify-test', { texto: 'Prueba desde la app del dron', con_imagen: false });
      toast(result.aviso || Object.entries(result).map(([k, v]) => `${k}: ${v}`).join(' · ') || 'Aviso enviado', Boolean(result.aviso), 6000);
    } catch (e) { if (!(e instanceof AuthError)) toast(e.message, true, 5000); }
  };

  // ───────────────────────────── pestañas y refresco ─────────────────────────────
  const loaders = { eventos: loadEvents, galeria: loadGallery, casa: loadHome, mas: () => { renderSystem(); loadAgenda(); } };

  function enterTab(name) {
    state.tab = name;
    document.body.dataset.tab = name;
    $('title').textContent = TITLES[name];
    for (const section of document.querySelectorAll('.tab')) section.hidden = section.id !== 'tab-' + name;
    for (const button of document.querySelectorAll('.tabs button')) {
      const on = button.dataset.tab === name;
      button.classList.toggle('on', on);
      if (on) button.setAttribute('aria-current', 'page'); else button.removeAttribute('aria-current');
    }
    $('main').scrollTop = 0;
    syncLive();
    if (state.token && loaders[name]) loaders[name]();
  }
  for (const button of document.querySelectorAll('.tabs button')) button.onclick = () => enterTab(button.dataset.tab);
  for (const button of document.querySelectorAll('[data-refresh]')) {
    button.onclick = () => (button.dataset.refresh === 'agenda' ? loadAgenda() : loadEvents());
  }

  // Estado cada 3 s y eventos cada 15 s, solo con la app visible y con sesión.
  async function tick(force = false) {
    if (document.hidden || !state.token || !$('login').hidden) return;
    state.ticks += 1;
    await refreshStatus();
    if (state.tab === 'eventos' && (force || state.ticks % 5 === 0)) loadEvents();
  }
  setInterval(tick, 3000);

  // ───────────────────────────── service worker ─────────────────────────────
  // Solo en contexto seguro (https o localhost). En http por la red local no existe y la app funciona igual.
  if ('serviceWorker' in navigator && window.isSecureContext) {
    navigator.serviceWorker.register('/sw.js')
      .then(() => { state.sw = 'Activo (service worker)'; })
      .catch(() => { state.sw = 'No se pudo registrar el service worker'; })
      .finally(() => { if (state.tab === 'mas') renderSystem(); });
  } else {
    state.sw = 'No disponible en http (hace falta https)';
  }

  // ───────────────────────────── arranque ─────────────────────────────
  state.token = store.get(TOKEN_KEY) || '';
  takeTokenFromUrl();
  syncLive();
  if (state.token) start();
  else showLogin();
})();
