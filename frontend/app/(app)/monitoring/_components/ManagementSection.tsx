"use client";

import { useState } from "react";
import { monitoringApi } from "@/lib/api";
import { GlassCard } from "@/components/ui/GlassCard";
import { GlassButton } from "@/components/ui/GlassButton";
import { useToast } from "@/components/ui/Toast";
import type { QueryLogItem } from "@/types/monitoring";

interface ManagementSectionProps {
    logs: QueryLogItem[];
    onDeleteLog?: (logId: number) => void;
    onBulkDelete?: (count: number) => void;
}

export function ManagementSection({ logs, onDeleteLog, onBulkDelete }: ManagementSectionProps) {
    const toast = useToast();
    const [deletingId, setDeletingId] = useState<number | null>(null);
    const [bulkFilters, setBulkFilters] = useState({
        user_id: "",
        status_code: "",
        date: "",
    });
    const [bulkDeleting, setBulkDeleting] = useState(false);
    const [resetingUserId, setResetingUserId] = useState<number | null>(null);
    const [resetDate, setResetDate] = useState("");

    const handleDeleteLog = async (logId: number) => {
        setDeletingId(logId);
        try {
            await monitoringApi.deleteRequestLog(logId);
            toast.success("Request log berhasil dihapus.");
            onDeleteLog?.(logId);
        } catch {
            toast.error("Gagal menghapus request log.");
        } finally {
            setDeletingId(null);
        }
    };

    const handleBulkDelete = async () => {
        if (!bulkFilters.user_id && !bulkFilters.status_code && !bulkFilters.date) {
            toast.error("Pilih minimal satu filter untuk bulk delete.");
            return;
        }

        const params: Record<string, number | string> = {};
        if (bulkFilters.user_id) params.user_id = Number(bulkFilters.user_id);
        if (bulkFilters.status_code) params.status_code = Number(bulkFilters.status_code);
        if (bulkFilters.date) params.date = bulkFilters.date;

        setBulkDeleting(true);
        try {
            const result = await monitoringApi.bulkDeleteRequestLogs(params);
            toast.success(`${result.deleted_count} request log berhasil dihapus.`);
            setBulkFilters({ user_id: "", status_code: "", date: "" });
            onBulkDelete?.(result.deleted_count);
        } catch {
            toast.error("Gagal melakukan bulk delete.");
        } finally {
            setBulkDeleting(false);
        }
    };

    const handleResetQuota = async () => {
        if (!resetingUserId) {
            toast.error("Pilih user untuk direset kuota-nya.");
            return;
        }

        setResetingUserId(resetingUserId);
        try {
            await monitoringApi.resetUserTokenUsage(resetingUserId, resetDate || undefined);
            toast.success("Token usage berhasil di-reset.");
            setResetingUserId(null);
            setResetDate("");
        } catch {
            toast.error("Gagal mereset token usage.");
        }
    };

    // Extract unique users from logs untuk dropdown
    const uniqueUsers = Array.from(
        new Map(logs.map((log) => [log.user_id, { id: log.user_id, email: log.user_email, username: log.user_username }])).values()
    );
    const uniqueStatusCodes = Array.from(new Set(logs.map((log) => log.status_code))).sort();

    return (
        <div className="space-y-4">
            {/* Delete Individual Log Section */}
            <GlassCard className="p-5 space-y-4">
                <div>
                    <h3 className="text-sm font-bold text-slate-900 dark:text-slate-100">
                        Hapus Request Log Individual
                    </h3>
                    <p className="text-[11px] text-slate-500 dark:text-slate-400 mt-1">
                        Hapus satu per satu request log dari daftar di bawah.
                    </p>
                </div>

                <div className="overflow-x-auto max-h-48 border border-slate-200 dark:border-slate-800 rounded-lg">
                    <table className="w-full text-left text-xs">
                        <thead className="sticky top-0 bg-slate-50 dark:bg-slate-900">
                            <tr className="border-b border-slate-200 dark:border-slate-800">
                                <th className="px-3 py-2 text-slate-600 dark:text-slate-400 font-semibold">Waktu</th>
                                <th className="px-3 py-2 text-slate-600 dark:text-slate-400 font-semibold">Pengguna</th>
                                <th className="px-3 py-2 text-slate-600 dark:text-slate-400 font-semibold">Status</th>
                                <th className="px-3 py-2 text-right text-slate-600 dark:text-slate-400 font-semibold">Aksi</th>
                            </tr>
                        </thead>
                        <tbody className="divide-y divide-slate-200 dark:divide-slate-800">
                            {logs.length === 0 ? (
                                <tr>
                                    <td colSpan={4} className="px-3 py-4 text-center text-slate-400 text-xs">
                                        Tidak ada log untuk ditampilkan.
                                    </td>
                                </tr>
                            ) : (
                                logs.slice(0, 5).map((log) => (
                                    <tr key={log.id} className="hover:bg-slate-50/50 dark:hover:bg-slate-800/30">
                                        <td className="px-3 py-2 text-slate-600 dark:text-slate-400 whitespace-nowrap">
                                            {log.created_at ? new Date(log.created_at).toLocaleTimeString("id-ID") : "-"}
                                        </td>
                                        <td className="px-3 py-2 font-medium text-slate-800 dark:text-slate-200">
                                            {log.user_username || log.user_email || "Anonymous"}
                                        </td>
                                        <td className="px-3 py-2">
                                            <span
                                                className={`inline-flex items-center rounded-md px-1.5 py-0.5 text-[10px] font-bold ${
                                                    log.status_code === 200
                                                        ? "bg-emerald-500/10 text-emerald-600 dark:bg-emerald-500/20 dark:text-emerald-400"
                                                        : log.status_code === 429
                                                        ? "bg-amber-500/10 text-amber-600 dark:bg-amber-500/20 dark:text-amber-400"
                                                        : "bg-rose-500/10 text-rose-600 dark:bg-rose-500/20 dark:text-rose-400"
                                                }`}
                                            >
                                                {log.status_code}
                                            </span>
                                        </td>
                                        <td className="px-3 py-2 text-right">
                                            <button
                                                onClick={() => handleDeleteLog(log.id)}
                                                disabled={deletingId === log.id}
                                                className="text-xs font-medium text-rose-600 dark:text-rose-400 hover:text-rose-700 dark:hover:text-rose-300 disabled:opacity-50"
                                            >
                                                {deletingId === log.id ? "Menghapus..." : "Hapus"}
                                            </button>
                                        </td>
                                    </tr>
                                ))
                            )}
                        </tbody>
                    </table>
                </div>
            </GlassCard>

            {/* Bulk Delete Section */}
            <GlassCard className="p-5 space-y-4">
                <div>
                    <h3 className="text-sm font-bold text-slate-900 dark:text-slate-100">
                        Bulk Delete Request Logs
                    </h3>
                    <p className="text-[11px] text-slate-500 dark:text-slate-400 mt-1">
                        Hapus multiple logs berdasarkan kriteria (user, status code, tanggal).
                    </p>
                </div>

                <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
                    {/* User Filter */}
                    <div className="space-y-1.5">
                        <label className="block text-xs font-medium text-slate-700 dark:text-slate-300">
                            Pengguna
                        </label>
                        <select
                            value={bulkFilters.user_id}
                            onChange={(e) => setBulkFilters({ ...bulkFilters, user_id: e.target.value })}
                            className="w-full text-xs px-2.5 py-1.5 rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-800 text-slate-900 dark:text-slate-100 focus:outline-none focus:ring-2 focus:ring-blue-500"
                        >
                            <option value="">-- Semua --</option>
                            {uniqueUsers.map((user) => (
                                <option key={user.id} value={user.id}>
                                    {user.username || user.email}
                                </option>
                            ))}
                        </select>
                    </div>

                    {/* Status Code Filter */}
                    <div className="space-y-1.5">
                        <label className="block text-xs font-medium text-slate-700 dark:text-slate-300">
                            Status Code
                        </label>
                        <select
                            value={bulkFilters.status_code}
                            onChange={(e) => setBulkFilters({ ...bulkFilters, status_code: e.target.value })}
                            className="w-full text-xs px-2.5 py-1.5 rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-800 text-slate-900 dark:text-slate-100 focus:outline-none focus:ring-2 focus:ring-blue-500"
                        >
                            <option value="">-- Semua --</option>
                            {uniqueStatusCodes.map((code) => (
                                <option key={code} value={code}>
                                    {code}
                                </option>
                            ))}
                        </select>
                    </div>

                    {/* Date Filter */}
                    <div className="space-y-1.5">
                        <label className="block text-xs font-medium text-slate-700 dark:text-slate-300">
                            Tanggal
                        </label>
                        <input
                            type="date"
                            value={bulkFilters.date}
                            onChange={(e) => setBulkFilters({ ...bulkFilters, date: e.target.value })}
                            className="w-full text-xs px-2.5 py-1.5 rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-800 text-slate-900 dark:text-slate-100 focus:outline-none focus:ring-2 focus:ring-blue-500"
                        />
                    </div>
                </div>

                <GlassButton
                    onClick={handleBulkDelete}
                    disabled={bulkDeleting}
                    className="w-full bg-rose-600 hover:bg-rose-700 text-white text-xs py-2"
                >
                    {bulkDeleting ? "Menghapus..." : "Bulk Delete"}
                </GlassButton>
            </GlassCard>

            {/* Reset User Quota Section */}
            <GlassCard className="p-5 space-y-4">
                <div>
                    <h3 className="text-sm font-bold text-slate-900 dark:text-slate-100">
                        Reset Token Usage Pengguna
                    </h3>
                    <p className="text-[11px] text-slate-500 dark:text-slate-400 mt-1">
                        Reset kuota token usage untuk pengguna tertentu (soft-delete usage record).
                    </p>
                </div>

                <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                    {/* User Selection */}
                    <div className="space-y-1.5">
                        <label className="block text-xs font-medium text-slate-700 dark:text-slate-300">
                            Pilih Pengguna
                        </label>
                        <select
                            value={resetingUserId || ""}
                            onChange={(e) => setResetingUserId(Number(e.target.value) || null)}
                            className="w-full text-xs px-2.5 py-1.5 rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-800 text-slate-900 dark:text-slate-100 focus:outline-none focus:ring-2 focus:ring-blue-500"
                        >
                            <option value="">-- Pilih User --</option>
                            {uniqueUsers.map((user) => (
                                <option key={user.id} value={user.id}>
                                    {user.username || user.email}
                                </option>
                            ))}
                        </select>
                    </div>

                    {/* Date Selection */}
                    <div className="space-y-1.5">
                        <label className="block text-xs font-medium text-slate-700 dark:text-slate-300">
                            Tanggal (Opsional)
                        </label>
                        <input
                            type="date"
                            value={resetDate}
                            onChange={(e) => setResetDate(e.target.value)}
                            className="w-full text-xs px-2.5 py-1.5 rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-800 text-slate-900 dark:text-slate-100 focus:outline-none focus:ring-2 focus:ring-blue-500"
                        />
                    </div>
                </div>

                <GlassButton
                    onClick={handleResetQuota}
                    disabled={!resetingUserId}
                    className="w-full bg-amber-600 hover:bg-amber-700 text-white text-xs py-2"
                >
                    Reset Token Usage
                </GlassButton>
            </GlassCard>
        </div>
    );
}
