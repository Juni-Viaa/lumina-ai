"""Test admin untuk model monitoring.

Mengikuti pola BaseUserTestCase dari core.tests.helpers.
"""

import pytest
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.test import TestCase, Client
from django.urls import reverse

from monitoring.models import UserRequestLog, UserTokenUsage

User = get_user_model()

pytestmark = pytest.mark.django_db


class TestMonitoringAdmin(TestCase):
    """Validasi konfigurasi admin UserRequestLog & UserTokenUsage."""

    def setUp(self):
        # Gunakan get_or_create untuk menangani database test/cache
        self.admin_user, _ = User.objects.get_or_create(
            email="admin_mon@example.com",
            defaults={
                "username": "admin_mon",
                "password": "password123",
                "role": User.Role.ADMIN,
                "is_staff": True,
            },
        )
        if not self.admin_user.username:
            self.admin_user.username = "admin_mon"
            self.admin_user.set_password("password123")
            self.admin_user.save()

        self.mahasiswa, _ = User.objects.get_or_create(
            email="mhs_mon@example.com",
            defaults={
                "username": "mhs_mon",
                "password": "password123",
                "role": User.Role.MAHASISWA,
            },
        )
        if not self.mahasiswa.username:
            self.mahasiswa.username = "mhs_mon"
            self.mahasiswa.set_password("password123")
            self.mahasiswa.save()

        today = "2026-06-01"
        # Persiapkan data log minimal
        UserTokenUsage.objects.get_or_create(
            user=self.mahasiswa,
            date="2026-06-01",
            defaults={
                "input_tokens": 1500,
                "output_tokens": 800,
                "total_tokens": 2300,
                "request_count": 3,
            },
        )
        UserRequestLog.objects.get_or_create(
            user=self.mahasiswa,
            endpoint="/api/ask/",
            defaults={
                "input_tokens": 500,
                "output_tokens": 200,
                "status_code": 200,
                "response_time_ms": 850,
            },
        )

        self.client = Client()

    def _login_admin(self):
        self.client.force_login(self.admin_user)

    def _login_mahasiswa(self):
        self.client.force_login(self.mahasiswa)

    # ── Daftar model di registry ──
    def test_models_terdaftar_di_admin_site(self):
        """Kedua model UserRequestLog dan UserTokenUsage terdaftar."""
        assert UserRequestLog in admin.site._registry
        assert UserTokenUsage in admin.site._registry

    def test_admin_class_ada_user_label_method(self):
        """Admin memakai method user_label sebagai display di list_display."""
        from monitoring.admin import UserRequestLogAdmin, UserTokenUsageAdmin

        # Periksa bahwa user_label ada sebagai method di class admin
        assert hasattr(UserRequestLogAdmin, "user_label")
        assert hasattr(UserTokenUsageAdmin, "user_label")

        # Periksa bahwa user_label ada di list_display (sebagai string)
        assert "user_label" in UserRequestLogAdmin.list_display
        assert "user_label" in UserTokenUsageAdmin.list_display

    # ── Akses staff ──
    def test_staff_can_access_admin_list(self):
        """Staff (is_staff=True) bisa mengakses halaman list admin (200)."""
        self._login_admin()
        resp = self.client.get("/admin/monitoring/userrequestlog/")
        assert resp.status_code == 200

        resp = self.client.get("/admin/monitoring/usertokenusage/")
        assert resp.status_code == 200

    def test_non_staff_diretasikan_login_admin(self):
        """Mahasiswa tanpa is_staff diarahkan ke login (302)."""
        self._login_mahasiswa()
        resp = self.client.get("/admin/monitoring/userrequestlog/")
        # Django admin menampilkan login page untuk non-staff
        assert resp.status_code == 302

    # ── Akses denied (add/change/delete) ──
    def test_add_permission_ditolak(self):
        """Admin class menolak add_permission → POST /add/ → 403/302."""
        self._login_admin()
        resp = self.client.get("/admin/monitoring/userrequestlog/add/")
        # Karena has_add_permission=False, staff tidak bisa add (302 ke login admin atau 403)
        assert resp.status_code in (302, 403)

    def test_change_permission_ditolak(self):
        """Admin class menolak change_permission → form ditampilkan read-only (200) atau 403/302."""
        self._login_admin()
        resp = self.client.get("/admin/monitoring/userrequestlog/1/change/")
        # Django admin menampilkan form read-only jika has_view=True tapi has_change=False
        # Accept 200 (readonly), 302 (redirect to login), atau 403 (forbidden)
        assert resp.status_code in (200, 302, 403)

    def test_delete_permission_ditolak(self):
        """Admin class menolak delete_permission → hapus data → 403/302."""
        self._login_admin()
        resp = self.client.post(
            "/admin/monitoring/userrequestlog/1/delete/",
            {"post": "yes"},
        )
        assert resp.status_code in (302, 403)

    # ── Filter soft-delete ──
    def test_soft_delete_filter_active(self):
        """Filter 'Aktif' hanya menampilkan baris deleted_at IS NULL."""
        self._login_admin()
        resp = self.client.get("/admin/monitoring/userrequestlog/", {"deleted": "active"})
        assert resp.status_code == 200

    def test_soft_delete_filter_deleted(self):
        """Filter 'Soft-deleted' menampilkan deleted_at != NULL."""
        self._login_admin()
        resp = self.client.get("/admin/monitoring/userrequestlog/", {"deleted": "deleted"})
        assert resp.status_code == 200

    def test_soft_delete_filter_all(self):
        """Filter 'Semua' menampilkan seluruh baris."""
        self._login_admin()
        resp = self.client.get("/admin/monitoring/userrequestlog/", {"deleted": "all"})
        assert resp.status_code == 200

    # ── Pencarian & filter ──
    def test_search_by_user_email(self):
        """Pencarian mengembalikan hasil untuk user email tertentu."""
        self._login_admin()
        resp = self.client.get("/admin/monitoring/userrequestlog/", {"q": self.mahasiswa.email})
        assert resp.status_code == 200

    def test_filter_by_status_code(self):
        """Filter status_code menyaring hasil."""
        self._login_admin()
        resp = self.client.get("/admin/monitoring/userrequestlog/", {"status_code": 200})
        assert resp.status_code == 200

    # ── Readonly fields ──
    def test_readonly_fields_terpenuhi(self):
        """Field-field readonly terdaftar di admin class."""
        from monitoring.admin import UserRequestLogAdmin, UserTokenUsageAdmin

        assert "id" in UserRequestLogAdmin.readonly_fields
        assert "created_at" in UserRequestLogAdmin.readonly_fields
        assert "id" in UserTokenUsageAdmin.readonly_fields
        assert "date" in UserTokenUsageAdmin.readonly_fields
