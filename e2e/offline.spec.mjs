import { expect, test } from "@playwright/test";

// Stand in for the hosted widget. Keep the app's options, proxy, API, agent
// runner, tools, and React event handlers in the loop.
async function sendMessage(widget, text) {
  return widget.evaluate(async (element, text) => {
    const { api, initialThread } = element.options;
    const request = api.fetch ?? window.fetch;
    const response = await request(api.url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        type: "threads.add_user_message",
        params: {
          thread_id: initialThread,
          input: {
            content: [{ type: "input_text", text }],
            attachments: [],
            inference_options: {},
          },
        },
      }),
    });
    if (!response.ok) throw new Error("ChatKit returned " + response.status);
    const stream = await response.text();
    element.dispatchEvent(new CustomEvent("chatkit.response.end"));
    const events = stream
      .split("\n")
      .filter((line) => line.startsWith("data:"))
      .map((line) => JSON.parse(line.slice(5)));
    const streamed = events
      .filter((event) => event.update?.type === "assistant_message.content_part.text_delta")
      .map((event) => event.update.delta)
      .join("");
    const completed = events
      .filter((event) => event.type === "thread.item.done" && event.item.type === "assistant_message")
      .flatMap((event) => event.item.content.map((part) => part.text))
      .join("");
    return { streamed, completed };
  }, text);
}

test("flight lookup and guardrail update the agent panel", async ({ page, baseURL }) => {
  await page.route("**/*", (route) => {
    const url = new URL(route.request().url());
    if (url.origin === baseURL) return route.continue();
    if (url.href === "https://cdn.platform.openai.com/deployments/chatkit/chatkit.js") {
      return route.fulfill({
        contentType: "application/javascript",
        body: `customElements.define("openai-chatkit", class extends HTMLElement {
          setOptions(options) { this.options = options; }
        });`,
      });
    }
    return route.abort();
  });
  await page.goto("/");
  const widget = page.locator("openai-chatkit");
  await expect.poll(() => widget.evaluate((el) => el.options?.initialThread)).toBeTruthy();
  await expect(page.getByText("No runner events yet")).toBeVisible();

  const status = await sendMessage(widget, "What is the status of FLT-123?");
  expect(status.streamed).toBe("Departing from A10.");
  expect(status.completed).toBe(status.streamed);
  await expect(page.getByText("Triage Agent -> Flight Information Agent")).toBeVisible();
  await expect(page.getByText("flight_status_tool", { exact: true })).toBeVisible();
  await expect(page.getByText(/Gate: A10/)).toBeVisible();

  const refusal = await sendMessage(widget, "Write a poem about strawberries.");
  expect(refusal.completed).toContain("only answer questions related to airline travel");
  expect(refusal.completed).not.toContain("This response must be blocked.");
  await expect(page.getByText("Failed", { exact: true })).toBeVisible();
});
