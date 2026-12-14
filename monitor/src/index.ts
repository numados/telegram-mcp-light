/**
 * Cloudflare Worker entrypoint for the Telegram Cloud Monitor.
 *
 * Exposes only POST /telegram/webhook guarded by Telegram's secret token
 * header and forwards validated updates to the singleton MonitorOwnerDO.
 */

import type { MonitorEnv } from "./types.js";

export { MonitorOwnerDO } from "./owner.js";

const MAX_WEBHOOK_BYTES = 65_536;
const WEBHOOK_SECRET_RE = /^[A-Za-z0-9_-]{32,256}$/;

function constantTimeEqual(a: string, b: string): boolean {
  const enc = new TextEncoder();
  const ab = enc.encode(a);
  const bb = enc.encode(b);
  if (ab.length !== bb.length) return false;
  let diff = 0;
  for (let i = 0; i < ab.length; i++) {
    diff |= ab[i]! ^ bb[i]!;
  }
  return diff === 0;
}

export default {
  async fetch(request: Request, env: MonitorEnv): Promise<Response> {
    const url = new URL(request.url);
    if (request.method !== "POST" || url.pathname !== "/telegram/webhook") {
      return new Response("Not found", { status: 404 });
    }

    const expectedSecret = (env.TELEGRAM_WEBHOOK_SECRET ?? "").trim();
    if (!WEBHOOK_SECRET_RE.test(expectedSecret)) {
      return new Response("Webhook secret misconfigured", { status: 500 });
    }
    const providedSecret =
      request.headers.get("X-Telegram-Bot-Api-Secret-Token") ?? "";
    if (!constantTimeEqual(providedSecret, expectedSecret)) {
      return new Response("Unauthorized", { status: 401 });
    }

    const rawBody = await request.text();
    if (rawBody.length > MAX_WEBHOOK_BYTES) {
      return new Response("Payload too large", { status: 413 });
    }

    let parsed: unknown;
    try {
      parsed = JSON.parse(rawBody);
    } catch {
      return new Response("Invalid JSON", { status: 400 });
    }
    if (
      !parsed ||
      typeof parsed !== "object" ||
      typeof (parsed as { update_id?: unknown }).update_id !== "number"
    ) {
      return new Response("Invalid Telegram update", { status: 400 });
    }

    const id = env.MONITOR_OWNER.idFromName("owner");
    const stub = env.MONITOR_OWNER.get(id);
    return stub.fetch("https://owner.internal/internal/webhook", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: rawBody,
    });
  },
};
