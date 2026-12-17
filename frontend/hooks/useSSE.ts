/**
 * Hook untuk Server-Sent Events connection real-time.
 */
"use client";

import { useCallback } from "react";
import { api } from "@/lib/api";
import { useEventSource } from "./useEventSource";

export interface DocumentStatsData {
    total: number;
    indexed: number;
    processing: number;
    failed: number;
}

export interface DocStatusData {
    id: number;
    document_name: string;
    status: string;
    size?: number;
    file_type?: string;
    is_ocr?: boolean;
}

interface UseSSEOptions {
    enabled?: boolean;
    onStats?: (stats: DocumentStatsData) => void;
    onDocStatus?: (doc: DocStatusData) => void;
    onError?: (error: unknown) => void;
}

interface DocumentSSEPayload {
    type?: "stats" | "doc_status";
    data?: DocumentStatsData | DocStatusData;
}

export function useDocumentSSE({
    enabled = true,
    onStats,
    onDocStatus,
    onError,
}: UseSSEOptions = {}) {
    const handleMessage = useCallback(
        (payload: DocumentSSEPayload) => {
            if (payload?.type === "stats" && onStats) {
                onStats(payload.data as DocumentStatsData);
            } else if (payload?.type === "doc_status" && onDocStatus) {
                onDocStatus(payload.data as DocStatusData);
            }
        },
        [onStats, onDocStatus]
    );

    useEventSource<DocumentSSEPayload>({
        url: enabled ? api.getEventSourceUrl("/documents/stream/") : null,
        enabled,
        retryDelay: 4000,
        onMessage: handleMessage,
        onError,
    });
}
