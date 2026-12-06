from dataclasses import asdict

from django.conf import settings
from django.db import transaction

from knowledge.models import Document, DocumentChunk

from .chunking import chunk_document, contextual_text
from .qwen import QwenClient
from .parsers import DocumentParseError, parse_document


class IngestionError(Exception):
    pass


def ingest_document(document: Document, client: QwenClient | None = None) -> None:
    try:
        try:
            parsed = parse_document(document.file.path, f".{document.file_type}")
        except DocumentParseError as exc:
            document.parse_warnings = [asdict(warning) for warning in exc.warnings]
            document.save(update_fields=["parse_warnings", "updated_at"])
            raise
        document.parse_warnings = parsed.warning_dicts()
        # Keep diagnostics even if splitting, embedding or writing later fails.
        document.save(update_fields=["parse_warnings", "updated_at"])
        if parsed.text_length > settings.MAX_EXTRACTED_CHARS:
            raise IngestionError(
                f"文档提取文本超过 {settings.MAX_EXTRACTED_CHARS} 字符，请拆分后上传。"
            )
        chunks = chunk_document(parsed, settings.RAG_CHUNK_SIZE, settings.RAG_CHUNK_OVERLAP)
        if not chunks:
            raise IngestionError("文档中没有可入库的文字。")

        client = client or QwenClient()
        embeddings: list[list[float]] = []
        batch_size = 16
        for start in range(0, len(chunks), batch_size):
            batch = chunks[start : start + batch_size]
            # Embed with the heading path; store the verbatim text for citations.
            embeddings.extend(client.embed([contextual_text(chunk.page_content, chunk.metadata) for chunk in batch]))

        with transaction.atomic():
            document.chunks.all().delete()
            DocumentChunk.objects.bulk_create(
                [
                    DocumentChunk(
                        document=document,
                        chunk_index=index,
                        content=chunk.page_content,
                        embedding=embeddings[index],
                        metadata={
                            **chunk.metadata,
                            "filename": document.original_name,
                            "embedding_model": settings.QWEN_EMBED_MODEL,
                            "embedding_dimension": settings.EMBEDDING_DIMENSION,
                        },
                    )
                    for index, chunk in enumerate(chunks)
                ]
            )
            document.status = Document.Status.READY
            document.chunks_count = len(chunks)
            document.error_message = ""
            document.save(update_fields=["status", "chunks_count", "error_message", "updated_at"])
    except (DocumentParseError, IngestionError):
        raise
    except Exception as exc:
        raise IngestionError(str(exc)) from exc
