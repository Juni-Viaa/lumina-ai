/**
 * Hook untuk streaming query logs via SSE.
 */
"use client";

import { useCallback } from "react";
import { monitoringApi } from "@/lib/api";
import type { QueryLogItem } from "@/types/monitoring";
import { useEventSource } from "./useEventSource";

interface UseQueryLogsSSEOptions {
    enabled?: boolean;
    onNewLog?: (log: QueryLogItem) => void;
    onError?: (error: unknown) => void;
}

interface QueryLogSSEPayload {
    type?: string;
    data?: QueryLogItem;
}

export function useQueryLogsSSE({
    enabled = true,
    onNewLog,
    onError,
}: UseQueryLogsSSEOptions = {}) {
    const handleMessage = useCallback(
        (payload: QueryLogSSEPayload) => {
            if (payload?.type === "new_log" && payload.data && onNewLog) {
                onNewLog(payload.data);
            }
        },
        [onNewLog]
    );

    useEventSource<QueryLogSSEPayload>({
        url: enabled ? monitoringApi.getQueryLogsStreamUrl() : null,
        enabled,
        retryDelay: 3000,
        onMessage: handleMessage,
        onError,
    });
}
