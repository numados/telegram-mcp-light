/**
 * OpenAI-compatible AI provider clients (GLM & DeepSeek) wrapped in a strict
 * pre-request budget reservation gate. Never falls back from free to paid.
 */

import { BudgetLedger } from "./budget.js";
import type { BudgetConfig, ProviderName, TokenUsage } from "./types.js";

export interface ProviderTariff {
  provider: Exclude<ProviderName, "rules">;
  model: string;
  /** Conservative upper-bound USD per 1M input tokens (PEAK / cache miss). */
  inputUsdPerMillion: number;
  /** Conservative upper-bound USD per 1M output tokens (PEAK). */
  outputUsdPerMillion: number;
}

export const DEFAULT_TARIFFS: Record<Exclude<ProviderName, "rules">, ProviderTariff> = {
  glm: {
    provider: "glm",
    model: "glm-4.7-flash",
    inputUsdPerMillion: 0,
    outputUsdPerMillion: 0,
  },
  deepseek: {
    provider: "deepseek",
    model: "deepseek-flash",
    inputUsdPerMillion: 0.3,
    outputUsdPerMillion: 1.2,
  },
};

/** Explicit tariff allowlist: unknown models fail closed instead of inheriting $0. */
export const ALLOWED_MODEL_TARIFFS: Record<string, ProviderTariff> = {
  "glm:glm-4.7-flash": {
    provider: "glm",
    model: "glm-4.7-flash",
    inputUsdPerMillion: 0,
    outputUsdPerMillion: 0,
  },
  "glm:glm-4.5-flash": {
    provider: "glm",
    model: "glm-4.5-flash",
    inputUsdPerMillion: 0,
    outputUsdPerMillion: 0,
  },
  "deepseek:deepseek-flash": {
    provider: "deepseek",
    model: "deepseek-flash",
    inputUsdPerMillion: 0.3,
    outputUsdPerMillion: 1.2,
  },
};

export class UnknownModelTariffError extends Error {
  constructor(provider: string, model: string) {
    super(
      `Model '${model}' for provider '${provider}' has no approved tariff; refusing to assume $0 cost.`,
    );
    this.name = "UnknownModelTariffError";
  }
}

export function resolveModelTariff(
  provider: Exclude<ProviderName, "rules">,
  model: string,
): ProviderTariff {
  const key = `${provider}:${model.trim().toLowerCase()}`;
  const tariff = ALLOWED_MODEL_TARIFFS[key];
  if (!tariff) {
    throw new UnknownModelTariffError(provider, model);
  }
  return tariff;
}

export interface LlmRequest {
  systemPrompt: string;
  userPrompt: string;
  maxOutputTokens: number;
  timeoutMs?: number;
}

export interface LlmResponse {
  content: string;
  inputTokens: number;
  outputTokens: number;
  model: string;
}

export interface LlmClient {
  readonly tariff: ProviderTariff;
  completeJson(req: LlmRequest): Promise<LlmResponse>;
}

export class ProviderApiError extends Error {
  readonly status: number;
  readonly isTimeoutOrNetwork: boolean;

  constructor(status: number, message: string, isTimeoutOrNetwork = false) {
    super(message);
    this.name = "ProviderApiError";
    this.status = status;
    this.isTimeoutOrNetwork = isTimeoutOrNetwork;
  }
}

export function estimateCostUsd(
  tariff: ProviderTariff,
  inputTokens: number,
  outputTokens: number,
): number {
  return (
    (inputTokens * tariff.inputUsdPerMillion +
      outputTokens * tariff.outputUsdPerMillion) /
    1_000_000
  );
}

/** Conservative upper-bound token estimate (~1 token per 2 UTF-16 chars + safety margin). */
export function conservativeInputTokens(systemPrompt: string, userPrompt: string): number {
  return Math.ceil((systemPrompt.length + userPrompt.length) / 2) + 256;
}

export type ReasoningEffort = "none" | "low" | "high" | "max";

export class OpenAiCompatibleClient implements LlmClient {
  readonly tariff: ProviderTariff;
  private readonly endpointUrl: string;
  private readonly apiKey: string;
  private readonly reasoningEffort?: ReasoningEffort;
  private readonly fetchImpl: typeof fetch;

  constructor(options: {
    tariff: ProviderTariff;
    baseUrl: string;
    apiKey: string;
    reasoningEffort?: ReasoningEffort;
    fetchImpl?: typeof fetch;
  }) {
    const key = options.apiKey.trim();
    if (!key) {
      throw new Error(`API key is required for provider '${options.tariff.provider}'.`);
    }
    this.tariff = options.tariff;
    this.endpointUrl = `${options.baseUrl.replace(/\/+$/, "")}/chat/completions`;
    this.apiKey = key;
    this.reasoningEffort = options.reasoningEffort;
    this.fetchImpl = options.fetchImpl ?? ((input, init) => fetch(input, init));
  }

  async completeJson(req: LlmRequest): Promise<LlmResponse> {
    const payload: Record<string, unknown> = {
      model: this.tariff.model,
      max_tokens: req.maxOutputTokens,
      response_format: { type: "json_object" },
      messages: [
        { role: "system", content: req.systemPrompt },
        { role: "user", content: req.userPrompt },
      ],
    };
    if (this.reasoningEffort) {
      payload.reasoning_effort = this.reasoningEffort;
    } else {
      payload.temperature = 0.1;
    }

    let response: Response;
    try {
      response = await this.fetchImpl(this.endpointUrl, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${this.apiKey}`,
        },
        body: JSON.stringify(payload),
        signal: AbortSignal.timeout(req.timeoutMs ?? 25_000),
      });
    } catch (err) {
      const msg = err instanceof Error ? err.message : "Network or timeout error";
      throw new ProviderApiError(0, `Provider '${this.tariff.provider}' failed: ${msg}`, true);
    }

    if (!response.ok) {
      const body = await response.text().catch(() => "");
      throw new ProviderApiError(
        response.status,
        `Provider '${this.tariff.provider}' returned HTTP ${response.status}: ${body.slice(0, 160)}`,
        false,
      );
    }

    const parsed = (await response.json()) as {
      model?: string;
      choices?: Array<{ message?: { content?: string } }>;
      usage?: { prompt_tokens?: number; completion_tokens?: number };
    };
    const content = parsed.choices?.[0]?.message?.content;
    if (typeof content !== "string" || !content.trim()) {
      throw new ProviderApiError(502, `Provider '${this.tariff.provider}' returned empty content`);
    }
    return {
      content,
      inputTokens: parsed.usage?.prompt_tokens ?? conservativeInputTokens(req.systemPrompt, req.userPrompt),
      outputTokens: parsed.usage?.completion_tokens ?? Math.ceil(content.length / 2),
      model: parsed.model ?? this.tariff.model,
    };
  }
}

export function dateKeysUtc(nowMs: number): { dayKey: string; monthKey: string } {
  const iso = new Date(nowMs).toISOString();
  return {
    dayKey: iso.slice(0, 10),
    monthKey: iso.slice(0, 7),
  };
}

/**
 * Execute one AI completion guarded by pre-request budget reservation.
 * Never switches to another provider on failure or budget exhaustion.
 */
export async function callWithBudgetGate(params: {
  ledger: BudgetLedger;
  client: LlmClient;
  monitorId: string;
  budget: BudgetConfig;
  request: LlmRequest;
  nowMs: number;
}): Promise<{ content: string; usage: TokenUsage }> {
  const { dayKey, monthKey } = dateKeysUtc(params.nowMs);
  const estInput = conservativeInputTokens(
    params.request.systemPrompt,
    params.request.userPrompt,
  );
  const reserveUsd = estimateCostUsd(
    params.client.tariff,
    estInput,
    params.request.maxOutputTokens,
  );

  const reservationId = params.ledger.reserve({
    monitorId: params.monitorId,
    provider: params.client.tariff.provider,
    model: params.client.tariff.model,
    dayKey,
    monthKey,
    reserveUsd,
    dailyLimitUsd: params.budget.dailyUsd,
    monthlyLimitUsd: params.budget.monthlyUsd,
    nowMs: params.nowMs,
  });

  try {
    const res = await params.client.completeJson(params.request);
    const actualUsd = estimateCostUsd(
      params.client.tariff,
      res.inputTokens,
      res.outputTokens,
    );
    params.ledger.settle(reservationId, res.inputTokens, res.outputTokens, actualUsd);
    return {
      content: res.content,
      usage: {
        provider: params.client.tariff.provider,
        model: res.model,
        inputTokens: res.inputTokens,
        outputTokens: res.outputTokens,
        estimatedUsd: actualUsd,
      },
    };
  } catch (err) {
    if (err instanceof ProviderApiError && !err.isTimeoutOrNetwork && err.status >= 400 && err.status < 500) {
      // Definite client-side rejection (401/400/429) — no tokens consumed
      params.ledger.settle(reservationId, 0, 0, 0);
    } else {
      // Network timeout or 5xx — spend is unknown; keep conservative reservation
      params.ledger.markUnknown(reservationId);
    }
    throw err;
  }
}
