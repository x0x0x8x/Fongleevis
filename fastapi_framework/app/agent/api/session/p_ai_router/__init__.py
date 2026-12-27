"""
AI Router - 统一 LLM 网关 【对外门面】
零改动对外接口，业务导入保持不变
"""
from ._router_api import (
    chat_completions,
    chat_completions_stream,
    generate_image,
    generate_speech,
    transcribe_audio,
    submit_video_generation,
    query_video_generation,
    generate_video,
)
from ._parser import ResponseParser, extract_llm_content, is_error_response
from ._config import (
    reload_config,
    set_log_level,
    get_log_level,
    print_connection_stats,
    get_connection_stats,
    get_multimodal_capabilities,
    supports_multimodal,
    get_model_multimodal_prompt,
)
from ._embedding_rerank import create_embedding, rerank
from ._exceptions import RouterBaseError, ModelNotFoundError, UpstreamRequestError, InvalidParamError

__all__ = [
    # LLM 对话主接口（纯文本 + 多模态内容块数组）
    "chat_completions",
    "chat_completions_stream",
    # 多媒体独立协议接口（生图 / TTS / 语音转写 / 视频生成）
    "generate_image",
    "generate_speech",
    "transcribe_audio",
    "submit_video_generation",
    "query_video_generation",
    "generate_video",
    # 响应解析工具
    "ResponseParser",
    "extract_llm_content",
    "is_error_response",
    # 配置管理
    "reload_config",
    "set_log_level",
    "get_log_level",
    # 模型多模态能力（由转发层模型配置提供，供编排层动态注入提示）
    "get_multimodal_capabilities",
    "supports_multimodal",
    "get_model_multimodal_prompt",
    # 连接统计
    "print_connection_stats",
    "get_connection_stats",
    # Embedding & Rerank
    "create_embedding",
    "rerank",
    # 自定义异常
    "RouterBaseError",
    "ModelNotFoundError",
    "UpstreamRequestError",
    "InvalidParamError",
]
