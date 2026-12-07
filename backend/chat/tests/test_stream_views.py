from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from rest_framework import status
from rest_framework.test import APIClient

from core.models import Conversation, Query
from core.tests.helpers import BaseUserTestCase

User = get_user_model()

class StreamViewsContentNegotiationTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="streamer@example.com",
            username="streamer",
            password="password123",
            role=User.Role.MAHASISWA,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def test_ask_stream_accepts_event_stream_header(self):
        """Verifikasi bahwa POST /api/ask/stream/ menerima header Accept: text/event-stream tanpa 406."""
        with patch("chat.views.stream_rag_query") as mock_stream:
            mock_stream.return_value = iter([
                {"type": "step", "step": "embedding", "message": "Embedding query..."},
                {"type": "token", "token": "Halo"},
                {"type": "done", "data": {"answer": "Halo", "sources": []}},
            ])
            response = self.client.post(
                "/api/ask/stream/",
                {"question": "Apa itu Lumina?"},
                format="json",
                HTTP_ACCEPT="text/event-stream",
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(response["Content-Type"], "text/event-stream")
            content = b"".join(response.streaming_content).decode("utf-8")
            self.assertIn("data: ", content)
            self.assertIn("embedding", content)

    def test_ask_stream_empty_question_validation(self):
        """Verifikasi validasi pertanyaan kosong tetap mengembalikan 400 dengan JSON."""
        response = self.client.post(
            "/api/ask/stream/",
            {"question": "   "},
            format="json",
            HTTP_ACCEPT="text/event-stream",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_document_stream_accepts_event_stream_header(self):
        """Verifikasi bahwa GET /api/documents/stream/ menerima header Accept: text/event-stream tanpa 406."""
        response = self.client.get(
            "/api/documents/stream/",
            HTTP_ACCEPT="text/event-stream",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response["Content-Type"], "text/event-stream")

    def test_query_stop_action(self):
        """Verifikasi bahwa POST /api/queries/{id}/stop/ menghentikan query pending."""
        query = Query.objects.create(
            user=self.user,
            query_text="Pertanyaan yang akan distop",
            query_title="Pertanyaan yang akan distop",
            status=Query.Status.PENDING,
        )
        response = self.client.post(f"/api/queries/{query.id}/stop/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["status"], Query.Status.STOPPED)
        query.refresh_from_db()
        self.assertEqual(query.status, Query.Status.STOPPED)
        self.assertEqual(query.current_step, "stopped")


class QueryAskRouteRemovalTestCase(SimpleTestCase):
    """Regresi: endpoint lama yang lolos dari rate limit sudah tidak terdaftar."""

    @patch("chat.views.run_rag_query")
    def test_query_ask_action_is_not_routed(self, mock_rag):
        """POST /api/queries/{id}/ask/ harus 404 dan tidak menjalankan RAG."""
        response = APIClient().post(
            "/api/queries/1/ask/",
            {"question": "Pertanyaan baru"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        mock_rag.assert_not_called()
