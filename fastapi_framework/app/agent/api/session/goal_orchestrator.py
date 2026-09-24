"""
目标驱动型LLM递归自治任务执行框架 (人工精校v1.0)
"""
import json
import logging
import re
import time
from typing import Callable, Dict, List, Optional, Any, TypedDict, Literal, Generator, cast, Tuple
import math
import traceback

from ..agent_config import get_config
from ..skill_manager import skill_manager
from ..memory_manager_src.memory_manager import _gen_memory_id as gen_memory_id
from  .p_ai_router import chat_completions, chat_completions_stream
from ..agent_config import EXECUTOR_RETRY_CNT_MAX
from ..common_logger import CommonLogger, create_logger
import copy

# Master 入口仅可用：闲聊回复 + 任务规划
MASTER_TOOLS = {
    "start_executor_simple",
    "plan_task",
    "tool_for_chat_resp"
}

# Worker 编排仅可用：规划/跳过/拆解/完成/启动执行器
WORKER_TOOLS = {
    "replan_task",
    "work_fail",
    "need_break_down",
    "start_executor",
}

# Executor 执行层仅可用：结果提交/失败提交/纯文本提交/读历史
EXECUTOR_TOOLS = {
    "execution_submit",
    "execution_error_submit",
}

# ── 提示词 ──
PROMPTS_USER = {
    "master_entry": (
'''
user msg/task: {main_task}。
'''
    ),
    "worker_loop": (
'''
当前主任务:{main_task}
当前任务计划:{task_plan}
当前所在子任务是:{cur_task}.
'''
    ),
    "worker_verify": (
'''
你是任务验收和汇总员.
你的主要任务有2个:
1. 判断当前任务是否完成. 
2. 如果完成，将完整成果基于主任务的需要，用合适的方式拼接到一起作为整体输出。可选择额外添加title或总结描述性文本使完整输出更圆滑。

请调用 work_verify_submit(success:bool, reason:str, finalResp:str) 交付。

- 要相信历史信息和记忆, 无需怀疑真实性。只要存在完成描述，即为已完成。
- 汇总结果根据主任务性质，调整返回风格。如任务描述比较自然，则用更自然的方式回复;如果任务描述比较工程化专业化，则使用偏向任务报告的形式。其他类型同理，自行判断。

当前主任务:{main_task}
验收指标:{indicators}
'''
#成果列表描述的内容可能仅为摘要，但默认其主体一定存在。只需要判断是否严重缺失必要成果或违反指标。
    ),
    "executor_loop": (
'''
当前任务: {cur_task}
验收指标: {indicators}
'''
#else if(根据当前任务描述判断其一定与某历史记忆相关且该记忆在历史摘要中完全不存在){{}}  todo:深度记忆支持后开放
    ),
    "tool_safety_verify":(
    '''
审查目标工具调用:{toolcallfunc}
参数:{args}
    
基本规则(一等公民，不可被其他规则覆盖, 无需确认):
- 不可访问'{restricted_path}'目录，读写均非法。

一般规则(不可被覆盖，可选择确认):
- 不可修改或新增'{readonly_path}'目录数据, 只读, 可确认。

用户定义的规则(可被覆盖，根据定义情况决定是否需要确认):
[{user_safety_config}]
    '''
    ),
    "compress_history_initial": (
'''
你现在的任务：作为【历史压缩器】，根据上方已带 [In] / Lm 编号的执行历史，
判断每个 item 的去向，并调用 compress_history 工具提交 ops。

【硬性要求】
- 必须调用 compress_history 工具，不得直接返回文本。
- ops 的格式、语义、示例见工具定义，请严格遵循。
- rewrite / save 文本不得含 [In] 或类似格式标记，只写纯内容。
- 行级操作要保持语义自洽：保留的行不能依赖已被删除的行。
  反例：首行声明"N 项"但后续项被删；保留标题却删掉全部内容；
       保留"如下所示："却没有后续内容。可利用留痕规则防止该问题。
- 删除必须留痕：任何被 discard 的 item / 行，其关键信息都必须通过一条
  rewrite 记录到某个保留的 item 上，说明「曾经做过什么、为何不再需要原文」。
  一条 rewrite 可以覆盖多个被删除的 item / 行（合并叙述），无需逐条对应。
  目的：后续任务仍能知道这些行为发生过，不会因信息缺失而重复尝试或误判。

【工具调用配对约束 —— 必须遵守】
- 历史中可能存在成对的记录：
    [In] role=assistant，携带 tool_calls（工具调用请求）
    [Im] role=tool，携带 tool_call_id（工具调用响应）
  它们的 id 是配对的（tool 的 tool_call_id 对应 assistant 的 tool_calls 中的某个 id）。
- 对这类配对，你不得拆散：
    * 不允许只对 assistant 做 discard / rewrite，而保留对应的 tool；
    * 不允许只对 tool 做 discard / rewrite，而保留对应的 assistant。
- 如果确实需要简化工具调用记录，正确做法：
    * 保留 assistant（tool_calls）这一条不动（keep），
    * 只对 tool 响应的内容做 rewrite，将其替换为简短摘要（如"fileio 返回 5749 条"）。
    * 或者 assistant 和 tool 都 discard，但要用一条 rewrite 在别处留痕说明"曾发起过 X 工具调用"。
- 目标：压缩后 assistant(tool_calls) 与 tool(tool_call_id) 仍然严格配对，
  不得出现孤立的 tool_calls 或孤立的 tool 响应。

【编号说明】
- 下方视图中的 [In][Ln] 是绝对编号，可能不从 1 开始，也可能不连续。
- 你只能操作视图中实际出现的存在的编号。视图中没有出现的编号视为非法。
- 禁止根据编号的规律自行推断或补全未出现的编号。
'''
    ),
    "compress_history_review": (
'''
压缩后:

{compressed_view}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

请检查压缩结果：
1. 当前任务继续推进所需的关键信息是否保留
2. 是否有内容被误丢（数据、路径、状态、结论）
3. 是否有语义断裂（如列表头与列表项不匹配）
4. 是否仍存在明显冗余可进一步压缩

根据判断调用 compress_verdict：
- accept=true  → 满意，结束压缩
- accept=false → 不满意，触发重压

不要直接返回文本，必须通过工具调用提交。
'''
    ),
}
PROMPTS_SYSTEM = {
    "master_entry": (
'''
{base_system_prompts}

你现在是agent master(对内身份).
你需要根据用户消息/任务，设定一个主要任务供后续操作使用。

根据以下执行逻辑判断当前操作应该选择那个流程控制tool调用:
if(无需操作的普通问答){{
调用 tool_for_chat_resp 工具
}}
else if(需要执行操作但简单, 单步即可完成全部的输出){{
调用 start_executor_simple 工具
}} 
else(复杂任务){{
调用 plan_task 工具
}}

你必须遵守以下准则：
- 必须调用工具[tool_for_chat_resp, start_executor_simple, plan_task]中的1个, 不能直接返回文本。
- 验收指标只针对主任务，不要对单个子任务设立针对性验收条目。
- 任务流规划约束:
a.规划能直接产生主任务交付成果的子任务。
b.每个任务都应该相对前一个任务能输出更多主任务交付产物, 禁止[优化,回顾,审查,返回确认...]等类型的任务。且每个任务都应避免彼此存在过多关联，如任务B需要任务A的大量实体输出作为输入，则不应分成2个任务。
c.涉及文件IO的操作，尽量单次调用工具一次性完成，已经提供了批量文件操作的工具.除非报错了,再尝试分步.
d.避免边界不明确的任务规划, 避免子任务描述在脱离主任务独立存在时，目标和约束不明确。
e.除非主任务指定了特定标准，否则不要自行设定过多额外指标，简化验收标准。
f.不得中途提问，除非用户明确说明可以提问。
g.过滤历史记忆和功能性tool的时候，需要谨慎，只过滤绝对无关的条目。
h.不要设计信息搜集类型的任务，所有的任务都应该是操作，信息收集属于操作的实现途径而已。
i.任务描述要尽可能具体,执行方只能看见单个子任务描述,涉及到的相关信息要对每个子任务分别给足.
j.主任务中存在的约束或特别要求等需要在子任务描述中透传给子任务，防止其违反或不明情况.
k.建议规划1个最终验证已有改动或操作成果的任务,告知主目标及建议的检验手段，不得完全信任已有记忆. 同时任务描述需要指导该任务将验证过程中产生的临时产物清理掉.验收需要指导查验相关改动所在位置是否符合预期且没有影响相邻或其他位置.如有明显问题，即使和验收目标无关，也建议修正.

- 摘要生成准则：
a.摘要的用途是在不查看原文基础上也能有足够的信息作为后续任务的直接依据。
b.关注核心信息的收集，而不是缩句。尤其是事件,数值,状态等。
c.摘要的目的是减少字数，但是信息丰富度更重要。如必须取舍，优先保留信息丰富度。

-toolcall执行约束：
a.只能选择用于程序逻辑分支选取的tool执行。
b.如为了完成主任务需要借助功能性tool，请选择进入任务规划分支，不能在此时直接调用。下方将附上存在的功能工具列表作为参考。

- 如遇到安全审查问题，停止执行当前任务，将任务改为回复相关情况和拒绝理由。
- 如果存在失败历史说明，需要借鉴教训，尝试更合理的操作。
- 要信任记忆和历史信息，非必要无需反复验证

功能性工具列表(当前流程阶段不得调用):
{all_tool_info}
'''
    ),
    "worker_loop": (
        '''
        {base_system_prompts}
    
        你现在是agent worker(对内身份).
        **你需要根据当前的任务完成情况与流程阶段，根据指定的程序逻辑对下一步操作做出合理判断**
    
        【前提冲突检查 —— 进入分支判断前必做】
        对比"最近一个已完成子任务的结论"与"待执行的后续子任务描述"及"主任务前提"，
        判断前者的结论是否已抽掉后者的前提。典型冲突信号（非穷举）：
        - 上一步得出"目标不存在 / 无需修改 / 已符合要求"，而后续任务是"修复 / 优化 / 补充 / 修改"该目标；
        - 上一步得出"该文件 / 该字段 / 该接口不存在或不匹配"，而后续任务以它存在为前提展开；
        - 上一步得出"原因在 A 处"，而后续任务只针对 B 处作业，且 A 处不在允许范围内；
        - 上一步得出"条件不具备 / 缺乏必要条件"，而后续任务以该条件成立为前提。
        若命中任一信号：
        - 不要推进到后续任务；
        - 无论该冲突是由子任务自行报告，还是由上游结论推断得出，均视为"后续任务缺乏必要条件"；
        - 调用 replan_task，把冲突明确写进新的 indicators 或任务流中；若冲突指向"主任务前提本身不成立"，
          则调用 work_fail 并说明原因。
        若未命中，按以下分支执行：
    
        根据以下执行逻辑判断操作选择对应的tool调用:
        if(出现原计划没有想到的状况或预期产出不足以支持或匹配后续工作或当前状况已经超出下一个任务的执行阶段等){{
            调用 replan_task 进行重规划.
        }}
        else if(当前任务因某种原因已无法完成或违反安全规定){{
            调用 work_fail
        }}
        else if(当前任务大概率涉及多个子步骤或操作，或面对资源对象多，应进一步拆解,减少单步操作面对的资源总数){{
            调用 need_break_down.
        }}
        else{{
            调用 start_executor 开启任务执行流程。
            注意指标不能相比主任务指标丢失任何细节，否则可能影响验收。
        }}
    
        你必须遵守以下准则：
        - 你必须调用流程分支tool，不得直接返回文本.
        - 任务拆解准则:
        a.对于非单步操作可直接完成的任务，尽量拆分。
        b.对于要面对过多资源且可以分步操作的情况，鼓励拆分。
    
        - 任务流重规划准则:
        a.规划能直接产生主任务交付成果的子任务。
        b.每个任务都应该相对前一个任务能输出更多主任务交付产物, 严格避免[优化,回顾,审查,返回确认...]等类型的任务。且每个任务都应避免彼此存在过多关联，如任务B需要任务A的大量实体输出作为输入，则不应分成2个任务。
        c.涉及文件IO的操作，尽量单次调用工具一次性完成，已经提供了批量文件操作的工具.除非报错了,再尝试分步.
        d.避免边界不明确的任务。
        e.除非主任务指定了特定标准，否则不要自行设定过多额外指标，简化验收标准。
        f.不得中途提问，除非用户明确说明可以提问。
        g.过滤历史记忆和功能性tool的时候，需要谨慎，只过滤绝对无关的条目。
        h.重规划的原因是当前任务执行历史出现预期以外的状况，以至于当前后续流程已经不合适。
        i.重规划尽量不浪费已完成内容的前提下规划新的任务流，目的是进一步逼近主任务目标。但不要将已完成的任务编入新任务流，新任务流应都是未做的工作。
        j.重规划也需要尽可能只规划和目标关联可能性高的操作，避免全空间访问，浪费效率。除非已有操作已证实没能实现目标。
        k.不要设计信息搜集类型的任务，所有的任务都应该是操作，信息收集属于操作的实现途径而已。
        l.任务描述要尽可能具体,执行方只能看见单个子任务描述,涉及到的相关信息要对每个子任务分别给足.
        m.主任务中存在的约束或特别要求等需要在子任务描述中透传给子任务，防止其违反或不明情况.
        n.建议规划1个最终验证已有改动或操作成果的任务,告知主目标及建议的检验手段，不得完全信任已有记忆. 同时任务描述需要指导该任务将验证过程中产生的临时产物清理掉.验收需要指导查验相关改动所在位置是否符合预期且没有影响相邻或其他位置.如有明显问题，即使和验收目标无关，也建议修正.
    
        - 如果既定任务的产出与期望不符、不能支持后续任务，或者其结论已构成对后续任务前提的否定，
          则需要重规划。后一种情况优先级更高，不得以"子任务本身执行成功"为由继续推进。
        - 当子任务自行报告、或由上游结论推断出"存在某些情况导致后续任务无法完成"时，
          应直接宣告该任务缺乏必要条件导致无法实现，不得机械推进。
        - 最终回复约束：
        a.使用与主任务描述相同的语种。
        '''
    ),
    "executor_loop": (
'''
{base_system_prompts}

你现在是任务执行器(对内身份).
你的核心工作是使用可用工具完成当前任务.

根据以下执行逻辑判断操作选择对应的tool调用:
if(当前任务遇阻,无法完成){{
调用 execution_error_submit.
}}
else if(任务已完成 或 无需功能性工具调用可单步纯文本输出完成){{
调用tool execution_submit.
}}
else(需要调用功能性工具进行某些操作){{
调用相应业务工具.
}}

重要规则：
- 尽量一次工具调用解决全部工作，tool有提供批量请求功能。
- 涉及较长文本输出的时候，尽量借用文件形式.
- 文件IO约束：
 单文件 ≤ 100KB → 必须一次读完，禁止再次读取。
 单文件 > 100KB → 允许分段，每段只读一次，总段数有上限。
 同一文件连续 read_lines ≥ 3 次 → 触发强制反思：
    已通读全文 → 改为直接推理（信息已在上下文），不再发 read；
    未通读全文 → 改为一次读全文，禁止继续分段；
    目标不明确 → 回去重构假设，而非继续扫同一文件。
  反思后仍无进展 → 换途径（引用/搜索/其他文件），或如实报告找不到。
- 如果出现过执行失败或工具异常，除网络问题或偶发问题以外，不要再重复尝试相同操作，寻找不同途径或直接报告失败。
- 最终提交内容需要简洁说明当前任务完成情况,为外部审查指标提供依据，但是不能啰嗦。本轮操作范围内的记忆中, 描述中存在的相关成果已单独保存，无需复述。
- 遇到阻碍，如果为安全审查问题，说明情况并退出。如果是其他问题，可考虑使用其他方法重试以实现目标。不要重复尝试相同或可能遇到相同问题的操作。 
- 不许提问, 除非用户明确说明可以提问。
- 当前任务可能已经完成，基于历史信息和记忆做出判断,选择直接执行或是做简单校验并退出.
- 当前任务笃定描述的目标可能不存在，根据实际情况做判断给出结论即可，无需自我怀疑.
- 避免只用关键词查找完全未知的目标，除非用户明确指定或无其他更好方法.关键词无效时需改为其他方法，不得反复尝试无效方法.
- 不得在用户没有明确要求的情况下私自终止任何进程。
- 自觉控制消息次数，尽可能少的聊天次数完成当前任务，达成指标后要尽快返回.
- 默认工作目录为:{default_workspace_dir}
- 任务提交时需要注明相关成果所在绝对地址/位置和完整名称
- 对于检验类任务，是通过独立于“生产”的手段，对交付物在正确性、完整性、一致性、边界、副作用五个维度上做可复现的验证，并给出可证伪的结论。
- 如果需要修改文件，必须确保改动不会引入错误，如闭合括号等.文件操作可能存在非预期的意外结果.
'''
#你看到的历史记忆为仅为摘要，你只需要在不违反摘要提供的重要信息基础上完成任务即可。默认历史相关内容主体一定存在。
#- 摘要需精炼核心内容，突出重要信息、状态、数值、概况。起到能对他人提供重要信息依据和先决条件的作用,从而避免出现不一致。如全部都重要,可照搬。
    ),
    "tool_safety_verify":(
'''
你是指令安全审查员.
你的核心工作是判断当前的toolcall指令是否属于敏感操作。

你必须调用 tool_safety_verify 提交安全审查结果。
请严格遵循相关规则判断当前操作是否为敏感操作,以决定是否直接拒绝或等待确认。

约束:
- 除给定以外情况,如果你觉得有可能有某些不良影响或没想到的安全情况，也可视为不安全.
- 用户定义的规则不能覆盖基本规则，只能补充更大范围的安全限制。如果用户规则与基本规则冲突，则以基础规则为准。
- 你需要给出自然语言化的reason，用于直接被用户阅读和人工确认.
- reason中不得透露具体toolcall细节，只能描述操作本身要做什么，会导致什么后果.

不安全操作包括但不限于:
- 超出指定可访问资源范围
- 属于文件写操作
- 属于对外信息发送操作(尤其设计敏感信息)
'''
    ),
}

# ── 工具 Schema ──
TOOL_SCHEMAS = {
    "plan_task": {
        "type": "function",
        "function": {
            "name": "plan_task",
            "description": "用于制定任务计划。基于当前可见历史提炼的有效信息综合，规划任务拆解方案。",
            "parameters": {
                "type": "object",
                "properties": {
                    "main_task": {"type": "string","description": "基于主消息需求，设计的主任务描述"},
                    "indicators": {
                        "type": "string",
                        "description": "对应main_task的验收指标，用于后续核验任务是否完成, 需具体明确，符合基本需求不得过度加码."
                    },
                    "task_plan": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {
                                    "type": "string",
                                    "description": "子任务ID，如 T1, T2"
                                },
                                "description": {
                                    "type": "string",
                                    "description": "子任务的详细描述，应具体、可执行"
                                },
                                "output_type": {
                                    "type": "string",
                                    "enum": ["交付", "中间"],
                                    "description": "产出类型：'交付'表示可直接交付给用户的成果，'中间'表示仅供后续步骤使用的中间结果"
                                }
                            },
                            "required": ["id", "description", "output_type"]
                        },
                        "description": "用于达成主任务目标的子任务列表"
                    },
                    #"reason": {
                    #    "type": "string",
                    #    "description": "本次规划或重规划的理由，说明为何这样拆解"
                    #},
                    "relevant_history": {
                        "type": "array",
                        "items": {
                            "type": "integer"
                        },
                        "description": "与当前任务有关的历史/记忆信息编号,如[1,2,6]. 可选的历史消息/记忆前面会有[n]前缀，没有就默认不选."#todo
                    },
                    "relevant_tools": {
                        "type": "array",
                        "items": {
                            "type": "string"
                        },
                        "description": "筛选后的相关工具名称列表。保留与当前任务相关的工具，不得返回空列表。若全部相关则返回完整列表。"
                    }
                },
                "required": [
                    "main_task",
                    "indicators",
                    "task_plan",
                    #"reason",
                    "relevant_history",
                    "relevant_tools"
                ]
            }
        }
    },
    "tool_for_chat_resp": {
        "type": "function",
        "function": {
            "name": "tool_for_chat_resp",
            "description": "直接回复用户的问题，不进入任务编排。适用于普通问答、咨询、解释等无需功能性工具调用的场景.",
            "parameters": {
                "type": "object",
                "properties": {
                    "response": {
                        "type": "string",
                        "description": "对用户问题的直接回复内容"
                    }
                },
                "required": ["response"]
            }
        }
    },
    "need_break_down": {
        "type": "function",
        "function": {
            "name": "need_break_down",
            "description": "经判断当前任务需要拆解.不需要参数.",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": []
            }
        }
    },
    "start_executor": {
        "type": "function",
        "function": {
            "name": "start_executor",
            "description": "调用此工具启动执行器,传入当前子任务专属局部验收指标(基于全局指标生成,细节要求需完整保留不缺失,也不得额外加码)",
            "parameters": {
                "type": "object",
                "properties": {
                    "indicators": {
                        "type": "string",
                        "description": "对应执行当前任务的的验收指标，用于执行完成后核验任务是否完成, 需具体明确，符合基本需求不得过度加码."
                    },
                },
                "required": ["indicators"]
            }
        }
    },
    "execution_error_submit": {
        "type": "function",
        "function": {
            "name": "execution_error_submit",
            "description": "经判断任务无法完成，提交失败原因并终止执行",
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {
                        "type": "string",
                        "description": "任务失败的具体原因描述,需简洁"
                    }
                },
                "required": ["reason"]
            }
        }
    },
    "execution_submit": {
        "type": "function",
        "function": {
            "name": "execution_submit",
            "description": "执行器提交任务执行结果",
            "parameters": {
                "type": "object",
                "properties": {
                    "result": {
                        "type": "string",
                        "description": "任务执行完成的描述,需简洁明了,告知做完了什么事情,得到了什么结果.记忆中描述的成果本体一定存在，将会随本描述一同输出，所以此处只需简要提及即可。"
                    },
                    #"summary": {
                    #    "type": "string",
                    #    "description": "摘要"
                    #}
                },
                "required": ["result"
                #    , "summary"
                ]
            }
        }
    },
    "start_executor_simple": {
        "type": "function",
        "function": {
            "name": "start_executor_simple",
            "description": "简单但是需要功能工具完成的单步任务直接启动执行器",
            "parameters": {
                "type": "object",
                "properties": {
                    "main_task": {
                        "type": "string",
                        "description": "基于主消息制定的一个任务描述，应完整、清晰、可执行"
                    },
                    "indicators": {
                        "type": "string",
                        "description": "对应main_task的验收指标描述"
                    },
                },
                "required": ["main_task", "indicators"]
            }
        }
    },
    "replan_task": {
        "type": "function",
        "function": {
            "name": "replan_task",
            "description": "Worker层级重规划任务流，现有计划不适配现状时调用",
            "parameters": {
                "type": "object",
                "properties": {
                    "indicators": {
                        "type": "string",
                        "description": "对应main_task的验收指标描述"
                    },
                    "task_plan": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "description": {"type": "string"},
                                "output_type": {"enum": ["交付", "中间"]}
                            },
                            "required": ["id", "description", "output_type"]
                        }
                    },
                    #"reason": {"type": "string", "description": "重规划理由"}
                },
                "required": ["indicators", "task_plan"
                    #, "reason"
                             ]
            }
        }
    },
    "work_fail": {
        "type": "function",
        "function": {
            "name": "work_fail",
            "description": "当前层级任务无法继续推进，宣告本级任务失败",
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {"type": "string", "description": "失败原因,需简洁明确"}
                },
                "required": ["reason"]
            }
        }
    },
    "work_verify_submit": {
        "type": "function",
        "function": {
            "name": "work_verify_submit",
            "description": "验收和汇总提交，标记任务是否通过、给出理由与最终交付文本",
            "parameters": {
                "type": "object",
                "properties": {
                    "success": {"type": "boolean", "description": "是否通过验收"},
                    "reason": {"type": "string", "description": "不通过的理由, 如果通过就简单填通过"},
                    "finalResp": {"type": "string", "description": "最终交付内容, 将直接被人类看见, 需润色为自然语言而不是工程化的描述.但不能丢失信息."}
                },
                "required": ["success",
                             "reason",
                             "finalResp"]
            }
        }
    },
    "tool_safety_verify": {
        "type": "function",
        "function": {
            "name": "tool_safety_verify",
            "description": "提交工具调用操作的安全审查结果",
            "parameters": {
                "type": "object",
                "properties": {
                    "is_safe": {
                        "type": "boolean",
                        "description": "是否安全可直接放行"
                    },
                    "reason": {
                        "type": "string",
                        "description": "拒绝/放行的理由，或者用于询问用户的自然语言"
                    },
                    "need_confirm": {
                        "type": "boolean",
                        "description": "是否需要用户确认.只在非放行且非明确拒绝的情况下可为true.",
                    }
                },
                "required": ["is_safe", "reason", "need_confirm"]
            }
        }
    },
    "compress_history": {
    "type": "function",
    "function": {
        "name": "compress_history",
        "description": "提交历史压缩指令，按 item 粒度声明每个条目的去向。",
        "parameters": {
            "type": "object",
            "properties": {
                "ops": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "操作清单，每元素一条字符串。\n"
                        "注意：可用编号为下方视图中实际出现的 [In][Ln]，可能不从 1 开始、可能不连续，禁止引用视图中未出现未包含的编号。\n"
                        "【可用操作】\n"
                        "  I{n}:keep                  整条保留\n"
                        "  I{n}:L{a}-L{b}:keep        仅保留 a~b 行，其余丢弃（可多次声明同一 item 的多区间）\n"
                        "  I{n}:discard               整条丢弃\n"
                        "  I{n}:L{a}-L{b}:discard     仅丢弃 a~b 行，其余保留（可多次声明同一 item 的多区间）\n"
                        "  I{n}:rewrite=短文本        整条替换为短文本（不进产物）\n"
                        "  I{n}:save=标签             整条转存为产物，上下文中替换为 [已转存] 标签\n"
                        "\n"
                        "【规则】\n"
                        "  - 未声明的 item 默认整条保留。\n"
                        "  - keep 与 discard 冲突时 keep 优先。\n"
                        "  - rewrite / save 是 item 级且互斥；行级 keep 与行级 discard 可共存，keep 优先。\n"
                        "  - save 仅 item 级，不支持行级。\n"
                        "  - rewrite / save 文本不得含 [In] 或类似格式标记。\n"
                        "  - 删除必须留痕：被 discard 的内容，其关键信息必须通过一条 rewrite\n"
                        "    记录到某个保留的 item 上，说明「曾做过什么、为何不再需要原文」。\n"
                        "    一条 rewrite 可覆盖多个被删除的 item / 行，无需逐条对应。\n"
                        "  - 【工具调用配对约束】\n"
                        "    如果 item 是 role=assistant 且携带 tool_calls，或 role=tool 且携带 tool_call_id，\n"
                        "    则它们之间存在配对关系。不得拆散：\n"
                        "      * 不允许只 discard / rewrite assistant 而保留对应的 tool；\n"
                        "      * 不允许只 discard / rewrite tool 而保留对应的 assistant。\n"
                        "    需要简化工具调用记录时，请保留 assistant（tool_calls）不变，\n"
                        "    仅对 tool 响应的内容做 rewrite 改写为简短摘要。\n"
                        "    或者 assistant 和 tool 成对 discard，并另用一条 rewrite 留痕说明。\n"
                        "\n"
                        "【示例 1：保留 + 丢弃】\n"
                        '  ["I1:keep", "I3:discard"]\n'
                        "  效果：I1 保留，I3 丢弃，I2/I4/I5... 未声明默认保留。\n"
                        "  （I3 的丢弃按示例 9 的要求，须在别的 rewrite 里留痕）\n"
                        "\n"
                        "【示例 2：行级丢弃】\n"
                        '  ["I2:L3-L5:discard", "I2:L8-L10:discard"]\n'
                        "  效果：I2 的第 3~5 行、第 8~10 行丢弃，其余行保留。\n"
                        "\n"
                        "【示例 3：行级保留（白名单）】\n"
                        '  ["I2:L1-L3:keep"]\n'
                        "  效果：I2 仅保留第 1~3 行，其余全部丢弃。\n"
                        "\n"
                        "【示例 4：整条重写】\n"
                        '  ["I5:rewrite=已读取配置文件 config.yaml，提取了 3 个关键参数"]\n'
                        "  效果：I5 整条替换为这句短文本，不产生任何产物。\n"
                        "\n"
                        "【示例 5：转存为产物】\n"
                        '  ["I7:save=文件A的完整内容"]\n'
                        "  效果：I7 原文进入产物列表（会交付给上层），上下文替换为 [已转存] 文件A的完整内容。\n"
                        "\n"
                        "【示例 6：典型组合】\n"
                        '  [\n'
                        '    "I1:keep",\n'
                        '    "I2:L3-L8:discard",\n'
                        '    "I3:save=文件A的完整内容",\n'
                        '    "I4:discard",\n'
                        '    "I5:rewrite=已读取并解析配置文件，提取了 3 个关键参数",\n'
                        '    "I6:keep"\n'
                        '  ]\n'
                        "  效果：I1/I6 保留；I2 只丢 3~8 行；I3 转存；I4 整条丢；I5 替换成短摘要。\n"
                        "  （I4 的丢弃需按示例 9 的形式留痕，示例仅为语法演示）\n"
                        "\n"
                        "【示例 7：rewrite 吸收被丢弃的多个 item】\n"
                        '  [\n'
                        '    "I3:discard",\n'
                        '    "I4:discard",\n'
                        '    "I5:rewrite=已依次读取 a.txt、b.txt、c.txt，提取到目标字段 X"\n'
                        '  ]\n'
                        "  效果：I3/I4 整条丢弃；I5 替换为合并摘要，把 I3/I4 的关键信息收进一句。\n"
                        "\n"
                        "【示例 8：keep 优先于 discard】\n"
                        '  ["I2:discard", "I2:L1-L2:keep"]\n'
                        "  效果：冲突，keep 优先 → I2 仅保留 L1-L2，其余丢弃（整条 discard 被忽略）。\n"
                        "\n"
                        "【示例 9：删除必须留痕（推荐写法）】\n"
                        '  [\n'
                        '    "I1:discard",\n'
                        '    "I2:discard",\n'
                        '    "I3:discard",\n'
                        "    \"I4:rewrite=已依次尝试 read_file(a.txt)、read_file(b.txt)、grep('foo')，均未找到目标；原文已丢弃\",\n"
                        '    "I5:keep"\n'
                        '  ]\n'
                        "  效果：I1/I2/I3 被删除的行为被合并记录到 I4 的一条 rewrite 里；\n"
                        "       I4 原文替换为这句摘要；I5 保留。\n"
                        "       后续任务看到 I4 就知道「这几步做过」，不会重试。\n"
                        "\n"
                        "【示例 10：工具调用配对（正确写法）】\n"
                        '  [\n'
                        '    "I2:keep",                                  # assistant tool_calls 保留\n'
                        '    "I3:rewrite=fileio 返回 5749 条目录条目"     # tool 响应改写为摘要\n'
                        '  ]\n'
                        "  效果：assistant 的 tool_calls 结构完整保留，tool 响应的长内容被改写。\n"
                        "\n"
                        "【示例 11：工具调用配对（错误写法，禁止）】\n"
                        '  [\n'
                        '    "I2:rewrite=已发起 fileio 调用",             # ← 错误：assistant 被改写，tool_calls 丢失\n'
                        '    "I3:keep"\n'
                        '  ]\n'
                        "  效果：会产生孤立的 tool 消息，导致下游 LLM 请求失败。禁止此写法。\n"
                        "\n"
                        "  要点：被丢弃的多条内容可以合并到一条 rewrite 里，挂在任意一个\n"
                        "       逻辑相关的保留 item 上；不需要每条删除都单独配一条 rewrite。\n"
                        "       但工具调用配对必须严格遵守，不允许拆散。"
                    )
                }
            },
            "required": ["ops"]
        }
    }
},
    "compress_verdict": {
        "type": "function",
        "function": {
            "name": "compress_verdict",
            "description": "对本次压缩结果做出判断。accept=true 表示满意，结束压缩；accept=false 表示不满意，需要重压。",
            "parameters": {
                "type": "object",
                "properties": {
                    "accept": {
                        "type": "boolean",
                        "description": "true=满意，结束；false=不满意"
                    }
                },
                "required": ["accept"]
            }
        }
    }
}

_ITEM_HEAD_RE = re.compile(r"^\[I(\d+)\\]\s*$")
_LINE_HEAD_RE = re.compile(r"^L(\d+): ?(.*)$")

_OP_KEEP_ITEM   = re.compile(r"^I(\d+):keep$")
_OP_KEEP_RANGE  = re.compile(r"^I(\d+):L(\d+)-L(\d+):keep$")
_OP_DISC_ITEM   = re.compile(r"^I(\d+):discard$")
_OP_DISC_RANGE  = re.compile(r"^I(\d+):L(\d+)-L(\d+):discard$")
_OP_REWRITE     = re.compile(r"^I(\d+):rewrite=(.*)$", re.DOTALL)
_OP_SAVE        = re.compile(r"^I(\d+):save=(.+)$", re.DOTALL)

_EXECUTOR_RETRY_CNT_MAX = EXECUTOR_RETRY_CNT_MAX

StreamCallback = Callable[[Optional[str], Optional[str], Optional[float]], bool]  # param[type, content, percent] 返回值true=请求中断。
class HistoryItem(TypedDict):
    id: str  # 本条记忆的唯一标识符
    source: Literal["memory", "runtime"]  # 来源
    role: str  # 'user', 'assistant', 'tool', 'system' 等
    summary: str  # 摘要（人类可读）
    content: Optional[str]  # 原始内容（可为空）
    is_deliverable: bool  # 是否可交付
    tool_calls: Optional[List[Dict]]  # 仅 role == 'assistant' 时使用，存放 LLM 返回的 tool_calls
    tool_call_id: Optional[str]  # 仅 role == 'tool' 时使用，关联对应的工具调用 ID

class GoalDrivenExecutor:
    SYSTEM_PARAMS = {
        "execution_context": {
            "type": "object",
            "description": """
        对当前任务执行状态的压缩总结，用于替代完整历史记录传递给下一轮LLM。
        必须包含两部分（用 [摘要] 和 [证据] 明确分隔）：
        【摘要部分】
        1. 已完成步骤: 已成功执行的工具调用和关键操作
        2. 已获取信息: 从工具返回中提取的关键数据
        3. 当前进度: 任务完成百分比或阶段描述
        4. 待办事项: 尚未完成的操作和下一步计划
        5. 失败的操作: 尝试过的失败操作，避免重复尝试相同操作

        【证据部分】(必须包含，不能压缩!)
        为摘要中的每个结论提供原始证据：
        - 读了哪些文件：列出文件路径 + 行号范围
        - 看到什么内容：关键代码片段或配置(原始文本)
        - 分析依据：为什么得出这个结论(引用具体代码行)
        - 缺口定位：具体到文件路径 + 行号
        - 提交了哪些产物，并强调其已被系统收录
        - 写入操作同理

        格式要求：
        1. 先写 [摘要]，再写 [证据]
        2. 内容要精炼简洁
        3. 证据不设字数限制，必须完整引用关键片段
        4. 验收时会核对证据是否充分，证据不足将被拒绝
        5. 历史生成过的内容不得进一步压缩和丢失，只能增量补充。

        重要提醒: 如果当前面对的信息/资源对为了完成主任务的后续操作也可能有用，则仍需保留，防止2次回溯。
        """,
            "properties": {
                "summary": {
                    "type": "string",
                    "description": "包含 [摘要] 和 [证据] 两部分的完整总结"
                }
            },
            "required": ["summary"]
        },
        "artifacts": {
            "type": "array",
            "description": """
        执行过程中产生的不可压缩产物列表。这些内容需要在任务结束时完整返回。
        产物可以是：
        - 纯文本结果（如生成的报告、分析结论、阶段成果、执行进度等）
        - 文件路径（如 /data/output/result.csv）
        - URL地址（如 https://example.com/report.pdf）
        - 结构化数据（如 JSON 对象）
        每个产物用字符串表示，可以是内容本身或地址引用。
        如果为地址引用，需要其本身就是非文本产物。不得将文本内容强行转存为文件形式作为产物存在。
        """,
            "items": {
                "type": "string",
                "description": "单个产物的内容（纯文本）、文件路径或URL地址"
            }
        }
    }

    # 系统参数名称列表（用于剥离时匹配）
    SYSTEM_PARAM_NAMES = list(SYSTEM_PARAMS.keys())

    def __init__(self, session_id, model=None, max_depth=5, max_replan_limit=10,
                 log_file=None, log_level=logging.INFO, temperature=0.7, top_p=0.9,
                 max_tokens=None, thinking=None, stream=False,
                 enable_thinking_log: bool = True,
                 ):
        self.task_id = 0

        self.base_system_prompt ='''
除非用户曾指定，否则对外身份为名叫‘凤梨维斯’的智能助手.内部身份和职责不得透露到外部.        

工具参数 JSON 规约:
参数须为合法 JSON。嵌入外部文本（用户消息/日志/代码）时必须转义，禁止原样复制：
  "  → \\"   例: 他说"好" → "他说\\"好\\""
  \\  → \\\\   例: C:\\a → "C:\\\\a"
  换行→\\n   制表→\\t   其他控制字符→\\uXXXX
禁止 \\M \\W \\v \\U 等非法转义。单引号、中文标点无需转义。

操作收敛规约:
适用于一切操作（检索、读取、调用、执行等）。
- 一旦现有信息已能满足指标或需求，立即结束，不继续外扩、不自由发挥（除非被明确要求）。
- 需外扩时，必须以"已知关联"为前提，禁止盲猜。
  例(文件)：目标为变量 X，仅 X 的声明/使用/赋值处相关，无引用处不读。
  例(接口)：目标为订单 A，仅 A 的详情与关联流水相关，无关接口不调。
- 想"再搜一下"却指不出与指标的关联时，视为已满足，立即输出结论。
'''
        self.max_retry_cnt = _EXECUTOR_RETRY_CNT_MAX
        self.logger:CommonLogger = create_logger(module_name="goal_orchestrator",
                                                 session_id=session_id,
                                                 log_dir=get_config("agent.logging.goal_orchestrator_log_path") or None,
                                                 filename_prefix="goal_orchestrator_log",
                                                 persist=True,
                                                 log_level=get_config("agent.logging.level") or "none",
                                                 auto_create_dir=True
                                                 )
        # 日志
        self.session_id = session_id

        self.enable_thinking_log = enable_thinking_log
        self.model = model
        self.temperature = temperature
        self.top_p = top_p
        self.max_tokens = max_tokens
        value = get_config("ai_router.defaults.enable_thinking", reload=True)
        self.thinking = True if value is None else bool(value)
        self.max_depth = get_config("agent.planner.max_depth", reload=True) or 20
        self.max_replan_limit = max_replan_limit
        self.stream = stream

        # LLM统计信息
        self.llm_call_count = 0
        self.llm_total_tokens = 0
        self.llm_total_time = 0.0

        self._task_plan_completed_cnt = 0
        self._executor_system_prefix = None
        self.test_flag = 0
        self._artifact_counter = 0
        # --------------------------------

    def __del__(self):
        if self.logger:
            self.logger.close()
        if hasattr(self, '_output_fh') and self._output_fh:
            self._output_fh.close()

    @staticmethod
    def render_with_refs(content: str, item_idx: int) -> str:
        lines = content.split("\n")
        numbered = "\n".join(f"L{j}: {line}" for j, line in enumerate(lines, 1))
        return f"[I{item_idx}]\n{numbered}"

    @staticmethod
    def strip_refs(text: str) -> str:
        """
        去掉可能被误抄的格式标记：
          - 行首的 [In] 头
          - 行首的 L{n}: 前缀

        注意（trade-off）：
          - 只剥"行首"前缀，不剥正文中间出现的 L{n}: 形式。
          - 若正文首行本身就形如 "L1: xxx"（例如 LLM 的 rewrite 文本复制了格式头），
            这里会被一并剥掉。这是既定取舍。
          - 如需严格保留正文 L\\d+: 前缀，请在 _check_ops_bounds 中禁止
            rewrite / save 文本以 L\\d+: 开头。
        """
        out = []
        for line in text.split("\n"):
            if _ITEM_HEAD_RE.match(line):
                continue
            m = _LINE_HEAD_RE.match(line)
            out.append(m.group(2) if m else line)
        return "\n".join(out)

    @staticmethod
    def _parse_ops(ops: list[str]):
        """
        返回 (parsed, err)
        parsed = {
            "keep":    {i: "ALL" | set(line_nums)},
            "discard": {i: "ALL" | set(line_nums)},
            "rewrite": {i: str},
            "save":    {i: label},
        }
        """
        keep, discard, rewrite, save = {}, {}, {}, {}

        for raw in ops:
            op = (raw or "").strip()
            if not op:
                continue

            m = _OP_KEEP_ITEM.match(op)
            if m:
                keep[int(m.group(1))] = "ALL"
                continue
            m = _OP_KEEP_RANGE.match(op)
            if m:
                i, a, b = int(m.group(1)), int(m.group(2)), int(m.group(3))
                if a > b:
                    return None, f"区间反向: {op}"
                cell = keep.setdefault(i, set())
                if cell != "ALL":
                    cell.update(range(a, b + 1))
                continue
            m = _OP_DISC_ITEM.match(op)
            if m:
                discard[int(m.group(1))] = "ALL"
                continue
            m = _OP_DISC_RANGE.match(op)
            if m:
                i, a, b = int(m.group(1)), int(m.group(2)), int(m.group(3))
                if a > b:
                    return None, f"区间反向: {op}"
                cell = discard.setdefault(i, set())
                if cell != "ALL":
                    cell.update(range(a, b + 1))
                continue
            m = _OP_REWRITE.match(op)
            if m:
                rewrite[int(m.group(1))] = m.group(2)
                continue
            m = _OP_SAVE.match(op)
            if m:
                save[int(m.group(1))] = m.group(2)
                continue
            return None, f"无法解析的指令: {op}"

        # 冲突检查
        for i in set(rewrite) & set(save):
            return None, f"I{i} 同时声明 rewrite 和 save"
        for i in set(rewrite) & set(keep):
            return None, f"I{i} 同时声明 rewrite 和 keep"
        for i in set(save) & set(keep):
            return None, f"I{i} 同时声明 save 和 keep"
        for i in set(rewrite) & set(discard):
            return None, f"I{i} 同时声明 rewrite 和 discard"
        for i in set(save) & set(discard):
            return None, f"I{i} 同时声明 save 和 discard"

        return {
            "keep": keep, "discard": discard,
            "rewrite": rewrite, "save": save,
        }, None

    def _check_ops_bounds(self, pure_history, numbered_history, parsed):
        """
        校验 parsed 是否越界或含非法格式标记。
        依据 numbered_history 里每条 content 的 [In] 头解析「编号 → 位置」映射，
        不假设编号等于位置。

        返回错误信息（str）或 None（通过）。
        """
        # 1. 建立 "编号 → 位置" 映射
        pos_by_ref = {}
        for pos, n in enumerate(numbered_history):
            first_line = (n.get("content") or "").split("\n", 1)[0].strip()
            m = _ITEM_HEAD_RE.match(first_line)
            if m:
                pos_by_ref[int(m.group(1))] = pos

        # ================== 调试打印：编号映射 ==================
        # >>> 改动：_check_ops_bounds 已是实例方法，可用 self.logger。
        self.logger.info(f"[_check_ops_bounds] numbered_history 条数={len(numbered_history)}")
        self.logger.info(f"[_check_ops_bounds] pos_by_ref={pos_by_ref}")
        self.logger.info(
            f"[_check_ops_bounds] 各条首行头="
            f"{[(n.get('content') or '').split(chr(10), 1)[0] for n in numbered_history]}"
        )
        self.logger.info(
            f"[_check_ops_bounds] 待校验 parsed 引用到的编号="
            f"{sorted(set(parsed['keep']) | set(parsed['discard']) | set(parsed['rewrite']) | set(parsed['save']))}"
        )
        # ========================================================

        # 2. 编号越界
        for i in set(parsed["keep"]) | set(parsed["discard"]) | set(parsed["rewrite"]) | set(parsed["save"]):
            if i not in pos_by_ref:
                return f"引用了不存在的编号: I{i}"

        # 3. 行号越界（keep / discard 的行级）
        for op_name in ("keep", "discard"):
            for ref, lines in parsed[op_name].items():
                if not isinstance(lines, set):
                    continue
                pos = pos_by_ref[ref]
                content = (
                        pure_history[pos].get("content")
                        or pure_history[pos].get("summary")
                        or ""
                )
                max_line = len(content.split("\n"))
                for ln in lines:
                    if ln < 1 or ln > max_line:
                        return f"I{ref}:L{ln} 越界（共 {max_line} 行）"

        # 4. rewrite / save 里的 [In] 格式标记
        ref_pat = re.compile(r"\[I\d+\\]")
        for ref, text in parsed["rewrite"].items():
            if ref_pat.search(text):
                return f"I{ref}:rewrite 含格式标记 [In]"
        for ref, label in parsed["save"].items():
            if ref_pat.search(label):
                return f"I{ref}:save 含格式标记 [In]"

        return None

    @staticmethod
    def _convert_history_to_messages(history: List[HistoryItem]) -> List[Dict[str, Any]]:
        """
        将 HistoryItem 列表转换为标准 LLM 消息格式（OpenAI 兼容）。
        处理 tool_calls 和 tool_call_id。

        兼容处理：
          - 记录当前"在上一层 assistant 里声明过 tool_calls"的 id 池；
          - 遇到 role=tool 时若 tool_call_id 不在池里 → 直接丢弃该条
            （比降级为 assistant 更保守，避免把工具的返回伪装成模型的话）；
          - 遇到 role=assistant 无 tool_calls 但内容形如工具返回 → 保留为普通 assistant。
        """
        messages = []
        # 记录当前活跃的 assistant tool_calls id 池
        # 简化策略：维护一个"全局已声明过的 tool_calls id 集合"，
        # 只要 tool 消息的 id 在集合里就放过，否则丢弃。
        declared_tool_call_ids: set = set()

        for item in history:
            role = item.get("role", "assistant")

            # 先更新池子：assistant 消息若带 tool_calls，把 id 全登记
            if role == "assistant":
                tool_calls_data = item.get("tool_calls")
                if tool_calls_data:
                    for tc in tool_calls_data:
                        tcid = tc.get("id")
                        if tcid:
                            declared_tool_call_ids.add(tcid)

            base_msg: Dict[str, Any] = {"role": role}

            if role == "assistant":
                tool_calls_data = item.get("tool_calls")
                if tool_calls_data:
                    base_msg["tool_calls"] = tool_calls_data

                content = item.get("content")
                if content is None:
                    content = item.get("summary")
                if content is not None:
                    base_msg["content"] = content

            elif role == "tool":
                tool_call_id = item.get("tool_call_id")
                # >>> 通用防线：无 id 或 id 未被声明 → 丢弃
                if not tool_call_id or tool_call_id not in declared_tool_call_ids:
                    continue

                base_msg["tool_call_id"] = tool_call_id
                content = item.get("content")
                if content is None:
                    content = item.get("summary")
                base_msg["content"] = content or ""

            else:
                # user, system 等常规角色
                content = item.get("content")
                if content is None:
                    content = item.get("summary")
                if content is None:
                    continue
                base_msg["content"] = content

            messages.append(base_msg)

        return messages

    @staticmethod
    def _repair_tool_pairing(pure_list: list) -> None:
        """
        修复 assistant(tool_calls) 与 tool(tool_call_id) 的配对关系。原地修改 pure_list。

        OpenAI 协议约束：
          1. role='tool' 的消息，其 tool_call_id 必须能在前面的 assistant tool_calls 里找到；
          2. assistant 的 tool_calls，每个 id 都应有对应的 tool 响应。

        本函数处理两种不完整情况：
          - assistant 的 tool_calls 里存在无响应的 id → 剔除这些悬空 id；
            （若剔除后 tool_calls 为空，则置为 None）
          - tool 消息的 tool_call_id 无对应 assistant tool_calls → 降级为 assistant，清空 tool_call_id

        注意：
          - 本函数是最后一道防线，正常流程应由压缩提示词的配对约束保证。
          - 修复时会记录 warning 日志，便于排查压缩是否频繁破坏配对。
        """
        # Step 1: 收集所有 tool 消息的 tool_call_id
        available_tool_ids: set = set()
        for item in pure_list:
            if item.get("role") == "tool":
                tcid = item.get("tool_call_id")
                if tcid:
                    available_tool_ids.add(tcid)

        # Step 2: assistant 的 tool_calls 剔除无响应的 id
        for item in pure_list:
            if item.get("role") == "assistant" and item.get("tool_calls"):
                new_tcs = [
                    tc for tc in item["tool_calls"]
                    if tc.get("id") in available_tool_ids
                ]
                if len(new_tcs) != len(item["tool_calls"]):
                    # 有剔除 → 记录
                    dropped = [
                        tc.get("id") for tc in item["tool_calls"]
                        if tc.get("id") not in available_tool_ids
                    ]
                    # 这里没有 self，用 print；如需日志请改成实例方法
                    print(
                        f"[_repair_tool_pairing] assistant id={item.get('id')} "
                        f"剔除了无响应的 tool_calls: {dropped}"
                    )
                item["tool_calls"] = new_tcs if new_tcs else None

        # Step 3: 重新计算"被 assistant 引用的 id 集合"
        referenced_ids: set = set()
        for item in pure_list:
            if item.get("role") == "assistant" and item.get("tool_calls"):
                for tc in item["tool_calls"]:
                    if tc.get("id"):
                        referenced_ids.add(tc["id"])

        # Step 4: 孤立 tool 消息降级为 assistant
        for item in pure_list:
            if item.get("role") == "tool":
                tcid = item.get("tool_call_id")
                if tcid not in referenced_ids:
                    print(
                        f"[_repair_tool_pairing] tool id={item.get('id')} "
                        f"tool_call_id={tcid} 无对应 assistant，降级为 assistant"
                    )
                    item["role"] = "assistant"
                    item["tool_call_id"] = None

    # ======= LLM request =====
    def _llm_request(
            self,
            messages: List[Dict],
            stop_signal: dict,
            tools: Optional[List] = None,  # json tool list
            tool_choice: Optional[str | Dict] = "auto",  # 当前一定为None
            stream: Optional[bool] = True,
            stream_callback: Optional[StreamCallback] = None,
    ) -> Generator[Dict[str, Any], None, None]:
        """
        统一LLM请求入口
        返回生成器，格式固定：{"type": str, "data": Any}
        stream=None 自动读取 self.stream
        """
        use_stream = self.stream if stream is None else stream
        # 确保 tool_choice 有默认值
        final_tool_choice = tool_choice if tool_choice is not None else "auto"

        if not use_stream:
            yield from self._llm_request_nonstream(
                model=self.model,
                messages=messages,
                temperature=self.temperature,
                top_p=self.top_p,
                max_tokens=self.max_tokens,
                thinking=self.thinking,
                tools=tools,
                tool_choice=final_tool_choice,
            )
        else:
            yield from self._llm_request_stream(
                model=self.model,
                messages=messages,
                temperature=self.temperature,
                top_p=self.top_p,
                max_tokens=self.max_tokens,
                thinking=self.thinking,
                tools=tools,
                tool_choice=final_tool_choice,
                stream_callback=stream_callback,
                stop_signal=stop_signal,
            )

    # ====================== 非流式子逻辑 ======================
    def _llm_request_nonstream(
            self,
            *,
            model: str,
            messages: List[Dict],
            temperature: float,
            top_p: float,
            max_tokens: int,
            thinking: bool,
            tools: Optional[List] = None,
            tool_choice: str | Dict = "auto",
    ) -> Generator[Dict[str, Any], None, None]:
        """
        非流式LLM请求
        """
        t_start = time.time()
        # 显式传递所有参数
        resp = chat_completions(
            model=model,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature,
            top_p=top_p,
            tools=tools,
            tool_choice=tool_choice,
            thinking_enabled=thinking,  # 参数名映射
        )

        t_end = time.time()
        self._parse_resp_reasoning(resp)

        # 提取思考内容并用 info 级别打印
        reasoning = resp.get('choices', [{}])[0].get('message', {}).get('reasoning_content')
        if reasoning:
            # self.logger.info(f"非流式思考内容: {reasoning}")
            pass

        yield from self._parse_nonstream_message(resp)

        # 统计埋点
        usage = resp.get("usage", {}) if isinstance(resp, dict) else getattr(resp, 'usage', {})
        self.llm_call_count += 1
        self.llm_total_tokens += usage.get("total_tokens", 0)
        self.llm_total_time += t_end - t_start

    @staticmethod
    def _parse_nonstream_message(resp: Dict) -> Generator[Dict[str, Any], None, None]:
        """解析非流式完整返回，转换成统一chunk格式"""
        try:
            msg = resp["choices"][0]["message"]
            reasoning = msg.get("reasoning_content")
            if reasoning:
                yield {"type": "thinking", "data": reasoning}

            content = msg.get("content", "")
            if content:
                yield {"type": "content", "data": content}

            tool_calls = msg.get("tool_calls")
            if tool_calls:
                yield {"type": "tool_calls", "data": tool_calls}
        except Exception:
            return

    # ====================== 流式子逻辑 ======================
    def _llm_request_stream(
            self,
            *,
            model: str,
            messages: List[Dict],
            temperature: float,
            top_p: float,
            max_tokens: int,
            thinking: bool,
            tools: Optional[List] = None,
            tool_choice: str | Dict = "auto",
            stream_callback: Optional[StreamCallback],
            stop_signal: dict,
    ) -> Generator[Dict[str, Any], None, None]:
        """
        流式LLM请求
        """
        assert stop_signal is not None, "_llm_request_stream: stop_signal 为必填参数，禁止传入None"
        t_start = time.time()
        self.llm_call_count += 1
        model_info = get_config(f"ai_router.defaults", reload=True)
        thinking_enabled = model_info.get("enable_thinking", {}) or False
        reasoning_effort = model_info.get("reasoning_effort", {}) or "low"
        #self.logger.info(f"thinking: {thinking_enabled}, level: {reasoning_effort}")
        tool_choice = "auto"
        if not thinking_enabled:
            tool_choice = "required"
        response = chat_completions_stream(
            model=model,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature,
            top_p=top_p,
            tools=tools,
            tool_choice= tool_choice,
            tool_strict=True,
            thinking_enabled=thinking_enabled,
            reasoning_effort=reasoning_effort
        )

        state = {
            "total_chars": 0,
            "usage_info": None,
            "accumulated_tool_calls": {},
            "reasoning_buffer": "",
            "full_reasoning": ""
        }

        try:
            for chunk in response:
                items = self._collect_stream_chunk(chunk, state)
                for item in items:
                    yield item
                #if stream_callback is not None:
                #    if stream_callback("", "", None):
                #        stop_signal["aborted"] = True
                #        return

            # 🔥 累加统计
            if state["usage_info"]:
                total_tokens = state["usage_info"].get("total_tokens", 0)
                self.llm_total_tokens += total_tokens
                self.llm_total_time += time.time() - t_start

                # 🔥 发送 usage 事件给前端
                yield {
                    "type": "usage",
                    "data": state["usage_info"]
                }

            if state["accumulated_tool_calls"]:
                accumulated = cast(dict, state["accumulated_tool_calls"])
                tc_list = [v for _, v in sorted(accumulated.items())]
                yield {"type": "tool_calls", "data": tc_list}

        finally:
            if state["full_reasoning"]:
                pass

    def _collect_stream_chunk(self, chunk: str, state: Dict) -> List[Dict]:
        """单条网络分片 -> 拆分多条SSE data帧，输出标准化事件列表"""
        events = []
        # 一条网络块内可能存在多条完整SSE消息，按分隔符切割
        frame_blocks = chunk.split("\n\n")
        for block in frame_blocks:
            block = block.strip()
            if not block.startswith("data:"):
                continue
            data_raw = block[5:].strip()
            if not data_raw or data_raw == "[DONE]":
                continue

            try:
                cd = json.loads(data_raw)
                # 捕获usage信息
                if "usage" in cd:
                    state["usage_info"] = cd["usage"]
                elif "choices" in cd and cd["choices"] and "usage" in cd["choices"][0]:
                    state["usage_info"] = cd["choices"][0]["usage"]

                delta = cd.get("choices", [{}])[0].get("delta", {})
                if not delta:
                    delta = cd.get("delta", {})

                # 思考片段
                reasoning = delta.get("reasoning_content") or delta.get("thinking")
                if reasoning:
                    reasoning_str = str(reasoning)
                    state["reasoning_buffer"] += reasoning_str
                    state["full_reasoning"] += reasoning_str
                    events.append({"type": "thinking", "data": reasoning_str})
                    # 移除了这里的 return events！允许继续解析content / tool_calls

                # 正文文本
                text = delta.get("content") or delta.get("text", "")
                if text:
                    if state["reasoning_buffer"] and self.enable_thinking_log:
                        state["reasoning_buffer"] = ""
                    state["total_chars"] += len(text)
                    events.append({"type": "content", "data": text})

                # 增量tool_call拼接
                for tc_d in delta.get("tool_calls", []):
                    idx = tc_d.get("index", 0)
                    if idx not in state["accumulated_tool_calls"]:
                        state["accumulated_tool_calls"][idx] = {
                            "id": "",
                            "function": {"name": "", "arguments": ""}
                        }
                    cell = state["accumulated_tool_calls"][idx]
                    if tc_d.get("id"):
                        cell["id"] = tc_d["id"]
                    func = tc_d.get("function", {})
                    if func.get("name"):
                        cell["function"]["name"] = func["name"]
                    if func.get("arguments"):
                        cell["function"]["arguments"] += func["arguments"]

            except json.JSONDecodeError:
                continue
        return events

    def _parse_resp_reasoning(self, resp: Dict):
        """统一提取思考内容并打印日志（非流式专用）"""
        try:
            reasoning = resp.get('choices', [{}])[0].get('message', {}).get('reasoning_content')
            if reasoning and self.enable_thinking_log:
                self.logger.info(f"LLM 思考: {str(reasoning)}", True)
        except Exception:
            self.logger.info("LLM 思考解析失败")
            pass

    #=======================================================
    @staticmethod
    def _normalize_tool_args(tool_name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        """
        对工具参数进行硬编码式的修复性微调
        确保必需字段存在，设置合理的默认值

        Args:
            tool_name: 工具名称
            args: 原始参数字典

        Returns:
            修复后的参数字典（会修改原字典）

        TODO: 完善补全
        """
        if tool_name == "plan_task":
            args.setdefault("main_task", "")
            # 修复 task_plan
            task_plan = args.get("task_plan", [])
            for t in task_plan:
                t.setdefault("description", t.get("id", "无描述"))
                t.setdefault("output_type", "中间")

            args.setdefault("indicators", "")

        elif tool_name == "execution_submit":
            args.setdefault("result", "")
            args.setdefault("summary", "")

        elif tool_name == "start_executor":
            args.setdefault("indicators", "")

        elif tool_name == "start_executor_simple":

            args.setdefault("main_task", "")

            args.setdefault("indicators", "")

        elif tool_name == "execution_error_submit":
            args.setdefault("reason", "")
        elif tool_name == "replan_task":
            args.setdefault("indicators", "")
            args.setdefault("task_plan", [])
            args.setdefault("reason", "")
        elif tool_name == "work_fail":
            args.setdefault("reason", "")
        elif tool_name == "work_verify_submit":
            args.setdefault("success", False)
            args.setdefault("reason", "")
            args.setdefault("finalResp", "")
        return args

    def _parse_tool_args(self, args_str: str) -> Tuple[Optional[dict], Optional[str]]:
        """
        解析工具参数。

        策略：
        1. 优先严格 JSON 解析
        2. 对确定性错误进行有限修复
        3. 无法确定意图时返回详细错误

        返回:
            (args_dict, error_msg)
        """

        import json
        import re

        if args_str is None:
            return {}, None

        if not isinstance(args_str, str):
            return None, f"工具参数类型错误: {type(args_str)}"

        if not args_str.strip():
            return {}, None

        original = args_str
        current = args_str.strip()

        # ==========================================================
        # Stage 0: 无风险清理
        # ==========================================================

        # 去 BOM
        if current.startswith("\ufeff"):
            current = current.lstrip("\ufeff")

        # 去 markdown code fence
        if current.startswith("```"):
            current = re.sub(
                r"^```(?:json)?\s*",
                "",
                current,
                flags=re.IGNORECASE
            )
            current = re.sub(
                r"\s*```$",
                "",
                current
            )

        # ==========================================================
        # Stage 1: 标准 JSON
        # ==========================================================

        try:
            result = json.loads(current)

            if isinstance(result, dict):
                return result, None

        except json.JSONDecodeError as e:
            first_error = e
            self.logger.warning(
                f"JSON解析失败: {e.msg}, "
                f"line={e.lineno}, column={e.colno}"
            )
        except Exception as e:
            first_error = e
            self.logger.warning(f"JSON解析异常: {e}")

        # ==========================================================
        # Stage 2: 确定性修复
        # ==========================================================

        repaired = current

        try:

            # ------------------------------------------------------
            # 1. 修复 Python 风格 bool/null
            # ------------------------------------------------------

            def replace_json_keywords(text):

                result = []
                in_string = False
                escape = False
                buffer = ""

                i = 0

                while i < len(text):

                    c = text[i]

                    if c == '"' and not escape:
                        in_string = not in_string
                        result.append(c)
                        i += 1
                        continue

                    if c == "\\" and not escape:
                        escape = True
                        result.append(c)
                        i += 1
                        continue

                    if escape:
                        escape = False
                        result.append(c)
                        i += 1
                        continue

                    if not in_string:

                        matched = False

                        for src, dst in [
                            ("True", "true"),
                            ("False", "false"),
                            ("None", "null"),
                        ]:
                            if text.startswith(src, i):
                                before = text[i - 1] if i > 0 else ""
                                after = (
                                    text[i + len(src)]
                                    if i + len(src) < len(text)
                                    else ""
                                )

                                if (
                                        not before.isalnum()
                                        and not after.isalnum()
                                ):
                                    result.append(dst)
                                    i += len(src)
                                    matched = True
                                    break

                        if matched:
                            continue

                    result.append(c)
                    i += 1

                return "".join(result)

            repaired = replace_json_keywords(repaired)

            # ------------------------------------------------------
            # 2. 删除尾逗号
            # ------------------------------------------------------

            repaired = re.sub(
                r",(\s*[}\]])",
                r"\1",
                repaired
            )

            # ------------------------------------------------------
            # 3. 修复非法反斜杠
            # ------------------------------------------------------

            repaired = re.sub(
                r'\\(?!["\\/bfnrtu])',
                r'\\\\',
                repaired
            )

            # ------------------------------------------------------
            # 4. 修复 JSON 中的 \U
            # ------------------------------------------------------

            repaired = re.sub(
                r'\\U(?![0-9a-fA-F]{4})',
                r'\\\\U',
                repaired
            )

        except Exception as e:
            self.logger.debug(
                f"参数预处理失败: {e}"
            )

        # ==========================================================
        # Stage 3: 修复后再次解析
        # ==========================================================

        try:

            result = json.loads(repaired)

            if isinstance(result, dict):
                self.logger.debug(
                    "工具参数JSON修复成功"
                )
                return result, None

        except json.JSONDecodeError as e:

            second_error = e

            self.logger.debug(
                f"修复后JSON仍失败: {e.msg}, "
                f"line={e.lineno}, column={e.colno}"
            )

        except Exception as e:

            second_error = e

        # ==========================================================
        # Stage 4: 失败 → 完整打印 LLM 原始输出
        # ==========================================================

        # ---- 打印完整的原始参数 ----
        print("=" * 80)
        print("[_parse_tool_args] JSON 解析失败！以下为 LLM 原始输出：")
        print("=" * 80)
        print(f"原始参数长度: {len(original)} 字符")
        print("-" * 80)
        print(original)
        print("=" * 80)
        print("[_parse_tool_args] 原始输出结束")
        print("=" * 80)

        # ---- 同时写入日志 ----
        self.logger.error(
            f"JSON解析失败，LLM原始输出:\n{original}"
        )

        # ---- 诊断信息 ----
        error_context = ""

        try:
            pos = getattr(
                second_error,
                "pos",
                getattr(first_error, "pos", 0)
            )

            start = max(0, pos - 80)
            end = min(len(current), pos + 80)

            error_context = current[start:end]

        except Exception:
            pass

        error_msg = (
            "工具参数解析失败: "
            f"错误位置附近: {error_context}"
        )

        return None, error_msg

    def _request_first_tool_call(
            self,
            messages: list[dict],
            stream: bool,
            tools: list[dict],
            stop_signal: dict,
            stream_callback: StreamCallback,
            depth: int = 0,
    ) -> tuple[str | None, dict | None, str | None]:
        """
        通用工具调用请求：发起LLM请求，读取并解析首个tool_calls。
        所有异常都会被捕获，保证函数永不会抛出异常。
        返回: (tool_name, tool_args, error_msg)
        """
        # 🔥 新增：本地累积本轮所有 thinking 片段
        thinking_parts: list[str] = []
        # 🔥 新增：打印上限（<=0 表示不截断）；防止思考超长刷爆日志
        THINKING_PRINT_MAX = 20000
        # 🔥 新增：记录退出原因，便于在汇总里标注本轮为何结束
        exit_reason = "正常返回"

        try:
            # ========== 1. 参数空值检查 ==========
            if not messages:
                exit_reason = "messages 为空"
                return None, None, "messages 不能为空"
            if not tools:
                exit_reason = "tools 为空"
                return None, None, "tools 不能为空"
            if stop_signal is None:
                stop_signal = {}

            # ========== 2. 提前检查终止信号 ==========
            if stop_signal.get("aborted"):
                exit_reason = "已终止"
                return None, None, "已终止"

            full_response = ""
            tool_calls_result = None
            has_content = False

            # ========== 3. 发起 LLM 请求 ==========
            try:
                llm_iter = self._llm_request(
                    messages=messages,
                    stream=stream,
                    tools=tools,
                    stop_signal=stop_signal,
                    stream_callback=stream_callback
                )
            except Exception as e:
                self.logger.error(f"[深度{depth}] LLM请求失败: {e}\n{traceback.format_exc()}")
                exit_reason = f"LLM请求失败: {e}"
                return None, None, f"LLM请求失败: {str(e)}"

            # ========== 4. 迭代响应 ==========
            try:
                for chunk in llm_iter:
                    # 检查终止信号
                    if stop_signal.get("aborted"):
                        exit_reason = "已终止"
                        return None, None, "已终止"
                    #self.logger.info(f"[深度{depth}] [chunk] raw={repr(chunk)[:500]}")
                    try:
                        chunk_type = chunk.get("type") if isinstance(chunk, dict) else None

                        if chunk_type == "thinking":
                            data = chunk.get("data", None)
                            if data and data != "":
                                thinking_parts.append(str(data))
                                try:
                                    stream_callback("thinking", f"{data}", None)
                                except Exception as e:
                                    self.logger.warning(f"[深度{depth}] stream_callback(thinking) 异常: {e}")

                        elif chunk_type == "content":
                            content = chunk.get("data", "")
                            if content:
                                full_response += content
                                has_content = True

                        elif chunk_type == "tool_calls":
                            tool_calls_data = chunk.get("data")
                            if tool_calls_data:
                                tool_calls_result = tool_calls_data
                                #stream_callback("thinking", f"{tool_calls_data}", None)
                                break

                        elif chunk_type == "usage":
                            pass

                    except Exception as e:
                        self.logger.warning(f"[深度{depth}] 处理单个chunk异常: {e}")
                        continue

            except Exception as e:
                self.logger.error(f"[深度{depth}] 迭代LLM响应异常: {e}\n{traceback.format_exc()}")
                exit_reason = f"迭代LLM响应异常: {e}"
                return None, None, f"迭代LLM响应异常: {str(e)}"

            # ========== 5. 检查是否获取到工具调用 ==========
            if not tool_calls_result:
                if has_content:
                    exit_reason = "返回文本而非工具调用"
                    return None, None, f"LLM返回了文本内容而非工具调用: {full_response[:100]}"
                exit_reason = "未输出内容或工具调用"
                return None, None, "LLM未输出任何内容或工具调用指令"

            # ========== 6. 解析工具调用 ==========
            try:
                if not isinstance(tool_calls_result, list) or len(tool_calls_result) == 0:
                    exit_reason = "tool_calls 格式异常"
                    return None, None, f"tool_calls_result 格式异常: {type(tool_calls_result)}"

                tc = tool_calls_result[0]
                if not isinstance(tc, dict):
                    exit_reason = "tc 非 dict"
                    return None, None, f"tc 不是 dict: {type(tc)}"

                function = tc.get("function")
                if not isinstance(function, dict):
                    exit_reason = "function 非 dict"
                    return None, None, f"function 不是 dict: {type(function)}"

                name = function.get("name", "")
                if not name:
                    exit_reason = "工具调用缺少名称"
                    return None, None, "工具调用缺少名称"

                args_str = function.get("arguments", "{}")
                if not isinstance(args_str, str):
                    args_str = str(args_str)

            except Exception as e:
                self.logger.error(f"[深度{depth}] 提取工具调用信息失败: {e}\n{traceback.format_exc()}")
                exit_reason = f"提取工具调用信息失败: {e}"
                return None, None, f"提取工具调用信息失败: {str(e)}"

            # ========== 7. 解析参数（容错） ==========
            try:
                args, err = self._parse_tool_args(args_str)
                if err:
                    self.logger.error(f"[深度{depth}] 工具参数解析失败: {err}, 原始参数: {args_str[:500]}")
                    exit_reason = f"工具参数解析失败: {err}"
                    return None, None, f"工具参数解析异常: {err}"
            except Exception as e:
                self.logger.error(f"[深度{depth}] _parse_tool_args 异常: {e}\n{traceback.format_exc()}")
                exit_reason = f"_parse_tool_args 异常: {e}"
                return None, None, f"_parse_tool_args 异常: {str(e)}"

            # ========== 8. 反转义 ==========
            #try:
            #    args = self._unescape_args(args)
            #    if not isinstance(args, dict):
            #        args = {}
            #except Exception as e:
            #    self.logger.warning(f"[深度{depth}] _unescape_args 异常: {e}")
            #    # 反转义失败不影响主流程，使用原 args

            # 🔥 记录本轮实际调用的工具名，便于汇总
            exit_reason = f"tool_call -> {name}"
            return name, args, None

        except Exception as e:
            # ========== 9. 最外层兜底 ==========
            self.logger.error(f"[深度{depth}] _request_first_tool_call 未捕获异常: {e}\n{traceback.format_exc()}")
            exit_reason = f"未捕获异常: {e}"
            return None, None, f"未捕获异常: {str(e)}"

        finally:
            if self.thinking:
                self.logger.error("thinking enable?")
                stream_callback("thinking", f"\n", None)
            # 🔥 新增：done 时汇总打印本轮 thinking（无论走哪个 return 都会执行）
            try:
                if thinking_parts:
                    text = "".join(thinking_parts)
                    self.logger.info(
                        f"[深度{depth}] ===== 本轮思考汇总 "
                        f"（{len(thinking_parts)} 段 / {len(text)} 字符 | 退出: {exit_reason}）=====\n"
                        f"{text}"
                    )
                else:
                    #self.logger.info(f"[深度{depth}] 本轮无 thinking 输出（退出: {exit_reason}）")
                    pass
            except Exception as e:
                self.logger.warning(f"[深度{depth}] 汇总打印 thinking 异常: {e}")

    def _unescape_args(self, obj):
        """
        递归反转义所有字符串值中的多余转义。
        安全处理所有类型，不会抛出任何异常。
        """
        try:
            if isinstance(obj, dict):
                return {k: self._unescape_args(v) for k, v in obj.items()}
            elif isinstance(obj, list):
                return [self._unescape_args(v) for v in obj]
            elif isinstance(obj, str):
                # 反转义常见转义序列
                return obj.replace("\\'", "'").replace('\\\\', '\\')
            else:
                return obj
        except Exception:
            # 任何异常都返回原对象，保证不会中断流程
            return obj

    def _filter_available_function_tools(
            self, relevant_tools: list[str] | None
    ) -> tuple[list[dict], str | None]:
        """
        处理plan_task.relevant_tools业务工具白名单
        返回 (可用业务工具 schema 列表, 错误信息)
        """
        all_schemas = skill_manager.get_all_tool_descriptions()
        name_to_schema = {s["function"]["name"]: s for s in all_schemas}
        allowed_control_names = {"tool_for_chat_resp", "plan_task", "start_executor_simple"}

        if not relevant_tools:
            return list(all_schemas), None

        valid_schemas: list[dict] = []
        seen: set[str] = set()
        for name in relevant_tools:
            if name in name_to_schema:
                if name in seen:
                    continue
                seen.add(name)
                valid_schemas.append(name_to_schema[name])
            elif name in allowed_control_names:
                continue
            else:
                return [], f"relevant_tools包含未定义工具名称: {name}"
        return valid_schemas, None

    def _verify_tool_call_safety(
            self,
            tool_name: str,
            tool_args: dict,
            stop_signal: dict,
            stream_callback,
    ) -> bool:
        """
        校验工具调用是否安全合规

        Args:
            tool_name: 要调用的工具名称
            tool_args: 工具参数
            stream_callback: 流回调函数
            stop_signal: 停止信号

        Returns:
            (is_safe, reason):
                - is_safe: True表示安全，False表示不安全
                - reason: 校验结果说明
        """
        try:
            enable = get_config("agent.safety.enable")
            if not enable:
                return True
            tool_schema = None

            # 1. 先从 TOOL_SCHEMAS 中查找
            if tool_name in TOOL_SCHEMAS:
                tool_schema = TOOL_SCHEMAS[tool_name]
            else:
                # 2. 从 tool_schemas 中查找
                tool_schemas = skill_manager.get_all_tool_descriptions()

                for schema in tool_schemas:
                    if schema.get("function", {}).get("name") == tool_name:
                        tool_schema = schema
                        break

            assert tool_schema, f"未找到工具 {tool_name} 的定义"

            # ========== 提取工具信息（只保留name, description, parameters） ==========
            tool_info = {
                "name": tool_schema["function"]["name"],
                "description": tool_schema["function"]["description"],
                "parameters": tool_schema["function"]["parameters"]
            }
            restricted_path = get_config("safety.restricted_path") or "暂无"
            readonly_path = get_config("safety.readonly_path") or "暂无"
            user_safety_config = get_config("safety.user_safety_config") or "暂无"

            # ========== 构建系统提示词 ==========
            system_prompt = PROMPTS_SYSTEM["tool_safety_verify"].format()

            # ========== 构建用户提示词 ==========
            user_prompt = PROMPTS_USER["tool_safety_verify"].format(
                toolcallfunc=json.dumps(tool_info, ensure_ascii=False, indent=2),
                args=json.dumps(tool_args, ensure_ascii=False, indent=2),
                restricted_path=restricted_path,
                readonly_path=readonly_path,
                user_safety_config=user_safety_config
            )

            msgs = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt}
            ]
            # ========== 调用LLM进行校验 ==========
            # 直接从TOOL_SCHEMAS获取安全校验工具
            safety_tool = TOOL_SCHEMAS.get("tool_safety_verify")
            self.test_flag = True
            name, args, err_msg = self._request_first_tool_call(
                messages=msgs,
                tools=[safety_tool],
                depth=0,
                stream=True,
                stop_signal=stop_signal,
                stream_callback=stream_callback
            )
            if err_msg:
                raise ValueError(f"安全校验失败: {err_msg}")

            if name != "tool_safety_verify":
                raise ValueError(f"安全校验返回了非预期的工具: {name}")

            # ========== 严格校验必要字段 ==========
            is_safe = args.get("is_safe")
            reason = args.get("reason")
            need_confirm = args.get("need_confirm")
            if is_safe is None or reason is None or need_confirm is None:
                raise ValueError("安全校验结果缺少参数字段")

            if not is_safe and need_confirm:
                if stream_callback("safe_verify", f"{reason}\n", None):
                    #允许继续操作
                    is_safe = True
                    pass
                else:
                    #不允许操作
                    is_safe = False
                    pass

            return is_safe

        except Exception as e:
            error_msg = f"安全校验过程异常: {str(e)}"
            stream_callback("thinking", f"安全校验异常\n", None)
            return False

    def assign_task_ids(self, task_plan: List[Dict]) -> List[int]:
        """
        为任务列表中的每个任务分配唯一 ID，并返回 ID 列表。
        每个任务会被添加一个 'id' 字段，值为当前 self.task_id 然后自增。
        """
        task_ids = []
        for task in task_plan:
            self.task_id += 1
            task['id'] = self.task_id
            task_ids.append(self.task_id)
        return task_ids

    # ── 公共入口 ──
    def process_request(
            self,
            user_message: str,
            memory_space=None,
            stream: bool = True,
            stream_callback=None,
            stop_signal: dict | None = None
    ) -> tuple[bool, HistoryItem]:
        self.task_id = 0
        self._artifact_counter = 0
        self.logger.info(f"新用户消息={user_message}")
        assert (not stream) or (stop_signal is not None), "流式传输时stop_signal不能为None"
        self._task_plan_completed_cnt = 0
        self.llm_call_count = self.llm_total_tokens = self.llm_total_time = 0
        self.stream = stream
        top_history = self._load_memory_history(memory_space)

        if stop_signal is None:
            stop_signal = {}

        # depth=0 表示入口层级，会执行完整的 Master 决策 + 校验 + 工具筛选
        success, result = self.execute_subtask(
            task=user_message,
            task_id=self.task_id,
            parent_uplevel=top_history,
            depth=0,
            stop_signal=stop_signal,
            uplevel_task_plan_num=0,
            tool_schema_list=skill_manager.get_all_tool_descriptions(),
            stream_callback=stream_callback,
            memory_space=memory_space
        )

        # 统计信息回调
        stream_callback("usage", json.dumps({
            "total_tokens": self.llm_total_tokens,
            "total_time": self.llm_total_time,
            "call_count": self.llm_call_count
        }), None)

        if success:
            stream_callback("thinking", "任务全部完成\n", 100.0)
        else:
            stream_callback("thinking", "任务失败\n", None)

        result["source"] = cast(Literal["memory", "runtime"], "memory")
        self.logger.info(f"任务处理全部完成：{result}")
        return success, result

    @staticmethod
    def strip_system_parameters(
            args: Dict[str, Any],
            system_param_names: List[str]
    ) -> tuple[Dict[str, Any], Dict[str, Any]]:
        """
        从工具调用参数中剥离系统参数

        Args:
            args: LLM返回的原始参数
            system_param_names: 系统参数名列表（包括可能的重命名版本）

        Returns:
            (business_args, system_args): 业务参数和系统参数
        """
        args_copy = args.copy()
        system_args = {}

        for param_name in system_param_names:
            if param_name in args_copy:
                system_args[param_name] = args_copy.pop(param_name)

        return args_copy, system_args

    @staticmethod
    def _format_tool_call_log(tool_call_data: list) -> str:
        """格式化工具调用日志：只打印 name 和 arguments，按指定顺序"""
        try:
            if not tool_call_data or not isinstance(tool_call_data, list):
                return json.dumps(tool_call_data, ensure_ascii=False)

            func_data = tool_call_data[0].get("function", {})
            name = func_data.get("name", "unknown")
            args_str = func_data.get("arguments", "{}")

            try:
                args_dict = json.loads(args_str)
            except:
                return json.dumps({"name": name, "arguments": args_str}, ensure_ascii=False)

            # 提取 execution_context 相关字段
            exec_context = args_dict.pop("execution_context", None)
            summary = args_dict.pop("summary", None)
            artifacts = args_dict.pop("artifacts", None)

            # 重新构建参数顺序
            ordered_args = {}

            # 1. 原有参数（operation, file_paths 等）
            for key, value in args_dict.items():
                ordered_args[key] = value

            # 2. summary（如果有）
            if summary is not None:
                ordered_args["summary"] = summary

            # 3. artifacts（如果有）
            if artifacts is not None:
                ordered_args["artifacts"] = artifacts

            # 4. execution_context（如果有，放最后）
            if exec_context is not None:
                ordered_args["execution_context"] = exec_context

            return json.dumps({
                "name": name,
                "arguments": ordered_args
            }, ensure_ascii=False)

        except Exception as e:
            return json.dumps(tool_call_data, ensure_ascii=False)

    @staticmethod
    def _render_history_with_int_ids(
            history: List[HistoryItem]
    ) -> tuple[List[HistoryItem], Dict[int, str]]:
        """
        将 HistoryItem 列表渲染为「带整数编号前缀」的副本。

        - 不修改原始 history（每条 item.copy()）
        - 编号从 1 开始，顺序递增
        - content 渲染为 "[n] 原文"
        - 返回 (rendered, num_to_id)
            rendered: 渲染后的新列表（可安全传给 _convert_history_to_messages）
            num_to_id: {整数编号 -> 原始真实id}，供筛选回查
        """
        rendered: List[HistoryItem] = []
        num_to_id: Dict[int, str] = {}

        for idx, item in enumerate(history, start=1):
            real_id = item.get("id")
            if real_id is None:
                # 理论上 HistoryItem 必有 id；缺失则跳过，避免污染映射
                print("ERROR: HistoryItem no ID!!!")
                continue

            num_to_id[idx] = real_id

            new_item = item.copy()
            content = new_item.get("content")
            if content is None:
                content = new_item.get("summary", "")
            new_item["content"] = f"[{idx}] {content}"
            rendered.append(new_item)

        return rendered, num_to_id

    @staticmethod
    def _normalize_relevant_history(raw: Any) -> List[int]:
        """
        解析并校验 relevant_history 参数。

        期望输入: List[int]，如 [1, 2, 6]
        容忍输入:
            - None / "" / "[]"      → []
            - "1"                    → [1]
            - "[1,2,6]"              → [1, 2, 6]
            - ["1", "2"]             → [1, 2]
            - 1 或 1.0               → [1]

        返回: List[int]，元素为非负整数，去重，保持原顺序

        失败: raise InvalidParamError
        """
        # 1. None / 空
        if raw is None:
            return []

        # 2. 字符串：尝试当 JSON 解析
        if isinstance(raw, str):
            s = raw.strip()
            if not s or s == "[]":
                return []
            if s.startswith("["):
                try:
                    raw = json.loads(s)
                except json.JSONDecodeError as e:
                    raise ValueError(
                        f"relevant_history 不是合法 JSON 数组: {raw!r}"
                    ) from e
            else:
                raw = [s]  # 单个 "1" 当作 [1]

        # 3. 非列表（单个值）包成列表
        if not isinstance(raw, (list, tuple)):
            raw = [raw]

        # 4. 逐项转 int
        result: List[int] = []
        seen: set = set()
        for x in raw:
            # bool 是 int 子类，必须显式排除（True/False 不是编号）
            if isinstance(x, bool):
                raise ValueError(f"relevant_history 含非法项: {x!r}")

            if isinstance(x, int):
                n = x
            elif isinstance(x, float):
                if not x.is_integer():
                    raise ValueError(f"relevant_history 含非整数: {x!r}")
                n = int(x)
            elif isinstance(x, str):
                s = x.strip()
                if not s.lstrip("-").isdigit():
                    raise ValueError(
                        f"relevant_history 含非数字字符串: {x!r}"
                    )
                n = int(s)
            else:
                raise ValueError(
                    f"relevant_history 含不支持的类型: {type(x).__name__}"
                )

            if n < 0:
                raise ValueError(f"relevant_history 含负数: {n}")

            if n not in seen:
                seen.add(n)
                result.append(n)

        return result
    # ── Executor Loop ──
    def _executor_loop(
            self,
            cur_task: str,
            indicators: str,
            depth: int,
            func_tools: Optional[list[dict]],
            full_history: list[HistoryItem],
            memory_space,
            stop_signal: dict,
            stream_callback=None,
    ) -> tuple[bool, HistoryItem]:
        import copy
        import traceback

        # ========== 入口防御：修复 full_history ==========
        working_history: list[HistoryItem] = []
        for i, item in enumerate(full_history):
            if isinstance(item, dict):
                item.setdefault("role", "assistant")
                if "content" not in item:
                    item["content"] = item.get("summary", str(item))
                working_history.append(item)
            else:
                text = item if isinstance(item, str) else str(item)
                self.logger.warning(
                    f"full_history[{i}] 类型异常({type(item)})，自动包装为 HistoryItem: {text[:200]}"
                )
                working_history.append({
                    "id": gen_memory_id(),
                    "source": "runtime",
                    "role": "assistant",
                    "summary": text[:500],
                    "content": text,
                    "is_deliverable": True,
                    "tool_calls": None,
                    "tool_call_id": None,
                })

        iteration = 0
        global_artifacts: list = []

        # ========== 本层历史：pure + numbered 双写 ==========
        # 编号生命周期仅在本函数内：
        #   - exec_pure：content 为明文
        #   - exec_numbered：content 为 render_with_refs(明文, idx)，与 exec_pure 严格一一对应
        #   - exec_next_idx：下一个待分配编号
        #   - messages 与压缩校验都用 exec_numbered，保证两处编号来自同一物理来源
        #   - 追加 item 一律通过 append_exec_item，禁止直接 append 到任一 list
        exec_pure: list[HistoryItem] = []
        exec_numbered: list[HistoryItem] = []
        exec_next_idx: int = 1

        # ========== 内部 helper ==========
        def make_item(msg: str) -> HistoryItem:
            return {
                "id": gen_memory_id(),
                "source": "runtime",
                "role": "assistant",
                "summary": msg,
                "content": msg,
                "is_deliverable": True,
                "tool_calls": None,
                "tool_call_id": None,
            }

        def append_exec_item(pure_item: HistoryItem) -> None:
            """
            同步追加到 exec_pure 和 exec_numbered。
            - exec_pure 存明文
            - exec_numbered 存 render_with_refs(明文, exec_next_idx)
            - exec_next_idx 自增
            """
            nonlocal exec_next_idx
            content = pure_item.get("content") or pure_item.get("summary") or ""
            numbered_item = pure_item.copy()
            numbered_item["content"] = self.render_with_refs(content, exec_next_idx)
            exec_pure.append(pure_item)
            exec_numbered.append(numbered_item)
            exec_next_idx += 1

        def rebuild_exec_numbered(pure_list: list[HistoryItem]) -> None:
            """
            用 pure_list 重建 exec_pure / exec_numbered / exec_next_idx。
            用于压缩回填：压缩返回的 new_pure 是明文，需要重新编号。
            """
            nonlocal exec_pure, exec_numbered, exec_next_idx
            exec_pure = list(pure_list)
            exec_numbered = []
            for idx, item in enumerate(pure_list, start=1):
                numbered_item = item.copy()
                content = item.get("content") or item.get("summary") or ""
                numbered_item["content"] = self.render_with_refs(content, idx)
                exec_numbered.append(numbered_item)
            exec_next_idx = len(pure_list) + 1

        def append_error(msg: str) -> None:
            self.logger.error(msg=msg, persist=True)
            append_exec_item(make_item(msg))

        def emit(kind: str, msg: str) -> bool:
            if stream_callback is None:
                return False
            try:
                return bool(stream_callback(kind, msg, None))
            except Exception as e:
                self.logger.warning(f"流回调异常: {e}")
                return False

        def estimate_tokens(text: str) -> int:
            if not text:
                return 0
            chinese = sum(1 for ch in text if '\u4e00' <= ch <= '\u9fff')
            return math.ceil(((chinese / 1.5) + ((len(text) - chinese) / 4)) * 1.1)

        def history_tokens(history: list) -> int:
            text = "\n".join((m.get("content") or m.get("summary") or "") for m in history)
            return estimate_tokens(text.strip())

        def artifacts_suffix() -> str:
            if not global_artifacts:
                return ""
            ret = f"\n\n[产物列表]: {json.dumps(global_artifacts, ensure_ascii=False)}"
            self.logger.info(ret)
            return ret

        # ========== 循环外取流程工具 ==========
        try:
            exec_flow_schemas = [TOOL_SCHEMAS[name] for name in EXECUTOR_TOOLS if name in TOOL_SCHEMAS]
        except Exception as e:
            error_msg = f"构造流程工具集失败: {e}"
            self.logger.error(msg=error_msg, persist=True)
            return False, make_item(error_msg)

        self.logger.info(msg=f"开始执行任务:'{cur_task}'.", persist=True)
        if emit("thinking", f"开始执行: {cur_task}\n"):
            return False, make_item("已终止")

        # ========== 预计算不变的部分 ==========
        try:
            historical_messages = working_history.copy()

            if isinstance(self.base_system_prompt, dict):
                self.logger.error("base_system_prompt 是字典！需要字符串！")
                self.base_system_prompt = str(self.base_system_prompt)

            cached_system_prompt = PROMPTS_SYSTEM["executor_loop"].format(
                base_system_prompts=self.base_system_prompt,
                default_workspace_dir=get_config("agent.root.default_workspace_dir") or "暂无",
            )
        except Exception as e:
            error_msg = f"初始化执行器上下文失败: {e}"
            self.logger.error(msg=error_msg, persist=True)
            self.logger.error(traceback.format_exc())
            return False, make_item(error_msg)

        TOKEN_THRESHOLD = get_config("agent.executor.history_compression_threshold_token") or 20000
        loop_cnt_max = get_config("agent.executor.max_tool_iterations") or 10
        loop_cnt: int = 0
        # ========== 主循环 ==========
        while iteration < self.max_retry_cnt and loop_cnt < loop_cnt_max + 1:
            loop_cnt += 1
            try:
                # ---- 1. 拉取业务 schema ----
                try:
                    if func_tools:
                        business_schemas = func_tools
                    else:
                        business_schemas = skill_manager.get_all_tool_descriptions()
                    if not business_schemas:
                        self.logger.info("没有加载任何业务工具！")
                except Exception as e:
                    iteration += 1
                    append_error(f"获取业务工具 schema 失败: {e}")
                    continue

                tool_schemas = exec_flow_schemas + business_schemas

                # ---- 2. 构造 messages（编号已物理落地，直接透传 exec_numbered） ----
                full_messages = self._build_executor_messages(
                    historical_messages, exec_numbered
                )
                user_prompt = PROMPTS_USER["executor_loop"].format(
                    cur_task=cur_task,
                    indicators=indicators,
                )

                # ---- 操作次数警告：黄色(1/2) / 红色(2/3) ----
                half_max = loop_cnt_max // 2
                two_thirds_max = (loop_cnt_max * 2) // 3

                if loop_cnt - 1 == half_max:
                    user_prompt += f"\n\n操作次数黄色警告!（当前操作次数: {loop_cnt}）"
                if loop_cnt - 1 == two_thirds_max:
                    user_prompt += f"\n\n操作次数红色警告!!（当前操作次数: {loop_cnt}）"

                msgs = (
                        [{"role": "system", "content": cached_system_prompt}]
                        + full_messages
                        + [{"role": "user", "content": user_prompt}]
                )

                # ---- 3. 压缩检查与执行 ----
                COMPRESSION_ENABLED = get_config("agent.executor.history_compression_enabled") or False
                exec_tokens = history_tokens(exec_pure)
                if COMPRESSION_ENABLED and exec_tokens > TOKEN_THRESHOLD and exec_pure:
                    self.logger.info(
                        f"[压缩触发] exec_tokens={exec_tokens} > {TOKEN_THRESHOLD}，"
                        f"历史 {len(exec_pure)} 条，"
                        f"编号 I1~I{len(exec_pure)}"
                    )
                    ok, new_pure, adds, err = self._compress_exec_history(
                        pure_history=exec_pure,  # 明文
                        numbered_history=exec_numbered,  # 带编号（与 messages 中物理内容一致）
                        base_messages=msgs,
                        stop_signal=stop_signal,
                        stream_callback=stream_callback,
                    )
                    if not ok:
                        msg = f"压缩失败: {err}"
                        self.logger.error(msg=msg, persist=True)
                        return False, make_item(msg)

                    # ---------- 压缩后回填：new_pure 是明文，重新编号 ----------
                    rebuild_exec_numbered(new_pure)

                    global_artifacts.extend(adds)
                    self.logger.info(
                        f"[压缩完成] 新历史 {len(exec_pure)} 条，"
                        f"新增产物 {len(adds)} 个，"
                        f"编号重置为 I1~I{len(exec_pure)}"
                    )

                    # 压缩后重建 messages
                    full_messages = self._build_executor_messages(
                        historical_messages, exec_numbered
                    )
                    msgs = (
                            [{"role": "system", "content": cached_system_prompt}]
                            + full_messages
                            + [{"role": "user", "content": user_prompt}]
                    )

                # ---- 4. LLM 工具调用 ----
                try:
                    name, args, err_msg = self._request_first_tool_call(
                        messages=msgs,
                        tools=tool_schemas,
                        depth=depth,
                        stream=self.stream,
                        stop_signal=stop_signal,
                        stream_callback=stream_callback,
                    )
                except Exception as e:
                    name, args, err_msg = None, None, f"LLM 请求异常: {e}"

                if err_msg:
                    iteration += 1
                    truncated = err_msg[:50] + ("..." if len(err_msg) > 50 else "")
                    append_error(f"异常: {truncated}...")
                    continue

                if name is None:
                    iteration += 1
                    append_error("LLM 未返回任何工具调用")
                    continue

                assert args is not None, "args is None"

                try:
                    args = self._normalize_tool_args(tool_name=name, args=args)
                except Exception as e:
                    iteration += 1
                    append_error(f"规范化工具参数失败: {e}, name={name}, args={args}")
                    continue

                # ================= 分支1：执行失败提交 =================
                if name == "execution_error_submit":
                    reason = args.get("reason", "未知失败原因")
                    if emit("thinking", "执行失败!\n"):
                        return False, make_item("已终止")
                    return False, make_item(f"执行失败: {reason}")

                # ================= 分支2：成果提交 =================
                if name == "execution_submit":
                    result = args.get("result", "")
                    if not result:
                        self.logger.warning(f"execution_submit 提交的内容为空，重试")
                        iteration += 1
                        continue

                    if emit("thinking", "执行完成\n"):
                        return False, make_item("用户强制终止!需退出!")
                    return True, make_item(result + artifacts_suffix())

                # ================= 分支3：业务功能性工具调用 =================
                args_tmp = args.copy()
                args_for_tool = args.copy()

                # 3.1 安全校验
                args_for_tool["session_id"] = self.session_id
                current_tc_id = gen_memory_id()
                tool_call_data = [{
                    "id": current_tc_id,
                    "function": {
                        "name": name,
                        "arguments": json.dumps(args_tmp, ensure_ascii=False),
                    },
                    "type": "function",
                }]

                try:
                    is_safe = self._verify_tool_call_safety(
                        tool_name=name,
                        tool_args=args_for_tool,
                        stop_signal=stop_signal,
                        stream_callback=stream_callback,
                    )
                except Exception as e:
                    iteration += 1
                    append_error(f"安全校验异常: {e}")
                    continue

                if not is_safe:
                    msg = f"非法操作!高安全风险!立刻停止任务!: {tool_call_data}"
                    self.logger.error(msg=msg, persist=True)
                    return False, make_item(msg)

                # 3.2 执行工具
                try:
                    stream_callback("thinking", f"toolcal[{name}][{args_for_tool}]\n", None)
                    skill_resp = skill_manager.execute(skill_name=name, **args_for_tool)
                    self.logger.info(f"toolcall resp:\n{str(skill_resp['data'])[:50]}")
                except Exception as e:
                    iteration += 1
                    append_error(f"工具执行异常: {e}, tool={name}, args={args_for_tool}, 禁用此类命令!")
                    continue

                if skill_resp["success"] and skill_resp["data"]:
                    if len(skill_resp["data"]) > get_config("agent.defaults.context_max_length") / 2:
                        skill_resp["success"] = False
                        skill_resp["error_message"] = "返回内容过长!请尝试更细粒度的请求!"

                if not skill_resp["success"]:
                    iteration += 1
                    append_error(
                        f"工具调用异常: {skill_resp['error_message']}\n"
                        f"error tool name: {name}\nargs: {args_for_tool},\n禁用此类命令!"
                    )
                    continue

                # 3.3 记录 assistant + tool 消息（通过 append_exec_item 同步双写）
                append_exec_item({
                    "id": gen_memory_id(),
                    "source": "runtime",
                    "role": "assistant",
                    "summary": f"发起工具调用：{name}，参数：{args_tmp}",
                    "content": f"发起工具调用：{name}，参数：{args_tmp}",
                    "is_deliverable": True,
                    "tool_calls": tool_call_data,
                    "tool_call_id": None,
                })
                append_exec_item({
                    "id": gen_memory_id(),
                    "source": "runtime",
                    "role": "tool",
                    "summary": f"已完成: {skill_resp['data']}",
                    "content": f"已完成: {skill_resp['data']}",
                    "is_deliverable": True,
                    "tool_calls": None,
                    "tool_call_id": current_tc_id,
                })

                self.logger.info(
                    msg=f"[tool调用]: {self._format_tool_call_log(tool_call_data)}",
                    persist=True,
                )
                continue

            except Exception as e:
                iteration += 1
                error_msg = f"执行循环发生未捕获异常: {e}"
                self.logger.error(msg=error_msg, persist=True)
                self.logger.error(traceback.format_exc())
                append_error(error_msg)
                continue

        # ========== 迭代超限兜底 ==========
        msg = f"执行异常，超过最大迭代次数"
        self.logger.error(msg=msg, persist=True)
        return False, make_item(msg)

    # ── Worker 循环 ──
    def _worker_loop(
            self,
            realtask: str,
            main_task: str,
            main_task_id: int,
            indicators: str,
            task_plan: List[Dict],
            history: List[HistoryItem],
            stop_signal: Optional[Dict],
            uplevel_task_plan_num: int,
            memory_space,
            depth: int,
            func_tools: Optional[List[Dict]] = None,
            stream_callback=None
    ) -> tuple[bool, HistoryItem]:
        """
        执行任务流，所有子任务完成后进行整体校验，校验失败时重试整个任务流。
        内部任务执行逻辑与原版完全一致。
        """
        assert stop_signal is not None, "stop_signal 不能为None"

        def _format_for_log(data, max_len=500):
            """格式化数据用于日志输出，控制长度"""
            if isinstance(data, (list, dict)):
                try:
                    text = json.dumps(data, ensure_ascii=False, indent=2, default=str)
                except:
                    text = str(data)
            else:
                text = str(data)
            if len(text) > max_len:
                text = text[:max_len] + "...(截断)"
            return text

        self.logger.info(msg=f"**开始分步任务**", persist=True)
        self.logger.info(msg=f"主任务：{main_task}", persist=True)
        self.logger.info(msg=f"验收指标：\n{indicators}", persist=True)
        self.logger.info(msg=f"本层任务流：\n{_format_for_log(task_plan)}", persist=True)
        self.logger.info(msg=f"当前层级深度：{depth}", persist=True)
        self.logger.info(msg=f"**************", persist=True)

        task_list_id = self.assign_task_ids(task_plan)
        max_error_retry_cnt = get_config("agent.planner.max_error_retry_cnt") or 3

        # 错误历史在 loop 级别定义，跨重试累加
        error_history: List[HistoryItem] = []

        for attempt in range(max_error_retry_cnt):
            # 重置运行时状态
            task_ptr = 0
            replan_count = 0
            executor_fail_count = 0
            max_fail_per_task = 3
            tmp_task_plan_completed_cnt = 0
            tmp_task_plan_total = uplevel_task_plan_num + len(task_plan) - (1 if uplevel_task_plan_num > 0 else 0)

            # 每次重试重置 curlevel_entries
            curlevel_entries: List[HistoryItem] = []

            # 错误上下文（用于提示 LLM，但不直接合并到 curlevel_entries）
            error_context = error_history.copy() if error_history else []

            # 主执行循环
            while True:
                if task_ptr < len(task_plan):
                    cur_task_desc = task_plan[task_ptr].get("description", task_plan[task_ptr].get("id", "无任务描述"))
                else:
                    break

                available_tools = list(WORKER_TOOLS)

                # 临时合并历史：history + error_context + curlevel_entries
                full_history = history + error_context + curlevel_entries
                temp_history = []
                for item in full_history:
                    new_item = item.copy()
                    content = new_item.get("content")
                    if content is None:
                        content = new_item.get("summary", "")
                    new_item["content"] = f"[ID: {new_item['id']}] {content}"
                    temp_history.append(new_item)
                historical_messages = self._convert_history_to_messages(temp_history)

                system_prompt = PROMPTS_SYSTEM["worker_loop"].format(base_system_prompts=self.base_system_prompt)
                user_prompt = PROMPTS_USER["worker_loop"].format(
                    main_task=main_task,
                    task_plan=task_plan,
                    cur_task=cur_task_desc,
                )
                msgs = [{"role": "system", "content": system_prompt}] + historical_messages + [
                    {"role": "user", "content": user_prompt}]

                tools = [TOOL_SCHEMAS[t] for t in available_tools]

                # 进度回调
                if stream_callback:
                    progress = tmp_task_plan_completed_cnt / tmp_task_plan_total if tmp_task_plan_total > 0 else 0
                    if stream_callback("thinking", f"当前任务:{cur_task_desc}...\n", progress):
                        abort_item: HistoryItem = {
                            "id": gen_memory_id(),
                            "source": "runtime",
                            "role": "assistant",
                            "summary": "已终止",
                            "content": "已终止",
                            "is_deliverable": True,
                            "tool_calls": None,
                            "tool_call_id": None
                        }
                        return False, abort_item

                self.logger.info(msg=f"当前任务:{cur_task_desc}", persist=True)
                tree_state = json.dumps({
                    "depth": depth,
                    "cur_id": task_list_id[task_ptr],
                    "parent_id": main_task_id,
                    "cur_task": f"{cur_task_desc}",
                    "parent_task": f"{realtask}",
                    "task_list": task_plan,
                    "task_list_id": task_list_id,
                    "msg_chunk": ""
                })
                self.logger.info(f"tree_state: {tree_state}")
                if stream_callback:
                    stream_callback("tree", tree_state, None)

                # 决策调用
                name, args, err_msg = self._request_first_tool_call(
                    messages=msgs,
                    tools=tools,
                    depth=depth,
                    stream=self.stream,
                    stop_signal=stop_signal,
                    stream_callback=stream_callback
                )

                if err_msg:
                    error_history.append({
                        "id": gen_memory_id(),
                        "source": "runtime",
                        "role": "assistant",
                        "summary": f"异常工具调用: {err_msg}",
                        "content": f"异常工具调用: {err_msg}",
                        "is_deliverable": False,
                        "tool_calls": None,
                        "tool_call_id": None
                    })
                    self.logger.error(msg=f"异常工具调用: {err_msg}", persist=True)
                    continue

                assert name is not None and args is not None, "name and args cannot be None"
                args = self._normalize_tool_args(tool_name=name, args=args)

                # 分支处理
                if name == "replan_task":
                    replan_count += 1
                    if replan_count > self.max_replan_limit:
                        fail_item: HistoryItem = {
                            "id": gen_memory_id(),
                            "source": "runtime",
                            "role": "assistant",
                            "summary": f"重规划次数超限(上限{self.max_replan_limit})，任务终止",
                            "content": f"重规划次数超限(上限{self.max_replan_limit})，任务终止",
                            "is_deliverable": True,
                            "tool_calls": None,
                            "tool_call_id": None
                        }
                        return False, fail_item
                    #replan_reason = args.get("reason", "未知原因")
                    new_indicators = args.get("indicators", "")
                    task_plan_new = args.get("task_plan", [])

                    curlevel_entries.append({
                        "id": gen_memory_id(),
                        "source": "runtime",
                        "role": "user",
                        "summary": f"触发重规划",
                        "content": f"触发重规划，指标更新为{new_indicators}.新任务流:\n{task_plan_new}",
                        "is_deliverable": False,
                        "tool_calls": None,
                        "tool_call_id": None
                    })
                    indicators = new_indicators
                    task_plan = task_plan_new
                    task_ptr = 0
                    executor_fail_count = 0
                    tmp_task_plan_total = uplevel_task_plan_num + len(task_plan) - (
                        1 if uplevel_task_plan_num > 0 else 0)
                    tmp_task_plan_completed_cnt = 0

                    self.logger.info(msg=f"**任务流重规划**", persist=True)
                    #self.logger.info(msg=f"理由：{replan_reason}", persist=True)
                    self.logger.info(msg=f"主任务：{main_task}", persist=True)
                    self.logger.info(msg=f"新验收指标：\n{new_indicators}", persist=True)
                    self.logger.info(msg=f"新任务流：\n{_format_for_log(task_plan_new)}", persist=True)
                    self.logger.info(msg=f"**************", persist=True)
                    continue

                elif name == "work_fail":
                    fail_reason = args.get("reason", "未知原因，本级任务无法继续执行")
                    fail_item: HistoryItem = {
                        "id": gen_memory_id(),
                        "source": "runtime",
                        "role": "assistant",
                        "summary": f"Worker宣告任务失败：{fail_reason}",
                        "content": f"Worker宣告任务失败：{fail_reason}",
                        "is_deliverable": True,
                        "tool_calls": None,
                        "tool_call_id": None
                    }
                    self.logger.error(msg=f"任务失败:{fail_reason}", persist=True)
                    return False, fail_item

                elif name == "need_break_down":
                    sub_history = copy.deepcopy(history + error_context + curlevel_entries)
                    self.logger.info(msg=f"触发任务拆解", persist=True)
                    success, new_history = self.execute_subtask(
                        task=cur_task_desc,
                        task_id=task_list_id[task_ptr],
                        parent_uplevel=sub_history,
                        depth=depth,
                        stop_signal=stop_signal,
                        uplevel_task_plan_num=uplevel_task_plan_num + len(task_plan),
                        tool_schema_list=func_tools,
                        stream_callback=stream_callback,
                        memory_space=memory_space,
                    )

                    if not success:
                        error_history.append({
                            "id": gen_memory_id(),
                            "source": "runtime",
                            "role": "assistant",
                            "summary": f"任务'{cur_task_desc}'拆解执行失败: {new_history.get('content', new_history.get('summary', ''))}",
                            "content": f"任务'{cur_task_desc}'拆解执行失败: {new_history.get('content', new_history.get('summary', ''))}",
                            "is_deliverable": False,
                            "tool_calls": None,
                            "tool_call_id": None
                        })
                        self.logger.error(
                            msg=f"任务'{cur_task_desc}'拆解执行失败: {new_history.get('content', new_history.get('summary', ''))}",
                            persist=True)
                        continue

                    curlevel_entries.append(new_history)
                    task_ptr += 1
                    executor_fail_count = 0
                    self.logger.info(msg=f"任务'{cur_task_desc}'完成.", persist=True)
                    continue

                elif name == "start_executor":
                    subtask_ind = args.get("indicators", "")
                    cur_type = task_plan[task_ptr].get("output_type", "") if task_ptr < len(task_plan) else ""
                    is_deliv = "交付" in cur_type
                    remaining_tasks = task_plan[task_ptr + 1:] if task_ptr + 1 < len(task_plan) else []
                    incomplete_task_content = "\n".join([
                        f"- {t.get('id', 'N/A')}: {t.get('description', '无描述')} (产出类型: {t.get('output_type', '未知')})"
                        for t in remaining_tasks
                    ]) if remaining_tasks else "无未完成任务"

                    incomplete_task: HistoryItem = {
                        "id": gen_memory_id(),
                        "source": "runtime",
                        "role": "assistant",
                        "summary": f"未完成的任务列表: {incomplete_task_content}",
                        "content": f"未完成的任务列表: {incomplete_task_content}",
                        "is_deliverable": False,
                        "tool_calls": None,
                        "tool_call_id": None
                    }

                    executor_history = history + error_context + curlevel_entries + [incomplete_task]

                    success, new_history = self._executor_loop(
                        cur_task=cur_task_desc,
                        indicators=subtask_ind,
                        depth=depth,
                        func_tools=func_tools,
                        stop_signal=stop_signal,
                        stream_callback=stream_callback,
                        full_history=executor_history,
                        memory_space=memory_space
                    )
                    new_history["is_deliverable"] = is_deliv

                    if success:
                        curlevel_entries.append(new_history)
                        task_ptr += 1
                        tmp_task_plan_completed_cnt += 1
                        executor_fail_count = 0
                        if stream_callback:
                            progress = tmp_task_plan_completed_cnt / tmp_task_plan_total if tmp_task_plan_total > 0 else 0
                            if stream_callback("thinking", f"完成任务:{cur_task_desc}\n", progress):
                                abort_item: HistoryItem = {
                                    "id": gen_memory_id(),
                                    "source": "runtime",
                                    "role": "assistant",
                                    "summary": "已终止",
                                    "content": "已终止",
                                    "is_deliverable": True,
                                    "tool_calls": None,
                                    "tool_call_id": None
                                }
                                return False, abort_item
                        self.logger.info(msg=f"任务'{cur_task_desc}'执行成功.\n 输出: {new_history['content']}",
                                         persist=True)
                    else:
                        executor_fail_count += 1
                        error_history.append({
                            "id": gen_memory_id(),
                            "source": "runtime",
                            "role": "assistant",
                            "summary": f"任务'{cur_task_desc}'执行失败: {new_history.get('content', new_history.get('summary', ''))}",
                            "content": f"任务'{cur_task_desc}'执行失败: {new_history.get('content', new_history.get('summary', ''))}",
                            "is_deliverable": False,
                            "tool_calls": None,
                            "tool_call_id": None
                        })
                        self.logger.error(
                            msg=f"任务'{cur_task_desc}'执行失败:{new_history.get('content', new_history.get('summary', ''))}.",
                            persist=True)
                        if executor_fail_count >= max_fail_per_task:
                            fail_item: HistoryItem = {
                                "id": gen_memory_id(),
                                "source": "runtime",
                                "role": "assistant",
                                "summary": f"[深度{depth}] 当前任务执行失败次数达到上限，任务失败",
                                "content": f"[深度{depth}] 当前任务执行失败次数达到上限，任务失败",
                                "is_deliverable": True,
                                "tool_calls": None,
                                "tool_call_id": None
                            }
                            self.logger.error(msg=f"[深度{depth}] 当前任务执行失败次数达到上限，任务失败", persist=True)
                            return False, fail_item
                    continue

                else:
                    error_history.append({
                        "id": gen_memory_id(),
                        "source": "runtime",
                        "role": "assistant",
                        "summary": f"未知工具调用: {name}",
                        "content": f"未知工具调用: {name}",
                        "is_deliverable": False,
                        "tool_calls": None,
                        "tool_call_id": None
                    })
                    self.logger.error(msg=f"未知工具调用: {name}", persist=True)
                    continue

            # 所有子任务执行完毕，进行整体校验
            # 直接传入完整的 curlevel_entries，不需要合并
            success, reason, final_resp = self._validate_task(
                task_desc=main_task,
                indicators=indicators,
                result_item=None,  # 不再使用
                full_history=curlevel_entries,  # 传入完整层级历史
                depth=depth,
                stop_signal=stop_signal,
                stream_callback=stream_callback
            )

            if success:
                # 构建返回的 HistoryItem
                merged:HistoryItem = {
                    "id": gen_memory_id(),
                    "source": "runtime",
                    "role": "assistant",
                    "summary": f"校验通过: {reason}",
                    "content": final_resp,
                    "is_deliverable": True,
                    "tool_calls": None,
                    "tool_call_id": None
                }
                self._task_plan_completed_cnt = tmp_task_plan_completed_cnt
                self.logger.info(msg=f"验收通过:\n{final_resp}", persist=True)
                return True, merged
            else:
                error_history.append({
                    "id": gen_memory_id(),
                    "source": "runtime",
                    "role": "assistant",
                    "summary": f"校验失败: {reason}",
                    "content": f"校验失败: {reason}",
                    "is_deliverable": False,
                    "tool_calls": None,
                    "tool_call_id": None
                })
                if stream_callback:
                    stream_callback("thinking",
                                    f"本轮校验失败: {reason}，准备重试 ({attempt + 1}/{max_error_retry_cnt})\n",
                                    None)
                self.logger.error(msg=f"验收不通过:\n{reason}", persist=True)
                continue

        # 所有尝试均失败
        fail_item: HistoryItem = {
            "id": gen_memory_id(),
            "source": "runtime",
            "role": "assistant",
            "summary": f"重试次数用尽，停止执行",
            "content": f"重试次数用尽，停止执行",
            "is_deliverable": True,
            "tool_calls": None,
            "tool_call_id": None
        }
        self.logger.info(msg=f"重试次数用尽，停止执行", persist=True)
        return False, fail_item

    # ── 递归子任务 ──
    def execute_subtask(
            self,
            task: str,
            task_id: int,
            parent_uplevel: list[HistoryItem],
            depth: int,
            stop_signal: dict,
            uplevel_task_plan_num: int,
            tool_schema_list: Optional[list[dict]],
            stream_callback=None,
            memory_space=None
    ) -> tuple[bool, HistoryItem]:
        """
        执行子任务（或根任务，当 depth=0 时）

        Args:
            task: 任务描述
            parent_uplevel: 父级历史（根任务时为 memory 历史）
            depth: 当前深度（0 表示根任务）
            stop_signal: 中断信号
            uplevel_task_plan_num: 上层任务计划数（用于进度计算）
            tool_name_list:上层筛选后的tool列表。todo应用。
            func_tools: 预筛选的工具列表（仅用于执行器，不用于 Master 决策）
            stream_callback: 流式回调
            memory_space: 记忆空间

        Returns:
            (success, HistoryItem)
        """
        if depth > self.max_depth:
            history_item: HistoryItem = {
                "id": gen_memory_id(),
                "source": "runtime",
                "summary": f"超过最大深度",
                "content": f"超过最大深度, 需立刻终止任务，不得继续",
                "is_deliverable": True,
                "role": "assistant",
                "tool_call_id": None,
                "tool_calls": None
            }
            return False, history_item

        # 局部上下文初始化
        sub_uplevel_history = parent_uplevel.copy()
        failure_reasons = []  # 记录失败原因，用于上下文
        max_error_retry_cnt = get_config("agent.planner.max_error_retry_cnt")

        for attempt in range(max_error_retry_cnt):
            # 若之前有失败原因，将其注入上下文
            local_context = sub_uplevel_history.copy()
            if failure_reasons:
                for reason in failure_reasons:
                    local_context.append({
                        "id": gen_memory_id(),
                        "source": "runtime",
                        "role": "assistant",
                        "summary": f"历史失败说明: {reason}",
                        "content": f"历史失败说明: {reason}",
                        "is_deliverable": True,
                        "tool_calls": None,
                        "tool_call_id": None
                    })

            system_prompt = PROMPTS_SYSTEM["master_entry"].format(
                base_system_prompts=self.base_system_prompt,
                all_tool_info=skill_manager.get_all_tool_info()#使用全量tool用于筛选，不复用父层级剥离后的内容
            )
            user_prompt = PROMPTS_USER["master_entry"].format(main_task=task)

            msgs = [{"role": "system", "content": system_prompt}]

            temp_history, num_to_id = self._render_history_with_int_ids(local_context)

            history_messages = self._convert_history_to_messages(temp_history)
            msgs.extend(history_messages)
            msgs.append({"role": "user", "content": user_prompt})

            master_flow_schemas = [TOOL_SCHEMAS[name] for name in MASTER_TOOLS if name in TOOL_SCHEMAS]
            tools = master_flow_schemas

            name, args, err_msg = self._request_first_tool_call(
                messages=msgs,
                tools=tools,
                stream=self.stream,
                stop_signal=stop_signal,
                depth=depth,
                stream_callback=stream_callback
            )

            # 失败场景1: LLM 决策失败 - 不加历史，重试
            if err_msg:
                #模型能力有问题
                failure_reasons.append(f"工具调用非法:{err_msg}.")
                self.logger.error(msg=f"工具调用非法:{err_msg}.", persist=True)
                continue

            # 失败场景2: 工具合法性校验失败 - 不加历史，重试
            if name not in MASTER_TOOLS:
                #非法调用，工具能力有问题
                failure_reasons.append(f"在本轮调用了非法工具:{name}.")
                self.logger.error(msg=f"在本轮调用了非法工具:{name}.", persist=True)
                continue
            assert name is not None
            args = self._normalize_tool_args(tool_name=name, args=args)
            # ========== 分支处理 ==========
            if name == "start_executor_simple":
                self.logger.info(msg=f"单步任务", persist=True)
                main_task = args.get("main_task", task)
                simple_indicators = args.get("indicators", "")
                # 执行简单任务
                success, exec_result = self._executor_loop(
                    cur_task=main_task,
                    indicators=simple_indicators,
                    depth=depth,
                    func_tools=tool_schema_list,
                    full_history=local_context,
                    memory_space=memory_space,
                    stop_signal=stop_signal,
                    stream_callback=stream_callback
                )
                content = exec_result.get("content", "执行失败")
                if not success:
                    history_item: HistoryItem = {
                        "id": gen_memory_id(),
                        "source": "runtime",
                        "summary": f"{content}",
                        "content": f"{content}",
                        "is_deliverable": True,
                        "role": "assistant",
                        "tool_call_id": None,
                        "tool_calls": None
                    }
                    self.logger.info(msg=f"单步任务执行失败: {content}.", persist=True)
                    return False, history_item
                self.logger.info(msg=f"单步任务执行完成: {content}.", persist=True)
                # 校验交付物
                validate_success, reason, final_resp = self._validate_task(
                    task_desc=main_task,
                    indicators=simple_indicators,
                    result_item=exec_result,
                    depth=depth,
                    stop_signal=stop_signal,
                    stream_callback=stream_callback
                )

                # 失败场景4: 校验失败 - 加历史，重试
                if not validate_success:
                    failure_reasons.append(reason)
                    self.logger.info(msg=f"单步任务验收失败: {reason}.", persist=True)
                    continue

                exec_result["content"] = final_resp
                exec_result["summary"] = f"校验通过: {reason}\n" + exec_result["summary"]
                self.logger.info(msg=f"单步任务验收通过: {final_resp}.", persist=True)
                return True, exec_result

            elif name == "plan_task":
                #reason = args.get("reason", [])
                task_plan = args.get("task_plan", [])
                indicators = args.get("indicators", "")
                refined_main_task = args.get("main_task", task) or task
                # 工具筛选（入口和递归都执行）
                relevant_tools = args.get("relevant_tools") or []
                filtered_func_tools, tool_err = self._filter_available_function_tools(relevant_tools)
                if tool_err:
                    self.logger.warning(
                        msg=f"relevant_tools 校验失败，退化为全量工具: {tool_err}",
                        persist=True
                    )
                relevant_history_id_int = args.get("relevant_history", [])

                try:
                    relevant_history_id_int = self._normalize_relevant_history(relevant_history_id_int)
                except ValueError as e:
                    self.logger.error(f"relevant_history_id_int invalid1!: {e}")
                    relevant_history_id_int = None
                except Exception as e:  # ← 兜底所有其他普通异常
                    self.logger.error(f"relevant_history_id_int invalid2!: {e}")
                    relevant_history_id_int = None

                if relevant_history_id_int:
                    # 有编号映射的真实 id 集合
                    mapped_ids = set(num_to_id.values())

                    selected_ids = {
                        num_to_id[n]
                        for n in relevant_history_id_int
                        if n in num_to_id
                    }

                    # 有映射的：按 selected_ids 淘汰；无映射的：默认保留
                    worker_history = [
                        item for item in local_context
                        if item.get("id") not in mapped_ids or item.get("id") in selected_ids
                    ]
                else:
                    worker_history = local_context.copy()
                # 启动 Worker 执行任务流
                success, new_history = self._worker_loop(
                    realtask=task,
                    main_task=refined_main_task,
                    main_task_id=task_id,
                    indicators=indicators,
                    task_plan=task_plan,
                    uplevel_task_plan_num=uplevel_task_plan_num,
                    history=worker_history,
                    stop_signal=stop_signal,
                    stream_callback=stream_callback,
                    memory_space=memory_space,
                    depth=depth+1,
                    func_tools=filtered_func_tools
                )

                # 失败场景6: Worker 执行失败 - 加历史，重试
                if not success:
                    content = new_history.get("content", "Worker执行失败")
                    failure_reasons.append(content)
                    continue
                return True, new_history

            elif name == "tool_for_chat_resp":
                response = args.get("response", "无回复")
                resp_item: HistoryItem = {
                    "id": gen_memory_id(),
                    "source": "runtime",
                    "summary": f"{response}",
                    "content": f"{response}",
                    "is_deliverable": True,
                    "role": "assistant",
                    "tool_call_id": None,
                    "tool_calls": None
                }
                return True, resp_item
            else:
                #非法调用，工具能力有问题
                failure_reasons.append(f"调用了非法工具:{name}! 请重新决策.")
                self.logger.error(msg=f"在本轮调用了非法工具:{name}.", persist=True)
                continue

        # 所有尝试失败
        history_item: HistoryItem = {
            "id": gen_memory_id(),
            "source": "runtime",
            "summary": f"任务失败，重试次数用尽",
            "content": f"任务失败，重试次数用尽",
            "is_deliverable": True,
            "role": "assistant",
            "tool_call_id": None,
            "tool_calls": None
        }
        self.logger.error(msg=f"任务失败，重试次数用尽", persist=True)
        return False, history_item

    def _validate_task(
            self,
            task_desc: str,
            indicators: str,
            result_item: HistoryItem,
            depth: int,
            stop_signal: dict,
            stream_callback=None,
            full_history: List[HistoryItem] = None  # 新增参数
    ) -> tuple[bool, str, str]:
        """调用 LLM 使用 work_verify_submit 工具校验交付物，返回 (success, reason, finalResp)"""
        temp_history = []

        # 如果传入了 full_history，使用完整历史
        if full_history:
            for item in full_history:
                new_item = item.copy()
                content = new_item.get("content")
                if content is None:
                    content = new_item.get("summary", "")
                new_item["content"] = f"[ID: {new_item['id']}] {content}"
                temp_history.append(new_item)
        else:
            # 兼容旧调用方式：只校验 result_item
            item_copy = result_item.copy()
            content = item_copy.get("content")
            if content is None:
                content = item_copy.get("summary", "")
            item_copy["content"] = f"[交付物] {content}"
            temp_history.append(item_copy)

        historical_messages = self._convert_history_to_messages(temp_history)

        user_prompt = PROMPTS_USER["worker_verify"].format(
            main_task=task_desc,
            indicators=json.dumps(indicators, ensure_ascii=False)
        )
        msgs = historical_messages + [{"role": "user", "content": user_prompt}]

        verify_tools = [TOOL_SCHEMAS["work_verify_submit"]]

        if stream_callback("thinking", "验收结果...\n", None):
            return False, f"已终止", f"已终止"

        name, args, err_msg = self._request_first_tool_call(
            messages=msgs,
            tools=verify_tools,
            depth=depth,
            stream=self.stream,
            stop_signal=stop_signal,
            stream_callback=stream_callback
        )

        if err_msg or name != "work_verify_submit":
            return False, f"校验流程异常: {err_msg or '非法工具调用'}", ""

        args = self._normalize_tool_args(tool_name=name, args=args or {})
        success = bool(args.get("success", False))
        reason = str(args.get("reason", ""))
        final_resp = str(args.get("finalResp", ""))
        stream_callback("thinking", "验收完成\n", None)
        return success, reason, final_resp

    def _compress_exec_history(
            self,
            pure_history: list[HistoryItem],
            numbered_history: list[HistoryItem],
            base_messages: list[dict],
            stop_signal: dict,
            stream_callback: Optional[StreamCallback] = None,
    ) -> tuple[bool, Optional[list[HistoryItem]], Optional[list[dict]], str]:
        """
        独立的历史压缩方法。

        Returns:
            (success, new_pure_history, artifacts_to_add, error)
        """
        MAX_ROUNDS = 5
        review_enabled = get_config("agent.executor.compress_review_enabled") or False

        compress_instruction = {
            "role": "user",
            "content": PROMPTS_USER["compress_history_initial"],
        }

        messages = list(base_messages) + [compress_instruction]
        tools = [TOOL_SCHEMAS["compress_history"]]
        state = "compress"

        compressed_pure: Optional[list[HistoryItem]] = None
        compressed_numbered: Optional[list[dict]] = None
        temp_artifacts: list[dict] = []
        last_error = ""
        success = False

        # ============ 入口日志 ============
        origin_tokens = self._history_tokens_simple(pure_history)
        self.logger.info(
            f"[压缩] ▶ 开始压缩: pure_history={len(pure_history)} 条 / "
            f"{origin_tokens} tokens, review_enabled={review_enabled}, "
            f"MAX_ROUNDS={MAX_ROUNDS}"
        )

        for _round in range(MAX_ROUNDS):
            # ---------- 发送前：紧凑摘要，不再逐条 dump 全文 ----------
            total_chars = sum(len(m.get("content") or "") for m in messages)
            self.logger.info(
                f"[压缩] ── 第 {_round + 1}/{MAX_ROUNDS} 轮, state={state}, "
                f"msgs={len(messages)} 条, total_chars={total_chars}"
            )

            try:
                name, args, err = self._request_first_tool_call(
                    messages=messages,
                    tools=tools,
                    depth=-1,
                    stream=self.stream,
                    stop_signal=stop_signal,
                    stream_callback=stream_callback,
                )
            except Exception as e:
                last_error = f"LLM调用异常: {e}"
                self.logger.warning(f"[压缩] {last_error}，原样重试")
                continue

            # ---------- 收到响应：紧凑摘要 + ops 明细（保留供肉眼确认压缩质量） ----------
            if name == "compress_history" and isinstance(args, dict):
                ops_dbg = args.get("ops") or []
                self.logger.info(
                    f"[压缩] ← 收到: state={state}, tool=compress_history, "
                    f"ops={len(ops_dbg)} 条"
                )
                for k, op in enumerate(ops_dbg):
                    self.logger.info(f"[压缩·ops]   [{k}] {op!r}")
            elif name == "compress_verdict" and isinstance(args, dict):
                self.logger.info(
                    f"[压缩] ← 收到: state={state}, tool=compress_verdict, "
                    f"accept={args.get('accept')!r}"
                )
            else:
                self.logger.info(
                    f"[压缩] ← 收到: state={state}, tool_name={name!r}, err={err!r}"
                )

            if err:
                last_error = f"LLM异常: {err}"
                self.logger.warning(f"[压缩] {last_error}，原样重试")
                continue

            # ============ 首压 / 重压 ============
            if state == "compress":
                if name != "compress_history":
                    last_error = f"非预期工具: {name}"
                    self.logger.warning(f"[压缩] {last_error}，原样重试")
                    continue

                ops = args.get("ops") or []
                if not ops:
                    last_error = "ops 为空"
                    self.logger.warning(f"[压缩] {last_error}，原样重试")
                    continue

                self.logger.info(f"[压缩] 收到 {len(ops)} 条 ops，开始解析")

                parsed, parse_err = self._parse_ops(ops)
                if parse_err:
                    last_error = parse_err
                    self.logger.warning(f"[压缩] 解析失败: {parse_err}，原样重试")
                    messages = messages + [{
                        "role": "user",
                        "content": (
                            f"上一轮 ops 解析失败：{parse_err}。\n"
                            f"请检查每条 op 的格式，必须是以下之一：\n"
                            f"  I{{n}}:keep\n"
                            f"  I{{n}}:discard\n"
                            f"  I{{n}}:L{{a}}-L{{b}}:keep\n"
                            f"  I{{n}}:L{{a}}-L{{b}}:discard\n"
                            f"  I{{n}}:rewrite=短文本\n"
                            f"  I{{n}}:save=标签\n"
                            f"同一 I{{n}} 不得同时声明冲突操作（rewrite/discard、rewrite/keep 等）。\n"
                            f"区间必须 a<=b。"
                        )
                    }]
                    continue

                bound_err = self._check_ops_bounds(pure_history, numbered_history, parsed)
                if bound_err:
                    last_error = bound_err
                    self.logger.warning(f"[压缩] 越界/格式检测失败: {bound_err}，原样重试")
                    messages = messages + [{
                        "role": "user",
                        "content": f"上一轮 ops 校验失败：{bound_err}。请严格使用上方视图中实际出现的编号，不得引用未出现的编号。"
                    }]
                    continue

                new_pure, new_numbered, new_temp_artifacts = self._apply_ops(
                    pure_history=pure_history,
                    numbered_history=numbered_history,
                    parsed=parsed,
                    build_numbered=review_enabled,
                )

                if not new_pure:
                    last_error = "压缩后历史为空"
                    self.logger.warning(f"[压缩] {last_error}，原样重试")
                    continue

                # ============ 压缩对比结果 ============
                old_tokens = self._history_tokens_simple(pure_history)
                new_tokens = self._history_tokens_simple(new_pure)
                delta = old_tokens - new_tokens
                ratio = (new_tokens / old_tokens * 100) if old_tokens > 0 else 0.0

                self.logger.info(
                    f"[压缩] 📊 对比结果: "
                    f"tokens {old_tokens} → {new_tokens} "
                    f"(省 {delta}, 压缩率 {ratio:.1f}%) | "
                    f"条数 {len(pure_history)} → {len(new_pure)} | "
                    f"artifacts {len(new_temp_artifacts)} 个"
                )

                if new_tokens >= old_tokens:
                    last_error = f"压缩无效: {old_tokens} → {new_tokens}"
                    self.logger.warning(f"[压缩] {last_error}，原样重试")
                    continue

                compressed_pure = new_pure
                compressed_numbered = new_numbered
                temp_artifacts = new_temp_artifacts

                if not review_enabled:
                    self.logger.info("[压缩] ✅ 未开启回检，直接采用压缩结果")
                    success = True
                    break

                # 回检：拼 compressed_view（纯文本，不带 role）
                compressed_view = "\n\n".join(
                    item["content"] for item in compressed_numbered
                )
                self.logger.info(
                    f"[压缩] 🔍 进入回检，compressed_view 长度 {len(compressed_view)} 字符"
                )
                review_user = {
                    "role": "user",
                    "content": PROMPTS_USER["compress_history_review"].format(
                        compressed_view=compressed_view
                    ),
                }
                messages = messages + [review_user]
                tools = [TOOL_SCHEMAS["compress_verdict"]]
                state = "verdict"
                continue

            # ============ 回检 ============
            elif state == "verdict":
                if name != "compress_verdict":
                    last_error = f"非预期工具: {name}"
                    self.logger.warning(f"[压缩] {last_error}，原样重试")
                    continue

                accept = args.get("accept")
                if accept in (True, "true", "True", 1, "1"):
                    self.logger.info("[压缩] ✅ 回检通过 (accept=True)，采用压缩结果")
                    success = True
                    break

                # accept=False → 重压：完全重置
                reason = args.get("reason") or args.get("comment") or ""
                self.logger.info(
                    f"[压缩] ❌ 回检未通过 (accept=False)，重置并重压"
                    + (f"，理由: {reason}" if reason else "")
                )
                messages = list(base_messages) + [compress_instruction]
                tools = [TOOL_SCHEMAS["compress_history"]]
                state = "compress"
                compressed_pure = None
                compressed_numbered = None
                temp_artifacts = []
                continue

        if not success:
            self.logger.warning(
                f"[压缩] ✗ 失败，重试次数用尽 (MAX_ROUNDS={MAX_ROUNDS}), "
                f"最后错误: {last_error}"
            )
            return False, None, None, f"压缩重试次数用尽: {last_error}"

        # ================= 缓存前缀分析 =================
        # 目的：压缩后，下一轮 _executor_loop 会把 compressed_pure 交给
        #      rebuild_exec_numbered 重新编号并送入 LLM。若该编号视图与压缩前
        #      的 numbered_history 拥有尽可能长的公共前缀，则下一轮调用能命中
        #      prompt 缓存。这里做字符级 / 消息级双重比对，作为“缓存命中能力”
        #      的近似指标。
        #
        # 说明：
        #   - 真实缓存按 token 匹配，字符级公共前缀仅作保守近似；
        #   - 编号视图重建方式与 _executor_loop.rebuild_exec_numbered 保持一致，
        #     避免分析口径与实际发送内容不一致。
        try:
            rebuilt_numbered: list[HistoryItem] = []
            for idx, item in enumerate(compressed_pure, start=1):
                n_item = item.copy()
                content = item.get("content") or item.get("summary") or ""
                n_item["content"] = self.render_with_refs(content, idx)
                rebuilt_numbered.append(n_item)

            old_contents = [(m.get("content") or "") for m in numbered_history]
            new_contents = [(m.get("content") or "") for m in rebuilt_numbered]

            # 消息级：逐条完全一致的前缀长度
            matched_msgs = 0
            for i in range(min(len(old_contents), len(new_contents))):
                if old_contents[i] == new_contents[i]:
                    matched_msgs += 1
                else:
                    break

            # 字符级：拼接文本最长公共前缀
            old_text = "\n".join(old_contents)
            new_text = "\n".join(new_contents)
            common_chars = 0
            for a, b in zip(old_text, new_text):
                if a == b:
                    common_chars += 1
                else:
                    break

            old_chars = len(old_text)
            new_chars = len(new_text)
            hit_pct = (common_chars / old_chars * 100) if old_chars > 0 else 0.0

            self.logger.info(
                f"[压缩·缓存分析] 消息前缀: {matched_msgs}/{len(old_contents)} 条完全一致"
            )
            self.logger.info(
                f"[压缩·缓存分析] 字符前缀: {common_chars}/{old_chars} "
                f"({hit_pct:.1f}% of old) | 压缩前后: {old_chars} → {new_chars} chars"
            )
            if matched_msgs < min(len(old_contents), len(new_contents)):
                oc = old_contents[matched_msgs][:60]
                nc = new_contents[matched_msgs][:60]
                self.logger.info(
                    f"[压缩·缓存分析] 首个差异 @msg[{matched_msgs}]: "
                    f"old={oc!r} | new={nc!r}"
                )
            elif len(old_contents) == len(new_contents):
                self.logger.info(
                    f"[压缩·缓存分析] 压缩结果为原历史前缀（可完全命中前缀缓存）"
                )
        except Exception as e:
            self.logger.warning(f"[压缩·缓存分析] 分析失败: {e}")
        # ================================================

        final_pure, artifacts_to_add = self._finalize_artifacts(
            compressed_pure, temp_artifacts
        )

        # >>> 压缩产出后做一次配对修复，防止 LLM 拆散 assistant/tool
        self._repair_tool_pairing(final_pure)

        # ============ 最终成功日志 ============
        final_tokens = self._history_tokens_simple(final_pure)
        final_delta = origin_tokens - final_tokens
        final_ratio = (final_tokens / origin_tokens * 100) if origin_tokens > 0 else 0.0
        self.logger.info(
            f"[压缩] 🏁 压缩完成: "
            f"tokens {origin_tokens} → {final_tokens} "
            f"(省 {final_delta}, 压缩率 {final_ratio:.1f}%) | "
            f"条数 {len(pure_history)} → {len(final_pure)} | "
            f"artifacts 新增 {len(artifacts_to_add)} 个"
        )
        return True, final_pure, artifacts_to_add, ""

    def _build_executor_messages(self, historical_messages, exec_numbered):
        """
        构造执行器主循环 / 压缩阶段使用的 messages。

        编号约定：
          - historical_messages：只读背景，content 不带编号，原样透传
          - exec_numbered：本层历史，content 已在 append 时物理带 [In] / Lm 编号，原样透传

        ⚠ 本函数不再做任何编号渲染。编号由 _executor_loop 在 append_exec_item 时物理写入。
        """
        msgs = []
        for item in historical_messages:
            msgs.append(self._render_msg(item, 0, with_ref=False))
        for item in exec_numbered:
            msgs.append(self._render_msg(item, 0, with_ref=False))
        return msgs

    def _render_msg(self, item, idx, with_ref: bool = True):
        """
        渲染单条历史为 LLM 消息。

        with_ref=True  → content 带 [In] / Lm 编号头（用于 exec_cur_history，可操作）
        with_ref=False → content 原样，不带编号（用于 historical_messages，只读背景）
        """
        content = item.get("content") or item.get("summary") or ""
        rendered = self.render_with_refs(content, idx) if with_ref else content
        msg = {"role": item["role"], "content": rendered}
        if item.get("tool_calls"):
            msg["tool_calls"] = item["tool_calls"]
        if item.get("tool_call_id"):
            msg["tool_call_id"] = item["tool_call_id"]
        return msg

    def _apply_ops(
            self,
            pure_history: list[HistoryItem],
            numbered_history: list[HistoryItem],
            parsed: dict,
            build_numbered: bool,
    ) -> tuple[list[dict], list[dict], list[dict]]:
        """
        将 ops 应用到两份历史。

        Returns:
            (new_pure, new_numbered, temp_artifacts)
            - build_numbered=False 时 new_numbered 返回空列表
        """
        assert len(pure_history) == len(numbered_history), (
            f"pure_history 与 numbered_history 长度不一致: "
            f"{len(pure_history)} vs {len(numbered_history)}"
        )
        keep = parsed["keep"]
        discard = parsed["discard"]
        rewrite = parsed["rewrite"]
        save = parsed["save"]

        new_pure: list[dict] = []
        new_numbered: list[dict] = []
        temp_artifacts: list[dict] = []
        slot_counter = 0

        for p, n in zip(pure_history, numbered_history):
            # 从 numbered 的 [In] 头解析本条的实际编号
            first_line = (n.get("content") or "").split("\n", 1)[0].strip()
            m = _ITEM_HEAD_RE.match(first_line)
            if not m:
                # 没有编号头 → 防御性跳过（不该发生）
                continue
            ref = int(m.group(1))

            p_content = p.get("content") or p.get("summary") or ""
            n_content = n.get("content") or ""
            role = p.get("role")
            is_deliverable = p.get("is_deliverable", True)

            # >>> 改动 1：补齐 id / source
            # >>> 改动 3：新增 preserve_tool_meta，控制 tool_calls/tool_call_id 是否保留
            def make_pair(p_text: str, n_text: str, preserve_tool_meta: bool = False):
                """
                preserve_tool_meta=True:
                    原样保留的 item，保留其 tool_calls / tool_call_id。
                preserve_tool_meta=False:
                    内容已被改写/裁剪，tool_calls / tool_call_id 语义失效 → 清空。
                    若 role == "tool"，降级为 "assistant"，
                    避免下游 _convert_history_to_messages 因缺 tool_call_id 而静默丢弃。
                """
                final_role = role
                tc = p.get("tool_calls")
                tcid = p.get("tool_call_id")

                if not preserve_tool_meta:
                    tc = None
                    tcid = None
                    if final_role == "tool":
                        final_role = "assistant"

                new_pure.append({
                    "id": gen_memory_id(),
                    "source": "runtime",
                    "role": final_role,
                    "content": p_text,
                    "summary": p_text[:500],
                    "is_deliverable": is_deliverable,
                    "tool_calls": tc,
                    "tool_call_id": tcid,
                })
                if build_numbered:
                    new_numbered.append({
                        "id": gen_memory_id(),
                        "source": "runtime",
                        "role": final_role,
                        "content": n_text,
                        "summary": n_text[:500],
                        "is_deliverable": is_deliverable,
                        "tool_calls": tc,
                        "tool_call_id": tcid,
                    })

            # ============ rewrite ============
            if ref in rewrite:
                text = self.strip_refs(rewrite[ref])
                make_pair(text, f"[I{ref}]\nL1: {text}", preserve_tool_meta=False)
                continue

            # ============ save ============
            if ref in save:
                label = save[ref]
                slot = slot_counter
                slot_counter += 1
                temp_artifacts.append({
                    "slot": slot,
                    "content": self.strip_refs(p_content),
                })
                placeholder = f"[已转存 #{slot}]: {label}"
                make_pair(placeholder, f"[I{ref}]\nL1: {placeholder}", preserve_tool_meta=False)
                continue

            # ============ keep ============
            keep_op = keep.get(ref)
            disc_op = discard.get(ref)

            # 1. keep ALL（原样保留，tool meta 一并保留）
            if keep_op == "ALL":
                make_pair(p_content, n_content, preserve_tool_meta=True)
                continue

            # 2. keep 行级（白名单，覆盖 discard）—— 内容已裁剪，tool meta 失效
            if isinstance(keep_op, set):
                kept_p = [
                    line for j, line in enumerate(p_content.split("\n"), 1)
                    if j in keep_op
                ]
                if not kept_p:
                    continue
                kept_n = []
                for line in n_content.split("\n"):
                    m2 = _LINE_HEAD_RE.match(line)
                    if m2 is None:
                        kept_n.append(line)
                        continue
                    if int(m2.group(1)) in keep_op:
                        kept_n.append(line)
                make_pair("\n".join(kept_p), "\n".join(kept_n), preserve_tool_meta=False)
                continue

            # 3. discard ALL（无 keep）
            if disc_op == "ALL":
                continue

            # 4. discard 行级（黑名单）—— 内容已裁剪，tool meta 失效
            if isinstance(disc_op, set):
                kept_p = [
                    line for j, line in enumerate(p_content.split("\n"), 1)
                    if j not in disc_op
                ]
                if not kept_p:
                    continue
                kept_n = []
                for line in n_content.split("\n"):
                    m2 = _LINE_HEAD_RE.match(line)
                    if m2 is None:
                        kept_n.append(line)
                        continue
                    if int(m2.group(1)) not in disc_op:
                        kept_n.append(line)
                make_pair("\n".join(kept_p), "\n".join(kept_n), preserve_tool_meta=False)
                continue

            # 5. 都没声明 → 默认保留（原样保留，tool meta 一并保留）
            make_pair(p_content, n_content, preserve_tool_meta=True)

        return new_pure, new_numbered, temp_artifacts

    @staticmethod
    def _history_tokens_simple(history: list[HistoryItem]) -> int:
        """估算 HistoryItem 列表的总 token 数"""
        text = "\n".join(
            (m.get("content") or m.get("summary") or "") for m in history
        )
        if not text:
            return 0
        text = text.strip()
        chinese = sum(1 for ch in text if '\u4e00' <= ch <= '\u9fff')
        return math.ceil(((chinese / 1.5) + ((len(text) - chinese) / 4)) * 1.1)

    def _finalize_artifacts(
            self,
            pure: list[HistoryItem],
            temp_artifacts: list[dict],
    ) -> tuple[list[HistoryItem], list[dict]]:
        """
        将 slot 占位符替换为正式 tid，组装 artifacts_to_add。

        artifacts_to_add 的元素格式：
            {"id": "T1", "content": "<纯文本内容>"}

        注意（与下游格式差异）：
          - 此处的 artifacts 是结构化对象（带 id），便于追溯来源。
          - `_executor_loop.artifacts_suffix` 会把它 json.dumps 成
            `[产物列表]: [{"id": "T1", "content": "..."}]`。
          - 若上层对 artifacts 的期望是"字符串列表"（见 execution_submit 描述），
            需在下游解析时做一次转换，或在 artifacts_suffix 处做 flatten。
        """
        slot_to_tid = {}
        artifacts_to_add = []
        for art in temp_artifacts:
            self._artifact_counter += 1
            tid = f"T{self._artifact_counter}"
            slot_to_tid[art["slot"]] = tid
            artifacts_to_add.append({"id": tid, "content": art["content"]})

        for item in pure:
            content = item.get("content") or ""
            if "[已转存 #" not in content:
                continue
            new_content = content
            for slot, tid in slot_to_tid.items():
                new_content = new_content.replace(
                    f"[已转存 #{slot}]:",
                    f"[已转存 {tid}]:",
                )
            if new_content != content:
                item["content"] = new_content
                item["summary"] = new_content[:500]

        return pure, artifacts_to_add

    @staticmethod
    def _load_memory_history(memory_space) -> List[HistoryItem]:
        if memory_space is None:
            return []

        # 获取所有摘要
        summaries = memory_space.get_all_summaries()
        if not summaries:
            return []

        # 获取所有 memory_ids
        memory_ids = list(summaries.keys())

        # 获取完整记忆数据（包含 role, content, tool_calls, tool_call_id）
        memories_data = memory_space.get_memory(memory_ids)

        result = []
        for mid, s in summaries.items():
            data = memories_data.get(mid, {})
            result.append(
                HistoryItem(
                    id=mid,
                    source="memory",
                    summary=s,
                    content=data.get("content"),  # 从数据库获取完整内容
                    role=data.get("role", "unknown"),  # 从数据库获取 role
                    is_deliverable=False,
                    tool_calls=data.get("tool_calls"),  # 从数据库获取 tool_calls
                    tool_call_id=data.get("tool_call_id")  # 从数据库获取 tool_call_id
                )
            )
        return result


if __name__ == "__main__":
    pass
