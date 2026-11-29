"use client";

import { useEffect, useRef, useState } from "react";
import type { SseEvent } from "./types";

// The server names each SSE event by its kind, so every kind the UI cares about is registered by name.
const KINDS = [
  "appointment.booked", "appointment.created", "appointment.confirmed", "appointment.pending", "appointment.approved",
  "appointment.rejected", "appointment.cancelled", "appointment.expired", "appointment.rescheduled", "appointment.moved",
  "appointment.updated", "appointment.invalidated", "appointment.completed", "appointment.no_show",
  "card.opened", "card.resolved", "card.updated", "swap.committed", "eta.updated", "chat.message",
  "sim.race_start", "sim.outcome", "sim.summary", "sim.ended",
];

// NEXT_PUBLIC_SETUHAUL_LIVE=poll: for the AgentCore demo deployment, which cannot hold an event stream open.
const POLL = process.env.NEXT_PUBLIC_SETUHAUL_LIVE === "poll";
const POLL_MS = 4000;

/**
 * EventSource with reconnect and backoff. `paused` is true from the first failure until the stream opens again.
 * `onReconnect` fires after a stream that was down opens again, so the caller can refetch what it missed.
 */
export function useEvents(url: string | null, onEvent: (e: SseEvent) => void, onReconnect?: () => void) {
  const [paused, setPaused] = useState(false);
  const [lastHhmm, setLastHhmm] = useState<string | null>(null);
  const handler = useRef(onEvent);
  const reconnect = useRef(onReconnect);
  useEffect(() => {
    handler.current = onEvent;
    reconnect.current = onReconnect;
  });

  useEffect(() => {
    if (!url) return;
    if (POLL) {
      // No events arrive in this mode: ask the caller to refetch, and only while the tab is visible.
      const poll = setInterval(() => {
        if (!document.hidden) reconnect.current?.();
      }, POLL_MS);
      return () => clearInterval(poll);
    }
    let es: EventSource | null = null;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let attempt = 0;
    let stopped = false;
    let wasDown = false;

    const handle = (m: MessageEvent) => {
      try {
        const ev = JSON.parse(m.data as string) as SseEvent;
        if (ev.hhmm) setLastHhmm(ev.hhmm);
        handler.current(ev);
      } catch {
        /* a malformed frame must not take the page down */
      }
    };

    const open = () => {
      if (stopped) return;
      const source = new EventSource(url, { withCredentials: true });
      es = source;
      source.onopen = () => {
        attempt = 0;
        setPaused(false);
        if (wasDown) {
          wasDown = false;
          reconnect.current?.();
        }
      };
      source.onmessage = handle;
      KINDS.forEach((k) => source.addEventListener(k, handle));
      source.onerror = () => {
        source.close();
        es = null;
        wasDown = true;
        setPaused(true);
        const delay = Math.min(15000, 1000 * 2 ** attempt);
        attempt += 1;
        timer = setTimeout(open, delay);
      };
    };

    open();
    return () => {
      stopped = true;
      if (timer) clearTimeout(timer);
      es?.close();
    };
  }, [url]);

  return { paused, lastHhmm };
}
