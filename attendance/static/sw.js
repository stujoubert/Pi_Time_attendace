// Service worker - network first, no HTML caching
// This ensures CSS/HTML changes always take effect immediately
const CACHE = 'attendance-v5';
const STATIC_ASSETS = [
  '/static/icon-192.png',
  '/static/icon-512.png',
];

self.addEventListener('install', e => {
  e.waitUntil(
    caches.open(CACHE)
      .then(c => c.addAll(STATIC_ASSETS))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', e => {
  // Delete ALL old caches
  e.waitUntil(
    caches.keys()
      .then(keys => Promise.all(keys.map(k => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', e => {
  const url = new URL(e.request.url);

  // Only ever touch same-origin GET requests. Cross-origin resources (Leaflet
  // from cdnjs, Bootstrap from jsdelivr, Google Fonts, OpenStreetMap tiles)
  // must be loaded by the browser directly: a fetch() issued from inside the
  // worker is evaluated against the page's connect-src CSP rather than
  // script-src/style-src/img-src, which would CSP-block the map's assets.
  if (url.origin !== self.location.origin || e.request.method !== 'GET') {
    return;  // don't call respondWith -> native browser handling
  }

  // Never cache HTML pages - always fetch fresh
  if (e.request.headers.get('accept')?.includes('text/html') ||
      url.pathname.endsWith('.html') ||
      url.pathname === '/' ||
      !url.pathname.includes('.')) {
    e.respondWith(fetch(e.request));
    return;
  }

  // Cache only static assets (icons, etc)
  if (url.pathname.startsWith('/static/')) {
    e.respondWith(
      caches.match(e.request).then(cached => cached || fetch(e.request))
    );
    return;
  }

  // Everything else - network only
  e.respondWith(fetch(e.request));
});

// ── Web Push: show shift-reminder notifications ─────────────────────────────
self.addEventListener('push', e => {
  let data = {};
  try { data = e.data ? e.data.json() : {}; } catch (err) { data = {}; }
  const title = data.title || 'Recordatorio';
  const options = {
    body: data.body || '',
    icon: '/static/icon-192.png',
    badge: '/static/icon-192.png',
    tag: data.tag || 'reminder',
    renotify: true,
    data: { url: data.url || '/gps/checkin' }
  };
  e.waitUntil(self.registration.showNotification(title, options));
});

self.addEventListener('notificationclick', e => {
  e.notification.close();
  const target = (e.notification.data && e.notification.data.url) || '/gps/checkin';
  e.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(cls => {
      for (const c of cls) {
        if ('focus' in c) { c.navigate(target); return c.focus(); }
      }
      return self.clients.openWindow(target);
    })
  );
});
