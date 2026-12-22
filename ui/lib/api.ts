export const sessionFetch: typeof fetch = (input, init) =>
  fetch(input, { ...init, credentials: "same-origin", cache: "no-store" });

// Fetch ChatKit thread state for the Agent panel
export async function fetchThreadState(threadId: string) {
  try {
    const res = await sessionFetch(`/chatkit/state?thread_id=${encodeURIComponent(threadId)}`);
    if (!res.ok) throw new Error(`State API error: ${res.status}`);
    return res.json();
  } catch (err) {
    console.error("Error fetching thread state:", err);
    return null;
  }
}

// React Strict Mode can start two requests before either cookie is set.
let bootstrap: ReturnType<typeof requestBootstrap> | undefined;

export function fetchBootstrapState() {
  return (bootstrap ??= requestBootstrap().finally(() => {
    bootstrap = undefined;
  }));
}

async function requestBootstrap() {
  try {
    const res = await sessionFetch(`/chatkit/bootstrap`);
    if (!res.ok) throw new Error(`Bootstrap API error: ${res.status}`);
    return res.json();
  } catch (err) {
    console.error("Error bootstrapping state:", err);
    return null;
  }
}
