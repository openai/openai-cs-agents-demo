"use client";
import { ChevronDown, ChevronRight } from "lucide-react";
import { useState } from "react";

interface PanelSectionProps {
  title: string;
  icon: React.ReactNode;
  children: React.ReactNode;
}

export function PanelSection({ title, icon, children }: PanelSectionProps) {
  const [show, setShow] = useState(true);

  return (
    <div className="mb-5">
      <h2 className="text-lg font-semibold mb-3 text-zinc-900">
        <button
          type="button"
          className="flex w-full items-center justify-between text-left"
          aria-expanded={show}
          onClick={() => setShow(!show)}
        >
          <span className="flex items-center">
            <span className="bg-blue-600/10 p-1.5 rounded-md mr-2 shadow-xs">{icon}</span>
            <span>{title}</span>
          </span>
          {show ? (
            <ChevronDown className="h-4 w-4 text-zinc-900" />
          ) : (
            <ChevronRight className="h-4 w-4 text-zinc-900" />
          )}
        </button>
      </h2>
      {show && children}
    </div>
  );
}
