"""独立文档读写内核（融合外部 document_processor 并补齐功能缺陷）。

设计定位：
- 只负责「把字节解析成结构化块 + 索引/按需读段 + 资产导出 + 安全编辑」，
  不持有持久化状态、不自建容量阈值；原件容器与生命周期由 docstore.store 负责。
- 所有风险/降级信号收敛为结构化 issues：{code, severity, page, part, message}，
  has_risk 与 risk_reason 均由 issues 派生，避免 Office 分支恒 False 的盲区。
- 白名单分三级：A 结构化、B 纯文本/代码、C 其余按文本兜底并留痕。
"""
from __future__ import annotations
import csv
import difflib
import io
import json
import re
import zipfile
from pathlib import Path
from typing import List, TypedDict, Optional, Any
from ruamel.yaml import YAML
import pymupdf as fitz  # PyMuPDF（替代已弃用的 fitz 别名）
from docx import Document as DocxDocument
from docx.table import Table as DocxTable
from docx.text.paragraph import Paragraph as DocxParagraph
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE
import pandas as pd


class DocBlock(TypedDict):
    block_id: str
    block_type: str  # text / table / heading / image
    content: str
    page: Optional[int]
    meta: dict[str, Any]


class ImageInfo(TypedDict):
    """image block 的 meta：既描述图片，也提供导出所需的定位信息"""

    part: str  # OOXML 包内路径（word/media/image1.png）或 pdf:xref=N
    ext: str
    size_bytes: int
    width_px: Optional[int]
    height_px: Optional[int]
    location: str  # body / package / page-2 / slide-3 / sheet-数据
    anchor: Optional[str]  # p-2 / C3 / shape name / None
    bbox: Optional[list[float]]  # PDF 页面坐标 [x0,y0,x1,y1]，其余格式为 None


IMAGE_META_KEYS = (
    "part",
    "ext",
    "size_bytes",
    "width_px",
    "height_px",
    "location",
    "anchor",
    "bbox",
)


class AttachmentInfo(TypedDict):
    part: str
    name: str
    ext: str
    size_bytes: int


class UnifiedDocument(TypedDict):
    file_type: str
    path: str
    blocks: List[DocBlock]
    has_risk: bool
    risk_reason: Optional[str]
    raw_meta: dict[str, Any]


class DocumentReadError(RuntimeError):
    """文件存在但无法解析：损坏、加密、格式不符"""


class UnsupportedFormatError(ValueError):
    """扩展名不在 READER_MAP 中"""


yaml = YAML()

# 阈值集中管理，便于按业务调参
MIN_FALLBACK_TEXT_LEN = 30  # 全文有效文本低于此长度 -> 建议走图像 fallback
MIN_PAGE_TEXT_LEN = 20  # 单页有效文本低于此长度 -> 需结合图片覆盖率判断
SCAN_PAGE_IMAGE_COVERAGE = 0.5  # 单页图片覆盖版面超过此比例 -> 判为扫描/纯图页
EMU_PER_PX = 9525  # 914400 EMU/英寸 ÷ 96 DPI

OOXML_MEDIA_DIRS = ("word/media/", "xl/media/", "ppt/media/")
OOXML_EMBED_MARKER = "/embeddings/"

# 编码探测顺序：utf-8-sig 同时处理有无 BOM 的 UTF-8；gb18030 是 GBK/GB2312 的超集
ENCODING_CANDIDATES = ("utf-8-sig", "gb18030")

# ---- 扩展名白名单（A 结构化 / B 纯文本与代码 / C 其余按文本兜底）----
STRUCTURED_EXTENSIONS = frozenset({
    ".pdf", ".docx", ".xlsx", ".pptx", ".csv", ".json", ".yaml", ".yml",
})
PLAIN_TEXT_EXTENSIONS = frozenset({
    ".txt", ".md", ".markdown", ".jsonl", ".log", ".tsv", ".xml", ".ini",
    ".cfg", ".conf", ".toml", ".sql", ".py", ".js", ".jsx", ".ts", ".tsx",
    ".java", ".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".go", ".rs", ".rb",
    ".php", ".sh", ".bash", ".bat", ".ps1", ".vue", ".css", ".scss", ".less",
    ".html", ".htm",
})
WHITELIST_EXTENSIONS = STRUCTURED_EXTENSIONS | PLAIN_TEXT_EXTENSIONS

# 解析配额（防恶意超大文档把进程拖死）
MAX_DOC_BYTES = 50 * 1024 * 1024
MAX_PAGES = 300
MAX_SLIDES = 200
MAX_SHEETS = 30
MAX_ROWS_PER_SHEET = 5000
MAX_ZIP_UNCOMPRESSED_BYTES = 200 * 1024 * 1024
MAX_ZIP_ENTRIES = 2000
MAX_ZIP_RATIO = 200

# ---- 结构化 issues 与风险派生 ----
RISK_SEVERITIES = frozenset({"warning", "error"})


def make_issue(
    code: str,
    message: str,
    severity: str = "warning",
    page: Optional[int] = None,
    part: Optional[str] = None,
) -> dict[str, Any]:
    """生成单条结构化问题/降级提示；severity=info 不触发 has_risk。"""
    return {
        "code": str(code),
        "severity": severity if severity in ("info", "warning", "error") else "warning",
        "page": page,
        "part": part,
        "message": str(message),
    }


def doc_issues(udoc: UnifiedDocument) -> List[dict[str, Any]]:
    """兼容无 issues 的历史 UnifiedDocument 字典。"""
    issues = (udoc.get("raw_meta") or {}).get("issues")
    return list(issues) if isinstance(issues, list) else []


def derive_risk(issues: List[dict[str, Any]]) -> tuple[bool, Optional[str]]:
    """从 issues 派生 has_risk 与 risk_reason（仅 warning/error 视为风险）。"""
    effective = [i for i in issues if i.get("severity") in RISK_SEVERITIES]
    if not effective:
        return False, None
    return True, "; ".join(str(i.get("message") or i.get("code")) for i in effective)


def finalize_document(
    udoc: UnifiedDocument, issues: Optional[List[dict[str, Any]]] = None
) -> UnifiedDocument:
    """把 issues 写入 raw_meta 并派生 has_risk / risk_reason（原地返回）。"""
    all_issues = list(issues or [])
    # 若 reader 已经按旧逻辑设置了 has_risk/risk_reason，但没有 issues，则补一条承接
    if not all_issues and udoc.get("has_risk"):
        all_issues.append(make_issue("legacy_risk", str(udoc.get("risk_reason") or "legacy risk")))
    udoc["raw_meta"]["issues"] = all_issues
    has_risk, reason = derive_risk(all_issues)
    udoc["has_risk"] = has_risk
    udoc["risk_reason"] = reason
    return udoc


def _safe_zip_inspect(filepath: Path) -> tuple[List[str], dict[str, int], List[str]]:
    """ZIP 容器安全检查：返回 (条目名, 条目大小, 风险码)；不解压即拒绝超限包。"""
    issues: List[str] = []
    try:
        with zipfile.ZipFile(filepath) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ZIP_ENTRIES:
                return [], {}, [f"zip_entries_exceeded:{len(infos)}"]
            total = 0
            sizes: dict[str, int] = {}
            for info in infos:
                total += int(info.file_size)
                sizes[info.filename] = int(info.file_size)
                if info.file_size > MAX_ZIP_UNCOMPRESSED_BYTES:
                    issues.append(f"zip_entry_too_large:{info.filename}")
            if total > MAX_ZIP_UNCOMPRESSED_BYTES:
                issues.append(f"zip_uncompressed_exceeded:{total}")
            # 压缩比异常（zip bomb）：只对非空条目计算
            compressed = sum(int(i.compress_size) for i in infos)
            if compressed > 0 and total / compressed > MAX_ZIP_RATIO:
                issues.append(f"zip_ratio_suspicious:{round(total / compressed, 1)}")
            return [i.filename for i in infos], sizes, issues
    except (zipfile.BadZipFile, OSError) as e:
        return [], {}, [f"zip_invalid:{type(e).__name__}"]


def decode_bytes(data: bytes) -> tuple[str, str]:
    """按候选编码严格解码，返回 (文本, 实际编码)。换行统一成 \\n，与文本模式一致。"""
    for enc in ENCODING_CANDIDATES:
        try:
            text = data.decode(enc)
        except UnicodeDecodeError:
            continue
        return text.replace("\r\n", "\n").replace("\r", "\n"), enc
    fallback = data.decode("utf-8", errors="replace")
    return fallback.replace("\r\n", "\n").replace("\r", "\n"), "utf-8-replace"


def detect_newline(data: bytes) -> str:
    if b"\r\n" in data:
        return "crlf"
    if b"\r" in data:
        return "cr"
    return "lf"


def csv_ragged_reason(text: str, delimiter: str, sample_rows: int = 200) -> Optional[str]:
    """列数一致性校验：pandas 遇到多余列会静默丢弃，必须自己发现"""
    try:
        reader = csv.reader(io.StringIO(text), delimiter=delimiter)
        rows = []
        for i, row in enumerate(reader):
            if i >= sample_rows:
                break
            rows.append(row)
    except csv.Error as e:
        return f"csv reader error: {e}"
    if not rows:
        return "empty csv"
    width = len(rows[0])
    for i, row in enumerate(rows[1:], start=2):
        if len(row) != width:
            return f"row {i} has {len(row)} fields, header has {width}"
    return None


def sniff_delimiter(text: str) -> str:
    """分隔符打分：分号/制表符/竖线在中文环境很常见，写死逗号会静默错列。

    不用 csv.Sniffer，它在"分隔符正确但行不整齐"的脏数据上会直接抛错。
    这里对每个候选分隔符解析前若干行，取"字段数众数的占比"作为得分。
    """
    sample = text[:8192]
    best, best_score = ",", 0.0
    for sep in (",", ";", "\t", "|"):
        try:
            rows = []
            for i, row in enumerate(csv.reader(io.StringIO(sample), delimiter=sep)):
                if i >= 50:
                    break
                if row:
                    rows.append(row)
        except csv.Error:
            continue
        if not rows:
            continue
        counts = [len(r) for r in rows]
        mode = max(set(counts), key=counts.count)
        if mode < 2:  # 全都只有一列，说明这个分隔符不对
            continue
        score = counts.count(mode) / len(counts)
        if score > best_score:
            best, best_score = sep, score
    return best


def cell_text(value: Any) -> str:
    """单元格转文本：换行/制表符必须转义，否则会破坏"行=记录、\\t=列"的结构"""
    if value is None:
        return ""
    text = str(value)
    return text.replace("\r\n", "\\n").replace("\n", "\\n").replace("\r", "\\n").replace("\t", "\\t")


def make_block(
    bid: str,
    btype: str,
    content: str,
    page: Optional[int] = None,
    meta: Optional[dict] = None,
) -> DocBlock:
    return {
        "block_id": bid,
        "block_type": btype,
        "content": content,
        "page": page,
        "meta": meta or {},
    }


def make_image_block(
    bid: str,
    part: str,
    ext: str,
    size_bytes: int,
    location: str,
    anchor: Optional[str] = None,
    width_px: Optional[int] = None,
    height_px: Optional[int] = None,
    page: Optional[int] = None,
    bbox: Optional[list[float]] = None,
) -> DocBlock:
    """图片以占位块进入 blocks，保留文档内位置；二进制不进契约，导出时回源读取"""
    label = f"[图片] {ext}"
    if width_px and height_px:
        label += f" {width_px}x{height_px}"
    meta: ImageInfo = {
        "part": part,
        "ext": ext,
        "size_bytes": size_bytes,
        "width_px": width_px,
        "height_px": height_px,
        "location": location,
        "anchor": anchor,
        "bbox": bbox,
    }
    return {
        "block_id": bid,
        "block_type": "image",
        "content": label,
        "page": page,
        "meta": meta,
    }


HEADING_STYLE_RE = re.compile(r"(?:heading|标题)\s*(\d+)", re.IGNORECASE)


def make_heading_block(bid: str, text: str, level: int, page: Optional[int] = None, source: str = "style") -> DocBlock:
    """标题块：只承载文档里明确定义的层级，source 标明来源可信度"""
    return {
        "block_id": bid,
        "block_type": "heading",
        "content": text,
        "page": page,
        "meta": {"level": max(1, int(level)), "source": source},
    }


def docx_heading_level(paragraph) -> Optional[int]:
    """只认 Word 里定义过的标题样式（Heading N / 标题 N / Title），不做语义猜测"""
    try:
        style = paragraph.style
        name = (style.name or "").strip()
    except Exception:
        return None
    if name.lower() in ("title", "标题"):
        return 1
    match = HEADING_STYLE_RE.search(name)
    if match:
        return max(1, min(int(match.group(1)), 9))
    # 自定义样式继承自 Heading：basedOn 链上也算定义过
    base = getattr(style, "base_style", None)
    if base is not None:
        match = HEADING_STYLE_RE.search(getattr(base, "name", "") or "")
        if match:
            return max(1, min(int(match.group(1)), 9))
    return None


def iter_shapes(shapes):
    """展平 PPT 图形树：分组图形里的图片/表格不会出现在顶层 shapes 里"""
    for shape in shapes:
        if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
            yield from iter_shapes(shape.shapes)
        else:
            yield shape


def check_need_fallback(udoc: UnifiedDocument) -> bool:
    """程序侧硬规则判断是否建议走图像 fallback"""
    if udoc["has_risk"]:
        return True
    # 图片占位符不算可读文本，否则图文混排页会被误判为"有足够文本"
    total_text = "".join(b["content"] for b in udoc["blocks"] if b["block_type"] != "image")
    if len(total_text.strip()) < MIN_FALLBACK_TEXT_LEN:
        return True
    return False


# --------------------------------------------------------------------------- #
# 索引层与分段取数
#
# 定位：这不是压缩，而是给同一份数据加"目录 + 按段取数"两个接口。
#   manifest(udoc)           -> 确定性派生的索引（页/块/表维度/图片档位/附件/规模），
#                               不含全文，但每一项都能对回 blocks，可逐条对账。
#   slice_document(udoc,...) -> 按页/类型/id/区间取原文，取到的永远是 blocks 里的真内容。
#   slice_table_rows(...)    -> 大表按行取数，可重复表头。
# 信息守恒：全文仍在 udoc，token 消耗从 O(文档体积) 变成 O(本次访问的段)。
# --------------------------------------------------------------------------- #
IMAGE_TIER_PAGE_AREA = 700_000  # 约 A4@96dpi：整页扫描 / 满版贴图
IMAGE_TIER_LARGE_AREA = 200_000  # 版面大图
DEFAULT_PREVIEW_CHARS = 20  # preview 只用于"提示这块讲什么"，取长反而把索引变成全文副本
FULLTEXT_PASSTHROUGH_CHARS = 1200  # 低于此体量索引比全文更贵，直接给全文


class BlockNotFoundError(LookupError):
    """block_id 在文档中不存在"""


def _id_range_parts(udoc: UnifiedDocument) -> List[str]:
    """把合法 id 按前缀族折叠成区间片段：p-1..p-8(8) / table-1 / img-1"""
    groups: dict[str, List[int]] = {}
    order: List[str] = []
    plain: List[str] = []
    for block in udoc["blocks"]:
        bid = block["block_id"]
        m = re.match(r"^(.*)-(\d+)$", bid)
        if not m:
            plain.append(bid)
            continue
        fam, num = m.group(1), int(m.group(2))
        if fam not in groups:
            groups[fam] = []
            order.append(fam)
        groups[fam].append(num)
    parts: List[str] = []
    for fam in order:
        nums = sorted(set(groups[fam]))
        if len(nums) == 1:
            parts.append(f"{fam}-{nums[0]}")
        elif nums == list(range(nums[0], nums[-1] + 1)):
            # 连续才给区间，不连续不编虚假区间
            parts.append(f"{fam}-{nums[0]}..{fam}-{nums[-1]}({len(nums)})")
        else:
            parts.append(f"{fam}-[{'|'.join(str(n) for n in nums)}]")
    parts.extend(plain)
    return parts


def id_ranges(udoc: UnifiedDocument) -> str:
    """合法 block_id 的区间表达，可直接放进 prompt / 错误信息"""
    return ", ".join(_id_range_parts(udoc))


def unknown_block_message(udoc: UnifiedDocument, missing: List[str], limit: int = 8) -> str:
    """错误信息要能让调用方自愈：近似匹配 + 合法 id 范围（不是截断的列表）"""
    ids = [b["block_id"] for b in udoc["blocks"]]
    parts = [f"block_id not found: {missing}"]
    for name in missing:
        near = difflib.get_close_matches(name, ids, n=3, cutoff=0.5)
        if near:
            parts.append(f"did you mean: {near}")
    spans = _id_range_parts(udoc)
    shown = spans[:limit]
    suffix = " …" if len(spans) > limit else ""
    parts.append(f"available ({len(ids)}): {', '.join(shown)}{suffix}")
    return "; ".join(parts)


def estimate_tokens(text: str) -> int:
    """粗略 token 估算，只用于预算提示，不替代真实分词器。

    口径：CJK 1.0 token/字；其余非空白 0.28 token/字符；连续空白按段计 0.5。
    """
    cjk = other = ws_runs = 0
    prev_space = False
    for ch in text:
        if ch.isspace():
            if not prev_space:
                ws_runs += 1
            prev_space = True
            continue
        prev_space = False
        if "\u4e00" <= ch <= "\u9fff" or "\u3000" <= ch <= "\u303f" or "\uff00" <= ch <= "\uffef":
            cjk += 1
        else:
            other += 1
    return round(cjk + other * 0.28 + ws_runs * 0.5)


def _split_table_lines(content: str) -> tuple[Optional[str], List[str]]:
    """拆出图表标题行，返回 (标题, 数据行)。图表块首行是 [图表] 标题，不是表格行"""
    lines = content.split("\n") if content else []
    title = None
    if lines and lines[0].startswith("[图表]"):
        title, lines = lines[0], lines[1:]
    return title, lines


def table_shape(content: str) -> tuple[int, int]:
    """(数据行数, 列数)；列数取各行列数的最大值，容忍不齐"""
    _, lines = _split_table_lines(content)
    if not lines:
        return 0, 0
    cols = max(len(line.split("\t")) for line in lines)
    return len(lines), cols


def table_header(content: str) -> List[str]:
    """表格首行当表头；空表返回 []"""
    _, lines = _split_table_lines(content)
    return lines[0].split("\t") if lines else []


def table_body(content: str) -> List[str]:
    """数据行（不含图表标题行、不含表头）"""
    _, lines = _split_table_lines(content)
    return lines[1:] if lines else []


def _cell_is_number(cell: str) -> bool:
    """数值列判定：去掉千分位/百分号/货币符号后能解析成数"""
    s = cell.strip().replace(",", "").replace("，", "")
    if s.endswith("%"):
        s = s[:-1]
    s = s.lstrip("¥$￥€£")
    if not s:
        return False
    try:
        float(s)
        return True
    except ValueError:
        return False


def table_col_chars(content: str) -> List[int]:
    """每列最长单元格字符数，用于判断哪列"重"（不截断任何内容，只做描述）"""
    header = table_header(content)
    body = table_body(content)
    width = max([len(header)] + [len(line.split("\t")) for line in body] + [0])
    out = [0] * width
    rows: List[List[str]] = ([header] if header else []) + [line.split("\t") for line in body]
    for cells in rows:
        for i, cell in enumerate(cells):
            if i < width:
                out[i] = max(out[i], len(cell))
    return out


def table_card(udoc: UnifiedDocument, block_id: str, sample_rows: int = 0) -> dict:
    """表卡片：只给可读元信息与读取菜单，让调用方自己决定怎么取。

    不裁剪、不摘要表内数据；sample_rows>0 时附原始前若干行（TSV 原样）。
    """
    block = next((b for b in udoc["blocks"] if b["block_id"] == block_id), None)
    if block is None:
        raise BlockNotFoundError(unknown_block_message(udoc, [block_id]))
    if block["block_type"] != "table":
        raise ValueError(f"block {block_id} is {block['block_type']}, not table")
    content = block["content"]
    title, lines = _split_table_lines(content)
    content_lines = lines
    header = content_lines[0].split("\t") if content_lines else []
    body = content_lines[1:] if content_lines else []
    cols = max([len(header)] + [len(line.split("\t")) for line in body] + [0])
    rows = len(body)
    # 空单元格数与数值列：只做描述，帮助调用方判断该取哪些行/列
    empty = sum(1 for line in body for cell in line.split("\t") if cell.strip() == "")
    formula = sum(1 for line in body for cell in line.split("\t") if cell.strip().startswith("="))
    numeric_cols: List[str] = []
    for i in range(cols):
        cells = [line.split("\t")[i] for line in body if i < len(line.split("\t"))]
        # 公式单元格是"=B2+B3"这类字符串，不能当数值判断，单独计数提示
        filled = [c for c in cells if c.strip() != "" and not c.strip().startswith("=")]
        if filled and all(_cell_is_number(c) for c in filled):
            numeric_cols.append(header[i] if i < len(header) else f"col{i}")
    per_row = round(estimate_tokens("\n".join(body)) / rows) if rows else 0
    card: dict[str, Any] = {
        "block_id": block_id,
        "rows": rows,
        "cols": cols,
        "header": header,
        "col_chars": table_col_chars(content),
        "chars": len(content),
        "est_tokens": estimate_tokens(content),
        "est_tokens_per_row": per_row,
        "row_range": f"0..{rows - 1}" if rows else "空表",
        "col_range": f"0..{cols - 1}" if cols else "无列",
        "empty_cells": empty,
        "formula_cells": formula,
        "numeric_cols": numeric_cols,
        "how_to_read": [
            f"read_table({block_id}) 全表原样",
            f"read_table({block_id}, start=a, stop=b) 数据行半开区间，自动带表头",
            f"read_table({block_id}, head=20) 前 20 行 / tail=20 后 20 行",
            f"read_table({block_id}, columns=['列名']) 选列，保持行对齐",
        ],
    }
    if title:
        card["title"] = title
    if sample_rows and body:
        card["sample"] = body[:sample_rows]
    return card


def image_tier(meta: dict) -> str:
    """尺寸档位，给文本流用；精确像素仍留在 meta 里，不重复占用 token"""
    width = meta.get("width_px") or 0
    height = meta.get("height_px") or 0
    area = width * height
    if area >= IMAGE_TIER_PAGE_AREA:
        return "整页"
    if area >= IMAGE_TIER_LARGE_AREA:
        return "大图"
    return "行内"


def _doc_extent(udoc: UnifiedDocument) -> Optional[int]:
    raw = udoc["raw_meta"]
    for key in ("page_count", "slide_count", "sheet_count"):
        if key in raw:
            return raw[key]
    return None


def _block_index(block: DocBlock, preview_chars: int) -> dict:
    idx: dict[str, Any] = {"block_id": block["block_id"], "block_type": block["block_type"]}
    btype = block["block_type"]
    if btype == "table":
        rows, cols = table_shape(block["content"])
        idx["rows"], idx["cols"] = rows, cols
        idx["data_rows"] = max(rows - 1, 0)  # 不含表头，和 read_table 的行号口径一致
        idx["chars"] = len(block["content"])
        idx["est_tokens"] = estimate_tokens(block["content"])
        header = table_header(block["content"])
        if header:
            idx["header"] = header
    elif btype == "image":
        meta = block["meta"]
        idx["ext"] = meta.get("ext")
        idx["tier"] = image_tier(meta)
        for key in ("width_px", "height_px", "location"):
            if meta.get(key) is not None:
                idx[key] = meta[key]
    else:
        text = block["content"].strip()
        idx["chars"] = len(text)
        # 短块不给预览：内容本身比"id+类型+字数"的索引开销大不了多少，直接取块更划算
        if len(text) > preview_chars:
            idx["preview"] = text[:preview_chars]
    return idx


def block_registry(udoc: UnifiedDocument, preview_chars: int = DEFAULT_PREVIEW_CHARS) -> List[dict]:
    """id → 最小粒度切片 的登记表：每段一行，id 就是取原文的凭据。

    不携带正文，只给定位元数据与极短 gist；原文用 get_block / slice_document 取。
    与 blocks 一对一，顺序一致，可供上层建哈希表或直接渲染成清单。
    """
    out: List[dict] = []
    for block in udoc["blocks"]:
        idx = _block_index(block, preview_chars)
        idx["page"] = block["page"]
        out.append(idx)
    return out


def get_block(udoc: UnifiedDocument, block_id: str) -> DocBlock:
    """按 id 取单个最小粒度分段的原文；meta 深拷贝，不改原文档。"""
    block = next((b for b in udoc["blocks"] if b["block_id"] == block_id), None)
    if block is None:
        raise BlockNotFoundError(unknown_block_message(udoc, [block_id]))
    return {**block, "meta": dict(block["meta"])}  # type: ignore[return-value]


def _file_size_bytes(path: str) -> Optional[int]:
    try:
        return Path(path).stat().st_size
    except OSError:
        return None


def route_decision(prompt_chars: int, threshold_chars: int = FULLTEXT_PASSTHROUGH_CHARS) -> dict:
    """预判该给全文还是给索引。上层软件可直接读 route 字段，不必自己算阈值"""
    route = "full" if prompt_chars <= threshold_chars else "index"
    if route == "full":
        reason = f"全文 {prompt_chars} 字符 ≤ 阈值 {threshold_chars}：索引开销摊不平，直接给全文"
    else:
        reason = f"全文 {prompt_chars} 字符 > 阈值 {threshold_chars}：给索引，按需 slice 取段"
    return {
        "route": route,
        "prompt_chars": prompt_chars,
        "threshold_chars": threshold_chars,
        "reason": reason,
    }


def outline(udoc: UnifiedDocument) -> List[dict]:
    """章节骨架：只列文档里明确定义过的标题，附每节字数与首句。

    heading 块的 meta["source"] 标明来源：
      style -> Word 标题样式 / PPT 标题占位符 / PDF 书签 / Excel sheet 名
    没有定义就不产出标题，宁可为空也不编造。
    """
    blocks = udoc["blocks"]
    heads = [(i, b) for i, b in enumerate(blocks) if b["block_type"] == "heading"]
    result: List[dict] = []
    for n, (i, block) in enumerate(heads):
        end = heads[n + 1][0] if n + 1 < len(heads) else len(blocks)
        section = blocks[i + 1:end]
        chars = sum(len(x["content"]) for x in section if x["block_type"] != "image")
        first = next(
            (x["content"].strip() for x in section if x["block_type"] == "text" and x["content"].strip()),
            None,
        )
        result.append(
            {
                "level": block["meta"].get("level", 1),
                "title": block["content"],
                "block_id": block["block_id"],
                "page": block["page"],
                "chars": chars,
                "first_sentence": first[:60] if first else None,
                "source": block["meta"].get("source", "style"),
            }
        )
    return result


def _section_blocks(udoc: UnifiedDocument, section: str) -> List[DocBlock]:
    """按标题取整节：从该标题起，到下一个同级或更高级标题为止（含标题块）"""
    blocks = udoc["blocks"]
    start = level = None
    for i, block in enumerate(blocks):
        if block["block_type"] == "heading" and (block["content"] == section or section in block["content"]):
            start, level = i, block["meta"].get("level", 1)
            break
    if start is None:
        raise BlockNotFoundError(f"section not found: {section}")
    end = len(blocks)
    for j in range(start + 1, len(blocks)):
        block = blocks[j]
        if block["block_type"] == "heading" and block["meta"].get("level", 1) <= level:
            end = j
            break
    return blocks[start:end]


def manifest(udoc: UnifiedDocument, preview_chars: int = DEFAULT_PREVIEW_CHARS) -> dict:
    """确定性索引：页 → 块摘要。只声明"有什么、多大、在哪"，正文不进索引。

    返回值是纯 JSON 可序列化的 dict，供上层软件直接判定：
      decision.route == "full"  -> 直接 render_blocks / render_for_prompt
      decision.route == "index" -> 先给 render_manifest，再按需 slice_document / slice_table_rows

    与 blocks 的守恒关系（供测试断言）：
      sum(每页块数) == len(blocks) == totals.blocks；块顺序与 blocks 一致；
      sum(每页 chars) == totals.text_chars；
      table 的 rows/cols 与 content 一致；image 的 tier 与 meta 尺寸一致；
      attachments/page_count/image_count 与 raw_meta 一致。
    """
    pages: dict[Any, List[dict]] = {}
    order: List[Any] = []
    for block in udoc["blocks"]:
        key = block["page"]
        if key not in pages:
            pages[key] = []
            order.append(key)
        pages[key].append(_block_index(block, preview_chars))
    blocks = udoc["blocks"]
    text_chars = sum(len(b["content"]) for b in blocks if b["block_type"] != "image")
    prompt_chars = len(render_blocks(blocks))
    page_entries = []
    for key in order:
        page_blocks = [b for b in blocks if b["page"] == key]
        page_entries.append(
            {
                "page": key,
                "chars": sum(len(b["content"]) for b in page_blocks if b["block_type"] != "image"),
                "est_tokens": estimate_tokens("".join(b["content"] for b in page_blocks)),
                "blocks": pages[key],
            }
        )
    return {
        "file_type": udoc["file_type"],
        "path": udoc["path"],
        "file_size_bytes": _file_size_bytes(udoc["path"]),
        "page_count": _doc_extent(udoc),
        "id_ranges": id_ranges(udoc),
        "totals": {
            "pages": len(order),
            "blocks": len(blocks),
            "text_chars": text_chars,
            "prompt_chars": prompt_chars,
            "tables": sum(1 for b in blocks if b["block_type"] == "table"),
            "images": sum(1 for b in blocks if b["block_type"] == "image"),
            "attachments": len(udoc["raw_meta"].get("attachments", [])),
            "est_tokens": estimate_tokens("".join(b["content"] for b in blocks)),
        },
        "decision": route_decision(prompt_chars),
        "outline": outline(udoc),
        "pages": page_entries,
        "attachments": [
            {"name": a["name"], "ext": a["ext"], "size_bytes": a["size_bytes"]}
            for a in udoc["raw_meta"].get("attachments", [])
        ],
        "risk": {
            "has_risk": udoc["has_risk"],
            "reason": udoc["risk_reason"],
            "issues": doc_issues(udoc),
        },
    }


def _render_index_line(idx: dict) -> str:
    btype = idx["block_type"]
    if btype == "table":
        line = f"{idx['block_id']} 表格 {idx['rows']}行×{idx['cols']}列"
        if idx.get("data_rows") is not None:
            line += f"(数据{idx['data_rows']}行)"
        if idx.get("est_tokens") is not None:
            line += f" ≈{idx['est_tokens']}tok"
        if idx.get("header"):
            line += " 表头=" + "|".join(idx["header"])
        return line
    if btype == "image":
        line = f"{idx['block_id']} 图片 {idx['tier']} {idx['ext']}"
        if idx.get("width_px") and idx.get("height_px"):
            line += f" {idx['width_px']}x{idx['height_px']}"
        if idx.get("location"):
            line += f" @{idx['location']}"
        return line
    preview = str(idx.get("preview", "")).replace("\n", " ")
    line = f"{idx['block_id']} {btype} {idx['chars']}字"
    return line + (f' "{preview}…"' if preview else "")


def render_manifest(man: dict) -> str:
    """把索引压成紧凑文本，可直接进 prompt；不含任何正文全量"""
    totals = man["totals"]
    head = (
        f"{Path(man['path']).name} | {man['file_type']} | {totals['pages']}段 | "
        f"{totals['blocks']}块 | 正文{totals['text_chars']}字 | 约{totals['est_tokens']}tok"
    )
    if man["page_count"] is not None:
        head += f" | 共{man['page_count']}页/张"
    if man["risk"]["has_risk"]:
        head += f" | 风险: {man['risk']['reason']}"
    out = [head]
    heads = man.get("outline") or []
    if heads:
        out.append("大纲:")
        for h in heads:
            indent = "  " * max(0, int(h.get("level", 1)) - 1)
            line = f"  {indent}{h['title']} {h['chars']}字"
            if h.get("page") is not None:
                line += f" @p{h['page']}"
            out.append(line)
    for page in man["pages"]:
        label = "正文" if page["page"] is None else f"第{page['page']}页"
        # 标题已在大纲里列过，块清单不再重复（结构化数据里仍保留完整记录）
        entries = [idx for idx in page["blocks"] if not (heads and idx["block_type"] == "heading")]
        if not entries:
            continue
        out.append(f"{label}:")
        out.extend("  " + _render_index_line(idx) for idx in entries)
    if man["attachments"]:
        joined = ", ".join(f"{a['name']}({a['size_bytes']}B)" for a in man["attachments"])
        out.append(f"附件: {joined}")
    return "\n".join(out)


def render_blocks(blocks: List[DocBlock], page_markers: bool = False) -> str:
    if not page_markers:
        return "\n".join(b["content"] for b in blocks)
    out: List[str] = []
    current: Any = object()
    for block in blocks:
        if block["page"] != current:
            current = block["page"]
            out.append("=== 正文 ===" if current is None else f"=== 第{current}页 ===")
        out.append(block["content"])
    return "\n".join(out)


def slice_document(
    udoc: UnifiedDocument,
    page: Optional[int] = None,
    block_type: Optional[str] = None,
    block_ids: Optional[List[str]] = None,
    section: Optional[str] = None,
    start: int = 0,
    stop: Optional[int] = None,
) -> UnifiedDocument:
    """按页/类型/id/章节/区间取块，返回同构 UnifiedDocument。内容为原文，未被改写。

    多条件同时给出时按"与"叠加；block_ids 的返回顺序始终跟随文档顺序。
    section 传标题文本（精确或包含匹配），取该节直到下一个同级/更高级标题。
    """
    if isinstance(start, bool) or not isinstance(start, int) or start < 0:
        raise ValueError(f"start must be int >= 0, got {start!r}")
    if stop is not None and stop < start:
        raise ValueError(f"stop ({stop}) < start ({start})")
    selected = _section_blocks(udoc, section) if section is not None else udoc["blocks"]
    if page is not None:
        selected = [b for b in selected if b["page"] == page]
    if block_type is not None:
        selected = [b for b in selected if b["block_type"] == block_type]
    if block_ids is not None:
        known = {b["block_id"] for b in udoc["blocks"]}
        missing = sorted(set(block_ids) - known)
        if missing:
            raise BlockNotFoundError(unknown_block_message(udoc, missing))
        wanted = set(block_ids)
        selected = [b for b in udoc["blocks"] if b["block_id"] in wanted]
    selected = selected[start:stop]
    out: UnifiedDocument = dict(udoc)  # type: ignore[assignment]
    out["raw_meta"] = dict(udoc["raw_meta"])
    out["raw_meta"]["slice"] = {
        "page": page,
        "block_type": block_type,
        "block_ids": block_ids,
        "section": section,
        "start": start,
        "stop": stop,
        "returned": len(selected),
    }
    # 复制块与其 meta，避免下游改写污染原文档
    out["blocks"] = [{**b, "meta": dict(b["meta"])} for b in selected]
    return out


def _table_parts(udoc: UnifiedDocument, block_id: str) -> tuple[Optional[str], Optional[str], List[str]]:
    """取 (图表标题, 表头行, 数据行)；块不存在/非表格时抛出可自愈的错误"""
    block = next((b for b in udoc["blocks"] if b["block_id"] == block_id), None)
    if block is None:
        raise BlockNotFoundError(unknown_block_message(udoc, [block_id]))
    if block["block_type"] != "table":
        raise ValueError(f"block {block_id} is {block['block_type']}, not table")
    title, lines = _split_table_lines(block["content"])
    header, body = (lines[0], lines[1:]) if lines else (None, [])
    return title, header, body


def read_table(
    udoc: UnifiedDocument,
    block_id: str,
    start: Optional[int] = None,
    stop: Optional[int] = None,
    head: Optional[int] = None,
    tail: Optional[int] = None,
    columns: Optional[List[Any]] = None,
    with_header: bool = True,
) -> str:
    """表格读取菜单：全表 / 行区间 / 前 N 行 / 后 N 行 / 选列，输出始终是 TSV 原样。

    约定：
      - start/stop 是数据行 0 基半开区间，不含表头；越界报错并给出合法区间。
      - head/tail 是"取前/后 N 行"，与 start/stop 互斥。
      - columns 用表头名或 0 基列号，保持行对齐；短缺行补空单元格（不裁内容）。
      - 任何模式都不截断单元格文本，取到什么给什么。
    """
    title, header, body = _table_parts(udoc, block_id)
    total = len(body)
    if head is not None and tail is not None:
        raise ValueError("head 与 tail 互斥")
    if (head is not None or tail is not None) and (start is not None or stop is not None):
        raise ValueError("head/tail 不能与 start/stop 同时使用")
    for name, value in (("start", start), ("stop", stop), ("head", head), ("tail", tail)):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
            raise ValueError(f"{name} must be int >= 0, got {value!r}")
    if head is not None:
        start, stop = 0, min(head, total)
    elif tail is not None:
        start, stop = max(total - tail, 0), total
    if start is None:
        start = 0
    if start > total:
        raise ValueError(f"start ({start}) 超出数据行范围 0..{total}（数据 {total} 行）")
    if stop is None:
        stop = total
    if stop < start:
        raise ValueError(f"stop ({stop}) < start ({start})")

    selected = body[start:stop]

    if columns is not None:
        names = header.split("\t") if header is not None else []
        width = len(names) or max([len(line.split("\t")) for line in body] + [0])
        idxs: List[int] = []
        for col in columns:
            if isinstance(col, bool):
                raise ValueError(f"列号不能是 bool: {col!r}")
            if isinstance(col, int):
                if not 0 <= col < width:
                    raise ValueError(f"列号 {col} 超出 0..{width - 1}；列名={names}")
                idxs.append(col)
                continue
            name = str(col)
            if name in names:
                idxs.append(names.index(name))
                continue
            if name.isdigit() and int(name) < width:
                idxs.append(int(name))
                continue
            raise ValueError(f"未知列 {name!r}；可选列名={names} 或列号 0..{width - 1}")
        picked: List[str] = []
        if with_header and names:
            picked.append("\t".join(names[i] for i in idxs if i < len(names)))
        for line in selected:
            cells = line.split("\t")
            picked.append("\t".join(cells[i] if i < len(cells) else "" for i in idxs))
        selected = picked if picked else []

    out: List[str] = []
    if title:
        out.append(title)
    if with_header and header is not None and columns is None:
        out.append(header)
    out.extend(selected)
    return "\n".join(out)


def slice_table_rows(
    udoc: UnifiedDocument,
    block_id: str,
    start: int = 0,
    stop: Optional[int] = None,
    keep_header: bool = True,
) -> str:
    """大表按行取数（read_table 的 start/stop 简写，保留旧签名）"""
    return read_table(udoc, block_id, start=start, stop=stop, with_header=keep_header)


def render_for_prompt(udoc: UnifiedDocument, max_chars: int = FULLTEXT_PASSTHROUGH_CHARS) -> str:
    """自动选路：小文档直接给全文，大文档给索引。

    索引的开销是按块计的（id/类型/字数），极短文档上索引比全文更贵，
    所以体量低于阈值一律直出全文，附件清单单独补一行。
    """
    full = render_blocks(udoc["blocks"])
    attachments = udoc["raw_meta"].get("attachments", [])
    if route_decision(len(full), max_chars)["route"] == "full":
        if not attachments:
            return full
        joined = ", ".join(f"{a['name']}({a['size_bytes']}B)" for a in attachments)
        return f"{full}\n附件: {joined}"
    return render_manifest(manifest(udoc))


# --------------------------------------------------------------------------- #
# OOXML 包级扫描：API 有盲区（页眉图、read_only 下的 xlsx 图、嵌入对象），
# 直接看 zip 目录最可靠
# --------------------------------------------------------------------------- #
def _zip_entries(filepath: Path) -> List[str]:
    entries, _, _ = _safe_zip_inspect(filepath)
    return entries


def _zip_issues(filepath: Path, issues: List[dict[str, Any]]) -> None:
    _, _, codes = _safe_zip_inspect(filepath)
    for code in codes:
        issues.append(make_issue(code, f"OOXML 容器异常: {code}", "error"))


def list_ooxml_images(filepath: Path, issues: Optional[List[dict[str, Any]]] = None) -> List[tuple[str, int]]:
    """返回 [(包内路径, 字节数)]"""
    entries, sizes, codes = _safe_zip_inspect(filepath)
    if issues is not None:
        for code in codes:
            issues.append(make_issue(code, f"OOXML 容器异常: {code}", "error"))
    return [
        (name, sizes[name])
        for name in entries
        if not name.endswith("/") and any(name.startswith(d) for d in OOXML_MEDIA_DIRS)
    ]


def list_ooxml_attachments(filepath: Path, issues: Optional[List[dict[str, Any]]] = None) -> List[AttachmentInfo]:
    """内嵌附件：docx/xlsx/pptx 的 embeddings 目录（OLE 对象、嵌入的文件）"""
    entries, sizes, codes = _safe_zip_inspect(filepath)
    if issues is not None:
        for code in codes:
            issues.append(make_issue(code, f"OOXML 容器异常: {code}", "error"))
        for name in entries:
            if name.endswith("/") or OOXML_EMBED_MARKER not in name:
                continue
            issues.append(make_issue(
                "ooxml_embedded_object",
                f"内嵌对象 {name.rsplit('/', 1)[-1]} 仅登记未解析（需按子文档导出）",
                "warning",
                part=name,
            ))
    return [
        {
            "part": name,
            "name": name.rsplit("/", 1)[-1],
            "ext": Path(name).suffix.lower(),
            "size_bytes": sizes[name],
        }
        for name in entries
        if not name.endswith("/") and OOXML_EMBED_MARKER in name
    ]


def _part_ext(part: str) -> str:
    return Path(part).suffix.lstrip(".").lower() or "bin"


def repair_pdf_name(name: str) -> str:
    """PDF 里的内嵌文件名可能是 UTF-8 字节被按 latin-1 解出的乱码，做一次可逆修复"""
    try:
        raw = name.encode("latin-1")
    except UnicodeEncodeError:
        return name
    for enc in ENCODING_CANDIDATES:
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return name


def page_is_scan_like(page, text: str, xrefs: list[int]) -> bool:
    """扫描页判定：文本少 且（无图 或 图片基本铺满版面）。

    只看文本长度会把"文字很少但配了张小图"的正常页误判成扫描页。
    """
    if len(text.strip()) >= MIN_PAGE_TEXT_LEN:
        return False
    if not xrefs:
        return True  # 无文本无图：空白页，同样需要兜底
    page_area = abs(page.rect)
    if page_area <= 0:
        return True
    covered = 0.0
    for xref in xrefs:
        try:
            for rect in page.get_image_rects(xref):
                covered += abs(rect)
        except Exception:
            continue
    return min(covered / page_area, 1.0) >= SCAN_PAGE_IMAGE_COVERAGE


class BaseReader:
    @staticmethod
    def read(filepath: Path) -> UnifiedDocument:
        raise NotImplementedError


class TextReader(BaseReader):
    @staticmethod
    def read(filepath: Path) -> UnifiedDocument:
        ext = filepath.suffix.lower()
        data = filepath.read_bytes()
        raw, encoding = decode_bytes(data)
        blocks: List[DocBlock] = []
        raw_meta: dict[str, Any] = {"encoding": encoding, "newline": detect_newline(data)}
        issues: List[dict[str, Any]] = []
        if ext and ext not in WHITELIST_EXTENSIONS:
            issues.append(make_issue(
                "unsupported_ext_text_fallback",
                f"扩展名 {ext} 不在白名单内，已按纯文本解析（不建议依赖此行为）",
                "info",
            ))
        if encoding == "utf-8-replace" or b"\x00" in data[:65536]:
            issues.append(make_issue(
                "likely_binary_text",
                "解码出现替换字符或空字节，疑似二进制文件被当作文本读取",
                "warning",
            ))
        if ext == ".jsonl":
            # jsonl 是逐行 JSON，不是单个 JSON 文档；逐行归一化可读性更好
            parsed_lines: List[str] = []
            for ln_no, line in enumerate(raw.splitlines(), 1):
                if not line.strip():
                    continue
                try:
                    parsed_lines.append(json.dumps(json.loads(line), ensure_ascii=False))
                except Exception:
                    parsed_lines.append(line)
            blocks.append(make_block("root", "text", "\n".join(parsed_lines)))
        elif ext in (".json", ".yaml", ".yml"):
            try:
                if ext == ".json":
                    data = json.loads(raw)
                else:
                    data = yaml.load(raw)
                blocks.append(make_block("root", "text", json.dumps(data, ensure_ascii=False, indent=2)))
            except Exception as e:
                # 结构化解析失败不算风险，但必须留痕，便于上层区分"纯文本"与"解析失败"
                raw_meta["parse_error"] = f"{type(e).__name__}: {e}"
                issues.append(make_issue("text_structure_parse_failed", raw_meta["parse_error"], "info"))
                blocks.append(make_block("raw", "text", raw))
        else:
            blocks.append(make_block("root", "text", raw))
        return finalize_document({
            "file_type": ext,
            "path": str(filepath),
            "blocks": blocks,
            "has_risk": False,
            "risk_reason": None,
            "raw_meta": raw_meta,
        }, issues)


class CsvReader(BaseReader):
    @staticmethod
    def read(filepath: Path) -> UnifiedDocument:
        data = filepath.read_bytes()
        text, encoding = decode_bytes(data)
        delimiter = sniff_delimiter(text)
        ragged = csv_ragged_reason(text, delimiter)
        issues: List[dict[str, Any]] = []
        try:
            df = pd.read_csv(io.StringIO(text), sep=delimiter, dtype=str, keep_default_na=False)
            # TSV：首行表头、无索引列、无等宽填充。
            # to_string() 的对齐空格是纯排版开销，且"列"只靠肉眼对齐而不靠制表符，
            # 下游按 tab 切列会得到 1 列 —— 这是结构性错误，不只是 token 浪费。
            lines = ["\t".join(cell_text(c) for c in df.columns)]
            lines += ["\t".join(cell_text(v) for v in record) for record in df.itertuples(index=False, name=None)]
            content = "\n".join(lines)
        except Exception as e:
            content = f"csv parse error: {e}"
            issues.append(make_issue("csv_parse_failed", "csv parse failed", "error"))
        if ragged and not any(i["code"] == "csv_parse_failed" for i in issues):
            # 解析成功但列数不齐：pandas 会静默丢列，必须标风险
            issues.append(make_issue("ragged_csv", f"ragged csv: {ragged}", "warning"))
        return finalize_document({
            "file_type": ".csv",
            "path": str(filepath),
            "blocks": [make_block("csv-table", "table", content)],
            "has_risk": False,
            "risk_reason": None,
            "raw_meta": {
                "encoding": encoding,
                "newline": detect_newline(data),
                "delimiter": delimiter,
                "ragged": ragged,
            },
        }, issues)


class DocxReader(BaseReader):
    @staticmethod
    def _paragraph_dims(paragraph) -> List[tuple[Optional[int], Optional[int]]]:
        """取段落内每个图形对象的显示尺寸（EMU -> px）"""
        dims: List[tuple[Optional[int], Optional[int]]] = []
        for node in paragraph._p.xpath(".//wp:extent"):
            try:
                dims.append((round(int(node.get("cx")) / EMU_PER_PX), round(int(node.get("cy")) / EMU_PER_PX)))
            except (TypeError, ValueError):
                dims.append((None, None))
        return dims

    @staticmethod
    def read(filepath: Path) -> UnifiedDocument:
        try:
            doc = DocxDocument(str(filepath))
        except Exception as e:
            raise DocumentReadError(f"cannot open docx: {e}") from e
        blocks: List[DocBlock] = []
        issues: List[dict[str, Any]] = []
        # 段落与表格各自独立计数，保证 block_id 全局唯一且可被 edit_block 精确定位
        p_idx = 0
        t_idx = 0
        img_idx = 0
        seen_parts: set[str] = set()
        # iter_inner_content 按文档真实顺序产出正文级元素，避免"段落全在前、表格全在后"
        for item in doc.iter_inner_content():
            if isinstance(item, DocxParagraph):
                if item.text.strip():
                    p_idx += 1
                    level = docx_heading_level(item)
                    if level:
                        blocks.append(make_heading_block(f"p-{p_idx}", item.text.strip(), level))
                    else:
                        blocks.append(make_block(f"p-{p_idx}", "text", item.text))
                pics = item._p.xpath(".//pic:pic")
                if pics:
                    dims = DocxReader._paragraph_dims(item)
                    for i, pic in enumerate(pics):
                        rids = pic.xpath(".//a:blip/@r:embed")
                        rel = doc.part.rels.get(rids[0]) if rids else None
                        if rel is None:
                            continue
                        part_name = str(rel.target_part.partname).lstrip("/")
                        if part_name in seen_parts:
                            continue
                        seen_parts.add(part_name)
                        img_idx += 1
                        w, h = dims[i] if i < len(dims) else (None, None)
                        blocks.append(
                            make_image_block(
                                f"img-{img_idx}",
                                part_name,
                                _part_ext(part_name),
                                len(rel.target_part.blob),
                                location="body",
                                anchor=f"p-{p_idx}" if p_idx else None,
                                width_px=w,
                                height_px=h,
                            )
                        )
            elif isinstance(item, DocxTable):
                t_idx += 1
                rows = ["\t".join(cell_text(c.text) for c in r.cells) for r in item.rows]
                blocks.append(make_block(f"table-{t_idx}", "table", "\n".join(rows)))
        # 兜底：正文未引用的包内图片（页眉/页脚 logo、浮动图）
        pkg_images = 0
        for part_name, size in list_ooxml_images(filepath, issues):
            if part_name in seen_parts:
                continue
            seen_parts.add(part_name)
            pkg_images += 1
            img_idx += 1
            blocks.append(
                make_image_block(f"img-{img_idx}", part_name, _part_ext(part_name), size, location="package")
            )
            issues.append(make_issue(
                "ooxml_unreferenced_image",
                f"包内图片 {part_name.rsplit('/', 1)[-1]} 未在正文引用（页眉页脚/浮动图），仅登记为资产",
                "info",
                part=part_name,
            ))
        attachments = list_ooxml_attachments(filepath, issues)
        if not any(b["block_type"] != "image" and b["content"].strip() for b in blocks):
            issues.append(make_issue(
                "ooxml_image_only",
                "DOCX 无可抽取正文（纯图或文本框/页眉页脚内容未纳入），建议图像兜底",
                "warning",
            ))
        return finalize_document({
            "file_type": ".docx",
            "path": str(filepath),
            "blocks": blocks,
            "has_risk": False,
            "risk_reason": None,
            "raw_meta": {
                "paragraph_count": p_idx,
                "table_count": t_idx,
                "image_count": img_idx,
                "attachment_count": len(attachments),
                "attachments": attachments,
                "package_image_count": pkg_images,
            },
        }, issues)


def _xlsx_resolve_rel(rels: dict[str, str], rid: str, base_dir: str) -> Optional[str]:
    target = rels.get(rid)
    if not target:
        return None
    if target.startswith("/"):
        return target.lstrip("/")
    parts = (base_dir + "/" + target).split("/")
    stack: List[str] = []
    for p in parts:
        if p in ("", "."):
            continue
        if p == "..":
            if stack:
                stack.pop()
        else:
            stack.append(p)
    return "/".join(stack)


def _xlsx_read_rels(zf: zipfile.ZipFile, rels_path: str) -> dict[str, str]:
    try:
        import xml.etree.ElementTree as ET
        root = ET.fromstring(zf.read(rels_path))
        return {r.get("Id"): (r.get("Target") or "").replace("\\", "/") for r in root if r.get("Id")}
    except Exception:
        return {}


def _xlsx_formula_cell_count(filepath: Path) -> int:
    """直接从工作表 XML 数 <f> 公式单元格（read_only + data_only 模式下拿不到公式文本）"""
    import xml.etree.ElementTree as ET
    ns_main = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    count = 0
    try:
        with zipfile.ZipFile(filepath) as zf:
            for name in zf.namelist():
                if not (name.startswith("xl/worksheets/sheet") and name.endswith(".xml")):
                    continue
                try:
                    root = ET.fromstring(zf.read(name))
                    count += sum(1 for _ in root.iter(ns_main + "f"))
                except Exception:
                    continue
    except Exception:
        return 0
    return count


def _xlsx_drawing_map(filepath: Path, issues: List[dict[str, Any]]) -> List[dict[str, Any]]:
    """精确解析 XLSX 图片锚点与包内 media 路径的映射（不依赖 openpyxl 的非 read_only 模式）。

    返回 [{sheet, anchor, part, width_px, height_px, format}]。
    """
    out: List[dict[str, Any]] = []
    try:
        import xml.etree.ElementTree as ET
        with zipfile.ZipFile(filepath) as zf:
            entries = set(zf.namelist())
            wb_rels = _xlsx_read_rels(zf, "xl/_rels/workbook.xml.rels")
            wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
            ns_main = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
            ns_r = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
            for sheet_el in wb_root.iter(ns_main + "sheet"):
                sheet_name = sheet_el.get("name") or ""
                sheet_target = _xlsx_resolve_rel(wb_rels, sheet_el.get(ns_r + "id"), "xl")
                if not sheet_target or sheet_target not in entries:
                    continue
                sheet_dir = sheet_target.rsplit("/", 1)[0] if "/" in sheet_target else ""
                sheet_rels = _xlsx_read_rels(
                    zf, f"{sheet_dir}/_rels/{sheet_target.rsplit('/', 1)[-1]}.rels"
                    if sheet_dir else f"_rels/{sheet_target}.rels"
                )
                for rel_target in sheet_rels.values():
                    drawing = _xlsx_resolve_rel(sheet_rels, next(
                        (rid for rid, t in sheet_rels.items() if t == rel_target), ""), sheet_dir)
                    if not drawing or "/drawings/" not in drawing or drawing not in entries:
                        continue
                    draw_dir = drawing.rsplit("/", 1)[0]
                    draw_rels = _xlsx_read_rels(
                        zf, f"{draw_dir}/_rels/{drawing.rsplit('/', 1)[-1]}.rels"
                    )
                    draw_root = ET.fromstring(zf.read(drawing))
                    ns_xdr = "{http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing}"
                    ns_a = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
                    for anchor_el in list(draw_root):
                        from_el = anchor_el.find(ns_xdr + "from")
                        blip = anchor_el.find(".//" + ns_a + "blip")
                        if blip is None:
                            continue
                        rid = blip.get(ns_r + "embed")
                        part = _xlsx_resolve_rel(draw_rels, rid, draw_dir) if rid else None
                        if not part or part not in entries:
                            continue
                        anchor = None
                        if from_el is not None:
                            try:
                                col = int(from_el.findtext(ns_xdr + "col"))
                                row = int(from_el.findtext(ns_xdr + "row"))
                                anchor = f"{get_column_letter(col + 1)}{row + 1}"
                            except (TypeError, ValueError):
                                anchor = None
                        ext = anchor_el.find(".//" + ns_xdr + "ext")
                        w = h = None
                        if ext is not None:
                            try:
                                # EMU -> px (96dpi)
                                w = round(int(ext.get("cx")) / EMU_PER_PX)
                                h = round(int(ext.get("cy")) / EMU_PER_PX)
                            except (TypeError, ValueError):
                                pass
                        out.append({
                            "sheet": sheet_name,
                            "anchor": anchor,
                            "part": part,
                            "width_px": w,
                            "height_px": h,
                            "format": _part_ext(part),
                        })
    except Exception as e:
        issues.append(make_issue(
            "xlsx_drawing_parse_failed", f"XLSX 绘图关系解析失败，退回包内顺序配对: {e}", "warning"
        ))
    return out


class XlsxReader(BaseReader):
    @staticmethod
    def _anchor_cell(image) -> Optional[str]:
        try:
            marker = image.anchor._from
            return f"{get_column_letter(marker.col + 1)}{marker.row + 1}"
        except Exception:
            return None

    @staticmethod
    def read(filepath: Path) -> UnifiedDocument:
        issues: List[dict[str, Any]] = []
        media = list_ooxml_images(filepath, issues)
        media_sizes = dict(media)
        # 统一 read_only 加载：避免大表撑爆内存；图片定位改由 drawing XML 精确解析
        try:
            wb = load_workbook(str(filepath), read_only=True, data_only=True)
        except Exception as e:
            raise DocumentReadError(f"cannot open xlsx: {e}") from e
        blocks: List[DocBlock] = []
        try:
            sheets = list(wb.worksheets)
            formula_cells = _xlsx_formula_cell_count(filepath)
            for sheet in sheets:
                lines = []
                row_idx = 0
                truncated_rows = False
                for row in sheet.iter_rows(values_only=True):
                    row_idx += 1
                    if row_idx > MAX_ROWS_PER_SHEET:
                        truncated_rows = True
                        break
                    lines.append("\t".join(cell_text(cell) for cell in row))
                if truncated_rows:
                    issues.append(make_issue(
                        "xlsx_rows_truncated",
                        f"工作表 {sheet.title} 超过 {MAX_ROWS_PER_SHEET} 行上限，余下行未解析",
                        "warning",
                    ))
                # sheet 名是文件里定义的结构名，按一级章节输出
                blocks.append(make_heading_block(f"sheet-{sheet.title}-heading", sheet.title, 1))
                blocks.append(make_block(f"sheet-{sheet.title}", "table", "\n".join(lines)))
            sheet_names = [s.title for s in sheets]
        finally:
            # read_only 模式同样持有文件句柄，必须显式关闭
            wb.close()

        drawing_map = _xlsx_drawing_map(filepath, issues)
        paired: set[str] = set()
        img_idx = 0
        # 优先按 drawing XML 的精确 (sheet, anchor, part) 输出
        for entry in drawing_map:
            part = entry["part"]
            if part not in media_sizes or part in paired:
                continue
            paired.add(part)
            img_idx += 1
            blocks.append(make_image_block(
                f"img-{img_idx}",
                part,
                entry["format"],
                media_sizes[part],
                location=f"sheet-{entry['sheet']}",
                anchor=entry["anchor"],
                width_px=entry["width_px"],
                height_px=entry["height_px"],
            ))
        # 兜底：drawing 未覆盖到的包内图片（页眉页脚/图表导出图等）
        for part, size in media:
            if part in paired:
                continue
            paired.add(part)
            img_idx += 1
            blocks.append(make_image_block(f"img-{img_idx}", part, _part_ext(part), size, location="package"))
            issues.append(make_issue(
                "ooxml_unreferenced_image",
                f"包内图片 {part.rsplit('/', 1)[-1]} 未关联到单元格锚点，仅登记为资产",
                "info",
                part=part,
            ))

        attachments = list_ooxml_attachments(filepath, issues)
        if formula_cells:
            issues.append(make_issue(
                "xlsx_formula_cells_uncached",
                f"检测到 {formula_cells} 个公式单元格，未计算公式结果（仅读取缓存值）",
                "info",
            ))
        if not any(b["block_type"] == "table" and b["content"].strip() for b in blocks):
            issues.append(make_issue(
                "ooxml_image_only",
                "XLSX 无可抽取表格内容（纯图或空表），建议图像兜底",
                "warning",
            ))
        return finalize_document({
            "file_type": ".xlsx",
            "path": str(filepath),
            "blocks": blocks,
            "has_risk": False,
            "risk_reason": None,
            "raw_meta": {
                "sheet_count": len(sheet_names),
                "sheet_names": sheet_names,
                "image_count": img_idx,
                "attachment_count": len(attachments),
                "attachments": attachments,
                "formula_cells": formula_cells,
            },
        }, issues)


class PptxReader(BaseReader):
    @staticmethod
    def _image_part(slide, image) -> str:
        """用 blob 反查图片在包内的真实路径，保证导出可用"""
        for rel in slide.part.rels.values():
            if not rel.reltype.endswith("/image"):
                continue
            try:
                if rel.target_part.blob == image.blob:
                    return str(rel.target_part.partname).lstrip("/")
            except Exception:
                continue
        return f"ppt/media/unknown.{image.ext}"

    @staticmethod
    def _chart_table(chart) -> Optional[str]:
        """图表不是文本也不是图片，但数据是结构化的；转成表格块最有用"""
        try:
            plot = chart.plots[0]
            categories = [str(c) for c in plot.categories]
            series = list(plot.series)
            if not categories or not series:
                return None
            header = ["类别"] + [str(s.name) if s.name else f"系列{i + 1}" for i, s in enumerate(series)]
            rows = ["\t".join(header)]
            for i, cat in enumerate(categories):
                cells = [cat]
                for s in series:
                    try:
                        cells.append(str(s.values[i]))
                    except Exception:
                        cells.append("")
                rows.append("\t".join(cells))
            title = ""
            if chart.has_title:
                title = chart.chart_title.text_frame.text.strip()
            body = "\n".join(rows)
            return f"[图表] {title}\n{body}" if title else f"[图表]\n{body}"
        except Exception:
            return None

    @staticmethod
    def read(filepath: Path) -> UnifiedDocument:
        try:
            prs = Presentation(str(filepath))
        except Exception as e:
            raise DocumentReadError(f"cannot open pptx: {e}") from e
        blocks: List[DocBlock] = []
        issues: List[dict[str, Any]] = []
        img_idx = 0
        t_idx = 0
        unparsed_frames = 0
        for slide_idx, slide in enumerate(prs.slides, start=1):
            text_parts = []
            pending: List[DocBlock] = []
            # 标题占位符是版式里定义的结构，只有它才算标题；分组图形里的不算
            title_shape = slide.shapes.title
            title_id = title_shape.shape_id if title_shape is not None else None
            title_text = title_shape.text.strip() if title_shape is not None and title_shape.has_text_frame else ""
            if title_text:
                blocks.append(
                    make_heading_block(f"slide-{slide_idx}-title", title_text, 1, page=slide_idx)
                )
            for shape in iter_shapes(slide.shapes):
                # 表格是 GraphicFrame，没有 text_frame，必须单独抽，否则整页被判空
                if getattr(shape, "has_table", False) and shape.has_table:
                    t_idx += 1
                    rows = ["\t".join(cell_text(c.text) for c in r.cells) for r in shape.table.rows]
                    pending.append(make_block(f"table-{t_idx}", "table", "\n".join(rows), page=slide_idx))
                elif getattr(shape, "has_chart", False) and shape.has_chart:
                    chart_content = PptxReader._chart_table(shape.chart)
                    if chart_content:
                        t_idx += 1
                        pending.append(make_block(f"table-{t_idx}", "table", chart_content, page=slide_idx))
                elif shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                    img_idx += 1
                    part = PptxReader._image_part(slide, shape.image)
                    pending.append(
                        make_image_block(
                            f"img-{img_idx}",
                            part,
                            shape.image.ext,
                            len(shape.image.blob),
                            location=f"slide-{slide_idx}",
                            anchor=shape.name,
                            width_px=shape.image.size[0],
                            height_px=shape.image.size[1],
                            page=slide_idx,
                        )
                    )
                elif shape.has_text_frame and shape.text.strip():
                    if title_id is not None and shape.shape_id == title_id:
                        continue  # 标题已作为 heading 块输出，正文不重复
                    text_parts.append(shape.text)
                else:
                    if not (getattr(shape, "has_text_frame", False) and not shape.text.strip()):
                        unparsed_frames += 1
            content = "\n".join(text_parts)
            if content:
                blocks.append(make_block(f"slide-{slide_idx}", "text", content, page=slide_idx))
            blocks.extend(pending)
        media = list_ooxml_images(filepath, issues)
        known_parts = {
            b["meta"]["part"] for b in blocks if b["block_type"] == "image"
        }
        for part, _ in media:
            if part not in known_parts:
                issues.append(make_issue(
                    "ooxml_unreferenced_image",
                    f"包内图片 {part.rsplit('/', 1)[-1]} 未被幻灯片引用（母版/版式图），仅登记为资产",
                    "info",
                    part=part,
                ))
        attachments = list_ooxml_attachments(filepath, issues)
        if unparsed_frames:
            issues.append(make_issue(
                "pptx_unparsed_graphic_frames",
                f"{unparsed_frames} 个图形对象（SmartArt/OLE 等）未结构化抽取，见内嵌对象清单",
                "warning",
            ))
        if not any(b["block_type"] != "image" and b["content"].strip() for b in blocks):
            issues.append(make_issue(
                "ooxml_image_only",
                "PPTX 无可抽取文字（纯图幻灯片），建议图像兜底",
                "warning",
            ))
        return finalize_document({
            "file_type": ".pptx",
            "path": str(filepath),
            "blocks": blocks,
            "has_risk": False,
            "risk_reason": None,
            "raw_meta": {
                "slide_count": len(prs.slides),
                "image_count": img_idx,
                "attachment_count": len(attachments),
                "attachments": attachments,
                "unparsed_graphic_frames": unparsed_frames,
            },
        }, issues)


class PdfReader(BaseReader):
    @staticmethod
    def read(filepath: Path) -> UnifiedDocument:
        try:
            doc = fitz.open(str(filepath))
        except Exception as e:
            raise DocumentReadError(f"cannot open pdf: {e}") from e
        blocks: List[DocBlock] = []
        issues: List[dict[str, Any]] = []
        risk_pages: List[int] = []
        img_idx = 0
        extracted: dict[int, dict] = {}
        seen_placements: set[tuple[int, Optional[tuple[float, ...]]]] = set()
        with doc:
            if doc.needs_pass:
                raise DocumentReadError(f"pdf is encrypted, password required: {filepath}")
            page_count_total = len(doc)
            # 书签目录是文件里定义过的层级；没有就如实为空，不靠字号瞎猜
            toc_by_page: dict[int, List[tuple[int, str]]] = {}
            try:
                for level, title, page_no in doc.get_toc(simple=True):
                    if isinstance(page_no, int) and 1 <= page_no <= page_count_total:
                        toc_by_page.setdefault(page_no, []).append((int(level), str(title).strip()))
            except Exception:
                toc_by_page = {}
            heading_idx = 0
            for page_idx, page in enumerate(doc, start=1):
                for level, title in toc_by_page.get(page_idx, []):
                    if not title:
                        continue
                    heading_idx += 1
                    blocks.append(
                        make_heading_block(f"toc-{heading_idx}", title, level, page=page_idx)
                    )
                text = page.get_text()
                blocks.append(make_block(f"pdf-page-{page_idx}", "text", text, page=page_idx))
                xrefs = [info[0] for info in page.get_images(full=True)]
                if page_is_scan_like(page, text, xrefs):
                    risk_pages.append(page_idx)
                    issues.append(make_issue(
                        "pdf_scan_like_page",
                        f"第 {page_idx} 页文字不足且疑似扫描/纯图页，建议页面图兜底",
                        "info",
                        page=page_idx,
                    ))
                for xref in xrefs:
                    if xref not in extracted:
                        try:
                            extracted[xref] = doc.extract_image(xref)
                        except Exception:
                            continue
                    data = extracted[xref]
                    bbox: Optional[list[float]] = None
                    try:
                        rects = page.get_image_rects(xref)
                        if rects:
                            r = rects[0]
                            bbox = [round(r.x0, 1), round(r.y0, 1), round(r.x1, 1), round(r.y1, 1)]
                    except Exception:
                        bbox = None
                    placement = (xref, tuple(bbox) if bbox else None)
                    if placement in seen_placements:
                        continue
                    seen_placements.add(placement)
                    img_idx += 1
                    blocks.append(
                        make_image_block(
                            f"img-{img_idx}",
                            f"pdf:xref={xref}",
                            data.get("ext", "bin"),
                            len(data.get("image", b"")),
                            location=f"page-{page_idx}",
                            anchor=None,
                            width_px=data.get("width"),
                            height_px=data.get("height"),
                            page=page_idx,
                            bbox=bbox,
                        )
                    )
            page_count = len(doc)
            attachments: List[AttachmentInfo] = []
            for raw_name in doc.embfile_names():
                name = repair_pdf_name(raw_name)
                try:
                    meta = doc.embfile_info(raw_name)
                    size = int(meta.get("size", 0))
                except Exception:
                    size = 0
                attachments.append(
                    {
                        # part 是回源定位符，必须用库返回的原始名字；name 才是展示名
                        "part": f"pdf:embfile={raw_name}",
                        "name": name,
                        "ext": Path(name).suffix.lower(),
                        "size_bytes": size,
                    }
                )
                issues.append(make_issue(
                    "pdf_embedded_file",
                    f"内嵌附件 {name} 仅登记未解析（需按子文档导出）",
                    "warning",
                    part=f"pdf:embfile={raw_name}",
                ))
        # 风险按页记录，理由可追溯，不再被最后一页覆盖
        if risk_pages:
            # 与基线兼容：保留 "pages [1] may be image-only / scanned" 口径
            issues.insert(0, make_issue(
                "pdf_scan_pages",
                f"pages {risk_pages} may be image-only / scanned",
                "warning",
            ))
        return finalize_document({
            "file_type": ".pdf",
            "path": str(filepath),
            "blocks": blocks,
            "has_risk": False,
            "risk_reason": None,
            "raw_meta": {
                "page_count": page_count,
                "risk_pages": risk_pages,
                "image_count": img_idx,
                "attachment_count": len(attachments),
                "attachments": attachments,
            },
        }, issues)


class PdfRenderer:
    @staticmethod
    def render_page(filepath: Path, page_no: int, out_png: Path, dpi: int = 150):
        """PDF 单页渲染成图片，page_no 从 1 开始"""
        if isinstance(page_no, bool) or not isinstance(page_no, int):
            raise TypeError(f"page_no must be int, got {type(page_no).__name__}")
        if page_no < 1:
            raise ValueError(f"page_no must be >= 1 (1-based), got {page_no}")
        if dpi < 1:
            raise ValueError(f"dpi must be >= 1, got {dpi}")
        try:
            doc = fitz.open(str(filepath))
        except Exception as e:
            raise DocumentReadError(f"cannot open pdf: {e}") from e
        with doc:
            if doc.needs_pass:
                raise DocumentReadError(f"pdf is encrypted, password required: {filepath}")
            if page_no > len(doc):
                raise IndexError(f"page_no {page_no} out of range: document has {len(doc)} page(s)")
            page = doc[page_no - 1]
            pix = page.get_pixmap(dpi=dpi)
            out_png = Path(out_png)
            out_png.parent.mkdir(parents=True, exist_ok=True)
            pix.save(str(out_png))
        return out_png


class DocumentEditor:
    """轻量编辑分发：内存改写 + 可选持久化（文本类回写正文，二进制类落 edits 覆盖层）"""

    @staticmethod
    def save_text(filepath: Path, content: str):
        filepath = Path(filepath)
        filepath.parent.mkdir(parents=True, exist_ok=True)
        filepath.write_text(content, encoding="utf-8")

    @staticmethod
    def edits_path(filepath: str | Path) -> Path:
        """二进制/结构化文档的编辑覆盖层路径（不破坏原件）"""
        p = Path(filepath)
        return p.with_name(p.name + ".edits.json")

    @staticmethod
    def persist_edits(udoc: UnifiedDocument, edits: Optional[dict[str, str]] = None) -> Path:
        """把块编辑持久化：纯文本 ext 直接回写正文；其余写 .edits.json 覆盖层。

        覆盖层保存 {block_id: new_content}，原件字节不变，随时可回溯；
        调用方重新 load_document 时由 apply_edits() 重建内存块。
        """
        p = Path(udoc["path"])
        ext = p.suffix.lower()
        if ext in PLAIN_TEXT_EXTENSIONS and len(udoc["blocks"]) == 1:
            DocumentEditor.save_text(p, udoc["blocks"][0]["content"])
            return p
        overlay = DocumentEditor.edits_path(p)
        data: dict[str, str] = {}
        if overlay.exists():
            try:
                data = json.loads(overlay.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        data.update(edits or {})
        overlay.parent.mkdir(parents=True, exist_ok=True)
        overlay.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return overlay

    @staticmethod
    def apply_edits(udoc: UnifiedDocument) -> UnifiedDocument:
        """应用 .edits.json 覆盖层到已加载的 UnifiedDocument（原件保持不变）"""
        overlay = DocumentEditor.edits_path(udoc["path"])
        if not overlay.exists():
            return udoc
        try:
            edits = json.loads(overlay.read_text(encoding="utf-8"))
            if not isinstance(edits, dict):
                return udoc
        except Exception:
            return udoc
        for block in udoc["blocks"]:
            if block["block_id"] in edits:
                block["content"] = str(edits[block["block_id"]])
        udoc["raw_meta"]["has_edit_overlay"] = True
        return udoc

    @staticmethod
    def edit_block(
        udoc: UnifiedDocument,
        block_id: str,
        new_content: str,
        persist: bool = False,
    ) -> bool:
        """按 block_id 改写内存块；persist=True 时同步持久化（文本回写/其余覆盖层）。"""
        for b in udoc["blocks"]:
            if b["block_id"] == block_id:
                b["content"] = str(new_content)
                if persist:
                    DocumentEditor.persist_edits(udoc, {block_id: str(new_content)})
                return True
        return False


# --------------------------------------------------------------------------- #
# 图片 / 附件导出：扫描件要 OCR、附件要归档，都必须能落盘
# --------------------------------------------------------------------------- #
def _read_part_bytes(udoc: UnifiedDocument, part: str) -> Optional[bytes]:
    src = Path(udoc["path"])
    if part.startswith("pdf:xref="):
        xref = int(part.split("=", 1)[1])
        try:
            with fitz.open(str(src)) as doc:
                return doc.extract_image(xref).get("image")
        except Exception:
            return None
    if part.startswith("pdf:embfile="):
        name = part.split("=", 1)[1]
        try:
            with fitz.open(str(src)) as doc:
                return doc.embfile_get(name)
        except Exception:
            return None
    try:
        entries, sizes, codes = _safe_zip_inspect(src)
        if codes or part not in entries or sizes.get(part, 0) > MAX_ZIP_UNCOMPRESSED_BYTES:
            return None
        with zipfile.ZipFile(src) as zf:
            return zf.read(part)
    except (KeyError, zipfile.BadZipFile, OSError):
        return None


def sanitize_export_name(name: str, fallback: str = "asset") -> str:
    """净化导出文件名：去掉路径分隔符、控制字符、Windows 保留字符与尾部点空格。"""
    cleaned = str(name or "").replace("\\", "/").split("/")[-1].strip()
    cleaned = re.sub(r"[\x00-\x1f\x7f<>:\"|?*]", "_", cleaned)
    cleaned = cleaned.strip(". ")
    cleaned = re.sub(r"\s+", "_", cleaned).strip("_.")
    if cleaned in ("", ".", "..") or cleaned.upper() in {
        "CON", "PRN", "AUX", "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }:
        cleaned = fallback
    return cleaned[:120]


def export_images(udoc: UnifiedDocument, outdir: str | Path) -> List[Path]:
    """把文档内所有 image block 落盘，返回写出的文件路径列表"""
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    stem = sanitize_export_name(Path(udoc["path"]).stem, "doc")
    written: List[Path] = []
    part_counts: dict[str, int] = {}
    for b in udoc["blocks"]:
        if b["block_type"] != "image":
            continue
        part = b["meta"]["part"]
        data = _read_part_bytes(udoc, part)
        if not data:
            continue
        seq = part_counts.get(part, 0)
        part_counts[part] = seq + 1
        bid = sanitize_export_name(b["block_id"], "img")
        suffix = f"_{seq}" if seq else ""
        ext = sanitize_export_name(b["meta"]["ext"], "bin").lstrip(".")
        dst = outdir / f"{stem}_{bid}{suffix}.{ext}"
        dst.write_bytes(data)
        written.append(dst)
    return written


def export_attachments(udoc: UnifiedDocument, outdir: str | Path) -> List[Path]:
    """把内嵌附件落盘，返回写出的文件路径列表"""
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    stem = sanitize_export_name(Path(udoc["path"]).stem, "doc")
    written: List[Path] = []
    for i, att in enumerate(udoc["raw_meta"].get("attachments", []), start=1):
        data = _read_part_bytes(udoc, att["part"])
        if not data:
            continue
        suffix = sanitize_export_name(att["ext"] or ".bin", "bin")
        if suffix and not suffix.startswith("."):
            suffix = "." + suffix
        att_stem = sanitize_export_name(Path(att["name"]).stem, f"att{i}")
        dst = outdir / f"{stem}_att{i}_{att_stem}{suffix}"
        dst.write_bytes(data)
        written.append(dst)
    return written


READER_MAP = {
    ".txt": TextReader,
    ".md": TextReader,
    ".markdown": TextReader,
    ".jsonl": TextReader,
    ".log": TextReader,
    ".tsv": TextReader,
    ".xml": TextReader,
    ".ini": TextReader,
    ".cfg": TextReader,
    ".conf": TextReader,
    ".toml": TextReader,
    ".sql": TextReader,
    ".py": TextReader,
    ".js": TextReader,
    ".jsx": TextReader,
    ".ts": TextReader,
    ".tsx": TextReader,
    ".java": TextReader,
    ".c": TextReader,
    ".h": TextReader,
    ".cc": TextReader,
    ".cpp": TextReader,
    ".hpp": TextReader,
    ".cs": TextReader,
    ".go": TextReader,
    ".rs": TextReader,
    ".rb": TextReader,
    ".php": TextReader,
    ".sh": TextReader,
    ".bash": TextReader,
    ".bat": TextReader,
    ".ps1": TextReader,
    ".vue": TextReader,
    ".css": TextReader,
    ".scss": TextReader,
    ".less": TextReader,
    ".html": TextReader,
    ".htm": TextReader,
    ".json": TextReader,
    ".yaml": TextReader,
    ".yml": TextReader,
    ".csv": CsvReader,
    ".docx": DocxReader,
    ".xlsx": XlsxReader,
    ".pptx": PptxReader,
    ".pdf": PdfReader,
}

TEXT_FALLBACK_PLACEHOLDER = "text-fallback"


def load_document(
    filepath: str | Path, allow_text_fallback: bool = True
) -> UnifiedDocument:
    """按白名单解析文件。

    - A/B 类走对应 reader；
    - C 类（白名单外）默认按纯文本兜底并记 unsupported_ext_text_fallback（不建议依赖）；
      allow_text_fallback=False 时直接拒绝。
    """
    p = Path(filepath)
    ext = p.suffix.lower()
    reader_cls = READER_MAP.get(ext)
    if reader_cls is None:
        if allow_text_fallback and ext not in STRUCTURED_EXTENSIONS:
            reader_cls = TextReader
        else:
            raise UnsupportedFormatError(f"unsupported file extension: {ext or '<none>'} ({p.name})")
    udoc = reader_cls.read(p)
    return DocumentEditor.apply_edits(udoc)


def classify_extension(ext: str) -> str:
    """返回 A / B / C 白名单等级。"""
    ext = (ext or "").lower()
    if ext in STRUCTURED_EXTENSIONS:
        return "A"
    if ext in PLAIN_TEXT_EXTENSIONS:
        return "B"
    return "C"


def load_document_bytes(
    raw: bytes,
    name: str,
    allow_text_fallback: bool = True,
    max_bytes: int = MAX_DOC_BYTES,
) -> tuple[UnifiedDocument, List[tuple[str, str, bytes]]]:
    """从内存字节解析文档，返回 (udoc, assets)。

    assets 为 [(相对路径, part 定位符, 字节)]，供 docstore 写入容器 assets/；
    udoc["path"] 使用虚拟文件名，不暴露临时目录绝对路径。
    临时文件在 finally 中清理。
    """
    import tempfile
    if len(raw) > max_bytes:
        raise DocumentReadError(f"document too large: {len(raw)} > {max_bytes}")
    safe_name = sanitize_export_name(name, "document")
    tmpdir = Path(tempfile.mkdtemp(prefix="docpipe_"))
    try:
        tmp_path = tmpdir / safe_name
        tmp_path.write_bytes(raw)
        udoc = load_document(tmp_path, allow_text_fallback=allow_text_fallback)
        assets: List[tuple[str, str, bytes]] = []
        seen: set[str] = set()
        for b in udoc["blocks"]:
            if b["block_type"] != "image":
                continue
            part = b["meta"]["part"]
            if part in seen:
                continue
            data = _read_part_bytes(udoc, part)
            if not data:
                continue
            seen.add(part)
            rel = f"assets/{sanitize_export_name(b['block_id'], 'img')}.{sanitize_export_name(b['meta']['ext'], 'bin').lstrip('.')}"
            assets.append((rel, part, data))
        for i, att in enumerate(udoc["raw_meta"].get("attachments", []), start=1):
            part = att["part"]
            if part in seen:
                continue
            data = _read_part_bytes(udoc, part)
            if not data:
                continue
            seen.add(part)
            rel = (
                f"assets/att{i}_"
                f"{sanitize_export_name(Path(att['name']).stem, 'att')}"
                f"{sanitize_export_name(att['ext'] or '.bin', 'bin')}"
            )
            assets.append((rel, part, data))
        udoc["path"] = safe_name
        return udoc, assets
    finally:
        try:
            for child in tmpdir.iterdir():
                if child.is_file():
                    child.unlink()
            tmpdir.rmdir()
        except OSError:
            pass
