from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework import status
from rest_framework.test import APIClient

from core.models import Conversation, Query
from core.tests.helpers import BaseUserTestCase

User = get_user_model()

class ConversationAccessControlTestCase(BaseUserTestCase):
    """Pengujian hak akses conversation: user hanya melihat milik sendiri, admin juga tidak boleh."""

    def setUp(self):
        super().setUp()
        self.conv_a = Conversation.objects.create(user=self.user_a, title="Conversation A")
        self.conv_b = Conversation.objects.create(user=self.user_b, title="Conversation B")
        self.client = APIClient()

    def test_user_can_see_own_conversation(self):
        self.client.force_authenticate(user=self.user_a)
        response = self.client.get(f"/api/conversations/{self.conv_a.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_user_cannot_see_other_user_conversation(self):
        self.client.force_authenticate(user=self.user_a)
        response = self.client.get(f"/api/conversations/{self.conv_b.id}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_admin_cannot_see_other_user_conversation(self):
        self.client.force_authenticate(user=self.admin)
        response = self.client.get(f"/api/conversations/{self.conv_a.id}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_admin_cannot_see_another_user_conversation_in_list(self):
        self.client.force_authenticate(user=self.admin)
        response = self.client.get("/api/conversations/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [item["id"] for item in response.data["results"]]
        self.assertNotIn(self.conv_a.id, ids)
        self.assertNotIn(self.conv_b.id, ids)


