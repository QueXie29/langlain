from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APITransactionTestCase

from knowledge.models import Document
from knowledge.services.rag import answer_question
from knowledge.services.qwen import ModelServiceError
from knowledge.services.parsers import DocumentParseError
from knowledge.tests.test_parsers import write_pdf
from knowledge.tests.test_rag import FakeClient, FakeQuerySet


class DocumentUploadFailureAPITests(APITransactionTestCase):
    def setUp(self):
        # Use real commits/rollbacks and isolate uploaded files from user data.
        media_directory = TemporaryDirectory()
        self.addCleanup(media_directory.cleanup)
        self.enterContext(override_settings(MEDIA_ROOT=media_directory.name))
        self.qwen = self.enterContext(
            patch("knowledge.services.ingestion.QwenClient")
        ).return_value
        self.user = get_user_model().objects.create_user("uploader")
        self.client.force_authenticate(self.user)
        self.client.raise_request_exception = False

    def assert_failed_upload(self, response, filename):
        document = Document.objects.get(owner=self.user, original_name=filename)
        self.assertEqual(document.status, Document.Status.FAILED)
        self.assertTrue(document.error_message)
        self.assertEqual(document.chunks_count, 0)
        self.assertFalse(document.chunks.exists())
        self.assertTrue(document.file.storage.exists(document.file.name))
        self.assertEqual(response.status_code, status.HTTP_502_BAD_GATEWAY)

        listing = self.client.get("/api/documents/")
        self.assertEqual(listing.status_code, status.HTTP_200_OK)
        listed_document = next(item for item in listing.data if item["id"] == document.id)
        self.assertEqual(listed_document["status"], Document.Status.FAILED)
        self.assertEqual(listed_document["error_message"], document.error_message)
        return document

    def test_corrupt_files_are_retained_as_failed(self):
        for filename in ("broken.pdf", "broken.docx"):
            with self.subTest(filename=filename):
                response = self.client.post(
                    "/api/documents/",
                    {"file": SimpleUploadedFile(filename, b"not a valid document")},
                    format="multipart",
                )

                document = self.assert_failed_upload(response, filename)
                self.assertTrue(document.error_message.startswith("解析文件失败："))
                self.assertEqual(str(response.data["detail"]), document.error_message)
                self.qwen.embed.assert_not_called()

    def test_parse_error_message_is_truncated_when_saved(self):
        message = "解析文件失败：" + "错误" * 300
        with patch(
            "knowledge.services.ingestion.parse_document",
            side_effect=DocumentParseError(message),
        ):
            response = self.client.post(
                "/api/documents/",
                {"file": SimpleUploadedFile("broken.txt", b"content")},
                format="multipart",
            )

        document = self.assert_failed_upload(response, "broken.txt")
        self.assertEqual(document.error_message, message[:500])
        self.qwen.embed.assert_not_called()

    def test_qwen_failure_retains_failed_document(self):
        self.qwen.embed.side_effect = ModelServiceError("千问请求超时")
        response = self.client.post(
            "/api/documents/",
            {"file": SimpleUploadedFile("timeout.txt", b"some text")},
            format="multipart",
        )

        document = self.assert_failed_upload(response, "timeout.txt")
        self.assertEqual(document.error_message, "千问请求超时")

    def test_chunk_write_failure_rolls_back_chunks_but_retains_failed_document(self):
        self.qwen.embed.return_value = [[0.0] * settings.EMBEDDING_DIMENSION]

        def partially_write_chunks(chunks):
            chunks[0].save(force_insert=True)
            raise IntegrityError("chunk write failed")

        with patch(
            "knowledge.services.ingestion.DocumentChunk.objects.bulk_create",
            side_effect=partially_write_chunks,
        ):
            response = self.client.post(
                "/api/documents/",
                {"file": SimpleUploadedFile("rollback.txt", b"some text")},
                format="multipart",
            )

        document = self.assert_failed_upload(response, "rollback.txt")
        self.assertEqual(document.error_message, "chunk write failed")


class StructuredDocumentUploadTests(APITransactionTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.enterContext(override_settings(MEDIA_ROOT=directory.name))
        self.model = self.enterContext(patch("knowledge.services.ingestion.QwenClient")).return_value
        self.model.embed.side_effect = lambda texts: [[0.1] * settings.EMBEDDING_DIMENSION for _ in texts]
        self.owner = get_user_model().objects.create_user("structured-owner")
        self.client.force_authenticate(self.owner)

    def upload_pdf(self, page_kinds):
        path = self.directory / "fixture.pdf"
        write_pdf(path, page_kinds)
        return self.client.post(
            "/api/documents/",
            {"file": SimpleUploadedFile("guide.pdf", path.read_bytes())}, format="multipart",
        )

    def test_markdown_metadata_and_indentation_survive_ingestion(self):
        code = "```python\ndef run():\n    return 1\n```"
        content = f"# 手册\n\n## 启动\n\n{code}\n\n- 第一步\n  - 子步骤"
        response = self.client.post(
            "/api/documents/",
            {"file": SimpleUploadedFile("guide.md", content.encode("utf-8"))}, format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        document = Document.objects.get(pk=response.data["id"])
        chunk = document.chunks.get(metadata__block_type="code")
        self.assertEqual(chunk.content, code)
        self.assertEqual(chunk.metadata["section_path"], ["手册", "启动"])
        self.assertEqual(chunk.metadata["filename"], "guide.md")
        self.assertEqual(chunk.metadata["embedding_model"], settings.QWEN_EMBED_MODEL)
        self.assertEqual(chunk.metadata["embedding_dimension"], settings.EMBEDDING_DIMENSION)
        self.assertEqual(response.data["parse_warnings"], [])

    def test_pdf_warnings_persist_and_page_location_reaches_answer(self):
        response = self.upload_pdf(("blank", "image", "answer"))
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        document = Document.objects.get(pk=response.data["id"])
        self.assertEqual(document.status, Document.Status.READY)
        self.assertEqual([warning["page_number"] for warning in document.parse_warnings], [1, 2])
        listing = self.client.get("/api/documents/")
        self.assertEqual(listing.data[0]["parse_warnings"], response.data["parse_warnings"])
        chunk = document.chunks.get()
        self.assertEqual(chunk.metadata["page_number"], 3)
        # Use the actual stored chunk through retrieval/reranking/generation;
        # replace only the database distance query and remote model responses.
        chunk.distance = 0.1
        with patch("knowledge.services.retrieval.DocumentChunk.objects.filter", return_value=FakeQuerySet([chunk])):
            result = answer_question(self.owner, "问题", FakeClient("回答。[资料1]"))
        self.assertEqual(result.sources[0]["page_number"], 3)
        self.assertEqual(result.sources[0]["location"], "第 3 页")

    def test_scanned_pdf_upload_indexes_bilingual_text_and_cites_ocr_page(self):
        with patch("requests.sessions.Session.request", side_effect=AssertionError("OCR must work offline")):
            response = self.upload_pdf(("scan",))
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        document = Document.objects.get(pk=response.data["id"])
        self.assertEqual(document.status, Document.Status.READY)
        self.assertEqual(document.parse_warnings, [])
        chunk = document.chunks.get()
        self.assertIn("差旅报销标准", chunk.content)
        self.assertIn("300", chunk.content)
        self.assertIn("TRAVEL 2026", chunk.content)
        self.model.embed.assert_called_once_with([chunk.content])
        self.assertEqual(chunk.metadata["parser"], "rapidocr")
        chunk.distance = 0.1
        with patch("knowledge.services.retrieval.DocumentChunk.objects.filter", return_value=FakeQuerySet([chunk])):
            result = answer_question(self.owner, "住宿上限多少？", FakeClient("300 元。[资料1]"))
        self.assertEqual(result.sources[0]["extraction_method"], "ocr")
        self.assertEqual(result.sources[0]["location"], "第 1 页（OCR）")

    def test_embedded_illustration_contents_reach_answer_excerpts_with_native_text_present(self):
        response = self.upload_pdf(("intro", "illustrated"))
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        document = Document.objects.get(pk=response.data["id"])
        page_chunks = list(document.chunks.filter(metadata__page_number=2))
        self.assertTrue(any("Figure 1" in c.content for c in page_chunks))
        evidence = [c for c in page_chunks if "300" in c.content and "住宿上限" in c.content]
        self.assertEqual(len(evidence), 1, "The image amount must be indexed alongside the native caption")
        chunk = evidence[0]
        self.assertEqual(chunk.metadata["extraction_method"], "ocr")
        self.assertEqual(chunk.metadata["block_type"], "image")
        self.assertEqual(chunk.metadata["image_index"], 1)
        self.assertNotIn("Figure 1", chunk.content)
        chunk.distance = 0.1
        with patch("knowledge.services.retrieval.DocumentChunk.objects.filter", return_value=FakeQuerySet([chunk])):
            result = answer_question(self.owner, "图里的住宿上限是多少？", FakeClient("300 元。[资料1]"))
        self.assertIn("300", result.sources[0]["excerpt"])
        self.assertEqual(result.sources[0]["page_number"], 2)
        self.assertEqual(result.sources[0]["image_index"], 1)

    def test_unreadable_image_fails_with_persisted_diagnostics_without_embedding(self):
        response = self.upload_pdf(("image",))
        self.assertEqual(response.status_code, status.HTTP_502_BAD_GATEWAY)
        document = Document.objects.get(owner=self.owner)
        self.assertEqual(document.status, Document.Status.FAILED)
        self.assertEqual(document.parse_warnings[0]["code"], "pdf_ocr_no_text")
        self.assertEqual(document.parse_warnings[0]["page_number"], 1)
        self.model.embed.assert_not_called()
        self.assertFalse(document.chunks.exists())

    def test_docx_table_is_indexed_between_surrounding_paragraphs(self):
        from docx import Document as DocxDocument

        source = DocxDocument()
        source.add_paragraph("表前说明")
        source.add_table(rows=1, cols=1).cell(0, 0).text = "表格内容"
        source.add_paragraph("表后说明")
        output = BytesIO()
        source.save(output)
        response = self.client.post(
            "/api/documents/",
            {"file": SimpleUploadedFile("ordered.docx", output.getvalue())}, format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        chunks = list(Document.objects.get(pk=response.data["id"]).chunks.all())
        self.assertEqual([chunk.metadata["block_type"] for chunk in chunks], ["paragraph", "table", "paragraph"])
        self.assertEqual(chunks[0].content, "表前说明")
        self.assertIn("表格内容", chunks[1].content)
        self.assertEqual(chunks[2].content, "表后说明")
