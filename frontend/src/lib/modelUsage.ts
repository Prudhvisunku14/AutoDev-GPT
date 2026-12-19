import type { RunEvent } from "./types";

export interface ModelRow {
  model: string;
  tier: number | null;
  requests: number;
  input: number;
  cached: number;
  output: number;
  cost: number;
}

const number = (value: unknown): number => (typeof value === "number" && Number.isFinite(value) ? value : 0);

/** One row per model, from the events a routed model request records. Runs on a single model record no model name and give none. */
export function modelUsage(events: RunEvent[]): { rows: ModelRow[]; retries: number } {
  const rows = new Map<string, ModelRow>();
  let retries = 0;
  for (const event of events) {
    if (event.type !== "llm.response" && event.type !== "coding.model_call" && event.type !== "llm.cut_off") continue;
    const p = event.payload;
    if (typeof p.model !== "string" || typeof p.provider !== "string") continue;
    const key = `${p.provider} ${p.model}`;
    const row = rows.get(key) ?? { model: key, tier: typeof p.tier === "number" ? p.tier : null, requests: 0, input: 0, cached: 0, output: 0, cost: 0 };
    row.requests += 1;
    row.input += number(p.input_tokens);
    row.cached += number(p.cached_input_tokens);
    row.output += number(p.output_tokens);
    row.cost += number(p.cost_usd);
    rows.set(key, row);
    if (Array.isArray(p.tried_first) && p.tried_first.length > 0) retries += 1;
  }
  return { rows: [...rows.values()].sort((a, b) => (a.tier ?? 9) - (b.tier ?? 9) || a.model.localeCompare(b.model)), retries };
}
