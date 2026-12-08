import { buildPushPayload } from '@block65/webcrypto-web-push';
import { nextReminder } from './horario.js';

const ACTIONS = new Set(['subscribe', 'unsubscribe', 'schedule', 'enable', 'purge', 'rest', 'cancel-rest', 'coach-notice']);
const LATE_LIMIT = 120_000;
const REST_LATE_LIMIT = 20_000;

function validToken(sent, expected) {
  if (typeof expected !== 'string' || sent.length !== expected.length) return false;
  let difference = 0;
  for (let index = 0; index < sent.length; index += 1) difference |= sent.charCodeAt(index) ^ expected.charCodeAt(index);
  return difference === 0;
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const header = request.headers.get('Authorization') || '';
    if (!header.startsWith('Bearer ') || !validToken(header.slice(7), env.PUSH_GATEWAY_TOKEN)) {
      return new Response('Forbidden', { status: 403 });
    }
    const action = url.pathname.slice(1);
    if (request.method !== 'POST' || !ACTIONS.has(action)) return new Response('Not found', { status: 404 });
    let body;
    try { body = await request.json(); } catch { return new Response('Invalid JSON', { status: 400 }); }
    if (!body || typeof body.account !== 'string' || !/^[a-zA-Z0-9_-]{1,64}$/.test(body.account)) {
      return new Response('Invalid account', { status: 400 });
    }
    const actor = env.ATHLETES.get(env.ATHLETES.idFromName(body.account));
    return actor.fetch('https://athlete.internal/' + action, { method: 'POST', body: JSON.stringify(body) });
  },
};

export class AthleteNotifications {
  constructor(context, env) {
    this.context = context;
    this.storage = context.storage;
    this.vapid = {
      subject: env.PUSH_VAPID_SUBJECT,
      publicKey: env.PUSH_VAPID_PUBLIC_KEY,
      privateKey: env.PUSH_VAPID_PRIVATE_KEY,
    };
  }

  async fetch(request) {
    return this.context.blockConcurrencyWhile(async () => {
      const action = new URL(request.url).pathname.slice(1);
      const data = await request.json();
      const state = await this.load();
      const now = Date.now();
      if (action === 'purge') {
        await this.storage.deleteAlarm();
        await this.storage.deleteAll();
        return Response.json({});
      }
      if (action === 'coach-notice') return this.coachNotice(state, data, now);
      if (action === 'subscribe') {
        if (state.disabled) return new Response('Disabled', { status: 409 });
        state.devices[data.device] = data.subscription;
        state.slots = data.slots;
        state.reminder = nextReminder(state.slots, now);
      } else if (action === 'unsubscribe') {
        delete state.devices[data.device];
        delete state.rest[data.device];
      } else if (action === 'schedule') {
        state.slots = data.slots;
        state.reminder = nextReminder(state.slots, now);
      } else if (action === 'enable') {
        state.disabled = !data.enabled;
        if (state.disabled) state.rest = {};
        state.reminder = nextReminder(state.slots, now);
      } else if (action === 'rest') {
        if (state.disabled || !state.devices[data.device]) return new Response('Subscription missing', { status: 404 });
        const deadline = Number.isSafeInteger(data.ends_at) ? data.ends_at : now + data.delay;
        if (!Number.isSafeInteger(deadline) || deadline > now + 121_000 || deadline <= now - REST_LATE_LIMIT) {
          return new Response('Invalid timer deadline', { status: 400 });
        }
        state.rest[data.device] = { id: data.timer, at: deadline };
      } else if (action === 'cancel-rest') {
        if (state.rest[data.device]?.id === data.timer) delete state.rest[data.device];
      }
      await this.save(state);
      return Response.json({});
    });
  }

  async load() {
    return (await this.storage.get('notifications')) || { devices: {}, slots: [], reminder: null, rest: {}, disabled: false };
  }

  async save(state) {
    const hasDevices = Object.keys(state.devices).length > 0;
    const deadlines = Object.values(state.rest).map(timer => timer.at);
    if (state.reminder) deadlines.push(state.reminder.at);
    const next = Math.min(...deadlines);
    await this.storage.put('notifications', state);
    if (hasDevices && !state.disabled && Number.isFinite(next)) await this.storage.setAlarm(Math.max(Date.now(), next));
    else await this.storage.deleteAlarm();
  }

  async coachNotice(state, data, now) {
    if (typeof data.request !== 'string' || !/^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/.test(data.request)
        || typeof data.title !== 'string' || !data.title.trim() || data.title.length > 100
        || typeof data.body !== 'string' || !data.body.trim() || data.body.length > 1000) {
      return new Response('Invalid notice', { status: 400 });
    }
    const history = (await this.storage.get('coachNotices') || []).filter(notice => now - notice.at < 86_400_000);
    const previous = history.find(notice => notice.id === data.request);
    if (previous) return Response.json(previous.result);
    const devices = state.disabled ? [] : Object.keys(state.devices);
    if (!devices.length) return Response.json({ devices: 0, accepted: 0, uncertain: false });

    const notice = { id: data.request, at: now, result: { devices: devices.length, accepted: 0, uncertain: true } };
    const updated = [...history.slice(-99), notice];
    // Reserve the operation before contacting push providers so a timeout can't resend it.
    await this.storage.put('coachNotices', updated);
    const message = { title: data.title, body: data.body, tag: 'coach-' + data.request };
    const deliveries = await Promise.all(devices.map(device => this.notify(state, device, message)));
    notice.result = { devices: devices.length, accepted: deliveries.filter(Boolean).length, uncertain: false };
    await this.save(state);
    await this.storage.put('coachNotices', updated);
    return Response.json(notice.result);
  }

  async notify(state, device, message) {
    const subscription = state.devices[device];
    if (!subscription) return false;
    const isRest = message.tag.startsWith('descanso-');
    try {
      const payload = await buildPushPayload(
        { data: JSON.stringify(message), options: { ttl: isRest ? 20 : message.tag.startsWith('coach-') ? 3600 : 60, urgency: 'high' } },
        subscription,
        this.vapid,
      );
      const response = await fetch(subscription.endpoint, {
        ...payload, redirect: 'manual', signal: AbortSignal.timeout(7000),
      });
      if (response.ok) {
        if (isRest) console.info('Rest push accepted', response.status);
        return true;
      }
      if (response.status === 404 || response.status === 410) {
        delete state.devices[device];
        delete state.rest[device];
      }
      const detail = await response.json().catch(() => null);
      const reason = typeof detail?.reason === 'string' && /^[a-zA-Z]{1,48}$/.test(detail.reason) ? detail.reason : '';
      console.warn('Push rejected', response.status, reason);
    } catch (error) {
      console.warn('Push delivery failed', error.name);
    }
    return false;
  }

  async alarm() {
    await this.context.blockConcurrencyWhile(async () => {
      const state = await this.load();
      const now = Date.now();
      if (state.disabled || !Object.keys(state.devices).length) {
        await this.save(state);
        return;
      }

      const outgoing = [];
      if (state.reminder && state.reminder.at <= now) {
        if (now - state.reminder.at < LATE_LIMIT) {
          for (const entry of state.reminder.entries) {
            const message = {
              title: entry.minutes === 15 ? '¡En 15 minutos entrenamos!' : '¡Te espero en 10 minutos!',
              body: entry.minutes === 15
                ? `Ponte a punto, que a las ${entry.label} empezamos. ¡Te espero! 💪`
                : `Espero que ya estés de camino. Yo ya estoy listo para nuestro entreno de las ${entry.label}. 💪`,
              tag: `entreno-${entry.start}-${entry.minutes}`,
            };
            for (const device of Object.keys(state.devices)) outgoing.push({ device, message });
          }
        }
        state.reminder = nextReminder(state.slots, now);
      }

      for (const [device, timer] of Object.entries(state.rest)) {
        if (timer.at > now) continue;
        if (now - timer.at < REST_LATE_LIMIT) {
          outgoing.push({ device, message: {
            title: '¡Descanso terminado!',
            body: '¡Vamos con la siguiente serie!',
            tag: 'descanso-' + timer.id,
            deadline: timer.at,
          } });
        }
        delete state.rest[device];
      }
      // Save the next deadline before sending so a restarted alarm does not replay a notification.
      await this.save(state);
      await Promise.all(outgoing.map(({ device, message }) => this.notify(state, device, message)));
      if (outgoing.length) await this.save(state);
    });
  }
}
