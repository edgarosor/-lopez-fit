const startupCache = 'lopez-fit-startup-v2';
const appUrl = new URL(self.registration.scope);
const loadingUrl = new URL('cargando.html', appUrl);

self.addEventListener('install', event => {
  event.waitUntil((async () => {
    const loading = await fetch(loadingUrl, { cache: 'reload', credentials: 'omit' });
    if (!loading.ok || loading.headers.get('X-Lopez-Fit-Page') !== 'loading') {
      throw new Error('La pantalla de arranque aún no está disponible.');
    }
    const cache = await caches.open(startupCache);
    await cache.put(loadingUrl, loading);
    await self.skipWaiting();
  })());
});

self.addEventListener('activate', event => {
  event.waitUntil(Promise.all([caches.delete('lopez-fit-startup-v1'), self.clients.claim()]));
});

self.addEventListener('fetch', event => {
  const request = event.request;
  const url = new URL(request.url);
  if (request.method === 'GET' && request.mode === 'navigate' && url.origin === appUrl.origin && url.pathname === appUrl.pathname) {
    event.respondWith(openApp(request, url.searchParams.has('lf-listo')));
  }
});

async function openApp(request, readyRetry) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), readyRetry ? 8000 : 1400);
  try {
    const response = await fetch(request, { cache: 'no-store', signal: controller.signal });
    if (response.ok && response.headers.get('X-Lopez-Fit-Page') === 'app') return response;
  } catch {}
  finally { clearTimeout(timeout); }

  const cache = await caches.open(startupCache);
  return await cache.match(loadingUrl) || Response.error();
}

self.addEventListener('push', event => {
  let payload = {};
  try { payload = event.data?.json() || {}; } catch {}
  const isRest = typeof payload.tag === 'string' && payload.tag.startsWith('descanso-');
  event.waitUntil(self.registration.showNotification(payload.title || 'López Fit', {
    body: payload.body || '',
    icon: './icon-192.png',
    tag: payload.tag,
    ...(isRest && { silent: false, timestamp: payload.deadline }),
    data: { url: self.registration.scope },
  }));
});

self.addEventListener('notificationclick', event => {
  event.notification.close();
  event.waitUntil((async () => {
    const url = self.registration.scope;
    const windows = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    const window = windows.find(client => client.url.startsWith(url));
    if (window) return window.focus();
    return self.clients.openWindow(url);
  })());
});
