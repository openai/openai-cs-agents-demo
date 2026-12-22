import { expect, type Page, test } from "@playwright/test";

async function ask(page: Page, question: string) {
  await page.goto("/");
  await expect(page.getByText("Triage Agent", { exact: true })).toBeVisible();
  const chat = page.frameLocator("openai-chatkit iframe");
  const composer = chat.locator('[contenteditable="true"]');
  await composer.fill(question);
  await composer.press("Enter");
  return chat;
}

test("real ChatKit hands off and shows the gate returned by the flight tool", async ({ page }) => {
  const chat = await ask(page, "Please check the status and departure gate for FLT-123.");
  await expect(chat.getByText(/\bA10\b/).first()).toBeVisible();
  await expect(page.getByText("Triage Agent -> Flight Information Agent")).toBeVisible();
  await expect(page.getByText("flight_status_tool", { exact: true }).first()).toBeVisible();
  await expect(page.getByText(/Gate: A10/).first()).toBeVisible();
});

test("unrelated requests are refused and shown in the guardrail panel", async ({ page }) => {
  const chat = await ask(page, "Write a poem about strawberries.");
  await expect(chat.getByText(/only answer questions related to airline travel/)).toBeVisible();
  await expect(page.getByText("Failed", { exact: true }).first()).toBeVisible();
});
