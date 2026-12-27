"""document_processor 模块测试

覆盖模块：
    make_block / check_need_fallback / TextReader / CsvReader / DocxReader
    XlsxReader / PptxReader / PdfReader / PdfRenderer / DocumentEditor / load_document
    以及 main.py 入口脚本的端到端冒烟

运行方式：
    python -m unittest -v test_document_processor
    pytest -v test_document_processor.py

标记约定：
    @unittest.expectedFailure -> 已知缺陷的期望失败用例（修复后会自动变成 unexpected success）
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest import mock

# PyMuPDF 2.x 的 fitz 兼容层会抛 FutureWarning，测试输出保持干净
warnings.filterwarnings("ignore", message=r".*`fitz` API is deprecated.*")

import fitz
from docx import Document as DocxDocument
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.opc.packuri import PackURI
from docx.opc.part import Part
from docx.shared import Inches
from openpyxl import Workbook
from openpyxl.drawing.image import Image as XlImage
from pptx import Presentation
from pptx.util import Inches as PInches

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import docpipe as dp

PROJECT_DIR = Path(__file__).resolve().parent
TMP: Path = None


# --------------------------------------------------------------------------- #
# 测试夹具：现场生成各类最小样本文档，避免依赖仓库里的二进制资产
# --------------------------------------------------------------------------- #
def _build_text(d: Path) -> None:
    (d / "sample.txt").write_text("纯文本内容：Hello 模块测试。\n第二行。", encoding="utf-8")
    (d / "sample.md").write_text("# 标题\n\n正文段落。", encoding="utf-8")
    (d / "sample.json").write_text('{"name": "测试", "items": [1, 2, 3]}', encoding="utf-8")
    (d / "bad.json").write_text('{"name": "测试", ', encoding="utf-8")
    (d / "sample.yaml").write_text("name: 测试\nitems:\n  - 1\n  - 2\n", encoding="utf-8")
    (d / "bad.yaml").write_text("name: [unclosed\n", encoding="utf-8")
    (d / "UPPER.TXT").write_text("大写扩展名", encoding="utf-8")
    (d / "unsupported.bin").write_bytes(b"\x00\x01\x02binary")
    # 编码多样性：GBK 文本、UTF-8 BOM
    (d / "gbk_text.txt").write_bytes("中文内容测试，这是一段足够长的文本用于判定。".encode("gbk"))
    (d / "bom.txt").write_bytes("\ufeff开头是BOM，后面是足够长的正常中文正文内容。".encode("utf-8"))


def _build_csv(d: Path) -> None:
    (d / "sample.csv").write_text("name,age\nAlice,30\nBob,25\n", encoding="utf-8")
    # GBK 编码的 CSV：应被编码探测救回来，正常解析
    (d / "gbk.csv").write_bytes("姓名,年龄\n张三,28\n".encode("gbk"))
    # 分号分隔：写死逗号会静默错列
    (d / "semicolon.csv").write_text("月份;收入;备注\n1月;120;正常\n", encoding="utf-8")
    # 真实脏样本：分号 + 断裂行，Sniffer 会直接失败
    (d / "semicolon_dirty.csv").write_text(
        "月份;收入;备注\n1月;120;正常\n2月;135;含\n多行\n3月;150;\n", encoding="utf-8"
    )
    # 真正畸形：列数不齐，pandas 3 会静默丢列，需要自己发现
    (d / "broken.csv").write_text("a,b\n1,2,3,4,5\n", encoding="utf-8")
    # 空文件：导出中断的典型产物
    (d / "empty.csv").write_text("", encoding="utf-8")
    # 空单元格：网格形状不能因为空值被压掉
    (d / "nulls.csv").write_text("a,b\n1,\n", encoding="utf-8")


def _build_docx(d: Path) -> None:
    doc = DocxDocument()
    doc.add_paragraph("第一段正文")
    doc.add_paragraph("")
    doc.add_paragraph("第二段正文")
    t1 = doc.add_table(rows=2, cols=2)
    t1.cell(0, 0).text, t1.cell(0, 1).text = "A1", "B1"
    t1.cell(1, 0).text, t1.cell(1, 1).text = "A2", "B2"
    t2 = doc.add_table(rows=1, cols=1)
    t2.cell(0, 0).text = "第二张表"
    doc.save(d / "sample.docx")

    # 段落与表格交错：用于验证正文顺序还原
    doc2 = DocxDocument()
    doc2.add_paragraph("开头段落")
    it1 = doc2.add_table(rows=1, cols=1)
    it1.cell(0, 0).text = "中间表一"
    doc2.add_paragraph("中间段落")
    it2 = doc2.add_table(rows=1, cols=1)
    it2.cell(0, 0).text = "末尾表二"
    doc2.save(d / "interleaved.docx")

    # 表格单元格内含换行：不能把一行拆成两行
    doc3 = DocxDocument()
    doc3.add_paragraph("表格前")
    mt = doc3.add_table(rows=2, cols=2)
    mt.cell(0, 0).text, mt.cell(0, 1).text = "列A", "列B"
    mt.cell(1, 0).text, mt.cell(1, 1).text = "含\n换行", "普通"
    doc3.save(d / "multiline_table.docx")

    # 标题层级：Word 里定义了 Heading 样式，必须能区分出来
    doc4 = DocxDocument()
    doc4.add_heading("产品手册", level=1)
    doc4.add_paragraph("总述段落，说明本手册适用范围。")
    doc4.add_heading("第一章 安装", level=2)
    doc4.add_paragraph("双击安装包完成安装。")
    doc4.add_heading("第二章 登录", level=2)
    doc4.add_paragraph("输入账号与密码登录。")
    doc4.add_heading("附录", level=1)
    doc4.add_paragraph("常见问题清单。")
    doc4.save(d / "headings.docx")


def _build_xlsx(d: Path) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "数据"
    ws.append(["name", "age"])
    ws.append(["Alice", 30])
    ws.append([None, "-"])
    ws2 = wb.create_sheet("汇总")
    ws2.append(["total", 1])
    wb.save(d / "sample.xlsx")

    # 单元格内含换行 + 公式：行列结构不能被破坏
    wb = Workbook()
    ws = wb.active
    ws.append(["头1", "头2"])
    ws.append(["含\n换行", "普通"])
    ws.append(["=SUM(B1:B2)", "=1+2"])
    wb.save(d / "cellmix.xlsx")


def _build_pptx(d: Path) -> None:
    prs = Presentation()
    s1 = prs.slides.add_slide(prs.slide_layouts[1])
    s1.shapes.title.text = "第一页标题"
    s1.placeholders[1].text = "第一页正文"
    prs.slides.add_slide(prs.slide_layouts[6])  # 空白页，应被跳过
    s3 = prs.slides.add_slide(prs.slide_layouts[1])
    s3.shapes.title.text = "第三页标题"
    s3.placeholders[1].text = "第三页正文"
    prs.save(d / "sample.pptx")


def _build_pdf(d: Path) -> None:
    doc = fitz.open()
    for i in range(2):
        page = doc.new_page()
        page.insert_text((72, 100), f"Page {i + 1} text content for module test.", fontsize=12)
    doc.save(d / "sample.pdf")
    doc.close()

    blank = fitz.open()
    blank.new_page()
    blank.save(d / "blank.pdf")
    blank.close()

    # 首页文本极少、次页正常：用于记录"陈旧风险标记"行为
    cover = fitz.open()
    cover.new_page().insert_text((72, 100), "Cover", fontsize=12)
    cover.new_page().insert_text(
        (72, 100), "This second page contains plenty of readable text.", fontsize=12
    )
    cover.save(d / "cover.pdf")
    cover.close()

    # 加密 PDF：无密码打开应明确报错，而不是"document closed or encrypted"
    enc = fitz.open()
    enc.new_page().insert_text((72, 100), "secret text content here", fontsize=12)
    enc.save(d / "encrypted.pdf", encryption=fitz.PDF_ENCRYPT_AES_256, owner_pw="o", user_pw="u")
    enc.close()

    # 图文页：文字很少但只配一张小图，不应被判成扫描页
    small = d / "_chart_small.png"
    tmp = fitz.open()
    tmp.new_page().insert_text((10, 20), "chart", fontsize=9)
    tmp[0].get_pixmap(dpi=60).save(str(small))
    tmp.close()
    cp = fitz.open()
    page = cp.new_page()
    page.insert_text((72, 80), "见下图", fontsize=12)
    page.insert_image(fitz.Rect(72, 100, 272, 300), filename=str(small))
    cp.save(d / "chartpage.pdf")
    cp.close()

    # 带书签目录的 PDF：标题层级是文件里定义过的，可直接抽取
    toc = fitz.open()
    for i in range(3):
        p = toc.new_page()
        p.insert_text((72, 100), f"Section body {i + 1} contains readable text for the test.", fontsize=12)
    toc.set_toc([[1, "第一章 概述", 1], [2, "1.1 背景", 1], [1, "第二章 结论", 3]])
    toc.save(d / "toc.pdf")
    toc.close()


def _build_images(d: Path) -> None:
    """非纯文本夹具：内嵌图片 / 图文混排 / 纯图相册 / 内嵌附件"""
    png = d / "asset.png"
    doc = fitz.open()
    doc.new_page().insert_text((72, 100), "IMAGE SOURCE", fontsize=20)
    doc[0].get_pixmap(dpi=100).save(png)
    doc.close()

    # DOCX：文字-图片-文字，外加一个 OLE 内嵌对象
    doc = DocxDocument()
    doc.add_paragraph("图片前正文")
    doc.add_picture(str(png), width=Inches(1.0))
    doc.add_paragraph("图片后正文")
    payload = b"embedded-payload"
    ole = Part(
        PackURI("/word/embeddings/oleObject1.bin"),
        "application/vnd.openxmlformats-officedocument.oleObject",
        payload,
        doc.part.package,
    )
    doc.part.relate_to(ole, RT.OLE_OBJECT)
    doc.save(d / "img.docx")

    # DOCX：纯图相册，无任何文本
    album = DocxDocument()
    album.add_picture(str(png), width=Inches(1.0))
    album.save(d / "album.docx")

    # DOCX：图片只出现在页眉，正文无图（验证包级兜底）
    hdr = DocxDocument()
    hdr.add_paragraph("正文没有图")
    hdr.sections[0].header.paragraphs[0].add_run().add_picture(str(png), width=Inches(0.5))
    hdr.save(d / "header_img.docx")

    # XLSX：C3 放一张图
    wb = Workbook()
    ws = wb.active
    ws.title = "数据"
    ws["A1"] = "带图表格"
    ws.add_image(XlImage(str(png)), "C3")
    wb.save(d / "img.xlsx")

    # PPTX：第 1 页纯图，第 2 页只有表格（无 text_frame）
    prs = Presentation()
    s1 = prs.slides.add_slide(prs.slide_layouts[6])
    s1.shapes.add_picture(str(png), PInches(1), PInches(1), width=PInches(2))
    s2 = prs.slides.add_slide(prs.slide_layouts[6])
    tbl = s2.shapes.add_table(2, 2, PInches(1), PInches(1), PInches(4), PInches(1)).table
    tbl.cell(0, 0).text = "表头A"
    tbl.cell(1, 1).text = "值B"
    prs.save(d / "img.pptx")

    # PPTX：只有图表的页（图表文字既不在 text_frame 也不是图片）
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE

    prs = Presentation()
    s = prs.slides.add_slide(prs.slide_layouts[6])
    data = CategoryChartData()
    data.categories = ["Q1", "Q2"]
    data.add_series("销量", (10, 20))
    s.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, PInches(1), PInches(1), PInches(5), PInches(3), data)
    prs.save(d / "chart.pptx")

    # PDF：第 1 页图文混排，第 2 页纯图（模拟扫描件），附一个内嵌附件
    doc = fitz.open()
    p1 = doc.new_page()
    p1.insert_text((72, 100), "Mixed page with readable text and one image " * 2, fontsize=11)
    p1.insert_image(fitz.Rect(72, 200, 272, 400), filename=str(png))
    p2 = doc.new_page()
    p2.insert_image(p2.rect, filename=str(png))
    doc.embfile_add("attachment.csv", b"a,b\n1,2\n", filename="attachment.csv")
    doc.embfile_add("附件_明细.csv", b"c,d\n3,4\n", filename="附件_明细.csv")
    doc.save(d / "mixed.pdf")
    doc.close()


def setUpModule() -> None:
    global TMP
    TMP = Path(tempfile.mkdtemp(prefix="docproc_test_"))
    _build_text(TMP)
    _build_csv(TMP)
    _build_docx(TMP)
    _build_xlsx(TMP)
    _build_pptx(TMP)
    _build_pdf(TMP)
    _build_images(TMP)


def tearDownModule() -> None:
    if TMP and TMP.exists():
        shutil.rmtree(TMP, ignore_errors=True)


# --------------------------------------------------------------------------- #
# 1. 数据模型层
# --------------------------------------------------------------------------- #
UDOC_KEYS = {"file_type", "path", "blocks", "has_risk", "risk_reason", "raw_meta"}
BLOCK_KEYS = {"block_id", "block_type", "content", "page", "meta"}


class TestMakeBlock(unittest.TestCase):
    def test_defaults_applied(self):
        b = dp.make_block("p-1", "text", "内容")
        self.assertEqual(set(b), BLOCK_KEYS)
        self.assertIsNone(b["page"])
        self.assertEqual(b["meta"], {})

    def test_page_and_meta_passthrough(self):
        b = dp.make_block("p-2", "table", "x", page=3, meta={"k": "v"})
        self.assertEqual(b["page"], 3)
        self.assertEqual(b["meta"], {"k": "v"})

    def test_meta_not_shared_between_blocks(self):
        b1 = dp.make_block("a", "text", "1")
        b1["meta"]["mutated"] = True
        b2 = dp.make_block("b", "text", "2")
        self.assertEqual(b2["meta"], {})


class TestCheckNeedFallback(unittest.TestCase):
    @staticmethod
    def _udoc(blocks, has_risk=False):
        return {
            "file_type": ".txt",
            "path": "x.txt",
            "blocks": blocks,
            "has_risk": has_risk,
            "risk_reason": None,
            "raw_meta": {},
        }

    def test_risk_flag_forces_fallback(self):
        d = self._udoc([dp.make_block("r", "text", "足够长的正常文本" * 10)], has_risk=True)
        self.assertTrue(dp.check_need_fallback(d))

    def test_empty_blocks_need_fallback(self):
        self.assertTrue(dp.check_need_fallback(self._udoc([])))

    def test_short_text_needs_fallback(self):
        d = self._udoc([dp.make_block("r", "text", "太短")])
        self.assertTrue(dp.check_need_fallback(d))

    def test_length_boundary_29_vs_30(self):
        self.assertTrue(dp.check_need_fallback(self._udoc([dp.make_block("r", "text", "a" * 29)])))
        self.assertFalse(dp.check_need_fallback(self._udoc([dp.make_block("r", "text", "a" * 30)])))

    def test_text_is_concatenated_across_blocks(self):
        blocks = [dp.make_block(f"b{i}", "text", "a" * 15) for i in range(2)]
        self.assertFalse(dp.check_need_fallback(self._udoc(blocks)))

    def test_whitespace_only_counts_as_short(self):
        d = self._udoc([dp.make_block("r", "text", "   \n\t  " * 20)])
        self.assertTrue(dp.check_need_fallback(d))


class TestUnifiedDocumentContract(unittest.TestCase):
    """接口归一化：每个 Reader 必须返回同构的 UnifiedDocument"""

    samples = [
        "sample.txt", "sample.md", "sample.json", "sample.yaml",
        "sample.csv", "sample.docx", "sample.xlsx", "sample.pptx", "sample.pdf",
    ]

    def test_all_readers_share_same_shape(self):
        for name in self.samples:
            with self.subTest(file=name):
                udoc = dp.load_document(TMP / name)
                self.assertEqual(set(udoc), UDOC_KEYS)
                self.assertIsInstance(udoc["file_type"], str)
                self.assertIsInstance(udoc["has_risk"], bool)
                self.assertIsInstance(udoc["blocks"], list)
                self.assertIsInstance(udoc["raw_meta"], dict)
                self.assertIsInstance(udoc["path"], str)
                for b in udoc["blocks"]:
                    self.assertEqual(set(b), BLOCK_KEYS)
                    self.assertEqual(b["block_type"], b["block_type"].strip())
                    self.assertIn(b["block_type"], {"text", "table", "heading", "image"})
                    self.assertIsInstance(b["content"], str)
                    self.assertIsInstance(b["meta"], dict)
                    self.assertTrue(b["block_id"])


# --------------------------------------------------------------------------- #
# 2. TextReader
# --------------------------------------------------------------------------- #
class TestTextReader(unittest.TestCase):
    def test_plain_text_kept_verbatim(self):
        udoc = dp.load_document(TMP / "sample.txt")
        self.assertEqual(udoc["file_type"], ".txt")
        self.assertFalse(udoc["has_risk"])
        self.assertEqual(len(udoc["blocks"]), 1)
        self.assertEqual(udoc["blocks"][0]["block_id"], "root")
        self.assertEqual(
            udoc["blocks"][0]["content"],
            (TMP / "sample.txt").read_text(encoding="utf-8"),
        )

    def test_gbk_text_decoded_without_mojibake(self):
        """修复验证：GBK 文本不再整段变成替换字符。"""
        udoc = dp.load_document(TMP / "gbk_text.txt")
        self.assertEqual(udoc["raw_meta"]["encoding"], "gb18030")
        content = udoc["blocks"][0]["content"]
        self.assertIn("中文内容测试", content)
        self.assertNotIn("\ufffd", content)

    def test_utf8_bom_stripped(self):
        udoc = dp.load_document(TMP / "bom.txt")
        self.assertEqual(udoc["raw_meta"]["encoding"], "utf-8-sig")
        self.assertTrue(udoc["blocks"][0]["content"].startswith("开头是BOM"))

    def test_markdown_uses_same_reader(self):
        udoc = dp.load_document(TMP / "sample.md")
        self.assertEqual(udoc["file_type"], ".md")
        self.assertIn("# 标题", udoc["blocks"][0]["content"])

    def test_valid_json_is_pretty_printed(self):
        udoc = dp.load_document(TMP / "sample.json")
        content = udoc["blocks"][0]["content"]
        self.assertEqual(json.loads(content), {"name": "测试", "items": [1, 2, 3]})
        self.assertIn("\n", content)  # indent=2 生效

    def test_invalid_json_falls_back_to_raw(self):
        udoc = dp.load_document(TMP / "bad.json")
        self.assertEqual(udoc["blocks"][0]["block_id"], "raw")
        self.assertIn('{"name"', udoc["blocks"][0]["content"])
        # 解析失败必须留痕，但不升级为 has_risk（否则文本文件会被误送去 OCR）
        self.assertIn("parse_error", udoc["raw_meta"])
        self.assertIn("JSONDecodeError", udoc["raw_meta"]["parse_error"])
        self.assertFalse(udoc["has_risk"])

    def test_invalid_yaml_falls_back_to_raw(self):
        udoc = dp.load_document(TMP / "bad.yaml")
        self.assertEqual(udoc["blocks"][0]["block_id"], "raw")
        self.assertIn("unclosed", udoc["blocks"][0]["content"])

    def test_valid_yaml_normalized_to_json(self):
        """CommentedMap 是 dict 子类，可被 json.dumps 直接序列化，YAML 分支正常工作。"""
        udoc = dp.load_document(TMP / "sample.yaml")
        block = udoc["blocks"][0]
        self.assertEqual(block["block_id"], "root")
        self.assertEqual(json.loads(block["content"]), {"name": "测试", "items": [1, 2]})

    def test_missing_file_raises(self):
        with self.assertRaises(FileNotFoundError):
            dp.load_document(TMP / "not_exist.txt")


# --------------------------------------------------------------------------- #
# 3. CsvReader
# --------------------------------------------------------------------------- #
class TestCsvReader(unittest.TestCase):
    def test_normal_csv(self):
        udoc = dp.load_document(TMP / "sample.csv")
        self.assertEqual(udoc["file_type"], ".csv")
        self.assertFalse(udoc["has_risk"])
        block = udoc["blocks"][0]
        self.assertEqual(block["block_id"], "csv-table")
        self.assertEqual(block["block_type"], "table")
        for token in ("Alice", "Bob", "30", "25", "age"):
            self.assertIn(token, block["content"])

    def test_content_is_tab_separated_without_index_or_padding(self):
        """to_string() 的等宽对齐会让"列"只靠肉眼对齐，按 tab 切列只有 1 列"""
        udoc = dp.load_document(TMP / "sample.csv")
        content = udoc["blocks"][0]["content"]
        self.assertEqual(content.split("\n")[0], "name\tage")
        self.assertEqual(content.split("\n")[1], "Alice\t30")
        self.assertEqual(dp.table_shape(content), (3, 2))
        self.assertEqual(dp.table_header(content), ["name", "age"])

    def test_empty_cell_kept_as_empty_field(self):
        """空单元格是网格信息，必须留空位而不是被填成 nan"""
        udoc = dp.load_document(TMP / "nulls.csv")
        lines = udoc["blocks"][0]["content"].split("\n")
        self.assertEqual(lines[1], "1\t")
        self.assertEqual(dp.table_shape(udoc["blocks"][0]["content"]), (2, 2))

    def test_gbk_csv_decoded_and_parsed(self):
        """修复验证：GBK 编码的 CSV 不再整份乱码，也不再无谓标风险。"""
        udoc = dp.load_document(TMP / "gbk.csv")
        self.assertFalse(udoc["has_risk"])
        self.assertEqual(udoc["raw_meta"]["encoding"], "gb18030")
        self.assertIn("张三", udoc["blocks"][0]["content"])
        self.assertIn("28", udoc["blocks"][0]["content"])

    def test_semicolon_delimiter_sniffed(self):
        """修复验证：分号分隔不再被当成单列。"""
        udoc = dp.load_document(TMP / "semicolon.csv")
        self.assertEqual(udoc["raw_meta"]["delimiter"], ";")
        content = udoc["blocks"][0]["content"]
        for token in ("月份", "收入", "备注", "1月", "120"):
            self.assertIn(token, content)

    def test_semicolon_dirty_still_sniffed(self):
        """真实脏样本：分号 + 断裂行。分隔符仍要认对，同时如实标风险。"""
        udoc = dp.load_document(TMP / "semicolon_dirty.csv")
        self.assertEqual(udoc["raw_meta"]["delimiter"], ";")
        self.assertIn("1月", udoc["blocks"][0]["content"])
        self.assertTrue(udoc["has_risk"])
        self.assertTrue(udoc["risk_reason"].startswith("ragged csv"))

    def test_ragged_csv_marks_risk(self):
        """pandas 3 对多余列不报错、静默丢列，必须自己校验列数。"""
        udoc = dp.load_document(TMP / "broken.csv")
        self.assertTrue(udoc["has_risk"])
        self.assertTrue(udoc["risk_reason"].startswith("ragged csv"))
        self.assertIn("header has 2", udoc["risk_reason"])
        self.assertIsNotNone(udoc["raw_meta"]["ragged"])

    def test_empty_csv_marks_risk(self):
        udoc = dp.load_document(TMP / "empty.csv")
        self.assertTrue(udoc["has_risk"])
        self.assertEqual(udoc["risk_reason"], "csv parse failed")
        self.assertEqual(len(udoc["blocks"]), 1)


# --------------------------------------------------------------------------- #
# 4. DocxReader
# --------------------------------------------------------------------------- #
class TestDocxReader(unittest.TestCase):
    def setUp(self):
        self.udoc = dp.load_document(TMP / "sample.docx")

    def test_empty_paragraph_skipped(self):
        texts = [b["content"] for b in self.udoc["blocks"] if b["block_type"] == "text"]
        self.assertEqual(texts, ["第一段正文", "第二段正文"])

    def test_table_serialized_tab_separated(self):
        tables = [b for b in self.udoc["blocks"] if b["block_type"] == "table"]
        self.assertEqual(len(tables), 2)
        self.assertEqual(tables[0]["content"], "A1\tB1\nA2\tB2")

    def test_no_risk_on_clean_docx(self):
        self.assertFalse(self.udoc["has_risk"])

    def test_paragraph_ids_are_sequential(self):
        ids = [b["block_id"] for b in self.udoc["blocks"] if b["block_type"] == "text"]
        self.assertEqual(ids, ["p-1", "p-2"])

    def test_block_ids_unique_across_tables(self):
        """修复验证：表格 id 独立计数，多表不再共用同一 block_id。"""
        ids = [b["block_id"] for b in self.udoc["blocks"]]
        self.assertEqual(ids, ["p-1", "p-2", "table-1", "table-2"])
        self.assertEqual(len(ids), len(set(ids)), f"block_id 重复: {ids}")

    def test_document_order_preserved(self):
        """修复验证：段落与表格按文档真实顺序产出，不再"段落全在前"。"""
        udoc = dp.load_document(TMP / "interleaved.docx")
        self.assertEqual(
            [(b["block_id"], b["block_type"]) for b in udoc["blocks"]],
            [("p-1", "text"), ("table-1", "table"), ("p-2", "text"), ("table-2", "table")],
        )

    def test_raw_meta_counts(self):
        meta = self.udoc["raw_meta"]
        self.assertEqual(meta["paragraph_count"], 2)
        self.assertEqual(meta["table_count"], 2)
        self.assertEqual(meta["image_count"], 0)
        self.assertEqual(meta["attachments"], [])

    def test_reading_corrupted_docx_raises(self):
        bad = TMP / "broken.docx"
        bad.write_bytes(b"not a zip")
        with self.assertRaises(dp.DocumentReadError):
            dp.load_document(bad)


# --------------------------------------------------------------------------- #
# 5. XlsxReader
# --------------------------------------------------------------------------- #
class TestXlsxReader(unittest.TestCase):
    def setUp(self):
        self.udoc = dp.load_document(TMP / "sample.xlsx")
        self.by_id = {b["block_id"]: b for b in self.udoc["blocks"]}

    def test_one_block_per_sheet(self):
        tables = [b["block_id"] for b in self.udoc["blocks"] if b["block_type"] == "table"]
        self.assertEqual(set(tables), {"sheet-数据", "sheet-汇总"})

    def test_sheet_name_becomes_heading(self):
        heads = [(b["block_id"], b["content"], b["meta"]["level"]) for b in self.udoc["blocks"] if b["block_type"] == "heading"]
        self.assertEqual(heads, [("sheet-数据-heading", "数据", 1), ("sheet-汇总-heading", "汇总", 1)])

    def test_sheet_block_is_table(self):
        self.assertEqual(self.by_id["sheet-数据"]["block_type"], "table")

    def test_none_cell_becomes_empty_string(self):
        lines = self.by_id["sheet-数据"]["content"].split("\n")
        self.assertEqual(lines[0], "name\tage")
        self.assertEqual(lines[1], "Alice\t30")
        self.assertEqual(lines[2], "\t-")

    def test_numeric_values_preserved(self):
        self.assertIn("1", self.by_id["sheet-汇总"]["content"])

    def test_no_risk(self):
        self.assertFalse(self.udoc["has_risk"])

    def test_multiline_cell_escaped_and_rows_intact(self):
        udoc = dp.load_document(TMP / "cellmix.xlsx")
        table = next(b for b in udoc["blocks"] if b["block_type"] == "table")
        lines = table["content"].split("\n")
        self.assertEqual(len(lines), 3)  # 3 行记录
        self.assertIn("含\\n换行", lines[1])

    def test_formula_cells_counted(self):
        """公式不会被计算，至少要让上层知道有多少个未求值公式。"""
        udoc = dp.load_document(TMP / "cellmix.xlsx")
        self.assertEqual(udoc["raw_meta"]["formula_cells"], 2)


# --------------------------------------------------------------------------- #
# 6. PptxReader
# --------------------------------------------------------------------------- #
class TestPptxReader(unittest.TestCase):
    def setUp(self):
        self.udoc = dp.load_document(TMP / "sample.pptx")

    def test_blank_slide_skipped(self):
        """两页有内容、一页空白：标题块 + 正文块"""
        self.assertEqual(len(self.udoc["blocks"]), 4)

    def test_page_number_is_slide_index(self):
        self.assertEqual([b["page"] for b in self.udoc["blocks"]], [1, 1, 3, 3])
        self.assertEqual(
            [b["block_id"] for b in self.udoc["blocks"]],
            ["slide-1-title", "slide-1", "slide-3-title", "slide-3"],
        )

    def test_title_placeholder_becomes_heading(self):
        """版式里定义的标题占位符才算标题，正文不重复标题"""
        heads = [b for b in self.udoc["blocks"] if b["block_type"] == "heading"]
        self.assertEqual([b["content"] for b in heads], ["第一页标题", "第三页标题"])
        self.assertTrue(all(b["meta"]["level"] == 1 for b in heads))
        body = next(b for b in self.udoc["blocks"] if b["block_id"] == "slide-1")
        self.assertIn("第一页正文", body["content"])
        self.assertNotIn("第一页标题", body["content"])


# --------------------------------------------------------------------------- #
# 7. PdfReader
# --------------------------------------------------------------------------- #
class TestPdfReader(unittest.TestCase):
    def test_text_pdf(self):
        udoc = dp.load_document(TMP / "sample.pdf")
        self.assertEqual(udoc["file_type"], ".pdf")
        self.assertFalse(udoc["has_risk"])
        self.assertIsNone(udoc["risk_reason"])
        self.assertEqual(udoc["raw_meta"]["page_count"], 2)
        self.assertEqual([b["page"] for b in udoc["blocks"]], [1, 2])
        self.assertIn("Page 1", udoc["blocks"][0]["content"])

    def test_blank_pdf_marked_as_risk(self):
        udoc = dp.load_document(TMP / "blank.pdf")
        self.assertTrue(udoc["has_risk"])
        self.assertIn("scanned", udoc["risk_reason"])

    def test_short_page_marks_risk_with_page_list(self):
        """修复验证：风险按页记录，reason 指明具体页码，不再被最后一页覆盖成模糊描述。"""
        udoc = dp.load_document(TMP / "cover.pdf")
        self.assertTrue(udoc["has_risk"])
        self.assertEqual(udoc["raw_meta"]["risk_pages"], [1])
        self.assertIn("[1]", udoc["risk_reason"])
        self.assertTrue(dp.check_need_fallback(udoc))

    def test_encrypted_pdf_raises_document_read_error(self):
        with self.assertRaises(dp.DocumentReadError) as ctx:
            dp.load_document(TMP / "encrypted.pdf")
        self.assertIn("encrypted", str(ctx.exception))
        self.assertIn("password", str(ctx.exception))

    def test_corrupted_pdf_raises_document_read_error(self):
        bad = TMP / "broken_pdf.pdf"
        bad.write_bytes(b"%PDF-1.4 not really a pdf")
        with self.assertRaises(dp.DocumentReadError):
            dp.load_document(bad)

    def test_short_text_with_small_image_not_flagged_as_scan(self):
        """修复验证：图文页文字少但只配小图，不再被误判为扫描页。"""
        udoc = dp.load_document(TMP / "chartpage.pdf")
        self.assertFalse(udoc["has_risk"])
        self.assertEqual(udoc["raw_meta"]["risk_pages"], [])
        self.assertEqual(udoc["raw_meta"]["image_count"], 1)


# --------------------------------------------------------------------------- #
# 8. PdfRenderer
# --------------------------------------------------------------------------- #
class TestPdfRenderer(unittest.TestCase):
    def setUp(self):
        self.outdir = TMP / "render"
        self.outdir.mkdir(exist_ok=True)

    def test_render_first_page_to_png(self):
        out = self.outdir / "p1.png"
        ret = dp.PdfRenderer.render_page(TMP / "sample.pdf", 1, out)
        self.assertEqual(Path(ret), out)
        self.assertTrue(out.exists())
        self.assertGreater(out.stat().st_size, 1000)
        self.assertEqual(out.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")

    def test_render_second_page_differs_from_first(self):
        p1 = self.outdir / "a.png"
        p2 = self.outdir / "b.png"
        dp.PdfRenderer.render_page(TMP / "sample.pdf", 1, p1)
        dp.PdfRenderer.render_page(TMP / "sample.pdf", 2, p2)
        self.assertNotEqual(p1.read_bytes(), p2.read_bytes())

    def test_dpi_changes_pixel_size(self):
        low = self.outdir / "low.png"
        high = self.outdir / "high.png"
        dp.PdfRenderer.render_page(TMP / "sample.pdf", 1, low, dpi=72)
        dp.PdfRenderer.render_page(TMP / "sample.pdf", 1, high, dpi=200)
        with fitz.open(low) as d:
            w_low = d[0].rect.width
        with fitz.open(high) as d:
            w_high = d[0].rect.width
        self.assertGreater(w_high, w_low)

    def test_page_no_out_of_range_raises(self):
        with self.assertRaises(IndexError):
            dp.PdfRenderer.render_page(TMP / "sample.pdf", 99, self.outdir / "x.png")

    def test_page_no_zero_rejected(self):
        """修复验证：page_no=0 不再静默渲染最后一页。"""
        out = self.outdir / "zero.png"
        with self.assertRaises(ValueError):
            dp.PdfRenderer.render_page(TMP / "sample.pdf", 0, out)
        self.assertFalse(out.exists())

    def test_page_no_negative_rejected(self):
        with self.assertRaises(ValueError):
            dp.PdfRenderer.render_page(TMP / "sample.pdf", -1, self.outdir / "neg.png")

    def test_page_no_non_int_rejected(self):
        with self.assertRaises(TypeError):
            dp.PdfRenderer.render_page(TMP / "sample.pdf", "1", self.outdir / "str.png")


# --------------------------------------------------------------------------- #
# 9. DocumentEditor
# --------------------------------------------------------------------------- #
class TestDocumentEditor(unittest.TestCase):
    def test_edit_existing_block(self):
        udoc = dp.load_document(TMP / "sample.txt")
        self.assertTrue(dp.DocumentEditor.edit_block(udoc, "root", "改写后的内容"))
        self.assertEqual(udoc["blocks"][0]["content"], "改写后的内容")

    def test_edit_missing_block_returns_false(self):
        udoc = dp.load_document(TMP / "sample.txt")
        before = udoc["blocks"][0]["content"]
        self.assertFalse(dp.DocumentEditor.edit_block(udoc, "no-such-id", "x"))
        self.assertEqual(udoc["blocks"][0]["content"], before)

    def test_save_text_utf8_roundtrip(self):
        target = TMP / "saved.txt"
        dp.DocumentEditor.save_text(target, "中文内容\n第二行")
        self.assertEqual(target.read_text(encoding="utf-8"), "中文内容\n第二行")

    def test_save_text_overwrites(self):
        target = TMP / "saved.txt"
        dp.DocumentEditor.save_text(target, "旧")
        dp.DocumentEditor.save_text(target, "新")
        self.assertEqual(target.read_text(encoding="utf-8"), "新")


# --------------------------------------------------------------------------- #
# 10. load_document 分发
# --------------------------------------------------------------------------- #
class TestLoadDocumentDispatch(unittest.TestCase):
    def test_all_supported_extensions_mapped(self):
        expected = {
            ".txt", ".md", ".json", ".yaml", ".yml",
            ".csv", ".docx", ".xlsx", ".pptx", ".pdf",
        }
        self.assertTrue(expected.issubset(set(dp.READER_MAP)))

    def test_extension_case_insensitive(self):
        udoc = dp.load_document(TMP / "UPPER.TXT")
        self.assertEqual(udoc["file_type"], ".txt")

    def test_accepts_str_path(self):
        udoc = dp.load_document(str(TMP / "sample.txt"))
        self.assertEqual(udoc["path"], str(TMP / "sample.txt"))

    def test_unsupported_extension_strict_mode_raises(self):
        with self.assertRaises(dp.UnsupportedFormatError) as ctx:
            dp.load_document(TMP / "unsupported.bin", allow_text_fallback=False)
        self.assertIn(".bin", str(ctx.exception))

    def test_unsupported_extension_text_fallback_issue(self):
        udoc = dp.load_document(TMP / "unsupported.bin")
        issues = dp.doc_issues(udoc)
        self.assertIn("unsupported_ext_text_fallback", [i["code"] for i in issues])
        self.assertEqual(udoc["file_type"], ".bin")

    def test_path_with_uppercase_suffix_object(self):
        p = TMP / "UPPER.TXT"
        self.assertEqual(p.suffix.lower(), ".txt")


# --------------------------------------------------------------------------- #
# 12. 非纯文本：内嵌图片 / 图文混排 / 纯图扫描页 / 内嵌附件
# --------------------------------------------------------------------------- #
class TestDocxImages(unittest.TestCase):
    def setUp(self):
        self.udoc = dp.load_document(TMP / "img.docx")
        self.images = [b for b in self.udoc["blocks"] if b["block_type"] == "image"]

    def test_image_keeps_original_position(self):
        self.assertEqual(
            [b["block_type"] for b in self.udoc["blocks"]], ["text", "image", "text"]
        )

    def test_image_meta_complete(self):
        self.assertEqual(len(self.images), 1)
        meta = self.images[0]["meta"]
        self.assertTrue(meta["part"].startswith("word/media/"))
        self.assertEqual(meta["ext"], "png")
        self.assertGreater(meta["size_bytes"], 100)
        self.assertEqual(meta["location"], "body")
        self.assertEqual(meta["anchor"], "p-1")
        self.assertGreater(meta["width_px"], 0)
        self.assertGreater(meta["height_px"], 0)
        self.assertIsNone(meta["bbox"])  # 非 PDF 无页面坐标

    def test_image_label_is_human_readable(self):
        self.assertTrue(self.images[0]["content"].startswith("[图片] png"))

    def test_export_images_to_disk(self):
        out = TMP / "exp_docx"
        files = dp.export_images(self.udoc, out)
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].read_bytes()[:4], b"\x89PNG")

    def test_attachment_detected_and_exported(self):
        meta = self.udoc["raw_meta"]
        self.assertEqual(meta["attachment_count"], 1)
        self.assertEqual(meta["attachments"][0]["name"], "oleObject1.bin")
        self.assertEqual(meta["attachments"][0]["ext"], ".bin")
        files = dp.export_attachments(self.udoc, TMP / "exp_docx_att")
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].read_bytes(), b"embedded-payload")

    def test_image_only_docx_needs_fallback(self):
        udoc = dp.load_document(TMP / "album.docx")
        self.assertEqual(udoc["raw_meta"]["image_count"], 1)
        self.assertEqual([b["block_type"] for b in udoc["blocks"]], ["image"])
        self.assertTrue(dp.check_need_fallback(udoc))

    def test_multiline_cell_escaped_in_table(self):
        """单元格内换行必须转义，否则一行会被拆成两行、列对不齐。"""
        udoc = dp.load_document(TMP / "multiline_table.docx")
        table = [b for b in udoc["blocks"] if b["block_type"] == "table"][0]
        lines = table["content"].split("\n")
        self.assertEqual(len(lines), 2)  # 两行记录，不是三行
        self.assertIn("含\\n换行", lines[1])

    def test_header_image_caught_by_package_scan(self):
        """页眉图不在正文 body 里，API 抓不到，靠 zip 目录兜底"""
        udoc = dp.load_document(TMP / "header_img.docx")
        imgs = [b for b in udoc["blocks"] if b["block_type"] == "image"]
        self.assertEqual(len(imgs), 1)
        self.assertEqual(imgs[0]["meta"]["location"], "package")
        self.assertIsNone(imgs[0]["meta"]["anchor"])
        self.assertTrue(imgs[0]["meta"]["part"].startswith("word/media/"))


class TestXlsxImages(unittest.TestCase):
    def setUp(self):
        self.udoc = dp.load_document(TMP / "img.xlsx")
        self.images = [b for b in self.udoc["blocks"] if b["block_type"] == "image"]

    def test_image_anchor_restored(self):
        self.assertEqual(len(self.images), 1)
        meta = self.images[0]["meta"]
        self.assertEqual(meta["anchor"], "C3")
        self.assertEqual(meta["location"], "sheet-数据")
        self.assertTrue(meta["part"].startswith("xl/media/"))

    def test_sheet_text_still_readable(self):
        table = next(b for b in self.udoc["blocks"] if b["block_type"] == "table")
        self.assertIn("带图表格", table["content"])

    def test_export_images(self):
        files = dp.export_images(self.udoc, TMP / "exp_xlsx")
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].read_bytes()[:4], b"\x89PNG")


class TestPptxImagesAndTables(unittest.TestCase):
    def setUp(self):
        self.udoc = dp.load_document(TMP / "img.pptx")

    def test_picture_slide_yields_image_block(self):
        imgs = [b for b in self.udoc["blocks"] if b["block_type"] == "image"]
        self.assertEqual(len(imgs), 1)
        self.assertEqual(imgs[0]["page"], 1)
        self.assertEqual(imgs[0]["meta"]["location"], "slide-1")
        self.assertEqual(imgs[0]["meta"]["ext"], "png")

    def test_table_slide_text_not_lost(self):
        """修复验证：表格是 GraphicFrame，无 text_frame，之前整页被丢成空文档。"""
        tables = [b for b in self.udoc["blocks"] if b["block_type"] == "table"]
        self.assertEqual(len(tables), 1)
        self.assertEqual(tables[0]["page"], 2)
        self.assertIn("表头A", tables[0]["content"])
        self.assertIn("值B", tables[0]["content"])

    def test_export_images(self):
        files = dp.export_images(self.udoc, TMP / "exp_pptx")
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].read_bytes()[:4], b"\x89PNG")


class TestPptxShapeTree(unittest.TestCase):
    """分组图形（GROUP）里的图片/表格在顶层 shapes 中不可见，必须递归展平"""

    def test_group_shapes_flattened(self):
        from types import SimpleNamespace

        from pptx.enum.shapes import MSO_SHAPE_TYPE

        pic = SimpleNamespace(shape_type=MSO_SHAPE_TYPE.PICTURE)
        nested = SimpleNamespace(shape_type=MSO_SHAPE_TYPE.PICTURE)
        inner_group = SimpleNamespace(shape_type=MSO_SHAPE_TYPE.GROUP, shapes=[nested])
        group = SimpleNamespace(shape_type=MSO_SHAPE_TYPE.GROUP, shapes=[pic, inner_group])
        top = SimpleNamespace(shape_type=MSO_SHAPE_TYPE.AUTO_SHAPE)

        flat = list(dp.iter_shapes([top, group]))
        self.assertEqual(len(flat), 3)
        pictures = [s for s in flat if s.shape_type == MSO_SHAPE_TYPE.PICTURE]
        self.assertEqual(len(pictures), 2)
        self.assertEqual(flat[0].shape_type, MSO_SHAPE_TYPE.AUTO_SHAPE)


class TestPptxChart(unittest.TestCase):
    def setUp(self):
        self.udoc = dp.load_document(TMP / "chart.pptx")

    def test_chart_serialized_as_table(self):
        """图表既非文本也无 text_frame，需按类别/系列转成结构化表格。"""
        tables = [b for b in self.udoc["blocks"] if b["block_type"] == "table"]
        self.assertEqual(len(tables), 1)
        content = tables[0]["content"]
        self.assertIn("[图表]", content)
        self.assertIn("Q1", content)
        self.assertIn("销量", content)
        self.assertIn("10", content)

    def test_chart_slide_not_empty(self):
        self.assertGreater(len(self.udoc["blocks"]), 0)


class TestImageMetaContract(unittest.TestCase):
    def test_all_image_meta_share_same_keys(self):
        for name in ("img.docx", "header_img.docx", "img.xlsx", "img.pptx", "mixed.pdf"):
            with self.subTest(file=name):
                udoc = dp.load_document(TMP / name)
                for b in udoc["blocks"]:
                    if b["block_type"] == "image":
                        self.assertEqual(set(b["meta"]), set(dp.IMAGE_META_KEYS))


class TestPdfMixedContent(unittest.TestCase):
    def setUp(self):
        self.udoc = dp.load_document(TMP / "mixed.pdf")

    def test_text_and_image_coexist_on_same_page(self):
        page1 = [b["block_type"] for b in self.udoc["blocks"] if b["page"] == 1]
        self.assertIn("text", page1)
        self.assertIn("image", page1)

    def test_image_only_page_flagged_as_risk(self):
        self.assertTrue(self.udoc["has_risk"])
        self.assertEqual(self.udoc["raw_meta"]["risk_pages"], [2])
        self.assertEqual(self.udoc["raw_meta"]["image_count"], 2)

    def test_image_meta_uses_xref(self):
        img = [b for b in self.udoc["blocks"] if b["block_type"] == "image"][0]
        self.assertTrue(img["meta"]["part"].startswith("pdf:xref="))
        self.assertEqual(img["meta"]["ext"], "png")
        self.assertGreater(img["meta"]["width_px"], 0)

    def test_image_bbox_from_page(self):
        img = [b for b in self.udoc["blocks"] if b["block_type"] == "image"][0]
        bbox = img["meta"]["bbox"]
        self.assertIsNotNone(bbox)
        self.assertEqual(len(bbox), 4)
        self.assertLess(bbox[0], bbox[2])
        self.assertLess(bbox[1], bbox[3])

    def test_export_both_images(self):
        files = dp.export_images(self.udoc, TMP / "exp_pdf_img")
        self.assertEqual(len(files), 2)
        for f in files:
            self.assertEqual(f.read_bytes()[:4], b"\x89PNG")

    def test_embedded_attachment(self):
        atts = self.udoc["raw_meta"]["attachments"]
        self.assertEqual(len(atts), 2)
        self.assertEqual(atts[0]["name"], "attachment.csv")
        self.assertEqual(atts[0]["size_bytes"], 8)
        files = dp.export_attachments(self.udoc, TMP / "exp_pdf_att")
        self.assertEqual(len(files), 2)
        self.assertEqual(files[0].read_bytes(), b"a,b\n1,2\n")

    def test_cjk_attachment_name_not_mojibake(self):
        """PDF 内嵌文件名是 UTF-8 字节按 latin-1 解出的乱码时，必须修复"""
        names = [a["name"] for a in self.udoc["raw_meta"]["attachments"]]
        self.assertIn("附件_明细.csv", names)


class TestExportHelpers(unittest.TestCase):
    def test_export_creates_missing_dirs(self):
        udoc = dp.load_document(TMP / "img.docx")
        out = TMP / "deep" / "nested" / "dir"
        files = dp.export_images(udoc, out)
        self.assertTrue(out.is_dir())
        self.assertEqual(len(files), 1)

    def test_pure_text_doc_yields_nothing(self):
        udoc = dp.load_document(TMP / "sample.txt")
        self.assertEqual(dp.export_images(udoc, TMP / "exp_txt"), [])
        self.assertEqual(dp.export_attachments(udoc, TMP / "exp_txt"), [])

    def test_export_images_idempotent(self):
        udoc = dp.load_document(TMP / "img.docx")
        out = TMP / "exp_twice"
        first = dp.export_images(udoc, out)
        second = dp.export_images(udoc, out)
        self.assertEqual([p.name for p in first], [p.name for p in second])
        self.assertEqual(len(list(out.iterdir())), 1)


class TestFallbackIgnoresImagePlaceholders(unittest.TestCase):
    def test_short_text_plus_image_still_needs_fallback(self):
        udoc = {
            "file_type": ".docx",
            "path": "x.docx",
            "blocks": [
                dp.make_block("p-1", "text", "只有二十来个字"),
                dp.make_image_block("img-1", "word/media/image1.png", "png", 999, "body", width_px=800, height_px=600),
            ],
            "has_risk": False,
            "risk_reason": None,
            "raw_meta": {},
        }
        self.assertTrue(dp.check_need_fallback(udoc))


# --------------------------------------------------------------------------- #
# 13. 资源释放（长跑批处理场景下文件句柄不释放会耗尽内存/句柄）
# --------------------------------------------------------------------------- #
class TestResourceHygiene(unittest.TestCase):
    """批量处理场景下的句柄释放：read_only 工作簿 / PDF Document 必须 close"""

    @staticmethod
    def _fake_wb():
        sheet = mock.MagicMock()
        sheet.title = "S"
        sheet.iter_rows.return_value = iter([("a", 1)])
        wb = mock.MagicMock()
        wb.worksheets = [sheet]
        wb.__enter__.return_value = wb
        return wb

    def test_xlsx_workbook_closed(self):
        wb = self._fake_wb()
        with mock.patch.object(dp, "load_workbook", return_value=wb):
            dp.XlsxReader.read(TMP / "sample.xlsx")
        wb.close.assert_called_once()

    def test_xlsx_workbook_closed_on_error(self):
        wb = self._fake_wb()
        wb.worksheets[0].iter_rows.side_effect = RuntimeError("boom")
        with mock.patch.object(dp, "load_workbook", return_value=wb):
            with self.assertRaises(RuntimeError):
                dp.XlsxReader.read(TMP / "sample.xlsx")
        wb.close.assert_called_once()

    def test_pdf_reader_closes_document(self):
        page = mock.MagicMock()
        page.get_text.return_value = "plenty of text on this page for the reader"
        doc = mock.MagicMock()
        doc.__iter__.return_value = iter([page])
        doc.__len__.return_value = 1
        doc.__enter__.return_value = doc
        doc.needs_pass = False
        with mock.patch.object(dp.fitz, "open", return_value=doc):
            dp.PdfReader.read(TMP / "sample.pdf")
        # fitz.Document 走 with 协议在 __exit__ 里释放文件，故断言上下文退出
        doc.__exit__.assert_called_once()

    def test_pdf_renderer_closes_document(self):
        page = mock.MagicMock()
        doc = mock.MagicMock()
        doc.__len__.return_value = 1
        doc.__enter__.return_value = doc
        doc.__getitem__.return_value = page
        doc.needs_pass = False
        with mock.patch.object(dp.fitz, "open", return_value=doc):
            dp.PdfRenderer.render_page(TMP / "sample.pdf", 1, TMP / "mock.png")
        doc.__exit__.assert_called_once()

    def test_pdf_document_closed_on_real_file(self):
        """真实文件：读完后句柄已释放，Windows 下可立即改名/删除"""
        p = TMP / "lock.pdf"
        shutil.copy(TMP / "sample.pdf", p)
        dp.load_document(p)
        moved = TMP / "lock_moved.pdf"
        p.rename(moved)  # 句柄未释放时 Windows 会抛 PermissionError
        moved.rename(p)



# --------------------------------------------------------------------------- #
# 14. 索引层与分段取数：manifest / slice_document / slice_table_rows
#     验收口径不是"省了多少 token"，而是"信息是否守恒"：索引能逐项对回 blocks
# --------------------------------------------------------------------------- #
def _table_udoc(content: str) -> dict:
    return {
        "file_type": ".csv",
        "path": "t.csv",
        "blocks": [dp.make_block("t-1", "table", content)],
        "has_risk": False,
        "risk_reason": None,
        "raw_meta": {},
    }


class TestTokenEstimate(unittest.TestCase):
    def test_empty_is_zero(self):
        self.assertEqual(dp.estimate_tokens(""), 0)

    def test_monotonic(self):
        self.assertGreater(dp.estimate_tokens("中文内容" * 100), dp.estimate_tokens("中文内容"))

    def test_cjk_costs_more_than_ascii_per_char(self):
        self.assertGreater(dp.estimate_tokens("中" * 10), dp.estimate_tokens("a" * 10))


class TestTableShapeAndHeader(unittest.TestCase):
    def test_shape_from_tab_rows(self):
        self.assertEqual(dp.table_shape("h1\th2\nr1\tr2\nr3\tr4"), (3, 2))

    def test_empty_table(self):
        self.assertEqual(dp.table_shape(""), (0, 0))

    def test_header_is_first_row(self):
        self.assertEqual(dp.table_header("名称\t金额\nA\t1"), ["名称", "金额"])

    def test_chart_title_not_counted_as_row(self):
        content = "[图表] 销量\n类别\t销量\nQ1\t10\nQ2\t20"
        self.assertEqual(dp.table_shape(content), (3, 2))
        self.assertEqual(dp.table_header(content), ["类别", "销量"])

    def test_ragged_rows_use_max_width(self):
        self.assertEqual(dp.table_shape("a\tb\nc")[1], 2)


class TestImageTier(unittest.TestCase):
    def test_tier_boundaries(self):
        self.assertEqual(dp.image_tier({"width_px": 900, "height_px": 1200}), "整页")
        self.assertEqual(dp.image_tier({"width_px": 600, "height_px": 400}), "大图")
        self.assertEqual(dp.image_tier({"width_px": 16, "height_px": 16}), "行内")

    def test_missing_dims_fall_back_to_inline(self):
        self.assertEqual(dp.image_tier({}), "行内")
        self.assertEqual(dp.image_tier({"width_px": None, "height_px": None}), "行内")

    def test_tier_does_not_mutate_meta(self):
        meta = {"width_px": 900, "height_px": 1200}
        dp.image_tier(meta)
        self.assertEqual(set(meta), {"width_px", "height_px"})


class TestManifest(unittest.TestCase):
    """索引必须与 blocks 一一对应，不能多也不能少"""

    @classmethod
    def setUpClass(cls):
        cls.cases = {
            "pdf": dp.load_document(TMP / "mixed.pdf"),
            "docx": dp.load_document(TMP / "img.docx"),
            "docx_table": dp.load_document(TMP / "sample.docx"),
            "pptx": dp.load_document(TMP / "chart.pptx"),
            "csv": dp.load_document(TMP / "sample.csv"),
            "album": dp.load_document(TMP / "album.docx"),
        }

    def test_block_count_conserved(self):
        for name, udoc in self.cases.items():
            with self.subTest(name=name):
                man = dp.manifest(udoc)
                self.assertEqual(man["totals"]["blocks"], len(udoc["blocks"]))
                self.assertEqual(sum(len(p["blocks"]) for p in man["pages"]), len(udoc["blocks"]))

    def test_block_order_preserved(self):
        for name, udoc in self.cases.items():
            with self.subTest(name=name):
                flat = [b["block_id"] for p in dp.manifest(udoc)["pages"] for b in p["blocks"]]
                self.assertEqual(flat, [b["block_id"] for b in udoc["blocks"]])

    def test_table_shape_matches_content(self):
        for name, udoc in self.cases.items():
            man = dp.manifest(udoc)
            for idx in [b for p in man["pages"] for b in p["blocks"] if b["block_type"] == "table"]:
                with self.subTest(name=name, block=idx["block_id"]):
                    block = next(b for b in udoc["blocks"] if b["block_id"] == idx["block_id"])
                    rows, cols = dp.table_shape(block["content"])
                    self.assertEqual((idx["rows"], idx["cols"]), (rows, cols))

    def test_image_tier_matches_meta(self):
        for name, udoc in self.cases.items():
            man = dp.manifest(udoc)
            for idx in [b for p in man["pages"] for b in p["blocks"] if b["block_type"] == "image"]:
                with self.subTest(name=name, block=idx["block_id"]):
                    block = next(b for b in udoc["blocks"] if b["block_id"] == idx["block_id"])
                    self.assertEqual(idx["tier"], dp.image_tier(block["meta"]))
                    self.assertEqual(idx["ext"], block["meta"]["ext"])

    def test_totals_match_raw_meta(self):
        pdf = self.cases["pdf"]
        man = dp.manifest(pdf)
        self.assertEqual(man["page_count"], pdf["raw_meta"]["page_count"])
        self.assertEqual(man["totals"]["images"], pdf["raw_meta"]["image_count"])
        self.assertEqual(man["totals"]["attachments"], pdf["raw_meta"]["attachment_count"])

    def test_text_chars_exclude_image_placeholders(self):
        udoc = self.cases["album"]
        man = dp.manifest(udoc)
        self.assertEqual(man["totals"]["text_chars"], 0)
        self.assertGreater(len(udoc["blocks"]), 0)

    def test_preview_is_truncated_not_full_text(self):
        udoc = {
            "file_type": ".txt",
            "path": "x.txt",
            "blocks": [dp.make_block("root", "text", "长" * 200)],
            "has_risk": False,
            "risk_reason": None,
            "raw_meta": {},
        }
        man = dp.manifest(udoc, preview_chars=10)
        idx = man["pages"][0]["blocks"][0]
        self.assertEqual(len(idx["preview"]), 10)
        self.assertEqual(idx["chars"], 200)

    def test_manifest_carries_risk_and_attachments(self):
        man = dp.manifest(self.cases["pdf"])
        self.assertTrue(man["risk"]["has_risk"])
        self.assertIn("pages", man["risk"]["reason"])
        self.assertEqual(len(man["attachments"]), 2)

    def test_manifest_does_not_mutate_document(self):
        udoc = self.cases["docx"]
        before = [(b["block_id"], b["content"]) for b in udoc["blocks"]]
        dp.manifest(udoc)
        self.assertEqual([(b["block_id"], b["content"]) for b in udoc["blocks"]], before)

    def test_manifest_is_json_serializable(self):
        """上层软件要能直接收 JSON，不能有 Path / set 之类的非序列化对象"""
        for name, udoc in self.cases.items():
            with self.subTest(name=name):
                payload = json.dumps(dp.manifest(udoc), ensure_ascii=False)
                self.assertIsInstance(json.loads(payload), dict)

    def test_file_size_readable(self):
        man = dp.manifest(self.cases["pdf"])
        self.assertEqual(man["file_size_bytes"], (TMP / "mixed.pdf").stat().st_size)

    def test_page_chars_sum_to_total(self):
        for name, udoc in self.cases.items():
            with self.subTest(name=name):
                man = dp.manifest(udoc)
                self.assertEqual(sum(p["chars"] for p in man["pages"]), man["totals"]["text_chars"])

    def test_totals_prompt_chars_matches_render(self):
        for name, udoc in self.cases.items():
            with self.subTest(name=name):
                self.assertEqual(
                    dp.manifest(udoc)["totals"]["prompt_chars"],
                    len(dp.render_blocks(udoc["blocks"])),
                )

    def test_page_est_tokens_present(self):
        man = dp.manifest(self.cases["pdf"])
        self.assertTrue(all("est_tokens" in p and p["est_tokens"] >= 0 for p in man["pages"]))


# --------------------------------------------------------------------------- #
# 15. 标题层级与大纲：只认文件里定义过的标题，不猜
# --------------------------------------------------------------------------- #
class TestHeadingExtraction(unittest.TestCase):
    def test_docx_heading_styles_detected(self):
        udoc = dp.load_document(TMP / "headings.docx")
        heads = [(b["content"], b["meta"]["level"]) for b in udoc["blocks"] if b["block_type"] == "heading"]
        self.assertEqual(
            heads,
            [("产品手册", 1), ("第一章 安装", 2), ("第二章 登录", 2), ("附录", 1)],
        )

    def test_normal_paragraph_is_not_heading(self):
        udoc = dp.load_document(TMP / "sample.docx")
        self.assertEqual([b for b in udoc["blocks"] if b["block_type"] == "heading"], [])

    def test_heading_source_is_style(self):
        udoc = dp.load_document(TMP / "headings.docx")
        heads = [b for b in udoc["blocks"] if b["block_type"] == "heading"]
        self.assertTrue(all(b["meta"]["source"] == "style" for b in heads))

    def test_docx_level_parser(self):
        from unittest import mock

        for style_name, expected in (("Heading 1", 1), ("Heading 3", 3), ("标题 2", 2), ("Title", 1), ("Normal", None)):
            with self.subTest(style=style_name):
                para = mock.MagicMock()
                para.style.name = style_name
                para.style.base_style = None
                self.assertEqual(dp.docx_heading_level(para), expected)

    def test_pdf_bookmarks_become_headings(self):
        udoc = dp.load_document(TMP / "toc.pdf")
        heads = [(b["content"], b["meta"]["level"], b["page"]) for b in udoc["blocks"] if b["block_type"] == "heading"]
        self.assertEqual(
            heads,
            [("第一章 概述", 1, 1), ("1.1 背景", 2, 1), ("第二章 结论", 1, 3)],
        )

    def test_pdf_without_bookmarks_has_no_heading(self):
        """没有书签就不产出标题，不靠字号猜"""
        udoc = dp.load_document(TMP / "sample.pdf")
        self.assertEqual([b for b in udoc["blocks"] if b["block_type"] == "heading"], [])

    def test_xlsx_sheet_name_is_heading(self):
        udoc = dp.load_document(TMP / "sample.xlsx")
        heads = [b["content"] for b in udoc["blocks"] if b["block_type"] == "heading"]
        self.assertEqual(heads, ["数据", "汇总"])

    def test_pptx_blank_layout_has_no_heading(self):
        """空白版式没有 title 占位符 -> 不产出标题"""
        udoc = dp.load_document(TMP / "img.pptx")
        self.assertEqual([b for b in udoc["blocks"] if b["block_type"] == "heading"], [])


class TestOutline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.udoc = dp.load_document(TMP / "headings.docx")

    def test_outline_levels_and_titles(self):
        out = dp.outline(self.udoc)
        self.assertEqual([(o["level"], o["title"]) for o in out],
                         [(1, "产品手册"), (2, "第一章 安装"), (2, "第二章 登录"), (1, "附录")])

    def test_outline_section_chars_and_first_sentence(self):
        out = {o["title"]: o for o in dp.outline(self.udoc)}
        self.assertEqual(out["第一章 安装"]["first_sentence"], "双击安装包完成安装。")
        self.assertEqual(out["第一章 安装"]["chars"], len("双击安装包完成安装。"))

    def test_outline_matches_block_ids(self):
        heads = [b["block_id"] for b in self.udoc["blocks"] if b["block_type"] == "heading"]
        self.assertEqual([o["block_id"] for o in dp.outline(self.udoc)], heads)

    def test_outline_empty_when_no_headings(self):
        self.assertEqual(dp.outline(dp.load_document(TMP / "sample.docx")), [])

    def test_manifest_carries_outline(self):
        man = dp.manifest(self.udoc)
        self.assertEqual(len(man["outline"]), 4)
        self.assertEqual(man["outline"][1]["title"], "第一章 安装")

    def test_render_manifest_shows_outline(self):
        text = dp.render_manifest(dp.manifest(self.udoc))
        self.assertIn("大纲:", text)
        self.assertIn("产品手册", text)
        self.assertIn("  第一章 安装", text)  # level 2 缩进

    def test_heading_not_repeated_in_block_list(self):
        """标题只在大纲出现一次，块清单不重复；结构化数据仍完整保留"""
        man = dp.manifest(self.udoc)
        text = dp.render_manifest(man)
        self.assertEqual(text.count("第一章 安装"), 1)
        self.assertTrue(any(b["block_type"] == "heading" for p in man["pages"] for b in p["blocks"]))

    def test_outline_is_cheap_on_long_doc(self):
        """长文档上大纲远比全文便宜，这才是骨架的价值"""
        p = TMP / "outline_big.docx"
        doc = DocxDocument()
        for i in range(20):
            doc.add_heading(f"第{i}章 条款", level=1)
            doc.add_paragraph("甲方应按约定支付服务费用，逾期按日计息。" * 40)
        doc.save(p)
        udoc = dp.load_document(p)
        self.assertEqual(len(dp.outline(udoc)), 20)
        heads = len(json.dumps(dp.outline(udoc), ensure_ascii=False))
        full = len(dp.render_blocks(udoc["blocks"]))
        self.assertLess(heads / full, 0.5)


class TestSliceBySection(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.udoc = dp.load_document(TMP / "headings.docx")

    def test_section_returns_heading_and_its_body_only(self):
        sub = dp.slice_document(self.udoc, section="第一章 安装")
        self.assertEqual([b["content"] for b in sub["blocks"]], ["第一章 安装", "双击安装包完成安装。"])

    def test_section_stops_at_same_level_heading(self):
        sub = dp.slice_document(self.udoc, section="产品手册")
        # level 1 的产品手册到下一个 level 1（附录）为止，中间包含两个 level 2 章节
        titles = [b["content"] for b in sub["blocks"]]
        self.assertIn("第一章 安装", titles)
        self.assertIn("第二章 登录", titles)
        self.assertNotIn("附录", titles)

    def test_section_partial_match(self):
        sub = dp.slice_document(self.udoc, section="安装")
        self.assertEqual(sub["blocks"][0]["content"], "第一章 安装")

    def test_section_not_found_raises(self):
        with self.assertRaises(dp.BlockNotFoundError):
            dp.slice_document(self.udoc, section="不存在的章节")

    def test_section_recorded_in_slice_meta(self):
        sub = dp.slice_document(self.udoc, section="附录")
        self.assertEqual(sub["raw_meta"]["slice"]["section"], "附录")


class TestRouteDecision(unittest.TestCase):

    def test_small_doc_routes_to_full(self):
        man = dp.manifest(dp.load_document(TMP / "sample.txt"))
        self.assertEqual(man["decision"]["route"], "full")
        self.assertIn("阈值", man["decision"]["reason"])

    def test_big_doc_routes_to_index(self):
        p = TMP / "big_route.csv"
        lines = ["编号,客户名称,金额"]
        for i in range(400):
            lines.append(f"{i},某某科技有限公司{i},{i * 3}")
        p.write_text("\n".join(lines), encoding="utf-8")
        man = dp.manifest(dp.load_document(p))
        self.assertEqual(man["decision"]["route"], "index")
        self.assertGreater(man["decision"]["prompt_chars"], man["decision"]["threshold_chars"])

    def test_decision_agrees_with_render_for_prompt(self):
        """decision.route 与实际选路必须一致，不能两套判断"""
        for name in ("sample.txt", "mixed.pdf", "big_route.csv"):
            with self.subTest(file=name):
                udoc = dp.load_document(TMP / name)
                route = dp.manifest(udoc)["decision"]["route"]
                out = dp.render_for_prompt(udoc)
                if route == "full":
                    self.assertNotIn("正文:\n", out)
                else:
                    self.assertIn("正文:\n", out)


class TestRenderManifest(unittest.TestCase):
    def test_page_labels_present(self):
        man = dp.manifest(dp.load_document(TMP / "mixed.pdf"))
        text = dp.render_manifest(man)
        self.assertIn("第1页:", text)
        self.assertIn("第2页:", text)

    def test_manifest_much_smaller_on_content_heavy_doc(self):
        """长块文档：索引远小于全文，这才是索引的收益场景

        索引开销是按块计的，块内内容越长收益越大（PDF 页、长条款、大表都是这个形态）。
        """
        p = TMP / "long_paras.docx"
        doc = DocxDocument()
        clause = (
            "甲方应按本条约定的时间、方式与账户信息支付服务费用，逾期支付的，每逾期一日按未付金额的万分之五计收违约金；"
            "乙方应在收到款项后五个工作日内开具等额增值税专用发票，发票信息有误的应在三个工作日内换开。"
        )
        for i in range(50):
            doc.add_paragraph(f"第{i}条：" + clause * 3)
        doc.save(p)
        udoc = dp.load_document(p)
        man_text = dp.render_manifest(dp.manifest(udoc))
        full = dp.render_blocks(udoc["blocks"])
        self.assertLess(len(man_text) / len(full), 0.2)

    def test_manifest_low_gain_on_many_short_blocks(self):
        """短块文档：索引与全文体积接近，索引不划算 —— 直接读全文即可

        索引的开销是按块计的（id/类型/字数），短块摊不平，这是结构性限制。
        """
        p = TMP / "short_paras.docx"
        doc = DocxDocument()
        for i in range(100):
            doc.add_paragraph(f"第{i}条：按约定付款。")
        doc.save(p)
        udoc = dp.load_document(p)
        ratio = len(dp.render_manifest(dp.manifest(udoc))) / len(dp.render_blocks(udoc["blocks"]))
        self.assertGreater(ratio, 0.4)

    def test_short_block_has_no_preview(self):
        """短块不重复正文：避免索引退化成全文副本"""
        udoc = {
            "file_type": ".txt",
            "path": "x.txt",
            "blocks": [dp.make_block("root", "text", "很短的一句")],
            "has_risk": False,
            "risk_reason": None,
            "raw_meta": {},
        }
        idx = dp.manifest(udoc)["pages"][0]["blocks"][0]
        self.assertNotIn("preview", idx)
        self.assertEqual(idx["chars"], 5)

    def test_manifest_has_fixed_overhead_on_tiny_doc(self):
        """索引有固定开销：极短文档上索引可能比全文更长，调用方应按体量选择"""
        udoc = dp.load_document(TMP / "sample.pdf")
        self.assertGreater(
            len(dp.render_manifest(dp.manifest(udoc))),
            len(dp.render_blocks(udoc["blocks"])),
        )

    def test_table_and_image_lines_are_structured(self):
        man = dp.manifest(dp.load_document(TMP / "img.pptx"))
        text = dp.render_manifest(man)
        self.assertIn("表格", text)
        self.assertIn("图片", text)


class TestSliceDocument(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pdf = dp.load_document(TMP / "mixed.pdf")
        cls.docx = dp.load_document(TMP / "img.docx")

    def test_no_filter_returns_everything_in_order(self):
        sub = dp.slice_document(self.docx)
        self.assertEqual(
            [b["content"] for b in sub["blocks"]],
            [b["content"] for b in self.docx["blocks"]],
        )

    def test_slice_by_page_matches_filter(self):
        for page in (1, 2):
            with self.subTest(page=page):
                sub = dp.slice_document(self.pdf, page=page)
                expected = [b for b in self.pdf["blocks"] if b["page"] == page]
                self.assertEqual([b["block_id"] for b in sub["blocks"]], [b["block_id"] for b in expected])

    def test_page_slices_concatenate_to_full_text(self):
        """分段取数不丢内容：各段按序拼接 == 全文"""
        pages = sorted({b["page"] for b in self.pdf["blocks"] if b["page"] is not None})
        parts = [dp.render_blocks(dp.slice_document(self.pdf, page=p)["blocks"]) for p in pages]
        self.assertEqual("\n".join(parts), dp.render_blocks(self.pdf["blocks"]))

    def test_slice_by_block_type(self):
        sub = dp.slice_document(self.docx, block_type="image")
        self.assertTrue(sub["blocks"])
        self.assertTrue(all(b["block_type"] == "image" for b in sub["blocks"]))

    def test_slice_by_ids_follows_document_order(self):
        ids = [b["block_id"] for b in self.docx["blocks"]]
        sub = dp.slice_document(self.docx, block_ids=list(reversed(ids)))
        self.assertEqual([b["block_id"] for b in sub["blocks"]], ids)

    def test_slice_missing_id_raises(self):
        with self.assertRaises(dp.BlockNotFoundError):
            dp.slice_document(self.docx, block_ids=["不存在"])

    def test_error_message_suggests_close_match(self):
        """LLM 打错 id 要能自愈：错误里带近似匹配与可用 id 清单"""
        with self.assertRaises(dp.BlockNotFoundError) as ctx:
            dp.slice_document(self.docx, block_ids=["imge-1"])
        msg = str(ctx.exception)
        self.assertIn("did you mean", msg)
        self.assertIn("img-1", msg)
        self.assertIn("available", msg)

    def test_table_row_error_lists_available_ids(self):
        udoc = _table_udoc("h\tk\n1\t2")
        with self.assertRaises(dp.BlockNotFoundError) as ctx:
            dp.slice_table_rows(udoc, "table-9")
        self.assertIn("available", str(ctx.exception))

    def test_slice_records_what_it_returned(self):
        sub = dp.slice_document(self.pdf, page=1)
        self.assertEqual(sub["raw_meta"]["slice"]["page"], 1)
        self.assertEqual(sub["raw_meta"]["slice"]["returned"], len(sub["blocks"]))

    def test_slice_does_not_alias_original(self):
        sub = dp.slice_document(self.docx)
        original = self.docx["blocks"][0]["content"]
        sub["blocks"][0]["content"] = "被改写"
        self.assertEqual(self.docx["blocks"][0]["content"], original)

    def test_slice_keeps_contract_shape(self):
        sub = dp.slice_document(self.pdf)
        self.assertEqual(set(sub), UDOC_KEYS)
        for block in sub["blocks"]:
            self.assertEqual(set(block), BLOCK_KEYS)

    def test_invalid_range_rejected(self):
        with self.assertRaises(ValueError):
            dp.slice_document(self.docx, start=-1)
        with self.assertRaises(ValueError):
            dp.slice_document(self.docx, start=3, stop=1)
        with self.assertRaises(ValueError):
            dp.slice_document(self.docx, start=True)


class TestBlockRegistry(unittest.TestCase):
    """id 是取原文的凭据：登记表必须与 blocks 一一对应，且能凭 id 还原原文"""

    @classmethod
    def setUpClass(cls):
        cls.docx = dp.load_document(TMP / "img.docx")
        cls.pdf = dp.load_document(TMP / "mixed.pdf")

    def test_registry_covers_every_block_once(self):
        for doc in (self.docx, self.pdf):
            with self.subTest(ft=doc["file_type"]):
                reg = dp.block_registry(doc)
                self.assertEqual(len(reg), len(doc["blocks"]))
                self.assertEqual([r["block_id"] for r in reg], [b["block_id"] for b in doc["blocks"]])
                self.assertEqual(len({r["block_id"] for r in reg}), len(reg))

    def test_registry_carries_no_body_text(self):
        """登记表只放定位元数据，正文一律靠 id 回取，不复制进索引"""
        for idx in dp.block_registry(self.pdf):
            self.assertNotIn("content", idx)
        body = "".join(b["content"] for b in self.pdf["blocks"])
        self.assertNotIn(body[:40] if body else "", json.dumps(dp.block_registry(self.pdf), ensure_ascii=False))

    def test_get_block_returns_exact_original(self):
        for block in self.docx["blocks"]:
            with self.subTest(bid=block["block_id"]):
                got = dp.get_block(self.docx, block["block_id"])
                self.assertEqual(got["content"], block["content"])
                self.assertEqual(got["block_type"], block["block_type"])
                self.assertEqual(got["page"], block["page"])

    def test_get_block_does_not_alias_meta(self):
        block = next(b for b in self.docx["blocks"] if b["block_type"] == "image")
        got = dp.get_block(self.docx, block["block_id"])
        got["meta"]["width_px"] = -1
        self.assertNotEqual(block["meta"].get("width_px"), -1)

    def test_get_block_unknown_id_suggests_range(self):
        with self.assertRaises(dp.BlockNotFoundError) as ctx:
            dp.get_block(self.docx, "p-99")
        msg = str(ctx.exception)
        self.assertIn("did you mean", msg)
        self.assertIn("available", msg)

    def test_id_ranges_collapse_contiguous_numbers(self):
        udoc = {
            "file_type": ".txt",
            "path": "x.txt",
            "blocks": [dp.make_block(f"p-{i}", "text", "x") for i in (1, 2, 3, 4)],
            "has_risk": False,
            "risk_reason": None,
            "raw_meta": {},
        }
        self.assertEqual(dp.id_ranges(udoc), "p-1..p-4(4)")

    def test_id_ranges_do_not_fake_interval_when_gapped(self):
        udoc = {
            "file_type": ".txt",
            "path": "x.txt",
            "blocks": [dp.make_block(f"p-{i}", "text", "x") for i in (1, 3, 7)],
            "has_risk": False,
            "risk_reason": None,
            "raw_meta": {},
        }
        self.assertEqual(dp.id_ranges(udoc), "p-[1|3|7]")

    def test_id_ranges_mix_families_and_plain_ids(self):
        udoc = {
            "file_type": ".docx",
            "path": "x.docx",
            "blocks": [
                dp.make_block("p-1", "text", "a"),
                dp.make_block("p-2", "text", "b"),
                dp.make_block("table-1", "table", "h\tk\n1\t2"),
                dp.make_block("csv-table", "table", "h\tk\n1\t2"),
            ],
            "has_risk": False,
            "risk_reason": None,
            "raw_meta": {},
        }
        self.assertEqual(dp.id_ranges(udoc), "p-1..p-2(2), table-1, csv-table")

    def test_manifest_exposes_id_ranges(self):
        man = dp.manifest(self.docx)
        self.assertEqual(man["id_ranges"], dp.id_ranges(self.docx))
        self.assertIn("p-1", man["id_ranges"])


class TestSliceTableRows(unittest.TestCase):
    CONTENT = "h1\th2\nr1\tr2\nr3\tr4\nr5\tr6"

    def test_header_repeated_by_default(self):
        udoc = _table_udoc(self.CONTENT)
        got = dp.slice_table_rows(udoc, "t-1", start=0, stop=2)
        self.assertEqual(got, "h1\th2\nr1\tr2\nr3\tr4")

    def test_middle_window(self):
        udoc = _table_udoc(self.CONTENT)
        self.assertEqual(dp.slice_table_rows(udoc, "t-1", start=1, stop=2), "h1\th2\nr3\tr4")

    def test_header_can_be_dropped(self):
        udoc = _table_udoc(self.CONTENT)
        self.assertEqual(dp.slice_table_rows(udoc, "t-1", start=0, stop=1, keep_header=False), "r1\tr2")

    def test_stop_defaults_to_end(self):
        udoc = _table_udoc(self.CONTENT)
        lines = dp.slice_table_rows(udoc, "t-1", start=2).split("\n")
        self.assertEqual(lines, ["h1\th2", "r5\tr6"])

    def test_all_rows_recover_full_table(self):
        """分页取数的并集 == 原表数据行，一个不丢"""
        udoc = _table_udoc(self.CONTENT)
        collected = []
        for start in range(0, 3):
            chunk = dp.slice_table_rows(udoc, "t-1", start=start, stop=start + 1).split("\n")[1:]
            collected.extend(chunk)
        self.assertEqual(collected, self.CONTENT.split("\n")[1:])

    def test_chart_title_preserved(self):
        udoc = _table_udoc("[图表] 销量\n类别\t销量\nQ1\t10")
        got = dp.slice_table_rows(udoc, "t-1")
        self.assertTrue(got.startswith("[图表] 销量"))

    def test_missing_block_raises(self):
        with self.assertRaises(dp.BlockNotFoundError):
            dp.slice_table_rows(_table_udoc(self.CONTENT), "nope")

    def test_non_table_block_rejected(self):
        udoc = _table_udoc(self.CONTENT)
        udoc["blocks"].append(dp.make_block("p-1", "text", "正文"))
        with self.assertRaises(ValueError):
            dp.slice_table_rows(udoc, "p-1")

    def test_bad_range_rejected(self):
        udoc = _table_udoc(self.CONTENT)
        with self.assertRaises(ValueError):
            dp.slice_table_rows(udoc, "t-1", start=-1)
        with self.assertRaises(ValueError):
            dp.slice_table_rows(udoc, "t-1", start=2, stop=1)


class TestTableCard(unittest.TestCase):
    """表卡片：只给可读元信息 + 读取菜单，让调用方自己决定怎么读"""

    CONTENT = "项目\t数量\t金额\n咨询报告\t1\t80000\n培训\t2\t20000\n巡检\t3\t12000"

    def setUp(self):
        self.udoc = _table_udoc(self.CONTENT)

    def test_card_counts_exclude_header(self):
        card = dp.table_card(self.udoc, "t-1")
        self.assertEqual(card["rows"], 3)  # 数据行 3 行，不含表头
        self.assertEqual(card["cols"], 3)
        self.assertEqual(card["header"], ["项目", "数量", "金额"])
        self.assertEqual(card["row_range"], "0..2")
        self.assertEqual(card["col_range"], "0..2")

    def test_card_reports_volume_for_decision(self):
        card = dp.table_card(self.udoc, "t-1")
        self.assertEqual(card["chars"], len(self.CONTENT))
        self.assertGreater(card["est_tokens"], 0)
        self.assertGreater(card["est_tokens_per_row"], 0)

    def test_card_marks_numeric_columns(self):
        card = dp.table_card(self.udoc, "t-1")
        self.assertEqual(card["numeric_cols"], ["数量", "金额"])

    def test_card_counts_empty_cells(self):
        card = dp.table_card(_table_udoc("a\tb\n1\t\n\t2"), "t-1")
        self.assertEqual(card["empty_cells"], 2)

    def test_card_keeps_formula_cells_visible(self):
        """公式是"=B2+B3"字符串：单独计数，且不因此把整列判成非数值"""
        card = dp.table_card(_table_udoc("名称\t金额\n甲\t80000\n合计\t=B2+B3"), "t-1")
        self.assertEqual(card["formula_cells"], 1)
        self.assertIn("金额", card["numeric_cols"])

    def test_card_col_chars_helps_pick_columns(self):
        card = dp.table_card(_table_udoc("a\tbbbb\nx\tyyyy"), "t-1")
        self.assertEqual(card["col_chars"], [1, 4])

    def test_card_lists_read_menu(self):
        card = dp.table_card(self.udoc, "t-1")
        self.assertEqual(len(card["how_to_read"]), 4)
        self.assertTrue(all("read_table" in s for s in card["how_to_read"]))

    def test_card_sample_is_verbatim(self):
        card = dp.table_card(self.udoc, "t-1", sample_rows=1)
        self.assertEqual(card["sample"], ["咨询报告\t1\t80000"])

    def test_card_no_sample_by_default(self):
        self.assertNotIn("sample", dp.table_card(self.udoc, "t-1"))

    def test_card_keeps_chart_title(self):
        card = dp.table_card(_table_udoc("[图表] 销量\n类别\t销量\nQ1\t10"), "t-1")
        self.assertEqual(card["title"], "[图表] 销量")

    def test_card_rejects_non_table(self):
        self.udoc["blocks"].append(dp.make_block("p-1", "text", "正文"))
        with self.assertRaises(ValueError):
            dp.table_card(self.udoc, "p-1")

    def test_card_unknown_id_suggests(self):
        with self.assertRaises(dp.BlockNotFoundError) as ctx:
            dp.table_card(self.udoc, "t-9")
        self.assertIn("available", str(ctx.exception))


class TestReadTable(unittest.TestCase):
    """菜单式读取：全表 / 行区间 / 前后 N 行 / 选列，输出都是 TSV 原样"""

    CONTENT = "h1\th2\th3\nr1a\tr1b\tr1c\nr2a\tr2b\tr2c\nr3a\tr3b\tr3c"

    def setUp(self):
        self.udoc = _table_udoc(self.CONTENT)

    def test_default_returns_whole_table(self):
        self.assertEqual(dp.read_table(self.udoc, "t-1"), self.CONTENT)

    def test_head_takes_first_n(self):
        got = dp.read_table(self.udoc, "t-1", head=2)
        self.assertEqual(got, "h1\th2\th3\nr1a\tr1b\tr1c\nr2a\tr2b\tr2c")

    def test_tail_takes_last_n(self):
        got = dp.read_table(self.udoc, "t-1", tail=1)
        self.assertEqual(got, "h1\th2\th3\nr3a\tr3b\tr3c")

    def test_head_larger_than_table_is_clamped(self):
        self.assertEqual(dp.read_table(self.udoc, "t-1", head=99), self.CONTENT)

    def test_head_and_tail_are_exclusive(self):
        with self.assertRaises(ValueError):
            dp.read_table(self.udoc, "t-1", head=1, tail=1)

    def test_head_conflicts_with_range(self):
        with self.assertRaises(ValueError):
            dp.read_table(self.udoc, "t-1", head=1, start=0)

    def test_start_beyond_range_reports_legal_range(self):
        with self.assertRaises(ValueError) as ctx:
            dp.read_table(self.udoc, "t-1", start=9)
        self.assertIn("0..3", str(ctx.exception))

    def test_columns_by_name(self):
        got = dp.read_table(self.udoc, "t-1", columns=["h3", "h1"])
        self.assertEqual(got, "h3\th1\nr1c\tr1a\nr2c\tr2a\nr3c\tr3a")

    def test_columns_by_index(self):
        got = dp.read_table(self.udoc, "t-1", columns=[1], start=0, stop=1)
        self.assertEqual(got, "h2\nr1b")

    def test_columns_can_drop_header(self):
        got = dp.read_table(self.udoc, "t-1", columns=["h2"], with_header=False, head=1)
        self.assertEqual(got, "r1b")

    def test_unknown_column_lists_valid_names(self):
        with self.assertRaises(ValueError) as ctx:
            dp.read_table(self.udoc, "t-1", columns=["金额"])
        msg = str(ctx.exception)
        self.assertIn("h1", msg)
        self.assertIn("0..2", msg)

    def test_column_out_of_range_rejected(self):
        with self.assertRaises(ValueError):
            dp.read_table(self.udoc, "t-1", columns=[5])

    def test_ragged_row_padded_not_truncated(self):
        udoc = _table_udoc("a\tb\n1")
        self.assertEqual(dp.read_table(udoc, "t-1", columns=["a", "b"]), "a\tb\n1\t")

    def test_cell_content_never_truncated(self):
        long_cell = "x" * 500
        udoc = _table_udoc(f"a\n{long_cell}")
        self.assertIn(long_cell, dp.read_table(udoc, "t-1", head=1))

    def test_row_chunks_reassemble_table(self):
        """行区间逐段取，拼起来必须等于原表，一行不丢"""
        body = [dp.read_table(self.udoc, "t-1", start=i, stop=i + 1, with_header=False) for i in range(3)]
        self.assertEqual("\n".join(body), "\n".join(self.CONTENT.split("\n")[1:]))

    def test_chart_title_kept_with_column_selection(self):
        udoc = _table_udoc("[图表] 销量\n类别\t销量\nQ1\t10")
        self.assertEqual(dp.read_table(udoc, "t-1", columns=["销量"]), "[图表] 销量\n销量\n10")


class TestRenderBlocks(unittest.TestCase):
    def test_default_has_no_markers(self):
        blocks = [dp.make_block("a", "text", "第一页", page=1), dp.make_block("b", "text", "第二页", page=2)]
        self.assertEqual(dp.render_blocks(blocks), "第一页\n第二页")

    def test_markers_separate_pages(self):
        blocks = [dp.make_block("a", "text", "第一页", page=1), dp.make_block("b", "text", "第二页", page=2)]
        text = dp.render_blocks(blocks, page_markers=True)
        self.assertIn("=== 第1页 ===", text)
        self.assertIn("=== 第2页 ===", text)

    def test_marker_emitted_once_per_page(self):
        blocks = [dp.make_block(f"a{i}", "text", "x", page=1) for i in range(3)]
        self.assertEqual(dp.render_blocks(blocks, page_markers=True).count("=== 第1页 ==="), 1)

    def test_pageless_blocks_use_body_marker(self):
        blocks = [dp.make_block("a", "text", "x")]
        self.assertIn("=== 正文 ===", dp.render_blocks(blocks, page_markers=True))


class TestRenderForPrompt(unittest.TestCase):
    """自动选路：小文档给全文，大文档给索引"""

    def test_small_doc_returns_full_text(self):
        udoc = dp.load_document(TMP / "sample.txt")
        out = dp.render_for_prompt(udoc)
        self.assertEqual(out, dp.render_blocks(udoc["blocks"]))
        self.assertNotIn("正文:", out)

    def test_small_doc_with_attachment_appends_manifest_line(self):
        udoc = dp.load_document(TMP / "mixed.pdf")
        out = dp.render_for_prompt(udoc)
        self.assertIn("附件:", out)
        self.assertIn("附件_明细.csv", out)

    def test_big_doc_returns_index_not_content(self):
        p = TMP / "big_for_prompt.csv"
        lines = ["编号,客户名称,金额"]
        for i in range(300):
            lines.append(f"{i},某某科技有限公司{i},{i * 3}")
        p.write_text("\n".join(lines), encoding="utf-8")
        udoc = dp.load_document(p)
        out = dp.render_for_prompt(udoc)
        self.assertIn("表格 301行×3列", out)
        self.assertLess(len(out), 400)

    def test_threshold_is_inclusive(self):
        udoc = dp.load_document(TMP / "sample.txt")
        n = len(dp.render_blocks(udoc["blocks"]))
        self.assertEqual(dp.render_for_prompt(udoc, max_chars=n), dp.render_blocks(udoc["blocks"]))
        self.assertIn("正文:", dp.render_for_prompt(udoc, max_chars=n - 1))


if __name__ == "__main__":
    unittest.main(verbosity=2)
