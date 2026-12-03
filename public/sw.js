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
