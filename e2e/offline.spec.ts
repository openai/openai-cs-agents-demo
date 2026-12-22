import { expect, type Locator, type Page, test } from "@playwright/test";

interface Reply {
  streamed: string;
  completed: string;
}

interface OfflineWidget extends HTMLElement {
  options: { api: { url: string; fetch?: typeof fetch }; initialThread: string };
  sendUserMessage(input: { text: string; signal?: AbortSignal }): Promise<Reply>;
  controller: AbortController;
  turn: Promise<Reply | string>;
}

interface StreamEvent {
  type: string;
  update?: { type: string; delta: string };
  item?: { type: string; content: { text: string }[] };
}

// Stand in for the hosted widget. Keep the app's options, proxy, API, agent
// runner, tools, and React event handlers in the loop.
async function sendMessage(widget: Locator, text: string) {
  return widget.evaluate((element: OfflineWidget, text) => element.sendUserMessage({ text }), text);
}

test.beforeEach(async ({ page, baseURL }) => {
  await page.addInitScript(() => {
    customElements.define(
      "openai-chatkit",
      class extends HTMLElement {
        options?: OfflineWidget["options"];
        setOptions(options: OfflineWidget["options"]) {
          this.options = options;
        }
      },
    );
  });
  await page.route("**/*", (route) => {
    const url = new URL(route.request().url());
    if (url.origin === baseURL) return route.continue();
    if (url.href === "https://cdn.platform.openai.com/deployments/chatkit/chatkit.js") {
      return route.fulfill({ contentType: "application/javascript", body: "" });
    }
    return route.abort();
  });
});

async function startChat(page: Page) {
  await page.goto("/");
  const widget = page.locator("openai-chatkit");
  await expect
    .poll(() => widget.evaluate((el: OfflineWidget) => el.options?.initialThread))
    .toBeTruthy();
  await widget.evaluate((element: OfflineWidget) => {
    element.sendUserMessage = async ({ text, signal }) => {
      element.dispatchEvent(new CustomEvent("chatkit.response.start"));
      const { api, initialThread } = element.options;
      const request = api.fetch ?? window.fetch;
      const response = await request(api.url, {
        method: "POST",
        signal,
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
      if (!response.ok) throw new Error(`ChatKit returned ${response.status}`);
      const stream = await response.text();
      const events: StreamEvent[] = stream
        .split("\n")
        .filter((line) => line.startsWith("data:"))
        .map((line) => JSON.parse(line.slice(5)));
      let streamed = "";
      let completed = "";
      for (const event of events) {
        if (event.type === "client_effect") {
          element.dispatchEvent(new CustomEvent("chatkit.effect", { detail: event }));
        }
        if (event.update?.type === "assistant_message.content_part.text_delta") {
          streamed += event.update.delta;
        }
        if (event.type === "thread.item.done" && event.item?.type === "assistant_message") {
          completed += event.item.content.map((part) => part.text).join("");
        }
      }
      element.dispatchEvent(new CustomEvent("chatkit.response.end"));
      return { streamed, completed };
    };
    element.dispatchEvent(new CustomEvent("chatkit.ready"));
  });
  await expect(page.getByText("No runner events yet")).toBeVisible();
  return widget;
}

test("flight lookup and guardrail update the agent panel", async ({ page }) => {
  const widget = await startChat(page);
  await expect(page.getByText("Not checked")).toHaveCount(2);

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

test("seat selection submits a real change on the bootstrapped thread", async ({ page }) => {
  const turns: { type: string; params: { thread_id: string } }[] = [];
  let bootstraps = 0;
  page.on("request", (request) => {
    const { pathname } = new URL(request.url());
    if (pathname === "/chatkit/bootstrap") bootstraps++;
    if (pathname === "/chatkit") turns.push(request.postDataJSON());
  });
  const widget = await startChat(page);
  const id = await widget.evaluate((el: OfflineWidget) => el.options.initialThread);
  await sendMessage(widget, "My confirmation is LL0EZ6. Show me a seat map for flight FLT-123.");
  const map = page.getByRole("dialog", { name: "Choose a seat on FLT-123" });
  await expect(map.getByRole("button", { name: /^Seat / })).toHaveCount(136);
  await expect(map.getByRole("button", { name: "Seat 14B" })).toBeDisabled();
  await expect(map.getByRole("button", { name: "Seat 23A" })).toBeDisabled();
  await map.getByRole("button", { name: "Seat 15A" }).click();
  await expect(map).toHaveCount(0);
  await expect(page.getByText("update_seat", { exact: true })).toBeVisible();
  await expect(page.getByText("15A", { exact: true })).toBeVisible();
  expect(bootstraps).toBe(1);
  expect(turns.map((t) => t.type)).toEqual([
    "threads.add_user_message",
    "threads.add_user_message",
  ]);
  expect(turns.map((t) => t.params.thread_id)).toEqual([id, id]);
});

test("startup and runner failures expose retry actions", async ({ page }) => {
  await page.route("**/chatkit/bootstrap", (route) => route.fulfill({ status: 503 }), { times: 1 });
  await page.goto("/");
  await expect(page.getByRole("main").getByRole("alert")).toContainText("Couldn’t start");
  await expect(page.locator("openai-chatkit")).toHaveCount(0);
  await page.route("**/chatkit/state/stream?*", (route) => route.fulfill({ status: 503 }), {
    times: 1,
  });
  await page.getByRole("button", { name: "Retry" }).click();
  await expect(page.getByRole("main").getByRole("alert")).toContainText("Couldn’t refresh");
  await page.getByRole("button", { name: "Retry" }).click();
  await expect(page.getByRole("main").getByRole("alert")).toHaveCount(0);
});

test("the panel rolls back a stopped turn even when cleanup follows response.end", async ({
  page,
}) => {
  const widget = await startChat(page);
  await widget.evaluate((el: OfflineWidget) => {
    el.controller = new AbortController();
    el.turn = el
      .sendUserMessage({
        text: "Pause after checking FLT-123.",
        signal: el.controller.signal,
      })
      .catch((error) => error.name);
  });
  await expect(page.getByText("flight_status_tool", { exact: true })).toBeVisible();
  await widget.evaluate((el) => el.dispatchEvent(new CustomEvent("chatkit.response.end")));
  await expect(page.getByText("Triage Agent -> Flight Information Agent")).toBeVisible();
  const result = await widget.evaluate((el: OfflineWidget) => {
    el.controller.abort();
    return el.turn;
  });
  expect(result).toBe("AbortError");
  await expect(page.getByText("No runner events yet")).toBeVisible();
  await expect(page.getByText("Active", { exact: true }).locator("../..")).toContainText(
    "Triage Agent",
  );
});

test("a new chat clears failures and previous runner activity", async ({ page }) => {
  const widget = await startChat(page);
  await sendMessage(widget, "What is the status of FLT-123?");
  await expect(page.getByText("flight_status_tool", { exact: true })).toBeVisible();
  await widget.evaluate((el) => el.dispatchEvent(new CustomEvent("chatkit.error")));
  await expect(page.getByText("Chat was interrupted.", { exact: false })).toBeVisible();
  await widget.evaluate((el) =>
    el.dispatchEvent(
      new CustomEvent("chatkit.thread.change", {
        detail: { threadId: null },
      }),
    ),
  );
  await expect(page.getByText("No runner events yet")).toBeVisible();
  await expect(page.getByText("Chat was interrupted.", { exact: false })).toHaveCount(0);
  await expect(page.getByText("Not checked")).toHaveCount(2);
});
