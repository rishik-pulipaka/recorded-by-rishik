"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { createQuote, type QuoteRequest, type QuoteResponse } from "@/lib/api";

const DEBOUNCE_MS = 450;
/** Treat quotes this close to expiry as expired so submit never races the TTL. */
const EXPIRY_MARGIN_MS = 5 * 60 * 1000;

export type QuoteState =
  | { status: "idle" }
  | { status: "loading"; key: string }
  | { status: "ready"; key: string; quote: QuoteResponse }
  | { status: "error"; key: string; message: string };

export function quoteKey(params: QuoteRequest | null): string | null {
  if (!params) return null;
  return JSON.stringify([
    params.shoot_type,
    params.package_id,
    [...params.addon_ids].sort(),
    params.date,
    params.location,
    params.group_size,
  ]);
}

export function isQuoteFresh(quote: QuoteResponse, nowMs = Date.now()): boolean {
  const until = new Date(quote.valid_until).getTime();
  return Number.isFinite(until) && until - EXPIRY_MARGIN_MS > nowMs;
}

/**
 * Debounced backend quote for the given params. Stale responses (params changed
 * while a request was in flight) are ignored. Returns the state, a retry
 * function, and `ensure`, which resolves a fresh quote for the *current* params
 * (reusing the cached one when it is still valid, otherwise creating one).
 */
export function useQuote(params: QuoteRequest | null) {
  const [state, setState] = useState<QuoteState>({ status: "idle" });
  const [attempt, setAttempt] = useState(0);
  const key = quoteKey(params);
  const paramsRef = useRef(params);
  paramsRef.current = params;
  const requestId = useRef(0);

  useEffect(() => {
    const current = paramsRef.current;
    const id = ++requestId.current;
    if (!current || !key) {
      setState({ status: "idle" });
      return;
    }
    setState({ status: "loading", key });
    const ctrl = new AbortController();
    const timer = setTimeout(async () => {
      try {
        const quote = await createQuote(current, ctrl.signal);
        if (requestId.current === id) setState({ status: "ready", key, quote });
      } catch (err) {
        if (ctrl.signal.aborted || requestId.current !== id) return;
        setState({
          status: "error",
          key,
          message: err instanceof Error ? err.message : "Couldn't load your quote.",
        });
      }
    }, DEBOUNCE_MS);
    return () => {
      clearTimeout(timer);
      ctrl.abort();
    };
  }, [key, attempt]);

  const retry = useCallback(() => setAttempt((n) => n + 1), []);

  const ensure = useCallback(
    async (wanted: QuoteRequest): Promise<QuoteResponse> => {
      const wantedKey = quoteKey(wanted);
      if (state.status === "ready" && state.key === wantedKey && isQuoteFresh(state.quote)) {
        return state.quote;
      }
      // Invalidate any in-flight debounced request so it can't overwrite this one.
      const id = ++requestId.current;
      const quote = await createQuote(wanted);
      if (requestId.current === id && wantedKey) {
        setState({ status: "ready", key: wantedKey, quote });
      }
      return quote;
    },
    [state]
  );

  // Only expose a result that matches the current params.
  const visible: QuoteState =
    state.status === "idle" || state.key === key ? state : key ? { status: "loading", key } : { status: "idle" };

  return { state: visible, retry, ensure };
}
