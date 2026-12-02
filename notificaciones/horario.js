const madrid = new Intl.DateTimeFormat('en-GB', {
  timeZone: 'Europe/Madrid', year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
});
const MINUTE = 60_000;
const DAY = 24 * 60 * MINUTE;

function madridClock(epoch) {
  const values = Object.fromEntries(madrid.formatToParts(epoch).map(({ type, value }) => [type, Number(value)]));
  return values;
}

function occurrence(date, hour, minute) {
  const wall = Date.UTC(date.getUTCFullYear(), date.getUTCMonth(), date.getUTCDate(), hour, minute);
  // Madrid uses UTC+1 or UTC+2. Select the first occurrence of a repeated local time.
  for (const offset of [2, 1]) {
    const instant = wall - offset * 60 * MINUTE;
    const local = madridClock(instant);
    if (local.day === date.getUTCDate() && local.hour === hour && local.minute === minute) return instant;
  }
  return null;
}

export function nextReminder(slots, after) {
  const date = madridClock(after);
  const localMidnight = Date.UTC(date.year, date.month - 1, date.day);
  let next = null;
  for (let index = 0; index <= 8; index += 1) {
    const localDay = new Date(localMidnight + index * DAY);
    for (const slot of slots) {
      if (slot.weekday !== localDay.getUTCDay()) continue;
      const [hour, minute] = slot.start.split(':').map(Number);
      const start = occurrence(localDay, hour, minute);
      if (start === null) continue;
      for (const minutes of [15, 10]) {
        const at = start - minutes * MINUTE;
        if (at <= after || (next && at > next.at)) continue;
        const entry = { minutes, start, label: slot.start };
        if (next && at === next.at) next.entries.push(entry);
        else next = { at, entries: [entry] };
      }
    }
  }
  return next;
}
