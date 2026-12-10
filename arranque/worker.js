import template from '../public/cargando.html';

const appUrl = 'https://lopez-fit.onrender.com/';
const loadingPage = template.replace('name="lopez-fit-destination" content="./"',
  `name="lopez-fit-destination" content="${appUrl}"`);

async function appReady(deadline) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), deadline);
  try {
    const response = await fetch(new URL('api/health', appUrl), {
      cache: 'no-store', redirect: 'error', signal: controller.signal,
      headers: { Accept: 'application/json' },
    });
    return response.ok && response.headers.get('content-type')?.includes('application/json')
      && (await response.json()).ready === true;
  } catch {
    return false;
  } finally {
    clearTimeout(timeout);
  }
}

export default {
  async fetch(request) {
    const path = new URL(request.url).pathname;
    const headers = { 'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff' };
    if (request.method !== 'GET') return new Response(null, { status: 405, headers });
    if (path === '/api/health') {
      const ready = Boolean(await appReady(7000));
      return Response.json({ ready }, { status: ready ? 200 : 503, headers });
    }
    if (path !== '/') return new Response(null, { status: 404, headers });
    if (await appReady(1400)) return new Response(null, { status: 302, headers: { ...headers, Location: appUrl } });
    return new Response(loadingPage, { headers: { ...headers, 'Content-Type': 'text/html; charset=utf-8' } });
  },
};
