"""
_router_api.py
高层对外API实现
分层规范：
1. /v1/chat/completions     → 对话（纯文本 str 与多模态内容块数组 content 兼容，按模型 multimodal 能力放行）
2. /v1/embeddings           → 向量生成独立通路
3. /v1/rerank               → 重排序独立通路
4. /v1/images/generations   → 文生图（独立协议：JSON → JSON）
5. /v1/audio/speech         → 文字转语音（独立协议：JSON → 二进制音频）
6. /v1/audio/transcriptions → 语音转写（独立协议：multipart/form-data 上传）
7. /v1/videos/generations   → 视频生成（独立协议：异步任务，支持前台主动轮询与后台轮询便捷版）
⚠️ 生成/转写类协议与 chat 链路互相隔离，不复用转发逻辑
"""
import json
import time
import asyncio
import concurrent.futures
from typing import (
    Optional, Union, List, Dict, Any, Callable, Generator, AsyncGenerator
)

from ...agent_config import get_config, resolve_platform_path
from ._config import (
    log, GATEWAY_CONFIG,
    is_chat_model, is_embedding_model, is_rerank_model,
    is_image_model, is_tts_model, is_asr_model, is_video_model,
    get_multimodal_capabilities,
)
from ._exceptions import InvalidParamError, ModelNotFoundError
from ._http_client import _stream_request, _fake_stream_response, _nonstream_request
from ._embedding_rerank import create_embedding, rerank
from ._logger import sanitize_for_log
from ._media_schema import validate_media_content_array, collect_required_capabilities
from ._multimodal import (
    image_generate_handler,
    tts_generate_handler,
    video_generate_handler,
    video_submit_handler,
    video_query_handler,
    audio_transcribe_handler,
)
from ...common_logger import CommonLogger, create_logger

test = get_config("ai_router.gateway.log_level")
gl_logger:CommonLogger = create_logger(
    module_name="ai_router",
    log_level=get_config("ai_router.gateway.log_level"),
    log_dir=resolve_platform_path(get_config("ai_router.logging.persist_path"), fallback="") or None,
)

# =========================================================
# 内部工具
# =========================================================
def _parse_sse_data(raw_line: str) -> Optional[str]:
    """内部工具：从SSE原始行中提取data字段内容"""
    line = raw_line.strip()
    if not line:
        return None
    if line.startswith("data: "):
        return line[6:].strip()
    return None


def _validate_multimodal_messages(model: str, messages: List[Dict[str, Any]]) -> None:
    """
    校验 chat messages 的 content 兼容规则：
    - content 为 str / None：纯文本，原有行为直接通过；
    - content 为 list：多模态内容块数组，仅允许 user 消息使用（system/assistant/tool 仍须字符串）；
      逐块校验结构（text/image_url/video_url/audio_url/input_audio），
      媒体块要求模型在 config.json 的 multimodal 标记中开启对应能力（image/video/audio）。
    """
    if not isinstance(messages, list):
        raise InvalidParamError("messages 必须是列表")
    capabilities = get_multimodal_capabilities(model)
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            raise InvalidParamError(f"messages[{idx}] 必须是对象")
        content = msg.get("content")
        if content is None or isinstance(content, str):
            continue
        if not isinstance(content, list):
            raise InvalidParamError(f"messages[{idx}].content 必须是字符串或内容块数组")
        role = msg.get("role")
        if role != "user":
            raise InvalidParamError(
                f"messages[{idx}] (role={role}) 的 content 仅支持字符串，媒体内容块只能出现在 user 消息中"
            )
        err = validate_media_content_array(content)
        if err:
            raise InvalidParamError(f"messages[{idx}].content 非法: {err}")
        required = collect_required_capabilities(content)
        missing = [cap for cap in required if not capabilities.get(cap, False)]
        if missing:
            raise InvalidParamError(
                f"模型 {model} 未开启多模态能力 {missing}，无法发送对应的内容块；"
                f"请确认 config.json 中 ai_router.models.{model}.multimodal 对应标记为 true，"
                "或更换支持该能力的模型"
            )


def _build_chat_request_body(
    *,
    model: str,
    messages: List[Dict[str, Any]],
    max_tokens: int,
    tools: Optional[List[Dict[str, Any]]],
    tool_choice: Optional[Union[str, Dict[str, Any]]] = "auto",
    tool_strict: Optional[bool] = True,
    temperature: float,
    top_p: float,
    stop: Optional[Union[str, List[str]]],
    presence_penalty: float,
    frequency_penalty: float,
    thinking_enabled: bool,
    reasoning_effort: Optional[str],
    extra_params: Optional[Dict[str, Any]],
    stream: bool
) -> Dict[str, Any]:
    """
    chat/completions 专用body构建
    兼容纯文本消息与多模态内容块数组消息
    """
    # ===================== 参数校验 =====================
    if not (-2.0 <= presence_penalty <= 2.0):
        raise InvalidParamError("presence_penalty 取值范围必须在 [-2.0, 2.0]")
    if not (-2.0 <= frequency_penalty <= 2.0):
        raise InvalidParamError("frequency_penalty 取值范围必须在 [-2.0, 2.0]")
    if not (0.0 <= temperature <= 2.0):
        raise InvalidParamError("temperature 取值范围必须在 [0.0, 2.0]")
    if not (0.0 <= top_p <= 1.0):
        raise InvalidParamError("top_p 取值范围必须在 [0.0, 1.0]")
    if max_tokens <= 0:
        raise InvalidParamError("max_tokens 必须大于0")

    # content 兼容：纯文本 str 原样通过；多模态内容块数组按模型 multimodal 能力校验后透传
    _validate_multimodal_messages(model, messages)

    # ===================== 组装请求体 =====================
    request_body: Dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": stream,
        "temperature": temperature,
        "top_p": top_p,
        "max_tokens": max_tokens,
    }

    if tools is not None:
        request_body["tools"] = tools
        # 标准 OpenAI 协议：strict 是 tool 级别的参数，放在每个 tool 定义内部
        # 而不是顶层 tool_strict
        for tool in tools:
            if "function" in tool and "parameters" in tool["function"]:
                # 在 parameters 的 schema 中设置 additionalProperties: false 和 strict
                # 或者在 function 级别设置 strict
                tool["function"]["strict"] = tool_strict
        # 如果需要在顶层控制，某些模型支持，但标准做法是在每个 tool 的 function 内
        # request_body["tool_strict"] = tool_strict  # 保留作为兼容

    if tool_choice is not None:
        request_body["tool_choice"] = tool_choice
    if stop is not None:
        request_body["stop"] = stop
    if abs(presence_penalty) > 1e-6:
        request_body["presence_penalty"] = presence_penalty
    if abs(frequency_penalty) > 1e-6:
        request_body["frequency_penalty"] = frequency_penalty

    # ===================== 标准思考参数处理 =====================
    # OpenAI 标准：只使用 reasoning_effort，没有 thinking_enabled
    """
    none: 完全禁用推理。模型将不会进行显式的推理步骤，直接生成回答。这适用于新版 GPT-5.1 及更新的推理模型。
    minimal: 极低强度的推理。比 low 的推理更少，速度更快，成本更低。
    low: 低强度的推理。最小化延迟和成本，但推理深度较浅。
    medium: 中等强度的推理。在推理深度和响应速度之间取得平衡，通常是默认值。
    high: 高强度的推理。最大化推理深度，思考更彻底，但耗时更长。
    xhigh: 超高强度的推理。比 high 的推理更深入，追求极致的推理质量。
    max: 使用模型允许的最大推理努力。将 reasoning_effort 设置为模型的上限。
    ["none", "minimal", "low", "medium", "high", "xhigh", "max"]
    """
    if thinking_enabled:
        # 标准做法：reasoning_effort 直接放在顶层
        request_body["reasoning_effort"] = reasoning_effort if reasoning_effort is not None else "medium"
    else:
        # 关闭思考：使用 reasoning_effort = "none"（如果模型支持）
        # 或者不传这个字段（让模型用默认行为）
        # 但有些模型不支持 "none"，所以最好用 "minimal" 或直接不传
        request_body["reasoning_effort"] = "none"
        pass
        # 注意：某些模型要关闭思考需要传 "reasoning_effort": "none"
        # 但这个值不是所有模型都支持，所以建议：
        # if thinking_enabled is False and reasoning_effort is None:
        #     request_body["reasoning_effort"] = "none"

    if extra_params and isinstance(extra_params, dict):
        request_body.update(extra_params)

    return request_body


# =========================================================
# 【私有底层】对话原始转发（不对外暴露）
# =========================================================
def _chat_completions_stream_raw(
        request_body: Dict[str, Any],
        on_progress: Optional[Callable[[Any, Any], None]] = None
) -> Generator[str, None, None]:
    loop = None
    async_gen = None
    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        if GATEWAY_CONFIG.get("fake_streaming", False):
            source_agen = _fake_stream_response(request_body, on_progress)
        else:
            source_agen = _stream_request(request_body, on_progress)

        gl_logger.info(msg="stream recving:")

        chunk_num = 0
        total_content_parts = []
        total_tool_calls: List[Dict[str, Any]] = []
        finish_reason = None
        done_received = False
        start_time = time.time()

        # 流式输出状态
        in_thinking = False
        in_content = False

        async def wrapped_source() -> AsyncGenerator[str, None]:
            nonlocal chunk_num, done_received, finish_reason, total_tool_calls
            nonlocal in_thinking, in_content

            try:
                async for raw_chunk in source_agen:
                    if not isinstance(raw_chunk, str):
                        raise TypeError(f"非法分片类型，预期字符串，得到 {type(raw_chunk)}")

                    sse_data = _parse_sse_data(raw_chunk)
                    chunk_dict: Optional[Dict[str, Any]] = None

                    if sse_data == "[DONE]":
                        done_received = True
                    elif sse_data:
                        try:
                            chunk_dict = json.loads(sse_data)
                        except json.JSONDecodeError as e:
                            raise ValueError(f"SSE data JSON 解析失败: {e}, raw: {sse_data[:200]}")

                    chunk_num += 1

                    if chunk_dict is not None:
                        choices = chunk_dict.get("choices")
                        if choices is not None:
                            if not isinstance(choices, list):
                                raise TypeError(f"choices 必须是列表，实际类型: {type(choices)}")
                            if len(choices) == 0:
                                raise ValueError(f"choices 为空列表")
                            choice = choices[0]
                            if not isinstance(choice, dict):
                                raise TypeError(f"choice 必须是 dict，实际类型: {type(choice)}")

                            delta = choice.get("delta", {})
                            if not isinstance(delta, dict):
                                raise TypeError(f"delta 必须是 dict，实际类型: {type(delta)}")

                            reasoning_text = delta.get("reasoning_content") or delta.get("reasoning")
                            content = delta.get("content")
                            tool_calls_delta = delta.get("tool_calls")

                            # 非预期检查：同一 chunk 只能有一种内容
                            if reasoning_text and content:
                                raise ValueError(f"同一 chunk 同时出现 reasoning 和 content: {delta}")
                            if reasoning_text and tool_calls_delta:
                                raise ValueError(f"同一 chunk 同时出现 reasoning 和 tool_calls: {delta}")
                            if content and tool_calls_delta:
                                raise ValueError(f"同一 chunk 同时出现 content 和 tool_calls: {delta}")

                            # 处理 thinking（应最先到达）
                            if reasoning_text:
                                if not isinstance(reasoning_text, str):
                                    raise TypeError(f"reasoning 必须是 str，实际类型: {type(reasoning_text)}")
                                if not in_thinking:
                                    gl_logger.raw("thinking: ")
                                    in_thinking = True
                                gl_logger.raw(reasoning_text)

                            # 处理 content
                            elif content is not None:
                                if not isinstance(content, str):
                                    raise TypeError(f"content 必须是 str，实际类型: {type(content)}")
                                if content:
                                    # 如果之前有 thinking，换行后切换到 content
                                    if in_thinking:
                                        gl_logger.raw("\n")
                                        in_thinking = False
                                    if not in_content:
                                        gl_logger.raw("content: ")
                                        in_content = True
                                    total_content_parts.append(content)
                                    gl_logger.raw(content)

                            # 处理 tool_calls
                            elif tool_calls_delta is not None:
                                if not isinstance(tool_calls_delta, list):
                                    raise TypeError(f"tool_calls 必须是 list，实际类型: {type(tool_calls_delta)}")

                                # 如果之前有 content，换行后切换到 tool_calls
                                if in_content:
                                    gl_logger.raw("\n")
                                    in_content = False

                                for tc in tool_calls_delta:
                                    if not isinstance(tc, dict):
                                        raise TypeError(f"tool_call 必须是 dict，实际类型: {type(tc)}")

                                    idx = tc.get("index")
                                    if idx is None:
                                        raise ValueError(f"tool_call 缺少 index 字段: {tc}")
                                    if not isinstance(idx, int):
                                        raise TypeError(f"index 必须是 int，实际类型: {type(idx)}")

                                    while len(total_tool_calls) <= idx:
                                        total_tool_calls.append({
                                            "id": "",
                                            "type": "function",
                                            "function": {"name": "", "arguments": ""}
                                        })

                                    existing = total_tool_calls[idx]

                                    if tc.get("id"):
                                        if not isinstance(tc["id"], str):
                                            raise TypeError(f"tool_call.id 必须是 str，实际类型: {type(tc['id'])}")
                                        existing["id"] = tc["id"]

                                    func = tc.get("function", {})
                                    if not isinstance(func, dict):
                                        raise TypeError(f"function 必须是 dict，实际类型: {type(func)}")

                                    if func.get("name"):
                                        if not isinstance(func["name"], str):
                                            raise TypeError(f"function.name 必须是 str，实际类型: {type(func['name'])}")
                                        existing["function"]["name"] = func["name"]

                                    if func.get("arguments"):
                                        if not isinstance(func["arguments"], str):
                                            raise TypeError(f"function.arguments 必须是 str，实际类型: {type(func['arguments'])}")
                                        existing["function"]["arguments"] += func["arguments"]

                            # finish_reason 单独处理（不打印）
                            if choice.get("finish_reason"):
                                finish_reason = choice["finish_reason"]

                        if chunk_dict.get("done"):
                            done_received = True

                    yield raw_chunk

            except Exception as e:
                gl_logger.error(msg=f"[STREAM ERROR] {type(e).__name__}: {e}")
                raise
            finally:
                gl_logger.raw("\n")
                gl_logger.info(
                    msg=f"stream done. chunks={chunk_num}, "
                        f"content_len={len(''.join(total_content_parts))}, "
                        f"tool_calls_count={len(total_tool_calls)}, "
                        f"finish_reason={finish_reason}, "
                        f"duration={time.time() - start_time:.3f}s"
                )

                if total_content_parts:
                    gl_logger.debug(msg=f"[FULL CONTENT]\n{''.join(total_content_parts)}")
                if total_tool_calls:
                    gl_logger.debug(
                        msg=f"[FULL TOOL_CALLS]\n{json.dumps(total_tool_calls, ensure_ascii=False, indent=2)}")

        async_gen = wrapped_source()

        while True:
            try:
                chunk: str = loop.run_until_complete(async_gen.__anext__())
                yield chunk
            except StopAsyncIteration:
                break
            except GeneratorExit:
                gl_logger.info(msg="[STREAM] GeneratorExit - client disconnected")
                break
            except Exception as e:
                gl_logger.error(msg=f"[STREAM] 生成器异常: {type(e).__name__}: {e}")
                raise

    except Exception as e:
        gl_logger.error(msg=f"[STREAM] 外层异常: {type(e).__name__}: {e}")
        raise

    finally:
        if async_gen is not None and loop is not None and not loop.is_closed():
            try:
                loop.run_until_complete(async_gen.aclose())
            except Exception as e:
                gl_logger.warning(msg=f"[STREAM] aclose 异常: {e}")
        if loop is not None and not loop.is_closed():
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception:
                pass
            loop.close()
            asyncio.set_event_loop(None)


def _chat_completions_nonstream_raw(
    request_body: Dict[str, Any]
) -> Dict[str, Any]:
    """【内部私有底层】非流式链路，强制stream=False"""
    gl_logger.info(msg=f"non-stream req: {sanitize_for_log(request_body)}")
    start_time = time.time()

    def _run_request():
        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                result = loop.run_until_complete(_nonstream_request(request_body, False))
                gl_logger.info(msg=f"non-stream resp: {sanitize_for_log(result)}")
                return result
            finally:
                if not loop.is_closed():
                    loop.close()
        except Exception as e:
            gl_logger.error(msg=f"non-stream resp None!!")
            raise

    try:
        asyncio.get_event_loop()
    except RuntimeError:
        return _run_request()
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(_run_request)
            return future.result()


# =========================================================
# 【对外公开接口】对话模型（/v1/chat/completions）
# =========================================================
def chat_completions(
    *,
    model: str,
    messages: List[Dict[str, Any]],
    max_tokens: int,
    tools: Optional[List[Dict[str, Any]]] = None,
    tool_choice: Optional[Union[str, Dict[str, Any]]] = "auto",
    temperature: float = 0.7,
    top_p: float = 0.95,
    stop: Optional[Union[str, List[str]]] = None,
    presence_penalty: float = 0.0,
    frequency_penalty: float = 0.0,
    thinking_enabled: bool = False,
    reasoning_effort: Optional[str] = "minimal",
    extra_params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    LLM对话【非流式】 /v1/chat/completions
    兼容纯文本（content 为 str）与多模态理解（content 为内容块数组：图文/视频/音频混合输入）；
    媒体块需模型在 config 中开启对应 multimodal 能力，纯文本路径行为不变
    """
    # 路由校验
    if not is_chat_model(model):
        raise ModelNotFoundError(f"模型 {model} 不属于文本对话模型，禁止使用chat/completions接口")

    body = _build_chat_request_body(
        model=model,
        messages=messages,
        max_tokens=max_tokens,
        tools=tools,
        tool_choice=tool_choice,
        temperature=temperature,
        top_p=top_p,
        stop=stop,
        presence_penalty=presence_penalty,
        frequency_penalty=frequency_penalty,
        thinking_enabled=thinking_enabled,
        reasoning_effort=reasoning_effort,
        extra_params=extra_params,
        stream=False
    )
    return _chat_completions_nonstream_raw(body)


def chat_completions_stream(
    *,
    model: str,
    messages: List[Dict[str, Any]],
    max_tokens: int,
    tools: Optional[List[Dict[str, Any]]] = None,
    tool_choice: Optional[Union[str, Dict[str, Any]]] = "auto",
    tool_strict = True,
    temperature: float = 0.7,
    top_p: float = 0.95,
    stop: Optional[Union[str, List[str]]] = None,
    presence_penalty: float = 0.0,
    frequency_penalty: float = 0.0,
    thinking_enabled: bool = False,
    reasoning_effort: Optional[str] = "minimal",
    on_progress: Optional[Callable[[Any, Any], None]] = None,
    extra_params: Optional[Dict[str, Any]] = None,
) -> Generator[str, None, None]:
    """
    LLM对话【流式】 /v1/chat/completions
    兼容纯文本（content 为 str）与多模态理解（content 为内容块数组：图文/视频/音频混合输入）；
    媒体块需模型在 config 中开启对应 multimodal 能力，纯文本路径行为不变
    """
    start_ts = time.time()
    log(f"[STREAM START] model={model}", "INFO")
    try:
        if not is_chat_model(model):
            raise ModelNotFoundError(f"模型 {model} 不属于文本对话模型，禁止使用chat/completions接口")

        body = _build_chat_request_body(
            model=model,
            messages=messages,
            max_tokens=max_tokens,
            tools=tools,
            tool_choice=tool_choice,
            tool_strict=tool_strict,
            temperature=temperature,
            top_p=top_p,
            stop=stop,
            presence_penalty=presence_penalty,
            frequency_penalty=frequency_penalty,
            thinking_enabled=thinking_enabled,
            reasoning_effort=reasoning_effort,
            extra_params=extra_params,
            stream=True
        )
        yield from _chat_completions_stream_raw(body, on_progress=on_progress)
    finally:
        cost = time.time() - start_ts
        log(f"[STREAM FINISH] model={model}, total_cost={cost:.3f}s", "INFO")


# =========================================================
# 【对外公开接口】向量 & Rerank 通路（/v1/embeddings / /v1/rerank）
# =========================================================
async def embedding_request(
    model: str,
    text_input: Union[str, List[str]],
    input_type: str = "passage",
    truncate: str = "NONE"
) -> Union[List[float], List[List[float]]]:
    """
    /v1/embeddings 向量生成接口
    独立通路，不和chat链路复用
    """
    if not is_embedding_model(model):
        raise InvalidParamError(f"{model} 不是embedding向量模型")
    return await create_embedding(
        text=text_input,
        model_alias=model,
        input_type=input_type,
        truncate=truncate
    )


async def rerank_request(
    query: str,
    passages: List[Union[str, Dict[str, Any]]],
    model: str,
    return_input: bool = False
) -> Dict[str, Any]:
    """
    /v1/rerank 重排序接口
    独立通路，不和chat链路复用
    """
    if not is_rerank_model(model):
        raise InvalidParamError(f"{model} 不是rerank重排序模型")
    return await rerank(
        query=query,
        passages=passages,
        model_alias=model,
        return_input=return_input
    )


# =========================================================
# 【对外公开接口】多媒体独立协议通路
# 理解型多模态（图/视频/音频输入）走 chat_completions 的 content 内容块数组；
# 以下为协议不同的生成/转写类接口：文生图 / TTS / 语音转写 / 视频生成（异步任务）
# =========================================================
async def generate_image(
    *,
    model: str,
    prompt: str,
    n: int = 1,
    size: Optional[str] = None,
    quality: Optional[str] = None,
    style: Optional[str] = None,
    response_format: Optional[str] = None,
    extra_params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    /v1/images/generations 文生图（JSON 请求 → JSON 响应）
    :return: 上游 OpenAI 兼容响应（data 中为 url 或 b64_json）
    """
    if not is_image_model(model):
        raise InvalidParamError(f"{model} 不是文生图模型（api_type 应为 image_generations）")
    body: Dict[str, Any] = {"model": model, "prompt": prompt, "n": n}
    if size is not None:
        body["size"] = size
    if quality is not None:
        body["quality"] = quality
    if style is not None:
        body["style"] = style
    if response_format is not None:
        body["response_format"] = response_format
    if extra_params and isinstance(extra_params, dict):
        body.update(extra_params)
    body["model"] = model
    body["prompt"] = prompt
    return await image_generate_handler(body)


async def generate_speech(
    *,
    model: str,
    text: str,
    voice: str,
    response_format: str = "mp3",
    speed: Optional[float] = None,
    extra_params: Optional[Dict[str, Any]] = None,
) -> bytes:
    """
    /v1/audio/speech 文字转语音（JSON 请求 → 二进制音频）
    :param text: 待合成文本（映射上游字段 input）
    :param voice: 音色名（如 alloy / default）
    :param response_format: 音频格式 mp3 / opus / aac / flac / wav / pcm
    :return: 音频二进制 bytes
    """
    if not is_tts_model(model):
        raise InvalidParamError(f"{model} 不是语音合成模型（api_type 应为 audio_speech）")
    body: Dict[str, Any] = {
        "model": model,
        "input": text,
        "voice": voice,
        "response_format": response_format,
    }
    if speed is not None:
        body["speed"] = speed
    if extra_params and isinstance(extra_params, dict):
        body.update(extra_params)
    body["model"] = model
    body["input"] = text
    return await tts_generate_handler(body)


async def transcribe_audio(
    *,
    model: str,
    audio: Union[bytes, bytearray, memoryview],
    filename: str = "audio.wav",
    content_type: Optional[str] = None,
    language: Optional[str] = None,
    prompt: Optional[str] = None,
    response_format: str = "json",
    temperature: Optional[float] = None,
    extra_fields: Optional[Dict[str, str]] = None,
) -> Any:
    """
    /v1/audio/transcriptions 语音转写（multipart/form-data 上传 → JSON 或文本）
    :param audio: 音频文件二进制内容
    :param response_format: json / verbose_json / text / srt / vtt
    :return: response_format 为 text/srt/vtt 时返回 str，否则返回上游 JSON
    """
    if not is_asr_model(model):
        raise InvalidParamError(f"{model} 不是语音转写模型（api_type 应为 audio_transcriptions）")
    body: Dict[str, Any] = {
        "model": model,
        "audio": audio,
        "filename": filename,
        "content_type": content_type,
        "language": language,
        "prompt": prompt,
        "response_format": response_format,
        "temperature": temperature,
        "extra_fields": extra_fields,
    }
    return await audio_transcribe_handler(body)


async def submit_video_generation(
    *,
    model: str,
    prompt: str,
    extra_params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    /v1/videos/generations 视频生成 · 异步任务提交（前台主动轮询版第 1 步）
    返回统一结构: {task_id, status: pending|succeeded|failed, raw_status, video_url, error, raw}
    后续由调用方自行调用 query_video_generation(model=..., task_id=...) 主动轮询
    """
    if not is_video_model(model):
        raise InvalidParamError(f"{model} 不是视频生成模型（api_type 应为 video_generations）")
    body: Dict[str, Any] = {"model": model, "prompt": prompt}
    if extra_params and isinstance(extra_params, dict):
        body.update(extra_params)
    body["model"] = model
    body["prompt"] = prompt
    return await video_submit_handler(body)


async def query_video_generation(
    *,
    model: str,
    task_id: str,
) -> Dict[str, Any]:
    """
    /v1/videos/generations 视频生成 · 任务查询（前台主动轮询版第 N 步）
    返回统一结构: {task_id, status: pending|succeeded|failed, raw_status, video_url, error, raw}
    """
    if not is_video_model(model):
        raise InvalidParamError(f"{model} 不是视频生成模型（api_type 应为 video_generations）")
    return await video_query_handler({"model": model, "task_id": task_id})


async def generate_video(
    *,
    model: str,
    prompt: str,
    poll_interval: Optional[float] = None,
    poll_timeout: Optional[float] = None,
    extra_params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    /v1/videos/generations 视频生成 · 后台轮询便捷版：一次调用内部完成 提交 + 轮询直到成功/失败
    :param poll_interval: 轮询间隔秒（默认读 video_polling.interval 或 5s）
    :param poll_timeout: 总超时秒（默认读 video_polling.timeout 或 600s），超时抛 UpstreamRequestError 并带 task_id
    :return: 统一结构 {task_id, status: succeeded|failed, raw_status, video_url, error, raw, polls}
    """
    if not is_video_model(model):
        raise InvalidParamError(f"{model} 不是视频生成模型（api_type 应为 video_generations）")
    body: Dict[str, Any] = {"model": model, "prompt": prompt}
    if poll_interval is not None:
        body["poll_interval"] = poll_interval
    if poll_timeout is not None:
        body["poll_timeout"] = poll_timeout
    if extra_params and isinstance(extra_params, dict):
        body.update(extra_params)
    body["model"] = model
    body["prompt"] = prompt
    return await video_generate_handler(body)