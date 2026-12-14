/**
 * HTTP client for Render's scoped POST /monitor/changes endpoint.
 */

import type {
  MonitorPageResponse,
  MonitorWireMessage,
  SourceMessage,
  SourceReader,
} from "../types.js";

export class SourceVersionMismatchError extends Error {
  readonly currentSourceVersion: string;

  constructor(alias: string, currentSourceVersion: string) {
    super(
      `Source '${alias}' version changed on server to '${currentSourceVersion}'.`,
    );
    this.name = "SourceVersionMismatchError";
    this.currentSourceVersion = currentSourceVersion;
  }
}

export class SourceFetchError extends Error {
  readonly status: number;

  constructor(status: number, detail: string) {
    super(`Monitor source request failed (${status}): ${detail}`);
    this.name = "SourceFetchError";
    this.status = status;
  }
}

export function normalizeWireMessage(
  alias: string,
  item: MonitorWireMessage,
): SourceMessage {
  return {
    source: alias,
    messageId: item.message_id,
    dateIso: item.date,
    text: item.text ?? "",
    topicId: item.topic_id ?? null,
    media: item.media,
    location: item.location,
    replyToMessageId: item.reply_to_message_id,
    reply: item.reply,
    link: item.link,
    truncated: item.truncated,
  };
}

export class TelegramMonitorReader implements SourceReader {
  private readonly baseUrl: string;
  private readonly endpointUrl: string;
  private readonly ackUrl: string;
  private readonly authToken: string;
  private readonly fetchImpl: typeof fetch;
  private readonly timeoutMs: number;

  constructor(options: {
    renderBaseUrl: string;
    authToken: string;
    fetchImpl?: typeof fetch;
    timeoutMs?: number;
  }) {
    if (!options.renderBaseUrl || !options.authToken) {
      throw new Error("Render URL and monitor reader token are required.");
    }
    this.baseUrl = options.renderBaseUrl.replace(/\/+$/, "");
    this.endpointUrl = `${this.baseUrl}/monitor/changes`;
    this.ackUrl = `${this.baseUrl}/monitor/ack`;
    this.authToken = options.authToken;
    this.fetchImpl = options.fetchImpl ?? ((input, init) => fetch(input, init));
    this.timeoutMs = options.timeoutMs ?? 25_000;
  }

  async ackRead(params: {
    alias: string;
    maxId: number;
    expectedSourceVersion?: string;
  }): Promise<void> {
    const body: Record<string, unknown> = {
      alias: params.alias,
      max_id: params.maxId,
    };
    if (params.expectedSourceVersion !== undefined) {
      body.expected_source_version = params.expectedSourceVersion;
    }
    const response = await this.fetchImpl(this.ackUrl, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${this.authToken}`,
      },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(this.timeoutMs),
    });
    if (!response.ok) {
      const errBody = await response.text().catch(() => "");
      throw new SourceFetchError(
        response.status,
        errBody.slice(0, 200) || response.statusText,
      );
    }
  }

  async readHead(alias: string): Promise<MonitorPageResponse> {
    return this.post({ alias, mode: "head" });
  }

  async readChanges(params: {
    alias: string;
    afterId: number;
    limit: number;
    expectedSourceVersion?: string;
    sinceIso?: string;
  }): Promise<MonitorPageResponse> {
    const payload: Record<string, unknown> = {
      alias: params.alias,
      mode: "changes",
      after_id: params.afterId,
      limit: params.limit,
    };
    if (params.expectedSourceVersion !== undefined) {
      payload.expected_source_version = params.expectedSourceVersion;
    }
    if (params.sinceIso !== undefined) {
      payload.since = params.sinceIso;
    }
    return this.post(payload);
  }

  private async post(
    body: Record<string, unknown>,
  ): Promise<MonitorPageResponse> {
    const response = await this.fetchImpl(this.endpointUrl, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${this.authToken}`,
      },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(this.timeoutMs),
    });

    if (response.status === 409) {
      const data = (await response.json().catch(() => ({}))) as {
        current_source_version?: string;
      };
      throw new SourceVersionMismatchError(
        String(body.alias ?? ""),
        data.current_source_version ?? "unknown",
      );
    }

    if (!response.ok) {
      const errBody = await response.text().catch(() => "");
      throw new SourceFetchError(
        response.status,
        errBody.slice(0, 200) || response.statusText,
      );
    }

    const parsed = (await response.json()) as Partial<MonitorPageResponse>;
    if (
      typeof parsed.alias !== "string" ||
      typeof parsed.source_version !== "string" ||
      !Array.isArray(parsed.items) ||
      typeof parsed.scanned_through !== "number" ||
      typeof parsed.has_more !== "boolean"
    ) {
      throw new SourceFetchError(502, "Malformed monitor changes payload");
    }

    return {
      alias: parsed.alias,
      source_version: parsed.source_version,
      mode: parsed.mode === "head" ? "head" : "changes",
      items: parsed.items,
      scanned_through: parsed.scanned_through,
      has_more: parsed.has_more,
      skipped_count: typeof parsed.skipped_count === "number" ? parsed.skipped_count : 0,
    };
  }
}
