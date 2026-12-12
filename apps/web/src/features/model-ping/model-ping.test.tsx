// TEMPORARY: tests for the "Test DeepSeek" button. Remove with it.
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { createModelPingApi, type ModelPing } from "./api";
import { ModelPingButton, ModelPingResult } from "./ModelPingButton";

const connected: ModelPing = {
  ok: true,
  provider: "deepseek",
  model: "deepseek-v4-flash",
  reply: "pong",
  duration_ms: 812.4,
  status_code: 200,
  input_tokens: 12,
  output_tokens: 1,
  error: null,
};

describe("model ping", () => {
  it("posts to the diagnostics endpoint", async () => {
    const calls: Array<[string, RequestInit | undefined]> = [];
    const api = createModelPingApi(async (input, init) => {
      calls.push([String(input), init]);
      return new Response(JSON.stringify(connected), { status: 200 });
    });

    await expect(api.ping()).resolves.toEqual(connected);
    expect(calls[0][0]).toMatch(/\/api\/diagnostics\/model-ping$/);
    expect(calls[0][1]?.method).toBe("POST");
  });

  it("renders the button", () => {
    const markup = renderToStaticMarkup(<ModelPingButton api={{ ping: async () => connected }} />);
    expect(markup).toContain("Test DeepSeek");
  });

  it("shows the reply, model and response time when connected", () => {
    const markup = renderToStaticMarkup(
      <ModelPingResult state={{ kind: "done", result: connected }} />,
    );
    expect(markup).toContain("Connected");
    expect(markup).toContain("deepseek-v4-flash");
    expect(markup).toContain("812 ms");
    expect(markup).toContain("pong");
    expect(markup).toContain("12 in, 1 out");
  });

  it("shows the exact error when not connected", () => {
    const markup = renderToStaticMarkup(
      <ModelPingResult
        state={{
          kind: "done",
          result: {
            ...connected,
            ok: false,
            reply: null,
            status_code: 401,
            input_tokens: null,
            output_tokens: null,
            error: "HTTP 401: Authentication Fails",
          },
        }}
      />,
    );
    expect(markup).toContain("Not connected");
    expect(markup).toContain("401");
    expect(markup).toContain("HTTP 401: Authentication Fails");
  });

  it("shows a request failure", () => {
    const markup = renderToStaticMarkup(
      <ModelPingResult state={{ kind: "error", message: "The request took too long." }} />,
    );
    expect(markup).toContain("Request failed: The request took too long.");
  });
});
