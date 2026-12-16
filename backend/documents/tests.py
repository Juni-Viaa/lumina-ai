from django.test import TestCase
from rest_framework import status
from rest_framework.test import APIClient

from uuid import uuid4

from core.models import User, Document, Chunk, IngestLog


class DocumentAccessControlTestCase(TestCase):
    """Pengujian hak akses dokumen: user hanya melihat milik sendiri, admin juga tidak boleh."""

    def setUp(self):
        self.admin = User.objects.create_user(
            email="admin@example.com",
            username="admin",
            password="password123",
            role="admin",
        )
        self.user_a = User.objects.create_user(
            email="usera@example.com",
            username="usera",
            password="password123",
            role="mahasiswa",
        )
        self.user_b = User.objects.create_user(
            email="userb@example.com",
            username="userb",
            password="password123",
            role="mahasiswa",
        )
        self.doc_a = Document.objects.create(
            user=self.user_a,
            document_name="doc_a.pdf",
            path_file="/tmp/doc_a.pdf",
            file_type="pdf",
            size=1024,
            status=Document.Status.INDEXED,
        )
        self.doc_b = Document.objects.create(
            user=self.user_b,
            document_name="doc_b.pdf",
            path_file="/tmp/doc_b.pdf",
            file_type="pdf",
            size=1024,
            status=Document.Status.INDEXED,
        )
        self.client = APIClient()

    def test_user_can_see_own_document(self):
        self.client.force_authenticate(user=self.user_a)
        response = self.client.get(f"/api/documents/{self.doc_a.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_user_cannot_see_other_user_document(self):
        self.client.force_authenticate(user=self.user_a)
        response = self.client.get(f"/api/documents/{self.doc_b.id}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_admin_cannot_see_other_user_document(self):
        self.client.force_authenticate(user=self.admin)
        response = self.client.get(f"/api/documents/{self.doc_a.id}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_admin_cannot_see_other_user_document_in_list(self):
        self.client.force_authenticate(user=self.admin)
        response = self.client.get("/api/documents/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [item["id"] for item in response.data["results"]]
        self.assertNotIn(self.doc_a.id, ids)
        self.assertNotIn(self.doc_b.id, ids)


class DocumentVisualActionTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            username="testuser",
            email="testuser@example.com",
            password="password123",
            role="mahasiswa",
        )
        self.other_user = User.objects.create_user(
            username="otheruser",
            email="otheruser@example.com",
            password="password123",
            role="mahasiswa",
        )
        self.doc = Document.objects.create(
            user=self.user,
            document_name="sample.pdf",
            path_file="/tmp/sample.pdf",
            file_type="pdf",
            size=1024,
            status=Document.Status.INDEXED,
        )

    def test_visual_action_returns_grouped_results(self):
        self.client.force_authenticate(user=self.user)

        # Chunks for image-1
        Chunk.objects.create(
            document=self.doc,
            chunk_text="OCR text for image 1",
            metadata={"source_type": "ocr", "image_ref": "page-1-image-1", "ocr_confidence": 0.95},
        )
        Chunk.objects.create(
            document=self.doc,
            chunk_text="Vision text for image 1",
            metadata={"source_type": "vision", "image_ref": "page-1-image-1"},
        )
        # Regular text chunk (should be ignored by visual)
        Chunk.objects.create(
            document=self.doc,
            chunk_text="Regular document paragraph",
            metadata={"source_type": "document_text"},
        )

        response = self.client.get(f"/api/documents/{self.doc.id}/visual/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(len(data), 1)
        group = data[0]
        self.assertEqual(group["imageRef"], "page-1-image-1")
        self.assertEqual(group["page"], 1)
        self.assertEqual(group["imageNumber"], 1)
        self.assertEqual(len(group["ocr"]), 1)
        self.assertEqual(group["ocr"][0]["chunk_text"], "OCR text for image 1")
        self.assertEqual(group["ocr"][0]["metadata"]["ocr_confidence"], 0.95)
        self.assertEqual(len(group["vision"]), 1)
        self.assertEqual(group["vision"][0]["chunk_text"], "Vision text for image 1")

    def test_visual_action_returns_empty_when_no_visual_chunks(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.get(f"/api/documents/{self.doc.id}/visual/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), [])

    def test_visual_action_does_not_guess_docx_page_from_saved_breaks(self):
        from docx import Document as WordDocument
        from docx.oxml import OxmlElement
        from tempfile import TemporaryDirectory
        from pathlib import Path

        with TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "manual.docx"
            word_document = WordDocument()
            word_document.add_paragraph("Halaman pertama")
            word_document.add_paragraph().add_run()._r.append(
                OxmlElement("w:lastRenderedPageBreak")
            )
            word_document.add_paragraph("Halaman kedua")
            word_document.save(path)
            self.doc.path_file = str(path)
            self.doc.file_type = "docx"
            self.doc.save(update_fields=["path_file", "file_type"])
            Chunk.objects.create(
                document=self.doc, chunk_text="Teks pada gambar",
                metadata={"source_type": "ocr", "image_ref": "section-2-image-1", "section": 2},
            )
            self.client.force_authenticate(user=self.user)
            response = self.client.get(f"/api/documents/{self.doc.id}/visual/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.json()[0]["page"])
        self.assertEqual(response.json()[0]["imageNumber"], 1)

    def test_visual_action_shows_skipped_image_without_a_chunk(self):
        session_id = uuid4()
        IngestLog.objects.create(
            document=self.doc, session_id=session_id, step="vision", status="success",
            message="Gambar dekoratif dilewati",
            metadata={
                "image_ref": "page-2-image-1", "vision_status": "skipped",
                "vision_reason": "Logo dekoratif",
            },
        )
        IngestLog.objects.create(
            document=self.doc, session_id=session_id, step="complete",
            status="success", message="All chunks stored",
        )
        self.client.force_authenticate(user=self.user)

        response = self.client.get(f"/api/documents/{self.doc.id}/visual/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()[0]["imageRef"], "page-2-image-1")
        self.assertEqual(response.json()[0]["visionStatus"], "skipped")
        self.assertEqual(response.json()[0]["visionReason"], "Logo dekoratif")

    def test_visual_action_404_for_missing_or_unauthorized_document(self):
        # 404 for non-existent document
        self.client.force_authenticate(user=self.user)
        response = self.client.get("/api/documents/999999/visual/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        # 404 for document belonging to another user
        self.client.force_authenticate(user=self.other_user)
        response = self.client.get(f"/api/documents/{self.doc.id}/visual/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
