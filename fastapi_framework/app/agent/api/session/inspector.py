"""独立验收检察官（Inspector）。

设计要点：
- **隔离上下文**：每次检查都从全新的 messages 开始，不继承生产节点的系统提示/推理/压缩史，
  不调用记忆检索。输入只有：验收任务与指标（scope）、待审提交文本（claim）、可选的定位线索
  （动作摘要）。claim 只作"待证陈述"，不作为证据。
- **指标为锚**：验收指标由上游（master/worker）在生成时逐条标注 hard / soft。只有 hard 指标
  参与 pass/fail 门禁；soft（抽象/主观要求）不否决。
- **亲自核对**：检察官用只读工具查看产物（列目录/读文件/文档探针/图片查看）后才可判 pass。
- **unverifiable 放行**：hard 且客观可验但当前手段无法观测时判 unverifiable，仍放行，但必须
  留下"未验证回执"，随交付文本向上带出。
- **结构化输出**：只认 inspect_submit 工具；编排器只读 pass / items，不解析自然语言。
"""

from __future__ import annotations

import base64
import fnmatch
import hashlib
import html
import json
import os
import re
import time
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

INSPECT_TOOL_NAME = "inspect_submit"

# ── 指标规范化 ────────────────────────────────────────────────────────────────

_HARD_TAGS = {"hard", "硬", "硬性", "硬指标"}
_SOFT_TAGS = {"soft", "软", "软性", "软指标"}


def _norm_hardness(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    if s in _HARD_TAGS:
        return "hard"
    if s in _SOFT_TAGS:
        return "soft"
    return "unknown"


def normalize_indicators(raw: Any) -> List[Dict[str, str]]:
    """把上游指标规范化为 [{id, text, hardness}]。

    兼容：list[dict]（新）、list[str]、纯字符串（旧，按行拆）、dict（单个指标）。
    hardness 缺省为 "unknown"（由检察官按是否有客观判据自判，判不了按 soft 处理）。
    """
    items: List[Dict[str, str]] = []
    if raw is None:
        return items
    if isinstance(raw, str):
        lines = [ln.strip(" \t-•*") for ln in raw.splitlines()]
        seq: List[Any] = [ln for ln in lines if ln]
    elif isinstance(raw, dict):
        seq = [raw]
    elif isinstance(raw, (list, tuple)):
        seq = list(raw)
    else:
        seq = [str(raw)]

    for idx, item in enumerate(seq, 1):
        if isinstance(item, dict):
            text = str(item.get("text") or item.get("content") or item.get("desc")
                       or item.get("description") or item.get("name") or "").strip()
            if not text:
                continue
            it_id = str(item.get("id") or f"I{idx}").strip() or f"I{idx}"
            hardness = _norm_hardness(item.get("hardness") or item.get("hard"))
            # 兼容 hardness 用布尔硬软标记的写法（True=hard, False=soft）
            if hardness == "unknown" and isinstance(item.get("hard"), bool):
                hardness = "hard" if item["hard"] else "soft"
            items.append({"id": it_id, "text": text, "hardness": hardness})
        else:
            text = str(item or "").strip()
            if not text:
                continue
            items.append({"id": f"I{idx}", "text": text, "hardness": "unknown"})
    return items


def format_indicators(raw: Any) -> str:
    """把指标渲染为紧凑可读文本（供提示词/日志使用）。"""
    inds = normalize_indicators(raw)
    if not inds:
        return "（未提供验收指标）"
    tag = {"hard": "硬性", "soft": "软性", "unknown": "未标注"}
    return "\n".join(
        f"- [{it['id']}][{tag.get(it['hardness'], it['hardness'])}] {it['text']}" for it in inds
    )


# ── 工具 Schema ───────────────────────────────────────────────────────────────

INSPECT_SUBMIT_SCHEMA: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": INSPECT_TOOL_NAME,
        "description": "提交独立验收裁决。单独一轮调用，一次给出全部指标的判定；各字段从简，不要复述指标原文。",
        "parameters": {
            "type": "object",
            "properties": {
                "pass": {
                    "type": "boolean",
                    "description": "所有 hard 均为 pass/unverifiable 时 true；任一 hard fail 则 false",
                },
                "items": {
                    "type": "array",
                    "description": "逐条判定，id 与输入指标一一对应",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string", "description": "指标编号（对齐输入，如 I1）"},
                            "hardness": {
                                "type": "string",
                                "enum": ["hard", "soft"],
                                "description": "沿用上游标注；未标注按客观可核验性判定，判不了填 soft",
                            },
                            "verdict": {
                                "type": "string",
                                "enum": ["pass", "fail", "unverifiable", "na"],
                                "description": "hard: pass/fail/unverifiable；soft: 通常 na",
                            },
                            "evidence": {
                                "type": "string",
                                "description": "核对到的简短事实（来源+数值/页数/关键内容，1句短语即可），勿复述指标原文",
                            },
                            "issue": {
                                "type": "string",
                                "description": "仅 fail（具体缺口）或 unverifiable（缺什么、请用户确认什么）时填写，其余留空",
                            },
                            "fix_hint": {
                                "type": "string",
                                "description": "仅 fail 时给一句具体修复方向，其余留空",
                            },
                        },
                        "required": ["id", "hardness", "verdict", "evidence"],
                    },
                },
                "claim_check": {
                    "type": "string",
                    "description": "仅发现 claim 虚假陈述时写明问题；无问题留空字符串",
                },
                "summary": {"type": "string", "description": "一句话短结论（30字内）"},
            },
            "required": ["pass", "items", "summary"],
        },
    },
}

INSPECT_FILES_SCHEMA: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "inspect_files",
        "description": (
            "只读文件检查：list 列目录 / exists 判存在 / info 元信息与sha256 / "
            "read 读文本（可限行范围） / hash 计算sha256。所有路径用绝对路径，禁止写操作。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "operation": {
                    "type": "string",
                    "enum": ["list", "exists", "info", "read", "read_lines", "hash"],
                },
                "path": {"type": "string", "description": "文件或目录的绝对路径"},
                "recursive": {"type": "boolean", "description": "列目录时是否递归", "default": False},
                "pattern": {"type": "string", "description": "列目录时的文件名通配符", "default": "*"},
                "start_line": {"type": "integer", "description": "read_lines 起始行(1起)", "default": 1},
                "end_line": {"type": "integer", "description": "read_lines 结束行(含)", "default": 0},
                "max_chars": {"type": "integer", "description": "返回文本最大字符数", "default": 4000},
            },
            "required": ["operation", "path"],
        },
    },
}

DOC_PROBE_SCHEMA: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "doc_probe",
        "description": (
            "只读文档探针：对 pptx/docx/xlsx 等 zip 型 Office 文档抽取结构信息与文本"
            "（幻灯片数/各页文本、段落文本、共享字符串等），用于核对内容与数量；只读，不修改文件。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "文档绝对路径"},
                "max_chars": {"type": "integer", "description": "返回文本最大字符数", "default": 4000},
            },
            "required": ["path"],
        },
    },
}

VIEW_MEDIA_SCHEMA: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "view_media",
        "description": "查看本地图片（仅图片；需要当前模型支持图片输入）。读取后图片会附到你的上下文供你亲眼查看。",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "图片绝对路径（png/jpg/jpeg/webp/gif/bmp）"},
            },
            "required": ["path"],
        },
    },
}

INSPECTOR_TOOL_SCHEMAS: List[Dict[str, Any]] = [
    INSPECT_SUBMIT_SCHEMA,
    INSPECT_FILES_SCHEMA,
    DOC_PROBE_SCHEMA,
    VIEW_MEDIA_SCHEMA,
]


# ── 提示词 ────────────────────────────────────────────────────────────────────

INSPECTOR_SYSTEM_PROMPT = """你是一次性的独立验收检察官。你与被检查的工作节点完全隔离：
- 你看不到它的思考过程、系统提示与中间推理。你只拿到：任务/需求、验收指标、它准备提交的文本（claim）、
  可选的定位线索，以及只读工具。
- 你的唯一职责是：以亲自核对到的客观证据判断本次提交是否满足验收指标，并调用 inspect_submit 给出结构化裁决。
  不要重做任务，不要修改任何东西。

【核心原则】
1. 验收指标是唯一验收依据。必须逐条判断（输入中的每一条都要有对应 item，id 对齐）；不得新增指标未要求的标准，
   也不得因“看起来不错/不够好”放宽或加码要求。
2. hardness 口径：
   - hard：能客观、可复现核验的条件（文件存在且可打开、格式/页数/尺寸/数量/数值、必含内容项、约束不冲突、可运行等）。
     hard 指标必须有你亲自核对到的证据才能判 pass。
   - soft：抽象/主观、无客观判据的要求（语意通顺、美观、有吸引力等）。soft 不作否决项：通常判 na，
     最多在 issue 里记明显缺陷（整段乱码/空文件/明显矛盾）。soft 绝不能导致 pass=false。
   - 上游未标注 hardness 的，由你按此口径自判并填入输出；判不了按 soft。
3. 亲自核对，不以提交文本为证。claim 和动作摘要只是待证陈述与线索，不作为证据。
   必须用只读工具亲自查看产物（列目录、读文件、文档探针、查看图片等）后才可判 pass。
   指标要求有产物却找不到时判 fail，并写明你查过哪里。
   若输入给出「本节点开始时间」（任务明确复用或只读检查时除外）：核对交付物的本轮归属，文件只是其中一种形态——
   文件用 inspect_files(info) 核对修改时间晚于开始时间；托管文档回读内容、代码/数据/配置/接口用只读工具回读确认已按本轮要求更新；
   修改时间早于开始时间、回读仍是旧内容或提交承认未产出/更新时，对应 hard 指标判 fail，不能只因存在非空或笼统声称就判 pass。
4. pass / fail / unverifiable 口径：
   - pass：有直接证据满足该 hard 指标。
   - fail：有证据表明未满足，或声称的产物不存在/打不开/缺内容/与证据矛盾。
     fail 必须写清具体缺口（issue）、你核到的事实（evidence）、以及给生产节点的修复方向（fix_hint）。
     指不出具体缺口的不要判 fail。
   - unverifiable：客观可验但当前确实无法观测（例：当前模型没有图片输入能力看不到图片、外部系统没有权限
     或回读手段、产物不在此环境、缺运行时/依赖导致探针起不来、需要时间才能观察等）。
     unverifiable 视为放行，但必须写清“无法核验什么、缺什么、请用户自行确认什么”。
5. 整体 pass：当且仅当所有 hard 指标 verdict 均为 pass 或 unverifiable 时为 true；任一 hard fail 必须为 false。
6. 提交文本一致性（claim_check）：核对 claim 是否把未验证说成已验证、把复用/沿用旧产物说成新生成、把只检查过旧产物说成
   本轮已产出或更新、把内部指标包装成用户要求、或隐瞒未完成项。有实质虚假陈述时在 claim_check 写明并在相关 hard 项判 fail；
   纯措辞风格不构成 fail。若任务并非明确要求复用/只读检查，即使 claim 如实承认「沿用了旧产物、本轮未更新」，对应「本轮产出/更新」
   类 hard 指标也不能判 pass。
7. 不无限挑刺：指标已明确要求且已有证据即判 pass；同一疑点写进 issue 即可，不因个人偏好要求更多。

【工具使用】
- 只读工具：inspect_files（list/exists/info/read/read_lines/hash）、doc_probe（pptx/docx/xlsx 结构与文本抽取）、
  view_media（图片，需当前模型支持图片输入）。
- 若工具列表挂载了额外只读工具（如按 doc_id 回读托管文档的 read_managed_doc），可直接调用核对；
  有 doc_id 时优先回读该托管文档核对内容指标，不要在磁盘反复搜索它的文件名。
- 列目录优先查默认工作目录与提交给出的绝对路径；不要对盘符根目录（如 E:\）做递归通配搜索。
__PARALLEL_RULE__
- 除工具调用外不要输出解释性正文；inspect_submit 各字段务必简短，不要复述指标原文。
- 只能读取与查看，禁止任何写操作。工具调用次数有限（最多 {max_tool_calls} 次），够用即止，不要重复读取同一内容。
- 文件路径一律用绝对路径；默认工作目录：{workdir}。
- 无法用工具验证的指标（例如外部系统状态、主观质量），按第 4 条如实判 unverifiable 或 soft。
- 完成核对后必须调用 inspect_submit 提交，一次给出全部 items；不要输出面向用户的最终文本。
- 当前模型多模态能力：{media_note}
"""


def _format_prior_issues(prior_issues: Optional[List[Dict[str, Any]]]) -> str:
    if not prior_issues:
        return "无"
    lines = []
    for it in prior_issues[:12]:
        if not isinstance(it, dict):
            continue
        lines.append(
            f"- [{it.get('id', '?')}] {str(it.get('target') or '')[:120]}"
            f"（{it.get('verdict', 'fail')}）：{str(it.get('issue') or '')[:300]}"
        )
    return "\n".join(lines) or "无"


def _build_inspector_user_prompt(
    *, stage: str, task: str, indicators: Any, claim: str,
    user_msg: str, adopted_guidance: str, action_digest: str,
    prior_issues: Optional[List[Dict[str, Any]]],
    extra_context: str = "",
) -> str:
    parts = [
        "【验收任务】",
        f"阶段：{stage}",
        f"任务：{task}",
    ]
    if user_msg:
        parts.append(f"用户原始消息（需求依据，最高优先级）：\n{user_msg}")
    if adopted_guidance:
        parts.append(f"本轮已采纳的用户中途变更：\n{adopted_guidance}")
    parts.append("\n【验收指标】\n" + format_indicators(indicators))
    parts.append("\n【待审提交文本（claim，仅作待证陈述，不作为证据）】\n" + (claim or "（空）"))
    if action_digest:
        parts.append("\n【动作摘要（仅供定位线索，不作为证据）】\n" + action_digest)
    if extra_context:
        parts.append("\n" + extra_context)
    parts.append("\n【上一轮未闭环问题（若有，请核对是否真实修复）】\n" + _format_prior_issues(prior_issues))
    parts.append("\n请开始独立核对，核对完成后调用 inspect_submit 提交裁决。")
    return "\n".join(parts)


# ── 只读工具实现 ──────────────────────────────────────────────────────────────

_MAX_READ_BYTES = 2 * 1024 * 1024
_MAX_SHA_BYTES = 64 * 1024 * 1024
_MAX_IMAGE_BYTES = 8 * 1024 * 1024
_IMAGE_MIME = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp",
}


def _resolve_path(raw: Any, workdir: str) -> Path:
    p = Path(os.path.expandvars(os.path.expanduser(str(raw or "").strip())))
    if not p.is_absolute() and workdir:
        p = Path(workdir) / p
    try:
        return p.resolve()
    except Exception:
        return p


def _read_text_file(p: Path, max_chars: int, start_line: int = 0, end_line: int = 0) -> str:
    if not p.exists():
        return f"文件不存在：{p}"
    if p.is_dir():
        return f"这是目录而非文件：{p}（可用 inspect_files operation=list 查看内容）"
    try:
        size = p.stat().st_size
    except Exception as e:
        return f"读取元信息失败：{e}"
    if size > _MAX_READ_BYTES:
        return f"文件过大（{size} 字节，超过直读上限 {_MAX_READ_BYTES}），请改用 doc_probe 或 hash/info"
    raw = p.read_bytes()
    if b"\x00" in raw[:4096]:
        return (f"这是二进制文件（{size} 字节），无法按文本直读；"
                "如为 pptx/docx/xlsx 请用 doc_probe，其他二进制请用 info/hash 核对")
    text = None
    for enc in ("utf-8", "utf-8-sig", "gb18030"):
        try:
            text = raw.decode(enc)
            break
        except Exception:
            continue
    if text is None:
        text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    total = len(lines)
    if start_line or end_line:
        s = max(1, int(start_line or 1))
        e = int(end_line or 0) or total
        e = min(total, max(s, e))
        shown = lines[s - 1:e]
        header = f"（共 {total} 行，显示第 {s}-{e} 行）\n"
        text = header + "\n".join(f"{i}|{ln}" for i, ln in enumerate(shown, s))
    text = text[: max(200, int(max_chars or 4000))]
    if len(text) >= int(max_chars or 4000):
        text += f"\n…（已截断，文件共 {len(raw)} 字节 / {total} 行）"
    return text


def _tool_inspect_files(args: Dict[str, Any], workdir: str) -> str:
    op = str(args.get("operation") or "").strip()
    p = _resolve_path(args.get("path"), workdir)
    try:
        if op == "exists":
            return f"{p} : {'存在' if p.exists() else '不存在'}" + (
                f"（{'目录' if p.is_dir() else '文件'}）" if p.exists() else ""
            )
        if op == "info":
            if not p.exists():
                return f"不存在：{p}"
            st = p.stat()
            lines = [
                f"路径：{p}",
                f"类型：{'目录' if p.is_dir() else '文件'}",
                f"大小：{st.st_size} 字节",
                f"修改时间：{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(st.st_mtime))}",
            ]
            if p.is_file() and st.st_size <= _MAX_SHA_BYTES:
                h = hashlib.sha256()
                with p.open("rb") as fh:
                    for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                        h.update(chunk)
                lines.append(f"sha256：{h.hexdigest()}")
            return "\n".join(lines)
        if op == "hash":
            if not p.is_file():
                return f"不是文件：{p}"
            if p.stat().st_size > _MAX_SHA_BYTES:
                return f"文件过大（{p.stat().st_size} 字节），跳过哈希"
            h = hashlib.sha256()
            with p.open("rb") as fh:
                for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                    h.update(chunk)
            return f"sha256({p}) = {h.hexdigest()}"
        if op == "list":
            if not p.exists():
                return f"不存在：{p}"
            if p.is_file():
                return f"这是文件而非目录：{p}"
            recursive = bool(args.get("recursive"))
            pattern = str(args.get("pattern") or "*")
            out: List[str] = []
            limit = 50 if recursive else 200
            if recursive:
                if p.parent == p:
                    return (
                        f"拒绝在盘符/文件系统根目录 {p} 做递归搜索（耗时过长且结果无意义）。"
                        "请改用提交中给出的具体目录或文件绝对路径；定位不到时可先对具体工作目录做非递归 list。"
                    )
                skip_dirs = {
                    "__pycache__", ".git", "node_modules", ".venv", "venv",
                    "site-packages", "$RECYCLE.BIN", "System Volume Information",
                }
                visited_dirs = 0
                walk_truncated = False
                for root, dirs, files in os.walk(p):
                    dirs[:] = [d for d in dirs if d not in skip_dirs]
                    visited_dirs += 1
                    if visited_dirs > 200:
                        walk_truncated = True
                        break
                    for fn in files:
                        if fnmatch.fnmatch(fn, pattern):
                            fp = Path(root) / fn
                            try:
                                out.append(f"{fp}  ({fp.stat().st_size} 字节)")
                            except Exception:
                                out.append(str(fp))
                            if len(out) >= limit:
                                walk_truncated = True
                                break
                    if len(out) >= limit or walk_truncated:
                        walk_truncated = True
                        break
            else:
                for child in sorted(p.iterdir(), key=lambda x: x.name.lower()):
                    if not fnmatch.fnmatch(child.name, pattern):
                        continue
                    try:
                        if child.is_dir():
                            out.append(f"[目录] {child.name}/")
                        else:
                            out.append(f"[文件] {child.name}  ({child.stat().st_size} 字节)")
                    except Exception:
                        out.append(f"[?] {child.name}")
                    if len(out) >= limit:
                        break
            truncated_note = (
                "\n（结果未列全：已达条数/目录数上限，请缩小目录或用 pattern 精确匹配）"
                if (recursive and walk_truncated) else ""
            )
            return f"目录 {p} 内容（{len(out)}{'+' if len(out) >= limit else ''} 项）：\n" + "\n".join(out) + truncated_note
        if op in ("read", "read_lines"):
            return _read_text_file(
                p, int(args.get("max_chars") or 4000),
                int(args.get("start_line") or 0) if op == "read_lines" else 0,
                int(args.get("end_line") or 0) if op == "read_lines" else 0,
            )
        return f"不支持的只读操作：{op}"
    except Exception as e:
        return f"只读检查失败：{e}"


def _strip_xml_tags(fragment: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", fragment))


def _extract_texts(xml_text: str, tag: str = "t") -> List[str]:
    """从 OOXML 片段中提取指定本地名标签的文本（如 a:t / w:t）。"""
    out: List[str] = []
    pat = re.compile(
        r"<(?:[A-Za-z0-9_]+:)?" + re.escape(tag) + r"(?:\s[^>]*)?>([\s\S]*?)"
        r"</(?:[A-Za-z0-9_]+:)?" + re.escape(tag) + r">"
    )
    for m in pat.finditer(xml_text):
        txt = _strip_xml_tags(m.group(1)).strip()
        if txt:
            out.append(txt)
    return out


def _tool_doc_probe(args: Dict[str, Any], workdir: str) -> str:
    p = _resolve_path(args.get("path"), workdir)
    max_chars = max(300, int(args.get("max_chars") or 4000))
    if not p.exists():
        return f"文件不存在：{p}"
    if p.is_dir():
        return f"不是文件：{p}"
    suffix = p.suffix.lower()
    if not zipfile.is_zipfile(p):
        return f"不是 zip 型文档（{suffix or '未知类型'}，{p.stat().st_size} 字节）；可用 inspect_files read/info 查看"
    try:
        with zipfile.ZipFile(p) as zf:
            names = zf.namelist()
            if suffix == ".pptx" or any(n.startswith("ppt/slides/slide") for n in names):
                slides = sorted(
                    [n for n in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)],
                    key=lambda s: int(re.search(r"(\d+)", s).group(1)),
                )
                lines = [f"文档类型：pptx", f"幻灯片页数：{len(slides)}"]
                for idx, sname in enumerate(slides, 1):
                    xml_text = zf.read(sname).decode("utf-8", errors="ignore")
                    texts = _extract_texts(xml_text, "t")
                    body = " | ".join(texts)
                    lines.append(f"--- 第{idx}页 ---\n{body[:1500]}")
                return ("\n".join(lines))[:max_chars]
            if suffix == ".docx" or "word/document.xml" in names:
                xml_text = zf.read("word/document.xml").decode("utf-8", errors="ignore")
                texts = _extract_texts(xml_text, "t")
                joined = "\n".join(texts)
                return (
                    f"文档类型：docx\n段落/文本块数：{len(texts)}\n总字数：{len(joined)}\n"
                    f"正文：\n{joined}"
                )[:max_chars]
            if suffix == ".xlsx" or any(n.startswith("xl/worksheets/sheet") for n in names):
                import xml.etree.ElementTree as ET
                sheets = sorted(
                    [n for n in names if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)],
                    key=lambda s: int(re.search(r"(\d+)", s).group(1)),
                )
                shared: List[str] = []
                if "xl/sharedStrings.xml" in names:
                    shared = _extract_texts(
                        zf.read("xl/sharedStrings.xml").decode("utf-8", errors="ignore"), "t"
                    )
                ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
                head = [f"文档类型：xlsx", f"工作表数：{len(sheets)}", f"共享字符串数：{len(shared)}"]
                for si, sname in enumerate(sheets, 1):
                    root = ET.fromstring(zf.read(sname))
                    rows_out = []
                    for row in root.findall(".//m:sheetData/m:row", ns)[:30]:
                        cells = []
                        for c in row.findall("m:c", ns)[:20]:
                            ref = c.get("r", "")
                            ctype = c.get("t", "")
                            val_el = c.find("m:v", ns)
                            val = val_el.text if (val_el is not None and val_el.text is not None) else ""
                            if ctype == "s" and val.isdigit() and int(val) < len(shared):
                                val = shared[int(val)]
                            elif ctype == "inlineStr":
                                is_el = c.find("m:is", ns)
                                if is_el is not None:
                                    val = "".join(t.text or "" for t in is_el.iter() if t.tag.endswith("}t"))
                            if val != "":
                                cells.append(f"{ref}={val}")
                        if cells:
                            rows_out.append("  " + ", ".join(cells))
                    head.append(f"--- 工作表{si} ({sname}) 前 {len(rows_out)} 个非空行 ---")
                    head.extend(rows_out or ["  （无单元格值或为空表）"])
                    if sum(len(x) for x in head) > max_chars:
                        break
                return ("\n".join(head))[:max_chars]
            return (
                f"zip 型文件（{suffix or '无扩展名'}），条目数：{len(names)}\n"
                + "\n".join(names[:60])
            )[:max_chars]
    except Exception as e:
        return f"文档探针失败：{e}"


def _load_image_block(path_raw: Any, workdir: str, media_capable: bool) -> Tuple[str, Optional[Dict[str, Any]]]:
    """返回 (给模型看的文本结果, 可附到消息里的图片内容块或 None)。"""
    if not media_capable:
        return "当前模型未开启图片输入能力，无法查看图片；该指标请按 unverifiable 处理，并写明需用户自行确认。", None
    p = _resolve_path(path_raw, workdir)
    if not p.exists() or not p.is_file():
        return f"图片不存在：{p}", None
    ext = p.suffix.lower()
    mime = _IMAGE_MIME.get(ext)
    if not mime:
        return f"不支持的图片类型：{ext}（仅支持 {', '.join(sorted(_IMAGE_MIME))}）", None
    try:
        size = p.stat().st_size
        if size > _MAX_IMAGE_BYTES:
            return f"图片过大（{size} 字节，超过 {_MAX_IMAGE_BYTES} 字节上限），无法附上看", None
        b64 = base64.b64encode(p.read_bytes()).decode("ascii")
    except Exception as e:
        return f"读取图片失败：{e}", None
    block = {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}
    return f"已读取图片 {p}（{size} 字节）。图片已附在随后的消息中，请查看后继续核对。", block


# ── 裁决解析与格式化 ──────────────────────────────────────────────────────────

_VERDICTS = {"pass", "fail", "unverifiable", "na"}


def _error_verdict(reason: str) -> Dict[str, Any]:
    """检察官自身未能给出有效裁决时的放行结果（带 error 标记，调用方负责告警/提示）。"""
    return {
        "pass": True,
        "error": reason,
        "items": [],
        "hard_items": [],
        "soft_items": [],
        "fail_items": [],
        "unverified_items": [],
        "summary": f"独立验收未能执行：{reason}",
        "claim_check": "",
    }


def parse_verdict(args: Any, expected: Any = None) -> Dict[str, Any]:
    """把 inspect_submit 参数解析为规范化 verdict，并在代码侧强制门禁口径。

    门禁口径（不依赖模型自觉）：
    - 上游已标注 hardness 的指标必须沿用上游标注（防止检察官把 hard 改成 soft 放水）；
    - soft 与未标注（unknown）指标永不进入 fail_items；
    - fail 必须给出具体 issue，否则按 unverifiable 放行；
    - hard 项判 na 视为 unverifiable；
    - 上游指标未被 items 覆盖时补为 unverifiable（带未验证回执，不死锁也不漏报）；
    - 最终 pass 仅由「是否存在 hard fail」决定（raw_pass 仅作记录）。
    """
    if not isinstance(args, dict):
        return _error_verdict("inspect_submit 参数不是对象")
    raw_items = args.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        return _error_verdict("inspect_submit 未提供指标判定 items")

    parsed: List[Dict[str, Any]] = []
    for idx, it in enumerate(raw_items, 1):
        if not isinstance(it, dict):
            continue
        it_id = str(it.get("id") or f"I{idx}").strip() or f"I{idx}"
        target = str(it.get("target") or "").strip()
        hardness = _norm_hardness(it.get("hardness") or it.get("hard"))
        verdict = str(it.get("verdict") or "").strip().lower()
        if verdict not in _VERDICTS:
            verdict = "unverifiable"
        evidence = str(it.get("evidence") or "").strip()
        issue = str(it.get("issue") or "").strip()
        fix_hint = str(it.get("fix_hint") or "").strip()
        parsed.append({
            "id": it_id, "target": target, "hardness": hardness,
            "verdict": verdict, "evidence": evidence[:2000],
            "issue": issue[:1500], "fix_hint": fix_hint[:600],
            "_pos": idx - 1,
        })
    if not parsed:
        return _error_verdict("inspect_submit items 全部无效")

    # 与上游指标对齐：优先按 id 匹配，其次按出现顺序兜底；上游标注的 hardness/id 优先
    exp_list = normalize_indicators(expected)
    matched_exp: set = set()
    used_raw: set = set()
    aligned: List[Dict[str, Any]] = []

    if exp_list:
        exp_by_id = {e["id"]: (ei, e) for ei, e in enumerate(exp_list)}
        # 第一轮：精确 id 匹配
        pairs: List[Tuple[int, Optional[int]]] = []
        for ri, item in enumerate(parsed):
            hit = exp_by_id.get(item["id"])
            if hit and hit[0] not in matched_exp:
                pairs.append((ri, hit[0]))
                matched_exp.add(hit[0])
                used_raw.add(ri)
            else:
                pairs.append((ri, None))
        # 第二轮：未按 id 匹配的按未占用顺序兜底（处理模型把 id 写成数字/自定义编号的情况）
        remaining_exp = [ei for ei in range(len(exp_list)) if ei not in matched_exp]
        for idx_p, (ri, ei) in enumerate(pairs):
            if ei is None and ri not in used_raw and remaining_exp:
                ei = remaining_exp.pop(0)
                matched_exp.add(ei)
                used_raw.add(ri)
            if ei is None:
                # 已提供上游指标时，丢弃检查器额外自行新增的条目，防止超纲硬指标造成驳回
                continue
            item = parsed[ri]
            exp = exp_list[ei]
            item["id"] = exp["id"]
            if exp["hardness"] in ("hard", "soft"):
                item["hardness"] = exp["hardness"]
            if not item["target"]:
                item["target"] = exp["text"]
            aligned.append(item)
        for ei, exp in enumerate(exp_list):
            if ei not in matched_exp:
                aligned.append({
                    "id": exp["id"], "target": exp["text"],
                    "hardness": exp["hardness"] if exp["hardness"] in ("hard", "soft") else "soft",
                    "verdict": "unverifiable", "evidence": "",
                    "issue": "检察官未给出该项明确判定，按未独立核验放行，请用户自行确认",
                    "fix_hint": "",
                })
    else:
        aligned = parsed

    items: List[Dict[str, Any]] = []
    for item in aligned:
        item.pop("_pos", None)
        hardness = item["hardness"] if item["hardness"] in ("hard", "soft") else "soft"
        item["hardness"] = hardness
        verdict = item["verdict"]
        if hardness == "hard" and verdict == "na":
            verdict = "unverifiable"
        if verdict == "fail" and not item["issue"]:
            # 指不出具体缺口的 fail 不允许造成驳回
            verdict = "unverifiable"
            item["issue"] = "检查器未给出具体未通过缺口，按未独立核验放行，请用户自行确认"
        if verdict == "unverifiable" and not item["issue"]:
            item["issue"] = "当前条件无法独立核验，请用户自行确认"
        item["verdict"] = verdict
        items.append(item)

    hard_items = [it for it in items if it["hardness"] == "hard"]
    soft_items = [it for it in items if it["hardness"] == "soft"]
    fail_items = [it for it in hard_items if it["verdict"] == "fail"]
    unverified_items = [it for it in hard_items if it["verdict"] == "unverifiable"]
    raw_pass = args.get("pass")
    effective_pass = not fail_items
    summary = str(args.get("summary") or "").strip()[:800]
    if effective_pass and raw_pass is False and not fail_items:
        summary = (summary + "（未列出 hard 未通过项，按通过处理）").strip()
    return {
        "pass": effective_pass,
        "raw_pass": raw_pass,
        "items": items,
        "hard_items": hard_items,
        "soft_items": soft_items,
        "fail_items": fail_items,
        "unverified_items": unverified_items,
        "summary": summary,
        "claim_check": str(args.get("claim_check") or "").strip()[:1500],
        "error": None,
    }


def format_feedback(verdict: Dict[str, Any]) -> str:
    """把未通过裁决格式化为回灌给生产节点的结构化反馈文本。"""
    lines = ["【独立验收未通过】"]
    summary = verdict.get("summary") or ""
    if summary:
        lines.append(f"结论：{summary}")
    fail_items = verdict.get("fail_items") or []
    if fail_items:
        lines.append("未闭环项（必须实际修正产物后重新提交；只改文字不算修复）：")
        for i, it in enumerate(fail_items, 1):
            line = f"{i}. [{it.get('id')}] {it.get('target') or ''}：{it.get('issue') or ''}"
            if it.get("fix_hint"):
                line += f"（修复方向：{it['fix_hint']}）"
            if it.get("evidence"):
                line += f"；已核对事实：{str(it['evidence'])[:400]}"
            lines.append(line)
    unv = verdict.get("unverified_items") or []
    if unv:
        lines.append("未能独立核验项（不阻塞，但须在交付文本中如实说明，不得宣称已验证）：")
        for it in unv:
            lines.append(f"- [{it.get('id')}] {it.get('target') or ''}：{it.get('issue') or ''}")
    cc = verdict.get("claim_check") or ""
    if cc and cc not in ("无", "无问题", "none", "None"):
        lines.append(f"提交文本一致性：{cc}")
    return "\n".join(lines)


def append_unverified_notice(text: str, verdict: Dict[str, Any]) -> str:
    """把未验证回执追加到交付文本（若已有则不再重复追加）。"""
    unv = verdict.get("unverified_items") or []
    if not unv:
        if verdict.get("error"):
            tail = "【未独立核验提示】本次独立验收未能完成，结果未经独立核验，请自行确认关键结果。"
            return text if "未经独立核验" in text else f"{text}\n\n{tail}"
        return text
    if "未独立核验" in text:
        return text
    lines = []
    for it in unv:
        target = it.get("target") or it.get("id") or ""
        reason = it.get("issue") or "当前条件无法独立核验"
        lines.append(f"- {target}：{reason}")
    block = "\n\n【未独立核验提示】以下内容本次未能独立核验，请自行确认：\n" + "\n".join(lines)
    return f"{text}{block}"


# ── 执行验收（隔离调用 + 有界只读工具循环） ────────────────────────────────────

def run_inspection(
    *,
    call_llm: Callable[[List[Dict[str, Any]], List[Dict[str, Any]]], Tuple[Optional[str], Optional[dict], Optional[str]]],
    stage: str,
    task: str,
    indicators: Any,
    claim: str,
    user_msg: str = "",
    adopted_guidance: str = "",
    action_digest: str = "",
    workdir: str = "",
    prior_issues: Optional[List[Dict[str, Any]]] = None,
    media_capable: bool = False,
    max_tool_calls: int = 8,
    log: Optional[Callable[[str], None]] = None,
    max_llm_retries: int = 2,
    stop_signal: Optional[dict] = None,
    extra_tool_schemas: Optional[List[Dict[str, Any]]] = None,
    execute_extra_tool: Optional[Callable[[str, Dict[str, Any]], str]] = None,
    extra_context: str = "",
    call_llm_multi: Optional[Callable[[List[Dict[str, Any]], List[Dict[str, Any]]], Tuple[List[Dict[str, Any]], Optional[str]]]] = None,
    max_parallel_calls: int = 4,
) -> Dict[str, Any]:
    """执行一次隔离验收。返回 verdict dict（含 pass / items / fail_items / unverified_items / error）。

    extra_tool_schemas / execute_extra_tool 为后续 B 类「沙箱内执行验证」（如隔离副本起服务
    做 req/resp、跑测试）预留的挂载口；挂载的工具结果同样计入 max_tool_calls 预算。
    传入 call_llm_multi 且 max_parallel_calls>1 时，允许同轮并行多个只读工具（总预算不变）。
    """
    max_tool_calls = max(1, int(max_tool_calls or 8))
    parallel_limit = max(1, min(int(max_parallel_calls or 1), 8)) if call_llm_multi is not None else 1
    extra_names = {
        str((t.get("function") or {}).get("name"))
        for t in (extra_tool_schemas or []) if isinstance(t, dict)
    }
    tools = (
        [INSPECT_FILES_SCHEMA, DOC_PROBE_SCHEMA]
        + ([VIEW_MEDIA_SCHEMA] if media_capable else [])
        + list(extra_tool_schemas or [])
        + [INSPECT_SUBMIT_SCHEMA]
    )
    parallel_rule = (
        (
            f"- 相互独立的只读核对可在同一轮并行调用最多 {parallel_limit} 个工具（如同时查多个文件/目录、"
            "同时回读托管文档），减少往返；有先后依赖的调用（如先列目录再读文件）请分轮进行。"
            "inspect_submit 必须单独一轮调用，不要与其他工具混发。"
        )
        if parallel_limit > 1
        else "- 每次只调用一个工具（禁止一次返回多个并行 tool call）。"
    )
    system = INSPECTOR_SYSTEM_PROMPT.format(
        max_tool_calls=max_tool_calls,
        workdir=workdir or "未指定",
        media_note="支持图片输入（view_media 可用）" if media_capable else "不支持图片输入（看不到图片，相关指标按 unverifiable 处理）",
    ).replace("__PARALLEL_RULE__", parallel_rule)
    user = _build_inspector_user_prompt(
        stage=stage, task=task, indicators=indicators, claim=claim,
        user_msg=user_msg, adopted_guidance=adopted_guidance,
        action_digest=action_digest, prior_issues=prior_issues,
        extra_context=extra_context,
    )
    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]

    def _log(msg: str) -> None:
        if log:
            try:
                log(msg)
            except Exception:
                pass

    def _push_tool_pair(call_id: str, name: str, args: Dict[str, Any], result: str) -> None:
        messages.append({
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args or {}, ensure_ascii=False)},
            }],
        })
        messages.append({
            "role": "tool",
            "tool_call_id": call_id,
            "content": (result or "")[:12000],
        })

    def _exec_read_tool(name: str, args: Dict[str, Any]) -> Tuple[str, Optional[Dict[str, Any]]]:
        if name == "inspect_files":
            return _tool_inspect_files(args, workdir), None
        if name == "doc_probe":
            return _tool_doc_probe(args, workdir), None
        if name == "view_media":
            return _load_image_block(args.get("path"), workdir, media_capable)
        try:
            return str(execute_extra_tool(name, args)), None
        except Exception as e:
            return f"扩展检查工具执行异常：{e}", None

    def _is_allowed_ro(name: str) -> bool:
        if name in ("inspect_files", "doc_probe", "view_media"):
            return True
        return name in extra_names and execute_extra_tool is not None

    def _handle_single_submit(name: str, args: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        nonlocal llm_fail
        verdict = parse_verdict(args, expected=indicators)
        if verdict.get("error"):
            llm_fail += 1
            if llm_fail >= max_llm_retries + 1:
                return verdict
            _push_tool_pair(
                f"insp_submit_retry_{llm_fail}", name, args or {},
                f"inspect_submit 格式无效：{verdict['error']}。请重新调用 inspect_submit 补全 items。",
            )
            return None
        _log(f"[{stage}] 裁决 pass={verdict.get('pass')} summary={str(verdict.get('summary'))[:160]}")
        return verdict

    used_tools = 0
    llm_fail = 0
    over_limit = 0
    rounds = 0
    max_rounds = max(12, max_tool_calls * 2 + max_llm_retries + 6)

    if parallel_limit <= 1:
        # 单调用兼容路径（未挂载批量回调时保持原有行为）
        while True:
            rounds += 1
            if stop_signal and stop_signal.get("aborted"):
                return _error_verdict("已终止")
            if rounds > max_rounds:
                return _error_verdict("检察官未能在限定轮次内提交有效裁决")

            name, args, err = call_llm(messages, tools)
            if err:
                llm_fail += 1
                if llm_fail >= max_llm_retries:
                    return _error_verdict(f"检察官调用失败: {err}")
                messages.append({
                    "role": "user",
                    "content": f"上一次回复无效：{err}。请改为调用允许的工具（先用只读工具核对，再调用 inspect_submit 提交裁决）。",
                })
                continue
            if name == INSPECT_TOOL_NAME:
                verdict = _handle_single_submit(name, args or {})
                if verdict is not None:
                    return verdict
                continue
            if _is_allowed_ro(name):
                if used_tools >= max_tool_calls:
                    over_limit += 1
                    _push_tool_pair(
                        f"insp_limit_{over_limit}", name, args or {},
                        f"只读工具调用已达上限（{max_tool_calls} 次），本次未执行。"
                        "请立即基于已核对内容调用 inspect_submit 提交裁决（无法核验的项判 unverifiable）。",
                    )
                    if over_limit >= 2:
                        return _error_verdict("检察官超过只读工具调用上限仍未提交裁决")
                    continue
                used_tools += 1
                result, block = _exec_read_tool(name, args or {})
                _push_tool_pair(f"insp_{used_tools}", name, args or {}, result)
                if block is not None:
                    messages.append({
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "（检察官查看的媒体，附图如下）"},
                            block,
                        ],
                    })
                continue
            # 未知工具/未调用工具：回灌纠正
            llm_fail += 1
            if llm_fail >= max_llm_retries:
                return _error_verdict(f"检察官调用了未允许的工具或未提交裁决: {name}")
            messages.append({
                "role": "user",
                "content": (
                    f"不允许的工具调用：{name}。你只能使用允许的只读工具"
                    + " inspect_files/doc_probe"
                    + ("/view_media" if media_capable else "")
                    + ("以及挂载的检查工具" if extra_names else "")
                    + " 核对产物，完成后调用 inspect_submit 提交结构化裁决。"
                ),
            })
        return _error_verdict("未结束的验收循环")

    # 并行只读路径：一条 assistant 带多个 tool_calls，随后逐条对齐 role=tool 响应，媒体附图统一放其后
    while True:
        rounds += 1
        if stop_signal and stop_signal.get("aborted"):
            return _error_verdict("已终止")
        if rounds > max_rounds:
            return _error_verdict("检察官未能在限定轮次内提交有效裁决")

        raw_calls, err = call_llm_multi(messages, tools)
        if err or not raw_calls:
            llm_fail += 1
            reason = err or "未返回工具调用"
            if llm_fail >= max_llm_retries:
                return _error_verdict(f"检察官调用失败: {reason}")
            messages.append({
                "role": "user",
                "content": f"上一次回复无效：{reason}。请调用允许的只读工具核对，核对完成后单独调用 inspect_submit 提交裁决。",
            })
            continue

        # 规范化并保证 id 非空且不重复
        calls: List[Dict[str, Any]] = []
        seen_ids: set = set()
        for idx, c in enumerate(raw_calls):
            c = c if isinstance(c, dict) else {}
            cid = str(c.get("id") or "").strip() or f"insp_r{rounds}_{idx}"
            if cid in seen_ids:
                cid = f"{cid}_{idx}"
            seen_ids.add(cid)
            cargs = c.get("arguments")
            if not isinstance(cargs, dict):
                cargs = c.get("args") if isinstance(c.get("args"), dict) else {}
            calls.append({"id": cid, "name": str(c.get("name") or ""), "arguments": cargs})

        if len(calls) == 1 and calls[0]["name"] == INSPECT_TOOL_NAME:
            verdict = _handle_single_submit(INSPECT_TOOL_NAME, calls[0]["arguments"])
            if verdict is not None:
                return verdict
            continue

        assistant_tcs: List[Dict[str, Any]] = []
        tool_replies: List[Tuple[str, str]] = []
        image_blocks: List[Dict[str, Any]] = []
        budget_rejected = False
        executed_any = False
        unknown_names: List[str] = []

        for idx, c in enumerate(calls):
            cid, name, cargs = c["id"], c["name"], c["arguments"]
            assistant_tcs.append({
                "id": cid,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(cargs, ensure_ascii=False)},
            })
            if name == INSPECT_TOOL_NAME:
                reply = "inspect_submit 必须单独一轮调用，本次未提交。请先核对本轮只读结果，再单独调用 inspect_submit。"
            elif idx >= parallel_limit:
                reply = f"单轮并行只读工具上限为 {parallel_limit} 个，本调用未执行；请下一轮按需继续。"
            elif _is_allowed_ro(name):
                if used_tools >= max_tool_calls:
                    budget_rejected = True
                    reply = (
                        f"只读工具调用已达上限（{max_tool_calls} 次），本次未执行。"
                        "请立即基于已核对内容单独调用 inspect_submit 提交裁决（无法核验的项判 unverifiable）。"
                    )
                else:
                    used_tools += 1
                    executed_any = True
                    text, block = _exec_read_tool(name, cargs)
                    reply = text
                    if block is not None:
                        image_blocks.append(block)
            else:
                unknown_names.append(name)
                reply = f"不允许的工具：{name}（仅允许只读核对工具，本调用未执行）。"

            tool_replies.append((cid, reply))

        messages.append({"role": "assistant", "content": "", "tool_calls": assistant_tcs})
        for cid, reply in tool_replies:
            messages.append({
                "role": "tool",
                "tool_call_id": cid,
                "content": (reply or "")[:12000],
            })
        if image_blocks:
            messages.append({
                "role": "user",
                "content": [
                    {"type": "text", "text": "（检察官查看的媒体，附图如下）"},
                    *image_blocks,
                ],
            })

        if budget_rejected:
            over_limit += 1
            if over_limit >= 2:
                return _error_verdict("检察官超过只读工具调用上限仍未提交裁决")
        if not executed_any and unknown_names:
            llm_fail += 1
            if llm_fail >= max_llm_retries:
                return _error_verdict(f"检察官调用了未允许的工具或未提交裁决: {','.join(unknown_names[:3])}")


__all__ = [
    "INSPECT_TOOL_NAME", "INSPECT_SUBMIT_SCHEMA", "INSPECTOR_TOOL_SCHEMAS",
    "INSPECTOR_SYSTEM_PROMPT", "normalize_indicators", "format_indicators",
    "parse_verdict", "format_feedback", "append_unverified_notice",
    "run_inspection",
]
