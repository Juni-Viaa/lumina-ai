/**
 * Konfigurasi navigasi sidebar & menu.
 */
import type { AuthUser } from "@/lib/auth";

export interface NavItemConfig {
    href: string;
    label: string;
    sidebarLabel: string;
    requiresAdmin?: boolean;
    requiresUploadPermission?: boolean;
}

export const NAV_ITEMS: NavItemConfig[] = [
    {
        href: "/",
        label: "Chat",
        sidebarLabel: "Tanya Jawab Dokumen",
    },
    {
        href: "/upload",
        label: "Upload",
        sidebarLabel: "Kelola Dokumen",
        requiresUploadPermission: true,
    },
    {
        href: "/monitoring",
        label: "Monitoring",
        sidebarLabel: "Monitoring Token",
        requiresAdmin: true,
    },
];

export function canAccessNavItem(item: NavItemConfig, user: AuthUser | null): boolean {
    const isAdmin = user?.role === "admin" || user?.is_staff === true;
    const isDosen = user?.role === "dosen";
    const canUpload = isAdmin || isDosen;

    if (item.requiresAdmin && !isAdmin) return false;
    if (item.requiresUploadPermission && !canUpload) return false;
    return true;
}
