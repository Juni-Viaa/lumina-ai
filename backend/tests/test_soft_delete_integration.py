"""Integration tests untuk soft delete behavior di User, Conversation, History."""

from django.test import TestCase
from django.utils import timezone

from core.models import Answer, Conversation, History, Query, User


class SoftDeleteIntegrationTest(TestCase):
    """Test soft delete behavior untuk User, Conversation, History."""

    def setUp(self):
        """Setup test data."""
        self.user = User.objects.create_user(
            email="test@example.com", password="pass123", username="testuser"
        )
        self.conversation = Conversation.objects.create(
            user=self.user, title="Test Conv"
        )
        self.query = Query.objects.create(
            user=self.user,
            conversation=self.conversation,
            query_text="What is X?",
            query_title="Q1",
        )
        self.answer = Answer.objects.create(
            query=self.query, answer_text="Answer"
        )
        self.history = History.objects.create(
            user=self.user,
            conversation=self.conversation,
            query=self.query,
            answer=self.answer,
        )

    def test_user_soft_delete_hides_from_query(self):
        """Soft-deleted user tidak muncul di User.objects.filter(deleted_at__isnull=True)."""
        self.user.deleted_at = timezone.now()
        self.user.save()

        result = User.objects.filter(deleted_at__isnull=True)
        self.assertNotIn(self.user, result)

    def test_conversation_soft_delete_hides_from_query(self):
        """Soft-deleted conversation tidak muncul di normal query."""
        self.conversation.deleted_at = timezone.now()
        self.conversation.save()

        result = Conversation.objects.filter(deleted_at__isnull=True)
        self.assertNotIn(self.conversation, result)

    def test_history_soft_delete_hides_from_query(self):
        """Soft-deleted history tidak muncul di normal query."""
        self.history.deleted_at = timezone.now()
        self.history.save()

        result = History.objects.filter(deleted_at__isnull=True)
        self.assertNotIn(self.history, result)

    def test_soft_deleted_records_still_accessible_with_explicit_filter(self):
        """Soft-deleted records bisa di-access dengan explicit filter deleted_at__isnull=False."""
        self.user.deleted_at = timezone.now()
        self.user.save()

        result = User.objects.filter(deleted_at__isnull=False)
        self.assertIn(self.user, result)

    def test_null_deleted_at_means_not_deleted(self):
        """Records dengan deleted_at=NULL dianggap aktif (not deleted)."""
        # Fresh user tanpa deleted_at
        active_user = User.objects.create_user(
            email="active@example.com", password="pass123", username="activeuser"
        )

        # Query normal (deleted_at__isnull=True) harus include active_user
        result = User.objects.filter(deleted_at__isnull=True)
        self.assertIn(active_user, result)

        # Query untuk deleted records harus exclude active_user
        deleted_result = User.objects.filter(deleted_at__isnull=False)
        self.assertNotIn(active_user, deleted_result)
