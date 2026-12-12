// TEMPORARY: backs the "Test DeepSeek" button. Remove this folder once the check is done.
import { apiUrl } from "../../api-url";
import { createHttpClient } from "../../http";

export type ModelPing = {
  ok: boolean;
  provider: string;
  model: string | null;
  reply: string | null;
  duration_ms: number | null;
  status_code: number | null;
  input_tokens: number | null;
  output_tokens: number | null;
  error: string | null;
};

type Fetcher = typeof fetch;

export function createModelPingApi(fetcher: Fetcher = fetch) {
  const request = createHttpClient(fetcher, "ModelPingApiError");
  return {
    ping(): Promise<ModelPing> {
      return request<ModelPing>(apiUrl("/api/diagnostics/model-ping"), {
        method: "POST",
        timeoutMs: 45_000,
        fallbackMessage: "The model test could not be completed.",
      });
    },
  };
}

export const modelPingApi = createModelPingApi();
