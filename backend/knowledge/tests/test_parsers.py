from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import SimpleTestCase
from docx import Document as DocxDocument
from pypdf import PdfReader, PdfWriter, Transformation
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject

from knowledge.services.parsers import DocumentParseError, parse_document
from knowledge.services.pdf_ocr import PdfOcrText
from knowledge.services.source_documents import ParsedDocument


SCAN_FIXTURE = Path(__file__).with_name("fixtures") / "travel-scan.pdf"


def write_pdf(path, page_kinds):
    """Build native, blank and raster pages. The bilingual scan has no text layer."""
    writer = PdfWriter()
    for number, kind in enumerate(page_kinds, 1):
        if kind == "scan":
            writer.add_page(PdfReader(SCAN_FIXTURE).pages[0])
            continue
        page = writer.add_blank_page(width=200, height=200)
        if kind == "blank":
            continue
        stream = DecodedStreamObject()
        if kind == "image":
            image = DecodedStreamObject()
            image.set_data(b"\x00\x00\x00")
            image.update({
                NameObject("/Type"): NameObject("/XObject"),
                NameObject("/Subtype"): NameObject("/Image"),
                NameObject("/Width"): NumberObject(1), NameObject("/Height"): NumberObject(1),
                NameObject("/ColorSpace"): NameObject("/DeviceRGB"),
                NameObject("/BitsPerComponent"): NumberObject(8),
            })
            page[NameObject("/Resources")] = DictionaryObject({
                NameObject("/XObject"): DictionaryObject({NameObject("/Im1"): writer._add_object(image)}),
            })
            stream.set_data(b"q 100 0 0 100 10 10 cm /Im1 Do Q")
        else:
            font = DictionaryObject({
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            })
            page[NameObject("/Resources")] = DictionaryObject({
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)}),
            })
            label = str(number) if kind == "numbered_scan" else kind
            if kind == "illustrated":
                label = "Figure 1: Travel policy. The rates and approval limits are listed inside the illustration below."
            stream.set_data(f"BT /F1 12 Tf 10 10 Td ({label}) Tj ET".encode("ascii"))
        page[NameObject("/Contents")] = writer._add_object(stream)
        if kind == "numbered_scan":
            page.merge_page(PdfReader(SCAN_FIXTURE).pages[0], over=False)
        if kind == "illustrated":
            page.merge_transformed_page(
                PdfReader(SCAN_FIXTURE).pages[0], Transformation().scale(0.4).translate(25, 65),
            )
    writer.write(path)


class DocumentParserTests(SimpleTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def write_text(self, content, suffix=".txt", encoding="utf-8"):
        path = self.directory / f"source{suffix}"
        path.write_bytes(content.encode(encoding))
        return parse_document(str(path), suffix)

    def test_text_encodings_lines_and_indentation_are_preserved(self):
        for encoding in ("utf-8", "utf-8-sig", "gb18030", "utf-16"):
            with self.subTest(encoding=encoding):
                result = self.write_text("第一行\r\n    缩进行\r\n\r\n第二段", encoding=encoding)
                self.assertIsInstance(result, ParsedDocument)
                self.assertEqual([block.page_content for block in result.blocks], ["第一行\n    缩进行", "第二段"])
                self.assertEqual(result.blocks[0].metadata["line_start"], 1)
                self.assertEqual(result.blocks[0].metadata["line_end"], 2)
                self.assertEqual(result.blocks[1].metadata["line_start"], 4)
                self.assertEqual(result.blocks[0].metadata["encoding"], encoding)

    def test_markdown_sections_code_lists_and_table_keep_source(self):
        code = "```python\ndef run():\n    if True:\n        return 1\n# not a heading\n```"
        listing = "1. 安装\n   - 下载\n   - 配置\n2. 启动"
        text = f"# 使用手册\n\n## 安装\n\n{code}\n\n{listing}\n\n| 名称 | 值 |\n| --- | --- |\n| a | 1 |\n\n## 维护\n\n重启说明"
        result = self.write_text(text, ".md")
        code_block = next(block for block in result.blocks if block.metadata["block_type"] == "code")
        list_block = next(block for block in result.blocks if block.metadata["block_type"] == "list")
        table_block = next(block for block in result.blocks if block.metadata["block_type"] == "table")
        self.assertEqual(code_block.page_content, code)
        self.assertEqual(code_block.metadata["code_language"], "python")
        self.assertEqual(code_block.metadata["section_path"], ["使用手册", "安装"])
        self.assertEqual(list_block.page_content, listing)
        self.assertIn("| 名称 | 值 |", table_block.page_content)
        self.assertEqual(result.blocks[-1].metadata["section_path"], ["使用手册", "维护"])
        source_lines = text.splitlines()
        for block in result.blocks:
            metadata = block.metadata
            expected = "\n".join(source_lines[metadata["line_start"] - 1:metadata["line_end"]]).rstrip("\n")
            self.assertEqual(block.page_content, expected)

    def test_markdown_setext_heading_and_indented_code_are_recognized(self):
        result = self.write_text("标题\n====\n\n    first()\n        nested()\n", ".md")
        self.assertEqual(result.blocks[0].metadata["block_type"], "heading")
        self.assertEqual(result.blocks[1].metadata["block_type"], "code")
        self.assertEqual(result.blocks[1].page_content, "    first()\n        nested()")

    def test_markdown_reference_link_targets_are_not_lost(self):
        result = self.write_text("[官网][site]\n\n[site]: https://example.com/docs\n", ".md")
        self.assertIn("https://example.com/docs", "\n".join(block.page_content for block in result.blocks))
        self.assertEqual([block.metadata["block_index"] for block in result.blocks], [0, 1])

    def test_docx_paragraph_table_order_and_sections(self):
        document = DocxDocument()
        document.add_heading("报销规则", level=1)
        document.add_paragraph("表格之前")
        table = document.add_table(rows=2, cols=2)
        for row, values in zip(table.rows, (("职级", "住宿上限"), ("员工", "300元"))):
            for cell, value in zip(row.cells, values):
                cell.text = value
        document.add_paragraph("表格之后")
        document.add_heading("其他规则", level=1)
        document.add_paragraph("新的章节")
        path = self.directory / "rules.docx"
        document.save(path)
        result = parse_document(str(path), ".docx")
        self.assertEqual([block.metadata["block_type"] for block in result.blocks], ["heading", "paragraph", "table", "paragraph", "heading", "paragraph"])
        self.assertEqual(result.blocks[1].page_content, "表格之前")
        self.assertIn("职级 | 住宿上限", result.blocks[2].page_content)
        self.assertIn("员工 | 300元", result.blocks[2].page_content)
        self.assertEqual(result.blocks[3].page_content, "表格之后")
        self.assertEqual(result.blocks[2].metadata["section_path"], ["报销规则"])
        self.assertEqual(result.blocks[-1].metadata["section_path"], ["其他规则"])
        self.assertEqual(result.blocks[2].metadata["table_index"], 1)
        self.assertNotIn("page_number", result.blocks[2].metadata)

    def test_empty_docx_table_does_not_become_searchable_content(self):
        document = DocxDocument()
        document.add_table(rows=2, cols=2)
        path = self.directory / "empty.docx"
        document.save(path)
        self.assertEqual(parse_document(str(path), ".docx").blocks, [])

    def test_pdf_keeps_physical_page_numbers_and_reports_missing_text(self):
        path = self.directory / "mixed.pdf"
        write_pdf(path, ("first", "blank", "image", "last"))
        result = parse_document(str(path), ".pdf")
        self.assertEqual([block.metadata["page_number"] for block in result.blocks], [1, 4])
        self.assertEqual([block.metadata["page_count"] for block in result.blocks], [4, 4])
        self.assertEqual([(warning.code, warning.page_number) for warning in result.warnings], [("pdf_empty_page", 2), ("pdf_ocr_no_text", 3)])

    def test_mixed_pdf_reads_scanned_body_behind_native_page_number(self):
        path = self.directory / "numbered.pdf"
        write_pdf(path, ("intro", "numbered_scan", "closing"))
        self.assertEqual(PdfReader(path).pages[1].extract_text().strip(), "2")
        result = parse_document(str(path), ".pdf")
        self.assertEqual(result.warnings, [])
        self.assertEqual([b.metadata["extraction_method"] for b in result.blocks], ["native", "ocr", "native"])
        self.assertEqual([b.metadata["page_number"] for b in result.blocks], [1, 2, 3])
        self.assertIn("差旅报销标准", result.blocks[1].page_content)
        self.assertIn("300", result.blocks[1].page_content)

    def test_small_logo_on_a_native_page_does_not_load_ocr(self):
        path, logo = self.directory / "text.pdf", self.directory / "logo.pdf"
        write_pdf(path, ("Short title",))
        write_pdf(logo, ("image",))
        writer = PdfWriter()
        page = writer.add_page(PdfReader(path).pages[0])
        page.merge_transformed_page(PdfReader(logo).pages[0], Transformation().scale(0.1))
        writer.write(path)
        with patch("knowledge.services.pdf_ocr._ocr_engine") as engine:
            result = parse_document(str(path), ".pdf")
        engine.assert_not_called()
        self.assertEqual(result.blocks[0].page_content, "Short title")
        self.assertEqual(result.warnings, [])

    def test_ocr_failure_preserves_native_text_and_skips_a_lone_page_number(self):
        path = self.directory / "fallback.pdf"
        write_pdf(path, ("Document title", "numbered_scan", "Closing"))
        outcomes = [RuntimeError("render failed"), ImportError("OCR unavailable"), []]
        with patch("knowledge.services.pdf_ocr.PdfPageOcr.read_page", side_effect=outcomes), \
                self.assertLogs("knowledge.services.parsers", level="WARNING"):
            result = parse_document(str(path), ".pdf")
        self.assertEqual([b.page_content for b in result.blocks], ["Document title", "Closing"])
        self.assertEqual([b.metadata["page_number"] for b in result.blocks], [1, 3])
        self.assertEqual([(w.code, w.page_number) for w in result.warnings], [
            ("pdf_ocr_failed", 1), ("pdf_ocr_unavailable", 2),
        ])

    def test_ocr_preserves_dates_and_native_text_and_skips_a_duplicate_text_layer(self):
        path = self.directory / "headings.pdf"
        write_pdf(path, ("Form A", "Form B", "Form C"))
        regions = [[PdfOcrText("Form A\n12/04", 1)], [PdfOcrText("300", 1)], [PdfOcrText("Form C", 1)]]
        with patch("knowledge.services.pdf_ocr.PdfPageOcr.read_page", side_effect=regions):
            result = parse_document(str(path), ".pdf")
        self.assertEqual([b.page_content for b in result.blocks], ["Form A", "Form A\n12/04", "Form B", "300", "Form C"])
        self.assertEqual(result.warnings, [])

    def test_rotated_cropped_page_uses_visible_figure_coordinates(self):
        path = self.directory / "rotated.pdf"
        write_pdf(path, ("Short caption",))
        writer = PdfWriter()
        page = writer.add_page(PdfReader(path).pages[0])
        page.cropbox.lower_left = (13, 25)
        page.cropbox.upper_right = (185, 190)
        page.merge_transformed_page(
            PdfReader(SCAN_FIXTURE).pages[0], Transformation().scale(0.35).rotate(90).translate(100, 85),
        )
        page.rotate(90)
        writer.write(path)
        result = parse_document(str(path), ".pdf")
        figures = [b for b in result.blocks if b.metadata["block_type"] == "image"]
        self.assertEqual(len(figures), 1)
        self.assertIn("住宿上限", figures[0].page_content)
        self.assertIn("300", figures[0].page_content)

    def test_one_failed_figure_does_not_drop_another_on_the_same_page(self):
        path = self.directory / "two.pdf"
        write_pdf(path, ("Two charts",))
        writer = PdfWriter()
        page = writer.add_page(PdfReader(path).pages[0])
        scan = PdfReader(SCAN_FIXTURE).pages[0]
        for offset in (10, 110):
            page.merge_transformed_page(scan, Transformation().scale(0.4).translate(offset, 60))
        writer.write(path)
        with patch("knowledge.services.pdf_ocr._recognize", side_effect=[RuntimeError("failed"), "Second chart: 300"]), \
                self.assertLogs("knowledge.services.parsers", level="WARNING"):
            result = parse_document(str(path), ".pdf")
        self.assertEqual([b.page_content for b in result.blocks], ["Two charts", "Second chart: 300"])
        self.assertEqual(result.blocks[-1].metadata["image_index"], 2)
        self.assertEqual([w.code for w in result.warnings], ["pdf_ocr_failed"])
        self.assertIn("页内图片 1", result.warnings[0].message)

    def test_pdf_page_failure_is_reported_and_does_not_renumber_pages(self):
        path = self.directory / "broken-page.pdf"
        write_pdf(path, ("first", "second", "last"))
        with patch("pypdf._page.PageObject.extract_text", side_effect=["first", ValueError("bad page"), "last"]):
            result = parse_document(str(path), ".pdf")
        self.assertEqual([block.metadata["page_number"] for block in result.blocks], [1, 3])
        self.assertEqual(result.warnings[0].code, "pdf_page_parse_failed")
        self.assertEqual(result.warnings[0].page_number, 2)

    def test_pdf_with_no_usable_text_fails_with_page_diagnostics(self):
        path = self.directory / "scan.pdf"
        write_pdf(path, ("blank", "image"))
        with self.assertRaises(DocumentParseError) as raised:
            parse_document(str(path), ".pdf")
        self.assertIn("未提取到可用文字", str(raised.exception))
        self.assertEqual([warning.page_number for warning in raised.exception.warnings], [1, 2])

    def test_password_pdf_is_rejected_explicitly(self):
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        writer.encrypt("secret")
        path = self.directory / "encrypted.pdf"
        writer.write(path)
        with self.assertRaisesMessage(DocumentParseError, "暂不支持有密码的 PDF"):
            parse_document(str(path), ".pdf")
