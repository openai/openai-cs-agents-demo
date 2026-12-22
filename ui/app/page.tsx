"use client";

import { useEffect, useRef, useState } from "react";
import { AgentPanel } from "@/components/agent-panel";
import { ChatKitPanel } from "@/components/chatkit-panel";
import { fetchBootstrapState, fetchThreadState, type ThreadState } from "@/lib/api";

export default function Home() {
  const [initial, setInitial] = useState<ThreadState | null>(null);
  const [state, setState] = useState<ThreadState | null>(null);
  const [failed, setFailed] = useState(false);
  const activeThread = useRef<string | null>(null);
  const request = useRef<AbortController | null>(null);

  useEffect(() => {
    let mounted = true;
    fetchBootstrapState().then((snapshot) => {
      if (!mounted) return;
      activeThread.current = snapshot.thread_id;
      setInitial(snapshot);
      setState(snapshot);
    }).catch(() => {
      if (mounted) setFailed(true);
    });
    return () => {
      mounted = false;
      request.current?.abort();
    };
  }, []);

  async function refresh(id = activeThread.current) {
    if (!id || id !== activeThread.current) return;
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    try {
      const next = await fetchThreadState(id, controller.signal);
      if (controller.signal.aborted) return;
      setState(next);
      setFailed(false);
    } catch {
      if (!controller.signal.aborted) setFailed(true);
    }
  }

  function changeThread(id: string | null) {
    if (id === activeThread.current) return;
    request.current?.abort();
    activeThread.current = id;
    setState(null);
    setFailed(false);
    void refresh(id);
  }

  if (!initial) {
    return (
      <main className="grid h-screen place-items-center">
        {failed ? (
          <div role="alert">
            Couldn’t start the conversation. Check that the backend is running.{" "}
            <button className="underline" onClick={() => window.location.reload()}>Retry</button>
          </div>
        ) : <p role="status">Starting chat…</p>}
      </main>
    );
  }

  return (
    <main className="flex h-screen gap-2 bg-gray-100 p-2">
      <AgentPanel
        agents={initial.agents}
        currentAgent={state?.current_agent ?? initial.current_agent}
        events={state?.events ?? []}
        guardrails={state?.guardrails ?? []}
        context={state?.context ?? initial.context}
        onRetry={failed ? () => void refresh() : undefined}
      />
      <ChatKitPanel
        initialThreadId={initial.thread_id}
        onThreadChange={changeThread}
        onRunnerUpdate={refresh}
        onResponseEnd={() => void refresh()}
      />
    </main>
  );
}
