"use client";

import { ChatKit, useChatKit } from "@openai/chatkit-react";
import { sessionFetch } from "@/lib/api";
import Script from "next/script";
import { useEffect, useState } from "react";

type ChatKitPanelProps = {
  initialThreadId: string;
  onThreadChange: (threadId: string | null) => void;
  onResponseEnd: () => void;
  onRunnerUpdate: (threadId: string) => void;
};

const CHATKIT_DOMAIN_KEY =
  process.env.NEXT_PUBLIC_CHATKIT_DOMAIN_KEY ?? "domain_pk_localhost_dev";

const startScreen = {
  greeting: "Hi! I'm your airline assistant. How can I help today?",
  prompts: [
    { label: "Change my seat", prompt: "Can you move me to seat 14C?" },
    {
      label: "Flight status",
      prompt: "What's the status of flight FLT-123?",
    },
    {
      label: "Missed connection",
      prompt:
        "My flight from Paris to New York was delayed and I missed my connection to Austin. Also, my checked bag is missing and I need to spend the night in New York. Can you help me?",
    },
  ],
};

export function ChatKitPanel({
  initialThreadId,
  onThreadChange,
  onResponseEnd,
  onRunnerUpdate,
}: ChatKitPanelProps) {
  const [showWelcome, setShowWelcome] = useState(true);
  const [ready, setReady] = useState(false);
  const [error, setError] = useState(false);

  useEffect(() => {
    if (ready) return;
    const timer = window.setTimeout(() => setError(true), 15000);
    return () => window.clearTimeout(timer);
  }, [ready]);

  const chatkit = useChatKit({
    api: {
      url: "/chatkit",
      fetch: sessionFetch,
      domainKey: CHATKIT_DOMAIN_KEY,
    },
    composer: {
      placeholder: "Message...",
    },
    history: {
      enabled: false,
    },
    theme: {
      colorScheme: "light",
      radius: "round",
      density: "normal",
      color: {
        accent: {
          primary: "#2563eb",
          level: 1,
        },
      },
    },
    initialThread: initialThreadId,
    startScreen,
    threadItemActions: {
      feedback: false,
    },
    onReady: () => {
      setReady(true);
      setError(false);
    },
    onThreadChange: ({ threadId }) => {
      if (threadId !== initialThreadId) setShowWelcome(false);
      onThreadChange(threadId);
    },
    onResponseStart: () => {
      setShowWelcome(false);
      setError(false);
    },
    onResponseEnd,
    onError: () => {
      setError(true);
      onResponseEnd();
    },
    onEffect: ({ name, data }) => {
      if (
        (name === "runner_bind_thread" || name === "runner_state_update") &&
        typeof data?.thread_id === "string"
      ) {
        onRunnerUpdate(data.thread_id);
      }
    },
  });

  return (
    <div className="flex flex-col h-full flex-1 bg-white shadow-sm border border-gray-200 border-t-0 rounded-xl">
      <div className="bg-blue-600 text-white h-12 px-4 flex items-center rounded-t-xl">
        <h2 className="font-semibold text-sm sm:text-base lg:text-lg">
          Customer View
        </h2>
      </div>
      <Script
        src="https://cdn.platform.openai.com/deployments/chatkit/chatkit.js"
        onError={() => setError(true)}
      />
      {error ? (
        <div role="alert" className="p-3 text-sm text-red-800 bg-red-50">
          {ready ? "Chat was interrupted. Please try again." : "Couldn’t load ChatKit."}{" "}
          <button className="underline" onClick={() => window.location.reload()}>
            Start a new chat
          </button>
        </div>
      ) : !ready && <p role="status" className="p-3 text-sm">Loading chat…</p>}
      <div className="relative flex-1 overflow-hidden pb-1.5">
        {/* ChatKit only renders its own start screen for threads without an ID. */}
        {ready && showWelcome && !error && (
          <div className="absolute inset-x-4 bottom-24 max-h-[65%] overflow-auto z-10">
            <p className="text-2xl font-semibold mb-3">{startScreen.greeting}</p>
            {startScreen.prompts.map(({ label, prompt }) => (
              <button
                key={label}
                className="block py-3 text-gray-600 hover:underline"
                onClick={() => {
                  setShowWelcome(false);
                  chatkit.sendUserMessage({ text: prompt }).catch(() => setError(true));
                }}
              >
                {label}
              </button>
            ))}
          </div>
        )}
        <ChatKit
          control={chatkit.control}
          className="block h-full w-full"
          style={{ height: "100%", width: "100%" }}
        />
      </div>
    </div>
  );
}
