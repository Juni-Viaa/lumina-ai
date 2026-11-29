from django.contrib.auth import get_user_model
from django.test import TestCase

User = get_user_model()


class BaseUserTestCase(TestCase):
    """Base test case yang menyediakan pengguna standar (admin, user_a, user_b)."""

    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_user(
            email="admin@example.com",
            username="admin",
            password="password123",
            role=User.Role.ADMIN,
        )
        self.user_a = User.objects.create_user(
            email="usera@example.com",
            username="usera",
            password="password123",
            role=User.Role.MAHASISWA,
        )
        self.user_b = User.objects.create_user(
            email="userb@example.com",
            username="userb",
            password="password123",
            role=User.Role.MAHASISWA,
        )
