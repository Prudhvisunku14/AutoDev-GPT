import { describe, expect, it } from "vitest";
import { modelUsage } from "./modelUsage";
import type { RunEvent } from "./types";

const event = (type: string, payload: Record<string, unknown>): RunEvent => ({ seq: 1, type, project_id: "p", run_id: "r", payload, ts: "2026-12-20T00:00:00Z" });

describe("modelUsage", () => {
  it("adds planning and coding requests per model, cheapest tier first, and counts fallbacks", () => {
    const { rows, retries } = modelUsage([
      event("coding.model_call", { provider: "openai", model: "terra", tier: 2, input_tokens: 100, output_tokens: 10, cost_usd: 0.01, tried_first: [{ model: "gemini:flash", error: "RATE_LIMIT" }] }),
      event("llm.response", { provider: "gemini", model: "lite", tier: 1, input_tokens: 50, cached_input_tokens: 20, output_tokens: 5, cost_usd: 0 }),
      event("llm.response", { provider: "gemini", model: "lite", tier: 1, input_tokens: 50, output_tokens: 5, cost_usd: 0 }),
    ]);
    expect(rows.map((r) => [r.model, r.requests, r.input, r.cached])).toEqual([["gemini lite", 2, 100, 20], ["openai terra", 1, 100, 0]]);
    expect(retries).toBe(1);
  });

  it("shows nothing for a run on a single model, which records no model name", () => {
    expect(modelUsage([event("llm.response", { input_tokens: 5, cost_usd: 0.1 }), event("run.paused", {})]).rows).toEqual([]);
  });
});
