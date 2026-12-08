// MARK: - Numbers

const whole = new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 });

export const formatCount = (value: number) => whole.format(value);

export const formatMs = (ms: number | null | undefined) => (ms === null || ms === undefined ? "–" : `${whole.format(ms)} ms`);

/** Seconds to two places, cut and not rounded, so a wait under a limit never reads as at it. */
export const formatSeconds = (ms: number | null | undefined) => {
  if (ms === null || ms === undefined) return "–";
  const text = (Math.floor(ms / 10) / 100).toFixed(2).replace(/\.?0+$/, "");
  return `${text} s`;
};

/** A rate as a whole percent, never rounded up to 100% or down to 0% past a miss. */
export function formatRate(rate: number | null | undefined): string {
  if (rate === null || rate === undefined) return "–";
  const percent = Math.round(rate * 100);
  if (percent === 100 && rate < 1) return "99%";
  if (percent === 0 && rate > 0) return "1%";
  return `${percent}%`;
}

/** Bytes in the largest whole unit that fits, one decimal from MB up. */
export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${whole.format(bytes)} B`;
  if (bytes < 1024 ** 2) return `${whole.format(bytes / 1024)} KB`;
  if (bytes < 1024 ** 3) return `${(bytes / 1024 ** 2).toFixed(1)} MB`;
  return `${(bytes / 1024 ** 3).toFixed(1)} GB`;
}

export function formatDuration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined) return "–";
  const total = Math.round(seconds);
  return total < 60 ? `${total} s` : `${Math.floor(total / 60)} min ${total % 60} s`;
}

// MARK: - Dates (MM/DD/YY)

/** `2026-11-09` as `11/09/26`. */
export function formatDate(date: string): string {
  const [year = "", month, day] = date.split("-");
  return `${month}/${day}/${year.slice(2)}`;
}

/** `11/23 to 11/29/26`. */
export const formatWeek = (start: string, end: string) => `${formatDate(start).slice(0, 5)} to ${formatDate(end)}`;

/** An instant as `11/09/26 2:05 PM`, in the owner's zone or else the browser's. */
export function formatDateTime(instant: string | number, timeZone?: string | null): string {
  const parts = Object.fromEntries(
    new Intl.DateTimeFormat("en-US", {
      timeZone: timeZone ?? undefined,
      year: "2-digit",
      month: "2-digit",
      day: "2-digit",
      hour: "numeric",
      minute: "2-digit",
    })
      .formatToParts(new Date(instant))
      .map((part) => [part.type, part.value]),
  );
  return `${parts["month"]}/${parts["day"]}/${parts["year"]} ${parts["hour"]}:${parts["minute"]} ${parts["dayPeriod"]}`;
}

// MARK: - Names

/** `stall_rebuilds` as `Stall rebuilds`. */
export function words(key: string): string {
  const text = key.replaceAll("_", " ").replace(/\bms\b/, "(ms)");
  return text.charAt(0).toUpperCase() + text.slice(1);
}

const ROUTES: Record<string, string> = {
  cloudflare_tunnel: "Cloudflare Tunnel",
  tailscale_serve: "Tailscale",
  proxy: "Proxy",
  direct: "Direct",
  unknown: "Not recorded",
};

export const routeName = (route: string) => ROUTES[route] ?? route;

/** A filter value as the menus show it. */
export function filterLabel(name: string, value: string): string {
  if (name === "route") return routeName(value);
  return value === "unknown" ? "Not recorded" : value;
}

const FIXTURES: Record<string, { name: string; what: string }> = {
  "quiet-question": { name: "Quiet question", what: "One question in a quiet room" },
  "tool-question": { name: "Tool question", what: "\"What time is it?\", which needs a tool" },
  "barge-in": { name: "Barge-in", what: "A second question while WatchTalk is speaking" },
  "background-voices": { name: "Nearby voices", what: "A question while two people talk nearby" },
};

export const fixtureName = (fixture: string) => FIXTURES[fixture]?.name ?? fixture;
export const fixtureWhat = (fixture: string) => FIXTURES[fixture]?.what ?? "";

// Counters the Watch sends as true or false; MLflow keeps them as 1 and 0.
const YES_NO = new Set([
  "app_active_at_end", "engine_running", "player_playing", "net_cellular", "net_constrained", "net_expensive", "net_proxy",
]);

export function watchValue(key: string, value: number | string): string {
  if (typeof value === "string") return value;
  if (YES_NO.has(key)) return value ? "Yes" : "No";
  return new Intl.NumberFormat("en-US", { maximumFractionDigits: 2 }).format(value);
}
