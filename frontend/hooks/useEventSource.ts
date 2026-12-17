/**
 * Hook wrapper untuk EventSource dengan reconnection logic.
 */
"use client";

import { useEffect, useRef } from "react";

export interface UseEventSourceOptions<T = Record<string, unknown>> {
    url: string | null;
    enabled?: boolean;
    retryDelay?: number;
    onMessage?: (payload: T) => void;
    onError?: (error: unknown) => void;
}

// ponytail: native browser EventSource for GET SSE streams with cookie auth. Upgrade to fetch-event-source if custom auth headers are needed.
export function useEventSource<T = Record<string, unknown>>({
    url,
    enabled = true,
    retryDelay = 3000,
    onMessage,
    onError,
}: UseEventSourceOptions<T>) {
    const onMessageRef = useRef(onMessage);
    const onErrorRef = useRef(onError);

    useEffect(() => {
        onMessageRef.current = onMessage;
        onErrorRef.current = onError;
    }, [onMessage, onError]);

    useEffect(() => {
        if (!enabled || !url || typeof window === "undefined") return;

        let es: EventSource | null = null;
        let retryTimeout: NodeJS.Timeout | null = null;
        let isClosed = false;

        function connect() {
            if (isClosed || !url) return;
            try {
                es = new EventSource(url, { withCredentials: true });

                es.onmessage = (event) => {
                    try {
                        const payload = JSON.parse(event.data) as T;
                        onMessageRef.current?.(payload);
                    } catch {
                        // ignore heartbeat or non-json message
                    }
                };

                es.onerror = (err) => {
                    es?.close();
                    es = null;
                    onErrorRef.current?.(err);
                    if (!isClosed) {
                        retryTimeout = setTimeout(connect, retryDelay);
                    }
                };
            } catch (err) {
                onErrorRef.current?.(err);
                if (!isClosed) {
                    retryTimeout = setTimeout(connect, retryDelay);
                }
            }
        }

        connect();

        return () => {
            isClosed = true;
            if (retryTimeout) clearTimeout(retryTimeout);
            if (es) es.close();
        };
    }, [enabled, url, retryDelay]);
}
