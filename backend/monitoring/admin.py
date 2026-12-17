"""Admin untuk monitoring token & request log.

Mendaftarkan UserRequestLog dan UserTokenUsage ke Django admin
dengan fitur filter soft-delete, pencarian, dan akses hanya staff.
"""

from django.contrib import admin

from .models import UserRequestLog, UserTokenUsage


class SoftDeleteFilter(admin.SimpleListFilter):
    """Filter opsional untuk menampilkan/h menyembunyikan data soft-deleted."""

    title = "status penghapusan"
    parameter_name = "deleted"

    def lookups(self, request, model_admin):
        return [
            ("active", "Aktif (belum dihapus)"),
            ("deleted", "Soft-deleted"),
            ("all", "Semua"),
        ]

    def queryset(self, request, queryset):
        if self.value() == "active":
            return queryset.filter(deleted_at__isnull=True)
        if self.value() == "deleted":
            return queryset.filter(deleted_at__isnull=False)
        # "all" → tanpa filter, tampilkan semua
        return queryset


@admin.register(UserRequestLog)
class UserRequestLogAdmin(admin.ModelAdmin):
    """Admin UserRequestLog — log setiap permintaan/query pengguna."""

    list_display = [
        "id",
        "user_label",
        "query",
        "endpoint",
        "input_tokens",
        "output_tokens",
        "status_code",
        "response_time_ms",
        "created_at",
        "deleted_at",
    ]
    list_filter = [
        SoftDeleteFilter,
        "status_code",
        "endpoint",
        "user__role",
        "created_at",
    ]
    search_fields = [
        "user__email",
        "user__username",
        "endpoint",
        "error_message",
        "query__query_title",
        "query__query_text",
    ]
    ordering = ["-created_at"]
    list_per_page = 50
    show_full_result_count = False
    date_hierarchy = "created_at"

    # Akses hanya staff/superuser
    def has_module_permission(self, request):
        return bool(request.user and request.user.is_staff)

    def has_view_permission(self, request, obj=None):
        return bool(request.user and request.user.is_staff)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def user_label(self, obj):
        """Label tampilkan email/username pengguna, fallback jika user null."""
        if obj.user_id:
            return obj.user.email or obj.user.username or "Anonim"
        return "Anonim"

    user_label.short_description = "Pengguna"
    user_label.admin_order_field = "user__email"

    readonly_fields = [
        "id",
        "user",
        "query",
        "endpoint",
        "input_tokens",
        "output_tokens",
        "status_code",
        "response_time_ms",
        "error_message",
        "created_at",
        "updated_at",
        "deleted_at",
    ]


@admin.register(UserTokenUsage)
class UserTokenUsageAdmin(admin.ModelAdmin):
    """Admin UserTokenUsage — ringkasan penggunaan token harian per pengguna."""

    list_display = [
        "id",
        "user_label",
        "date",
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "request_count",
        "deleted_at",
        "created_at",
    ]
    list_filter = [
        SoftDeleteFilter,
        "date",
        "user__role",
    ]
    search_fields = ["user__email", "user__username"]
    ordering = ["-date", "-total_tokens"]  # mengikuti Meta.ordering model
    list_per_page = 50
    show_full_result_count = False

    # Akses hanya staff/superuser
    def has_module_permission(self, request):
        return bool(request.user and request.user.is_staff)

    def has_view_permission(self, request, obj=None):
        return bool(request.user and request.user.is_staff)

    def has_add_permission(self, request):
        return bool(request.user and request.user.is_staff)

    def has_change_permission(self, request, obj=None):
        return bool(request.user and request.user.is_staff)

    def has_delete_permission(self, request, obj=None):
        return False

    def user_label(self, obj):
        """Label tampilkan email/username pengguna, fallback jika user null."""
        if obj.user_id:
            return obj.user.email or obj.user.username or "Anonim"
        return "Anonim"

    user_label.short_description = "Pengguna"
    user_label.admin_order_field = "user__email"

    readonly_fields = [
        "id",
        "user",
        "created_at",
        "updated_at",
        "deleted_at",
    ]
    
    fields = [
        "user",
        "date",
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "request_count",
        "created_at",
        "updated_at",
        "deleted_at",
    ]

    # agar user_label bisa diurutkan dari list_filter/user__email
    def get_queryset(self, request):
        qs = super().get_queryset(request)
        return qs.select_related("user")
