"use client";

import { useEffect, useState } from "react";
import { AgentPanel } from "@/components/agent-panel";
import { ChatKitPanel } from "@/components/chatkit-panel";
import { fetchBootstrapState, parseSnapshot, type ThreadState } from "@/lib/api";

export default function Home() {
  const [initial, setInitial] = useState<ThreadState | null>(null);
  const [state, setState] = useState<ThreadState | null>(null);
  const [failed, setFailed] = useState(false);
  // Each subscription opens a fresh stream, including retries for the same thread.
  const [subscription, setSubscription] = useState<{ threadId: string } | null>(null);

  useEffect(() => {
    let mounted = true;
    fetchBootstrapState()
      .then((snapshot) => {
        if (!mounted) return;
        setSubscription({ threadId: snapshot.thread_id });
        setInitial(snapshot);
      })
      .catch(() => {
        if (mounted) setFailed(true);
      });
    return () => {
      mounted = false;
    };
  }, []);

  // Stop can end ChatKit's response before the server rolls back the turn.
  // Keep listening for the final snapshot independently of the chat response.
  useEffect(() => {
    if (!subscription) return;
    const { threadId } = subscription;
    const source = new EventSource(
      `/chatkit/state/stream?thread_id=${encodeURIComponent(threadId)}`,
    );
    source.onmessage = ({ data }) => {
      try {
        const snapshot = parseSnapshot(JSON.parse(data));
        if (snapshot.thread_id !== threadId) throw new Error("Conversation changed");
        setState(snapshot);
        setFailed(false);
      } catch {
        setFailed(true);
      }
    };
    source.onerror = () => setFailed(true);
    return () => {
      source.onmessage = null;
      source.onerror = null;
      source.close();
    };
  }, [subscription]);

  if (!initial) {
    return (
      <main className="grid h-screen place-items-center">
        {failed ? (
          <div role="alert">
            Couldn’t start the conversation. Check that the backend is running.{" "}
            <button type="button" className="underline" onClick={() => window.location.reload()}>
              Retry
            </button>
          </div>
        ) : (
          <p role="status">Starting chat…</p>
        )}
      </main>
    );
  }

  const current = state && state.thread_id === subscription?.threadId ? state : initial;
  return (
    <main className="flex h-screen gap-2 bg-gray-100 p-2">
      <AgentPanel
        agents={initial.agents}
        currentAgent={current.current_agent}
        events={current.events}
        guardrails={current.guardrails}
        context={current.context}
        onRetry={failed && subscription ? () => setSubscription({ ...subscription }) : undefined}
      />
      <ChatKitPanel
        initialThreadId={initial.thread_id}
        onThreadChange={(id) => {
          setState(null);
          setFailed(false);
          setSubscription(id ? { threadId: id } : null);
        }}
      />
    </main>
  );
}
