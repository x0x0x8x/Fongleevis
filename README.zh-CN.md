# Fongleevis · 长任务自主 Agent 运行时

[English](README.md) · **简体中文**

[![License](https://img.shields.io/badge/License-AGPL--3.0-blue.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20Linux-lightgrey.svg)]()
[![Python](https://img.shields.io/badge/Python-3.10%2B-green.svg)]()
[![Release](https://img.shields.io/badge/Download-Release%20便携包-orange.svg)](https://github.com/x0x0x8x/FongleevisHarness/releases)

> **面向长链路复杂任务的分层自主 Agent**：以大模型原生规划驱动任务树生长，让每个小执行节点在干净、隔离的上下文里专注完成一小步。

[核心特色：低认知负载](#核心特色局部小执行节点的上下文隔离) · [时间线记忆](#补充特色仿生时间线记忆系统) · [动态技能装卸](#补充特色动态技能装卸能力按需伸缩) · [中途插话与提前交付](#补充特色执行中随时插话多产物提前交付) · [快速开始](#快速开始)

---

## 核心特色：局部小执行节点的上下文隔离

长任务最容易失败的原因，往往不是模型不够聪明，而是**上下文塞得太满、太杂**：
传统单循环 Agent 把几十步的工具返回、报错堆栈、网页原文全堆进同一个对话框，越到后面越容易忘记最初目标、被无关信息带偏。

Fongleevis 的做法是：**把大任务拆成足够小的执行节点，每个节点拥有独立的上下文空间。**

![局部小执行节点的上下文隔离示意图](images/feature_context_isolation.png)

<table>
  <tr>
    <td width="50%">
      <h4>① 一次只装一个小目标</h4>
      <p>每个小执行节点只需要理解「当前这一小步要做什么、做到什么标准」，不需要通读全局几十步的中间细节。</p>
    </td>
    <td width="50%">
      <h4>② 试错过程不外溢</h4>
      <p>节点内部的工具调用、报错与重试留在自己的小空间里闭环；回到上一层时，只交付该节点完成后的结果。</p>
    </td>
  </tr>
  <tr>
    <td width="50%">
      <h4>③ 按复杂度拆，不一刀切</h4>
      <p>简单任务直接执行；只有复杂分支才继续向下拆分成子任务。任务树非均匀生长，不为拆而拆。</p>
    </td>
    <td width="50%">
      <h4>④ 低认知负载，更稳更省</h4>
      <p>上下文短而聚焦，注意力不被稀释；局部失败只在小范围内重试，不会把错误上下文传染给其他分支。</p>
    </td>
  </tr>
</table>

### 直观对比：步骤变多时，上下文负载如何变化

![上下文负载对比数据图（原理示意）](images/feature_context_load_chart.png)

> [!TIP]
> **用户能直接感受到的好处**：长链路任务不容易「做着做着忘了初衷」；某一步反复试错不会污染后续环节；模型输入更精简，减少无效上下文开销。

---

## 补充特色：仿生时间线记忆系统

记忆直接带来的是一项非常直观的使用体验解放：**不用再操心会话上下文长度，也不用去压缩会话上下文。** 无论一个会话聊得多长、内容多驳杂，历史都自然外置在记忆时间线上，用到哪段取哪段，上下文窗口始终清爽。

![时间线记忆与全局经验召回示意图](images/feature_memory_recall.png)

这套记忆系统的核心不是层级目录，也不是人工连线的知识图谱，而是**仿生人类「顺时间回忆」的习惯**：

| 核心设计 | 为什么好用 |
| --- | --- |
| **会话即召回边界：只在当前时间线内回忆** | 每个会话是一条独立生长的时间线。**会话的作用就是让用户自己控制召回范围**：向量匹配与时间线辐射都只查当前会话这一条时间线，**绝不跨时间线串味**——不同项目、不同话题分开聊，记忆互不污染。 |
| **时间线关联，代替人工/硬编码关联** | **时间上就近的内容默认就是高概率关联**：向量命中若干「靶心」后，沿时间线向前后各取紧邻的几条邻居一起「辐射」召回。关联直接来自时间顺序，**不需要预建海量两两关联边，空间复杂度低**；命中后按条目带回完整原文与全部关联记忆点（附记录时间，方便区分新旧规则）。 |
| **全局经验：跨会话全量随行，同一个坑不踩第二次** | 全局经验独立于任何单条会话时间线，沉淀通用做法、偏好与踩坑教训。它**不参与向量匹配，而是全量无条件加载**（带独立预算保护），无论在哪个会话都会自动随行提供，遇到相似问题**不必重新试错**。 |

- **可视化记忆图谱页**：内置前端气泡星图，可直观查看记忆点与经验的分布，支持在线检索、编辑、删除与整库导入导出（SQLite 单文件上限 256 MB）。
- **删得干净**：删除消息、成对对话或整个会话时，对应的私有记忆与索引一并清理；跨会话的全局通用经验独立保留。

---

## 补充特色：动态技能装卸（能力按需伸缩）

能力不应该是一成不变的固定工具箱。Fongleevis 支持**在运行过程中动态加载、卸载和更新技能**：

<table>
  <tr>
    <td width="50%">
      <h4>热插拔，无需重启服务</h4>
      <p>新增或替换一个技能目录即可被系统识别加载；卸载时同步清理模块缓存，下次使用按最新代码干净加载。</p>
    </td>
    <td width="50%">
      <h4>执行中装卸有保护</h4>
      <p>正在被调用执行的技能不会被强行卸载打断；已禁用或未加载的动态技能不会被误触发。</p>
    </td>
  </tr>
</table>

- **三类能力来源统一协同**：内置基础工具（文件读写、编码自动识别、命令执行等）开箱即用；**动态技能**按领域扩展专业能力；**MCP 外部工具**（兼容 Model Context Protocol，stdio / JSON-RPC 2.0）随时挂载外部生态。
- **为后续「Agent 自己造技能」留好了底座**：技能即插即用，新领域能力可以像插件一样按需补上，不必改动主程序。

---

## 补充特色：执行中随时插话，多产物提前交付

长任务不必是「你发一句、等它跑十分钟、再回你一段」的黑盒。执行过程中双方都能互动，产物也能边做边给。

<table>
  <tr>
    <td width="50%">
      <h4>中途可发消息</h4>
      <p>Agent 还在干活时就能插一句话，系统先判断这句话的性质再处理，而不是粗暴打断一切：</p>
      <ul>
        <li><b>问进度 / 闲聊</b>：即时回答，不会误当成新任务去跑工具</li>
        <li><b>改当前做法</b>（如「配色换成深蓝」）：就地采纳，后续执行立刻按新要求来</li>
        <li><b>新加一个独立任务</b>：排入队列，当前段结束后接续处理，不静默丢消息</li>
      </ul>
    </td>
    <td width="50%">
      <h4>多产物可提前吐出</h4>
      <p>已经做好的部分不用憋到最后——支持在任务未完成时<b>连续提前发出多个阶段产物</b>：</p>
      <ul>
        <li>大纲先好就发大纲、草图先出就发草图，<b>用户马上可以先取用</b></li>
        <li>每条都带「其余仍在执行中」的明确状态说明</li>
        <li>确认属于本任务的产物才写入记忆，未确认部分不乱写历史，收尾也不会丢</li>
      </ul>
    </td>
  </tr>
</table>

---

## 看得见的任务树与实时交互

执行结构直接呈现在 Web 界面上，而不是一个只会转圈的对话框：任务怎么拆、当前做到哪一步、哪些分支已完成，一目了然。

<table>
  <tr>
    <td align="center" width="50%"><img src="images/tree_model1.png" width="360" alt="任务树动画示例 1"></td>
    <td align="center" width="50%"><img src="images/tree_model2.png" width="360" alt="任务树动画示例 2"></td>
  </tr>
  <tr>
    <td align="center"><b>非均匀任务树动态生长</b></td>
    <td align="center"><b>分支推进与状态实时更新</b></td>
  </tr>
</table>

| 交互能力 | 说明 |
| --- | --- |
| **实时进度推送** | 基于 SSE 的流式状态与任务树动画，执行过程透明可见 |
| **结果独立核验** | 交付前由独立核验环节把关，避免「自己说自己做完了」 |
| **软中断控制** | 支持随时请求中止当前推进，保留已有进度与上下文 |
| **深色 / 浅色界面** | 现代 Web UI，适配不同使用习惯 |

---

## 更多能力

| 能力方向 | 支持的功能 |
| --- | --- |
| **图片理解** | 支持对话上传图片或提供图片链接，模型按需查看分析；内置内网地址访问保护（SSRF 拦截） |
| **办公文档处理** | 本地结构化解析 PDF / DOCX / PPTX / XLSX，提取文本、表格与公式并提示潜在风险；支持生成文档交付 |
| **模型媒体接口** | 模型网关内置文生图、语音转写、语音合成、视频生成等接口，便于接入上层应用（取决于所接模型服务） |
| **安全与防护** | 预定义安全规则（禁访路径、只读路径、自定义规则）+ ConfigGuard 配置防篡改保护、密钥自动随机生成 |
| **便携部署** | PyInstaller 独立发行包，无需预装 Python；支持 Windows / Linux；监听本机回环地址、端口自动避让 |

安全防护的核心是**「不打扰」**：你可以通过**预定义规则**（禁访目录、只读目录或自定义安全规则）明确划定**不许做的操作**；**除此以外不会反复审批打断你，直到任务安静跑完。**

---

## 快速开始

### 方式 A：下载发行包（最省事，无需 Python 环境）

1. 从 [Releases](https://github.com/x0x0x8x/FongleevisHarness/releases) 下载对应平台的压缩包（Windows 为 `FongleevisHarness-<版本>-windows-x64.zip`，Linux 为 `FongleevisHarness-<版本>-linux-x64.tar.gz`），解压。
2. 运行 `FongleevisHarness.exe`（Windows）或 `./FongleevisHarness`（Linux）。
   - 自动在本地启动服务（默认 `127.0.0.1`，端口被占用时自动顺延）并打开浏览器。
   - 所有运行数据都写入程序旁边的 `data/` 目录；**卸载只需关闭进程、删除解压目录**，无注册表或服务残留。
3. 填入你的模型 API Key：打开 Web 界面的配置管理页修改，或直接编辑 `data/config.json`（默认占位 Key 会在填入真实 Key 后自动解除保护，无需重启）。

### 方式 B：源码一键脚本运行

<details>
<summary><b>点击展开：Windows / Linux 一键启动与手动安装命令</b></summary>

**Windows**

```bat
git clone https://github.com/x0x0x8x/FongleevisHarness.git
cd FongleevisHarness
start_for_windows.bat
```

**Linux**

```bash
git clone https://github.com/x0x0x8x/FongleevisHarness.git
cd FongleevisHarness
chmod +x start_for_linux.sh
./start_for_linux.sh
```

一键脚本会自动：创建 `.venv` → 安装依赖 → 生成 `fastapi_framework/.env` 随机密钥 → 启动服务。
随后到 Web 配置管理页（或 `fastapi_framework/app/agent/api/config.json`）填入真实的模型 API Key 即可开始对话。

如需手动安装依赖：

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate     Linux: source .venv/bin/activate
pip install -r requirements_windows.txt   # Linux 使用 requirements_linux.txt
```

</details>

> [!NOTE]
> 本地嵌入模型默认支持开箱即用的轻量编码回退；如需启用本地 `bge-m3` 语义编码，可在 `.venv` 中额外安装 CPU 版 PyTorch 与 `sentence-transformers`。

---

## 前端可插拔

后端通过统一的 [`/agent` 前端协议](FRONTEND_PROTOCOL.md) 对外提供服务，支持任意独立域名前端跨域对接。协议覆盖会话管理、流式对话、记忆可视化、动态技能与人在环交互，并附带 [TypeScript 类型定义](protocol.d.ts)、零依赖的[纯离线验证脚本](protocol_verify.py)、[能力验收 case 清单](protocol_cases.json)（按必须/补充功能分级判定第三方前端是否可用）与可选的[前端对接探针](protocol_probe.js)，方便独立替换前端并验收对接结果。

可通过 `SFA_AGENT_API_TOKEN` 开启 Bearer 鉴权，通过 `SFA_CORS_ALLOW_ALL=0` 收回跨域放行。

## 许可证

本项目采用 [GNU Affero General Public License v3.0](LICENSE)（AGPL-3.0）开源许可。
各历史版本的授权边界说明见英文版 [README](README.md#licensing-scope-and-version-history)。
