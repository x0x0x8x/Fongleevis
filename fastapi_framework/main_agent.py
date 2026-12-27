# -*- coding: utf-8 -*-
"""Agent 独立命令行入口（跳过 website，无 UI）。

用法：
    python main_agent.py
    python main_agent.py --session <会话ID>   # 继续已有会话
    python main_agent.py --list              # 列出已有会话
    python main_agent.py --verbose           # 显示执行进度

说明：
    - 纯文本命令行交互，不启动 HTTP 服务，不加载 sweetmido / iptv / paint / 静态前端页面；
    - 多模态受限：不能直接传入图片/文档附件或 data URL，请在文字中给出本机文件路径
      （或 http(s) 地址），由 agent 在执行阶段自行调用 request_media 读取。
"""
from app.agent.cli import run_cli


if __name__ == "__main__":
    raise SystemExit(run_cli())
