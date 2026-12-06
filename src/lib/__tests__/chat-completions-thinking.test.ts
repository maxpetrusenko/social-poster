import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("server-only", () => ({}));

import { callChatCompletions } from "@/lib/chat-completions";

const base = { name: "t", apiKey: "k", model: "deepseek-flash", prompt: "p", jsonMode: true };

function mockFetch(body: object) {
  const fn = vi.fn(async () => new Response(JSON.stringify(body), { status: 200 }));
  vi.stubGlobal("fetch", fn);
  return fn;
}

describe("callChatCompletions thinking switch", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("sends thinking disabled to DeepSeek only", async () => {
    const ok = { choices: [{ message: { content: "{}" }, finish_reason: "stop" }] };
    let fn = mockFetch(ok);
    await callChatCompletions({ ...base, baseUrl: "https://api.deepseek.com", thinking: "disabled" });
    expect(JSON.parse((fn.mock.calls[0] as unknown as [string, { body: string }])[1].body).thinking).toEqual({ type: "disabled" });

    fn = mockFetch(ok);
    await callChatCompletions({ ...base, baseUrl: "https://api.other.example", thinking: "disabled" });
    expect(JSON.parse((fn.mock.calls[0] as unknown as [string, { body: string }])[1].body).thinking).toBeUndefined();

    fn = mockFetch(ok);
    await callChatCompletions({ ...base, baseUrl: "https://api.deepseek.com" });
    expect(JSON.parse((fn.mock.calls[0] as unknown as [string, { body: string }])[1].body).thinking).toBeUndefined();
  });

  it("names finish_reason when reasoning ate the budget and content is empty", async () => {
    mockFetch({ choices: [{ message: { content: "", reasoning_content: "long" }, finish_reason: "length" }] });
    await expect(callChatCompletions({ ...base, baseUrl: "https://api.deepseek.com" })).rejects.toThrow(/finish_reason=length/);
  });
});
