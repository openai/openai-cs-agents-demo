"use client";

import { useEffect, useRef } from "react";

export type SeatMapData = {
  thread_id: string;
  confirmation_number: string;
  flight_number: string;
  selected: string | null;
  cabins: { name: string; rows: number[]; letters: string }[];
  occupied: string[];
  exit_rows: number[];
};

export function isSeatMap(data?: Record<string, unknown>): data is SeatMapData {
  return (
    typeof data?.thread_id === "string" &&
    typeof data.confirmation_number === "string" &&
    typeof data.flight_number === "string" &&
    (typeof data.selected === "string" || data.selected === null) &&
    Array.isArray(data.occupied) &&
    Array.isArray(data.exit_rows) &&
    Array.isArray(data.cabins) &&
    data.cabins.every(
      (cabin) =>
        typeof cabin?.name === "string" &&
        typeof cabin.letters === "string" &&
        Array.isArray(cabin.rows) &&
        cabin.rows.every(Number.isInteger),
    )
  );
}

interface SeatMapProps {
  map: SeatMapData;
  onSelect: (seat: string) => void;
  onDismiss: () => void;
}

export function SeatMap({ map, onSelect, onDismiss }: SeatMapProps) {
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const el = dialog.current;
    if (!el) return;
    el.showModal();
    return () => el.close();
  }, []);

  return (
    <dialog
      ref={dialog}
      onCancel={onDismiss}
      aria-labelledby="seat-map-title"
      className="m-auto w-full max-w-sm rounded-xl shadow-xl backdrop:bg-black/40"
    >
      <div className="flex max-h-[85vh] flex-col">
        <header className="border-b p-4">
          <div className="flex items-center justify-between">
            <h3 id="seat-map-title" className="font-semibold">
              Choose a seat on {map.flight_number}
            </h3>
            <button type="button" className="text-sm text-blue-700 underline" onClick={onDismiss}>
              Close
            </button>
          </div>
          <p className="my-2 text-sm text-gray-700">
            Confirmation {map.confirmation_number}.{" "}
            {map.selected && `Current seat ${map.selected}. `}
            Choose an available seat to request a change.
          </p>
          <div className="flex gap-3 text-xs">
            <span className="rounded-sm bg-emerald-100 px-2 py-1">Available</span>
            <span className="rounded-sm bg-gray-200 px-2 py-1">Occupied</span>
            <span className="rounded-sm bg-yellow-100 px-2 py-1">Exit row</span>
          </div>
        </header>
        <div className="overflow-auto px-3 pb-4">
          {map.cabins.map(({ name, rows, letters }) => (
            <section key={name}>
              <h4 className="mb-2 mt-4 text-center text-sm font-semibold">{name}</h4>
              {rows.map((row) => (
                <div key={row} className="mb-1 flex items-center justify-center gap-1">
                  <span className="w-6 text-sm text-gray-600">{row}</span>
                  {Array.from(letters, (letter, index) => {
                    const seat = `${row}${letter}`;
                    const current = map.selected === seat;
                    const occupied = map.occupied.includes(seat);
                    const exit = map.exit_rows.includes(row);
                    const color = current
                      ? "bg-blue-700 text-white"
                      : occupied
                        ? "bg-gray-200 text-gray-500"
                        : exit
                          ? "bg-yellow-100 hover:bg-yellow-200"
                          : "bg-emerald-100 hover:bg-emerald-200";
                    return (
                      <button
                        type="button"
                        key={seat}
                        disabled={occupied || current}
                        aria-label={`Seat ${seat}`}
                        aria-current={current}
                        aria-description={occupied ? "Occupied" : exit ? "Exit row" : undefined}
                        onClick={() => onSelect(seat)}
                        className={`h-9 w-9 rounded-sm text-sm font-medium disabled:cursor-not-allowed ${color} ${index === letters.length / 2 ? "ml-4" : ""}`}
                      >
                        {letter}
                      </button>
                    );
                  })}
                </div>
              ))}
            </section>
          ))}
        </div>
      </div>
    </dialog>
  );
}
