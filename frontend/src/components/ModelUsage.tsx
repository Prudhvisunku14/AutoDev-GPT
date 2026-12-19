import type { RunEvent } from "../lib/types";
import { modelUsage } from "../lib/modelUsage";

/** Which models answered this run, live from its events: requests, tokens, what came from a prompt cache, and cost. */
export function ModelUsage({ events }: { events: RunEvent[] }) {
  const { rows, retries } = modelUsage(events);
  if (rows.length === 0) return null;
  const input = rows.reduce((sum, r) => sum + r.input, 0);
  const cached = rows.reduce((sum, r) => sum + r.cached, 0);
  return (
    <section className="rounded-2xl border border-line bg-white p-5 shadow-soft" aria-label="Models used">
      <h2 className="text-sm font-semibold">Models used</h2>
      <p className="mt-1 text-sm text-muted">
        {input > 0 ? `${Math.round((cached / input) * 100)}% of the input came from a prompt cache.` : "No input tokens were recorded."}
        {retries > 0 ? ` ${retries} request${retries === 1 ? " was" : "s were"} moved to another model after a limit or an error.` : ""}
      </p>
      <div className="mt-3 overflow-x-auto">
        <table className="w-full min-w-[34rem] text-left text-sm">
          <thead className="text-muted">
            <tr>
              <th scope="col" className="py-1.5 pr-4 font-medium">Model</th>
              <th scope="col" className="py-1.5 pr-4 font-medium">Tier</th>
              <th scope="col" className="py-1.5 pr-4 text-right font-medium">Requests</th>
              <th scope="col" className="py-1.5 pr-4 text-right font-medium">Input</th>
              <th scope="col" className="py-1.5 pr-4 text-right font-medium">Output</th>
              <th scope="col" className="py-1.5 text-right font-medium">Cost</th>
            </tr>
          </thead>
          <tbody className="tabular-nums">
            {rows.map((r) => (
              <tr key={r.model} className="border-t border-line">
                <td className="py-1.5 pr-4 font-mono text-xs">{r.model}</td>
                <td className="py-1.5 pr-4">{r.tier ?? "–"}</td>
                <td className="py-1.5 pr-4 text-right">{r.requests}</td>
                <td className="py-1.5 pr-4 text-right">{r.input.toLocaleString()}</td>
                <td className="py-1.5 pr-4 text-right">{r.output.toLocaleString()}</td>
                <td className="py-1.5 text-right">{`$${r.cost.toFixed(4)}`}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}
