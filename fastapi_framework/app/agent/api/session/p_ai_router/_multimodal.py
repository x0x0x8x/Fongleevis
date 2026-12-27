"""
_multimodal.py
多媒体独立协议处理器汇总（生图 / TTS / 语音转写 / 视频生成）
理解型多模态（图片/视频/音频输入）已并入 chat_completions / chat_completions_stream 的
content 内容块数组（按模型 multimodal 能力放行），不在此模块单独导出接口
"""
from ._media_generate import (
    image_generate_handler,
    tts_generate_handler,
    video_generate_handler,
    video_submit_handler,
    video_query_handler,
)
from ._media_audio_transcribe import audio_transcribe_handler

# 对外统一导出
__all__ = [
    "image_generate_handler",
    "tts_generate_handler",
    "video_generate_handler",
    "video_submit_handler",
    "video_query_handler",
    "audio_transcribe_handler",
]
