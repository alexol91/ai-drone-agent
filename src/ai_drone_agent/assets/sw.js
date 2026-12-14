/* Service worker de la app del dron. Solo se registra en contexto seguro (https o localhost).
 *
 * Cachea ÚNICAMENTE el «cascarón» (HTML, JS, CSS, manifest e iconos) para que la app abra rápido.
 * Nada que lleve datos pasa por aquí: /api/, /media/, /frame.jpg y /stream.mjpg van siempre directos
 * a la red y jamás se guardan. El token tampoco: el cascarón se guarda bajo rutas fijas, sin query.
 */
const VERSION = '__VERSION__';  // el hub lo sustituye por un hash del cascarón: si cambia, caché nueva
const CACHE = 'dron-cascaron-' + VERSION;
const SHELL = ['/', '/app.js', '/app.css', '/manifest.webmanifest', '/icon-180.png', '/icon-192.png', '/icon-512.png'];
const NEVER = ['/api/', '/media/', '/frame.jpg', '/stream.mjpg', '/healthz'];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE)
      .then((cache) => cache.addAll(SHELL.map((path) => new Request(path, { cache: 'reload' }))))
      .then(() => self.skipWaiting()),
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((names) => Promise.all(names.filter((name) => name !== CACHE).map((name) => caches.delete(name))))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener('fetch', (event) => {
  const request = event.request;
  if (request.method !== 'GET') return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;
  if (NEVER.some((prefix) => url.pathname.startsWith(prefix))) return;  // siempre a la red, sin tocar
  if (!SHELL.includes(url.pathname)) return;
  // Caché primero y actualización en segundo plano. La clave es la ruta sin query: «/?t=…» nunca se guarda.
  event.respondWith(
    caches.open(CACHE).then(async (cache) => {
      const cached = await cache.match(url.pathname);
      const fresh = fetch(url.pathname, { cache: 'no-cache' })
        .then((response) => {
          if (response.ok) cache.put(url.pathname, response.clone());
          return response;
        })
        .catch(() => cached);
      if (cached) {
        event.waitUntil(fresh);
        return cached;
      }
      return fresh;
    }),
  );
});
