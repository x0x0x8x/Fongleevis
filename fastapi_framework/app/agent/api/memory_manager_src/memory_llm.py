# -*- coding: utf-8 -*-
"""
记忆提炼 LLM 轻量封装
=====================
两个方向：
  - extract_memories_for_write : 把节点输出提炼成"原文 + 记忆点"标准结构里的记忆点
  - extract_queries_for_recall : 从当前任务生成探索 query 数组（上下文可选、默认不传）

设计约束（来自 AI 记忆分层召回改造设计 v3.1）：
  - 写侧素材是 executor 的**返回输出**（已简化），不传执行期历史 exec_pure/new_pure；
  - 读侧默认只传任务文本，就近上下文受 agent.memory.extract.max_context_chars 控制，
    默认 0（不传），符合"LLM 调用轻量、不传太多上下文"；
  - 思考等级走 agent.memory.extract.thinking_level 占位，轻量（呼应"动态思考等级"待办）；
  - 提炼失败一律回落：写侧原文整条作为普通记忆，读侧用任务文本本身当 query。

本模块独立自足：仅依赖 agent_config 与 p_ai_router，且 router 延迟导入以避免根包依赖链。
"""

from __future__ import annotations

import json
import re
from typing import List, Dict, Any, Optional

try:
    from ..agent_config import get_config
except ImportError:  # 允许顶层模块模式直接运行
    try:
        from agent_config import get_config
    except ImportError:
        def get_config(path, default=None):
            return default


def _cfg(path: str, default):
    try:
        v = get_config(path)
    except Exception:
        v = None
    return default if v is None else v


def _default_model() -> str:
    return _cfg("agent.defaults.model", "deepseek-v4-flash")


def _extract_max_tokens() -> int:
    return int(_cfg("agent.memory.extract.max_tokens", 1024))


def _extract_temperature() -> float:
    return float(_cfg("agent.memory.extract.temperature", 0.3))


def _thinking_level() -> str:
    return str(_cfg("agent.memory.extract.thinking_level", "low"))


def _max_context_chars() -> int:
    return int(_cfg("agent.memory.extract.max_context_chars", 0))


# ============================================================
# 轻量 LLM 调用
# ============================================================
def _call_llm(messages: List[Dict[str, str]], max_tokens: Optional[int] = None) -> str:
    """非流式、轻量地调用一次 LLM，返回 assistant 主文本；失败返回空串。

    thinking 关闭 + reasoning_effort=minimal：提炼类调用不需要深度推理。
    """
    try:
        from ..session.p_ai_router import chat_completions, extract_llm_content
    except ImportError:
        from session.p_ai_router import chat_completions, extract_llm_content

    thinking_level = _thinking_level()
    # "low"/"off"/"minimal" 一律关闭 thinking；只有明确 high 才开启（占位，待动态思考等级接入）
    thinking_enabled = thinking_level.lower() in ("high", "medium", "on", "true")
    try:
        resp = chat_completions(
            model=_default_model(),
            messages=messages,
            max_tokens=max_tokens or _extract_max_tokens(),
            temperature=_extract_temperature(),
            top_p=0.95,
            thinking_enabled=thinking_enabled,
            reasoning_effort="minimal",
        )
        return extract_llm_content(resp) or ""
    except Exception:
        return ""


def _parse_json_array(text: str) -> Optional[List[Any]]:
    """从 LLM 文本中稳健解析 JSON 数组；失败返回 None。"""
    if not text:
        return None
    cleaned = text.strip()
    fenced = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", cleaned, re.S)
    if fenced:
        cleaned = fenced.group(1)
    start = cleaned.find("[")
    end = cleaned.rfind("]")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(cleaned[start:end + 1])
        return data if isinstance(data, list) else None
    except Exception:
        return None


def _parse_json_object(text: str) -> Optional[Dict[str, Any]]:
    """从 LLM 文本中稳健解析 JSON 对象；失败返回 None。"""
    if not text:
        return None
    cleaned = text.strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.S)
    if fenced:
        cleaned = fenced.group(1)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(cleaned[start:end + 1])
        return data if isinstance(data, dict) else None
    except Exception:
        return None


# ============================================================
# 写侧：提炼记忆点
# ============================================================
_SOURCE_PROMPTS: Dict[str, str] = {
    "user_input": "从用户输入里提炼字词级检索关键词（写词不写句）。用户输入只是任务委托时，经验留空数组；"
                  "只有用户原话明确给出、且不限于本次任务、以后其他任务也需要遵守的全局规则、偏好或禁止项时，"
                  "才写入 experiences；只针对本次任务或本次会话生效的要求只写 memories。",
    "master_decision": "从任务拆解与决策输出里提炼字词级检索关键词：核心目标名词、验收要点关键词、关键决策关键词。"
                       "本节点是执行前规划，尚无本 agent 的实际操作结果，经验留空数组；"
                       "只有用户原话已明确给出全局规则，或此前步骤已有实操证据时才写 experiences。",
    "executor_summary": "从执行节点返回输出里提炼字词级检索关键词：目标对象、关键结果词、产物标识。"
                        "经验只收本次已实证、脱离本任务仍成立且以后能直接参考的发现（如环境限制、已验证可行的做法）；"
                        "没有就留空。",
    "execution_error": (
        "从执行失败提交里提炼字词级检索关键词：任务对象、失败原因词、关键结论词。"
        "只依据本次实际操作产生的失败现象与已确认结论，把已证实不可行的做法、失败原因与已验证的替代方向"
        "写入 experiences，写成“适用条件+做法/原因”的凝练一条；没有就留空。"
    ),
    "worker_output": "从 worker 输出里提炼字词级检索关键词：产出对象、关键发现词、交付物标识。"
                     "只有本次已实证且可跨任务复用的发现才写 experiences，没有就留空。",
    "worker_decision": "从 worker 编排决策（下发执行、委派拆解、重规划）里提炼字词级检索关键词："
                       "子任务名、对象标识、指标关键词、计划变更词。尚未产生实际操作结果，经验留空数组；"
                       "只有此前步骤已有实操证据时才写 experiences。",
    "assistant_reply": "从助手对用户的直接回复里提炼字词级检索关键词：回复主题、结论对象、关键结论词。"
                       "本节点未执行实际操作，经验留空数组；只有回复中明确给出跨任务的长期规则/偏好时才写 experiences。",
}
_DEFAULT_SOURCE_PROMPT = "从材料里提炼字词级检索关键词（写词不写句）。"

# 两类产物的定义与边界（正向指引，不列具体场景例子）。
# 记忆点绑定本次原文/产物，经验独立且跨会话常驻——两者用 JSON 字段分开承载，不靠 type 区分。
_FIELD_GUIDANCE = (
    "memories（记忆点）是这次事件在记忆里的检索关键词，用于以后按关键词映射召回并闪回这一刻，"
    "目的是关键词映射，不是事件摘要。"
    "每个记忆点必须是字词粒度的关键词或专名短语：只写一个实体、术语、专名或标识"
    "（中文约 2-10 字，或一个英文词/文件名/路径）；"
    "不写成完整句子，不写主谓宾陈述、动作与结论叙述"
    "（如“用户有一个纯C项目”“完成了目录结构分析”“支持增删改查”），也不要整句照抄原文。"
    "优先收：任务对象与项目名、模块/组件/算法/协议等技术名词、库与工具名、文件名与路径、关键实体与专名。"
    "同一事件下不同关键词分别成条，不要合并成一句；只合并完全同义的写法，保留最常见的一种"
    "（固定中英专名可并列，如 BufferManager/缓冲池）。"
    "不收没有检索区分度的泛化词（如 分析、完成、实现、查看、任务、项目、结果、问题）"
    "和通用格式或尺寸等细碎属性。"
    "数量最多 8 个（短材料 1-3 个即可）：只取最可能被后续任务检索命中的核心词，"
    "按检索价值取舍，禁止把材料里的宏名、常量、文件名逐个罗列凑数；宁缺勿滥。"
    "experiences（经验）是脱离本次产物、可跨任务直接参考复用的高浓缩信息，一条只说清一个要点。"
    "它可以是规则约束、可复用做法、失败教训、稳定环境限制、长期用户偏好、用户明确要求、工具选择等。"
    "只收同时满足以下条件的内容：有明确适用条件与具体做法或原因；由本次材料证实或用户明确表态；"
    "非常识、有信息量；去掉只针对本次任务的临时路径、一次性文件名与偶然数值后仍成立且仍具体"
    "（但界定作用对象的工具名、库名、语言、框架、协议或格式名等主体名词必须保留并写明）。"
    "每条经验必须是能完全脱离原材料与上下文独立读懂的自包含陈述：直接写明具体的作用对象或适用主体名称"
    "（是什么工具/库/技术/协议/格式/环境/系统功能，或用户偏好针对的具体主题），写清在什么条件下对该对象怎么做或为什么。"
    "严禁使用代词或指代性省略来指代对象：不使用“它/他/她、这个/这种、该文件/该对象/该方法/该工具、此、上述、前者/后者”等指代词，"
    "也不省略主语让读者猜在说什么对象。如果脱离原材料后看不出这条经验针对的是哪个具体对象或技术主题，必须补全该对象名称；"
    "材料里无法确认明确对象名称时宁可不写这条经验。"
    "经检验的环境事实按实际情况陈述（条件+具体对象）。"
    "经验必须来源于本 agent 实际执行操作或行为之后观察到的事实与结果（工具返回、报错、失败重试、环境探测等），"
    "不得把模型先验知识里的通用方法论或做事建议当作经验；尚未产生实际操作结果的节点（如 user_input、"
    "master_decision 规划阶段），除非用户原话明确给出全局规则，否则 experiences 给空数组。"
    "经验必须能脱离当前任务与当前会话独立成立：换一个任务或会话仍然成立、仍可被其他任务直接参考复用；"
    "只对某个特定任务、某次委托或某个会话生效的要求、约束与临时约定，属于本次记忆点，不得写入 experiences。"
    "经验是跨会话常驻的有限资源，宁可留空，只写满足上述条件的要点；其余情况一律给空数组。"
    "两者互不混用：本次产物、路径、实体与结果关键词属于 memories；"
    "可迁移的规则/做法/环境发现/偏好/用户明确要求属于 experiences。"
)

# 去重提示的已有经验字符上限：经验跨会话常驻，最坏可达上万 token，
# 这里只把最近的一小段喂给写侧轻量调用，避免把它撑成重型请求。
_MAX_DEDUP_EXPERIENCE_CHARS = 1200

# 经验冲突处理：experiences 元素可为字符串（新增）或
# {"content": "新经验", "replaces": [旧经验id, ...]}（冲突/更新时覆盖旧经验）。
# replaces 里的 id 来自已有经验段，由写侧 LLM 判断语义冲突后给出，存储层执行删旧插新。
_EXPERIENCE_CONFLICT_GUIDANCE = (
    "experiences 的每项可以是字符串（表示新增一条经验），"
    "也可以是 {\"content\": \"新经验\", \"replaces\": [已有经验id]} 对象——"
    "当新经验与已有经验针对同一主题给出不同或更新的做法/规则时，视为冲突，"
    "默认用新经验覆盖旧经验：把被覆盖的已有经验 id 填进 replaces。"
    "replaces 只能填写 [已有经验] 中实际列出的 id；没有合适对象时不要填写。"
    "若只是新增一条互不相关的经验，用字符串即可，replaces 留空。"
)


def extract_memories_for_write(
        material: str,
        source: str = "user_input",
        existing_experiences: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """把节点输出提炼成两类独立内容。

    返回: {"memories": [str, ...], "experiences": [{"content": str, "replaces": [int, ...]}, ...]}。
    记忆点绑定本次原文/产物，经验独立且跨会话常驻，两者用不同 JSON 字段承载。
    existing_experiences: 已有经验（全局），每项为 {"exp_id": int, "content": str}，
        仅取最近若干条拼入提示词并携带 id，供 LLM 判断冲突时给出 replaces。
        同时兼容纯字符串列表（无 id，无法触发替换，仅作去重展示）。
    失败回落：把 material 原样作为 1 条记忆点返回，experiences 为空。
    """
    if not material or not str(material).strip():
        return {"memories": [], "experiences": []}
    material = str(material)
    hint = _SOURCE_PROMPTS.get(source, _DEFAULT_SOURCE_PROMPT)

    dedup_section = ""
    if existing_experiences:
        lines, used = [], 0
        for item in existing_experiences:
            if isinstance(item, dict):
                exp_id = item.get("exp_id") or item.get("memory_id")
                text = item.get("content") or item.get("exp_content") or item.get("memory_content") or ""
            else:
                exp_id, text = None, item
            c = str(text).strip()
            if not c:
                continue
            if used + len(c) > _MAX_DEDUP_EXPERIENCE_CHARS:
                break
            prefix = f"- id={int(exp_id)}: " if exp_id is not None else "- "
            lines.append(prefix + c)
            used += len(c)
        if lines:
            dedup_section = (
                "\n\n[已有经验（id 见每行；新经验与某条冲突/是更新版本时，"
                "用 replaces 填该 id 覆盖之；语义相同无需新增则不要产出）]\n"
                + "\n".join(lines)
            )

    system = (
        "你是记忆提炼器。只输出一个 JSON 对象，不要任何解释文字。"
        "输出格式：{\"memories\": [\"关键词1\", \"关键词2\"], \"experiences\": [\"经验1\", {\"content\": \"经验2\", \"replaces\": [已有id]}]}。"
        "memories 和 experiences 是两个独立字段，分别承载两类完全不同的内容，"
        "不要把其中一类写进另一类。memories 必须写，从材料里提炼字词级检索关键词（写词不写句，不做摘要）；"
        "experiences 只有确实没有可复用经验时才给空数组。"
        + _FIELD_GUIDANCE
        + _EXPERIENCE_CONFLICT_GUIDANCE
        + hint
        + dedup_section
    )
    raw = _call_llm([
        {"role": "system", "content": system},
        {"role": "user", "content": material},
    ])
    data = _parse_json_object(raw)
    if data is None:
        # 兼容旧输出（JSON 数组 + type 字段）作为降级解析
        legacy = _parse_json_array(raw) or []
        data = {"memories": [], "experiences": []}
        for item in legacy:
            if isinstance(item, dict):
                c = str(item.get("content") or item.get("text") or "").strip()
                typ = item.get("type", 0)
            elif isinstance(item, str):
                c, typ = item.strip(), 0
            else:
                continue
            if not c:
                continue
            try:
                typ = int(typ)
            except (TypeError, ValueError):
                typ = 0
            data["experiences" if typ == 1 else "memories"].append(c)

    def _strings(value: Any) -> List[str]:
        if not isinstance(value, list):
            return []
        out: List[str] = []
        for item in value:
            if isinstance(item, str):
                c = item.strip()
            elif isinstance(item, dict):
                c = str(item.get("content") or item.get("text") or "").strip()
            else:
                continue
            if c:
                out.append(c)
        return out

    def _experience_items(value: Any) -> List[Dict[str, Any]]:
        """统一成 [{"content": str, "replaces": [int, ...]}]；兼容纯字符串（replaces 为空）。"""
        if not isinstance(value, list):
            return []
        out: List[Dict[str, Any]] = []
        for item in value:
            if isinstance(item, str):
                c = item.strip()
                reps: List[int] = []
            elif isinstance(item, dict):
                c = str(item.get("content") or item.get("text") or "").strip()
                reps = []
                raw_reps = item.get("replaces")
                if isinstance(raw_reps, (int, str)):
                    raw_reps = [raw_reps]
                if isinstance(raw_reps, list):
                    for rid in raw_reps:
                        try:
                            reps.append(int(rid))
                        except (TypeError, ValueError):
                            continue
            else:
                continue
            if c:
                out.append({"content": c, "replaces": reps})
        return out

    memories = _strings(data.get("memories"))
    experiences = _experience_items(data.get("experiences"))
    if not memories and not experiences:
        memories = [material]
    return {"memories": memories, "experiences": experiences}


# ============================================================
# 读侧：提炼探索 query
# ============================================================
def _local_recall_queries(task: str, max_queries: int = 4) -> List[str]:
    """本地确定性生成多粒度检索 query（零 LLM 输出）：
    首条保留完整任务原文保证全局语义，后续取任务自身的非空子句/分行补充细粒度向量锚点。
    不改变 recall 的 top_k / 轮数 / 就近召回 / 经验范围。
    """
    cleaned = str(task or "").strip()
    if not cleaned:
        return []
    queries: List[str] = [cleaned]
    seen = {cleaned}
    # 按换行与句末标点切分，去掉常见列表编号/项目符号前缀
    for seg in re.split(r"[\n。；;！？!?]+", cleaned):
        seg = re.sub(r"^\s*(?:[-*•]|\d+[.、)）]|[（(]\d+[)）])\s*", "", seg).strip()
        if len(seg) < 6:
            continue
        # 过长子句截到适中长度（仅作辅助锚点，完整任务已在首条）
        if len(seg) > 120:
            seg = seg[:120].strip()
        if seg and seg not in seen and seg != cleaned:
            seen.add(seg)
            queries.append(seg)
            if len(queries) >= max_queries:
                break
    return queries


def extract_queries_for_recall(task: str, recent_context: str = "") -> List[str]:
    """生成探索 query 数组，供 recall(query_text=数组) 使用。

    默认走本地确定性切分（不调用 LLM，省检索词生成 token 与一次往返延迟，召回范围不变）；
    配置 agent.memory.extract.llm_query_enabled=true 可恢复旧 LLM 检索词生成。
    失败回落：用任务文本本身作为单一 query。
    """
    if not task or not str(task).strip():
        return []
    task = str(task)

    if not bool(_cfg("agent.memory.extract.llm_query_enabled", False)):
        try:
            return _local_recall_queries(task) or [task]
        except Exception:
            return [task]

    user_text = task
    limit = _max_context_chars()
    if limit > 0 and recent_context:
        ctx = str(recent_context)
        if len(ctx) > limit:
            ctx = ctx[-limit:]  # 保留最近的上下文
        user_text = f"[当前任务]\n{task}\n\n[最近上下文]\n{ctx}"

    system = (
        "你是记忆检索词生成器。根据当前任务，输出 3-8 个可能相关的记忆检索关键词/词/句。"
        "只输出 JSON 字符串数组，不要任何解释文字。粒度要细，便于语义检索。"
    )
    raw = _call_llm([
        {"role": "system", "content": system},
        {"role": "user", "content": user_text},
    ])
    data = _parse_json_array(raw)
    if data is None:
        return [task]

    queries = [str(x).strip() for x in data if x is not None and str(x).strip()]
    return queries[:8] or [task]


# ============================================================
# 附件压缩：提炼文本附件重要内容
# ============================================================
def summarize_attachment_text(name: str, text: str, max_chars: int = 800) -> str:
    """把长文本附件压缩成“重要内容提炼”后的短文本；失败返回空串由调用方兜底裁剪。"""
    if not text or not str(text).strip():
        return ""
    text = str(text)
    max_chars = max(80, int(max_chars))
    # 长文采样：头 70% + 尾 30%，控制单次提示规模
    if len(text) > 12000:
        head = 8400
        tail = 3600
        source = text[:head] + "\n…（中段省略）…\n" + text[-tail:]
    else:
        source = text
    system = (
        "你是记忆附件压缩器。请从附件全文中提炼后续召回最重要的内容："
        "关键事实、结论、数据、字段/标识符、待办与约束，删除寒暄、重复与次要细节。"
        "只输出提炼后的正文，不要解释、不要标题。"
        f"长度严格控制在 {max_chars} 字以内。"
    )
    raw = _call_llm([
        {"role": "system", "content": system},
        {"role": "user", "content": f"文件名：{name or '未命名'}\n\n{source}"},
    ], max_tokens=max(256, min(1024, max_chars * 2)))
    cleaned = (raw or "").strip()
    # 去掉可能的代码块围栏
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars]
    return cleaned


__all__ = [
    "extract_memories_for_write",
    "extract_queries_for_recall",
    "summarize_attachment_text",
]
