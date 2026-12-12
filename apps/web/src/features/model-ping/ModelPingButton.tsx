// TEMPORARY: a button that checks the hosted model answers. Remove once the check is done.
import { useState } from "react";
import { modelPingApi, type ModelPing } from "./api";

type PingState =
  | { kind: "idle" }
  | { kind: "pending" }
  | { kind: "done"; result: ModelPing }
  | { kind: "error"; message: string };

export function ModelPingResult({ state }: { state: PingState }) {
  if (state.kind === "idle") return null;
  if (state.kind === "pending") {
    return <p role="status" className="mt-3 text-sm">Asking the model…</p>;
  }
  if (state.kind === "error") {
    return (
      <p role="alert" className="mt-3 text-sm text-red-700 dark:text-red-300">
        Request failed: {state.message}
      </p>
    );
  }
  const { result } = state;
  const time = result.duration_ms === null ? "–" : `${Math.round(result.duration_ms)} ms`;
  return (
    <dl
      role="status"
      className={`mt-3 grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm ${
        result.ok ? "text-emerald-800 dark:text-emerald-200" : "text-red-700 dark:text-red-300"
      }`}
    >
      <dt className="font-semibold">Result</dt>
      <dd>{result.ok ? "Connected" : "Not connected"}</dd>
      <dt className="font-semibold">Provider</dt>
      <dd>{result.provider}</dd>
      <dt className="font-semibold">Model</dt>
      <dd>{result.model ?? "–"}</dd>
      <dt className="font-semibold">Response time</dt>
      <dd>{time}</dd>
      {result.status_code !== null && (
        <>
          <dt className="font-semibold">HTTP status</dt>
          <dd>{result.status_code}</dd>
        </>
      )}
      {result.ok ? (
        <>
          <dt className="font-semibold">Reply</dt>
          <dd>{result.reply}</dd>
          <dt className="font-semibold">Tokens</dt>
          <dd>
            {result.input_tokens ?? "–"} in, {result.output_tokens ?? "–"} out
          </dd>
        </>
      ) : (
        <>
          <dt className="font-semibold">Error</dt>
          <dd>{result.error}</dd>
        </>
      )}
    </dl>
  );
}

export function ModelPingButton({ api = modelPingApi }: { api?: { ping(): Promise<ModelPing> } }) {
  const [state, setState] = useState<PingState>({ kind: "idle" });

  async function ping() {
    setState({ kind: "pending" });
    try {
      setState({ kind: "done", result: await api.ping() });
    } catch (error) {
      setState({ kind: "error", message: error instanceof Error ? error.message : String(error) });
    }
  }

  return (
    <section
      aria-label="Model connection test"
      className="mt-10 rounded-xl border border-dashed border-stone-300 p-4 dark:border-white/15"
    >
      <button
        type="button"
        onClick={ping}
        disabled={state.kind === "pending"}
        className="rounded-full border border-emerald-700 px-4 py-2 text-sm font-semibold text-emerald-800 disabled:opacity-50 dark:border-emerald-300 dark:text-emerald-200"
      >
        Test DeepSeek
      </button>
      <ModelPingResult state={state} />
    </section>
  );
}

export type { PingState };
