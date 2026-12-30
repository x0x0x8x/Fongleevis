# Fongleevis · Autonomous Agent Runtime for Long-Horizon Tasks

**English** · [简体中文](README.zh-CN.md)

[![License](https://img.shields.io/badge/License-AGPL--3.0-blue.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20Linux-lightgrey.svg)]()
[![Python](https://img.shields.io/badge/Python-3.10%2B-green.svg)]()
[![Release](https://img.shields.io/badge/Download-Release%20Package-orange.svg)](https://github.com/x0x0x8x/FongleevisHarness/releases)

> **A hierarchical, LLM-native Agent runtime for long-horizon complex tasks**: plans grow dynamically as a task tree, and every small execution node focuses on one step inside its own clean, isolated context.

[Core Feature: Low Cognitive Load](#core-feature-context-isolation-in-small-execution-nodes) · [Timeline Memory](#biomimetic-timeline-memory-system) · [Dynamic Skills](#dynamic-skill-loading-and-unloading) · [Mid-Task Steering & Early Delivery](#mid-task-steering-and-early-multi-artifact-delivery) · [Quick Start](#quick-start)

---

## Core Feature: Context Isolation in Small Execution Nodes

Long-horizon tasks rarely fail because the model isn't smart enough — they fail because the **context gets too crowded and noisy**: single-loop agents pile dozens of tool outputs, stack traces, and raw web pages into one conversation, gradually losing the original goal.

Fongleevis takes a different approach: **decompose large tasks into small execution nodes, each with its own isolated context space.**

![Context isolation in small execution nodes](images/feature_context_isolation_en.png)

<table>
  <tr>
    <td width="50%">
      <h4>1. One small goal at a time</h4>
      <p>Each execution node only needs to know what this specific step requires and what done looks like — not the intermediate details of dozens of other steps.</p>
    </td>
    <td width="50%">
      <h4>2. Trial-and-error stays local</h4>
      <p>Tool calls, errors, and retries iterate inside the node's own loop. When returning to the parent level, only the completed result is handed back.</p>
    </td>
  </tr>
  <tr>
    <td width="50%">
      <h4>3. Splits by complexity, not dogma</h4>
      <p>Simple tasks execute directly; only complex branches decompose further. The task tree grows non-uniformly — structure appears only where it is needed.</p>
    </td>
    <td width="50%">
      <h4>4. Lower cognitive load</h4>
      <p>Short, focused context keeps attention sharp. Local failures retry locally instead of contaminating sibling branches with noisy error context.</p>
    </td>
  </tr>
</table>

### At a Glance: Context Load as Steps Grow

![Context load comparison chart (conceptual illustration)](images/feature_context_load_chart_en.png)

> [!TIP]
> **What you actually feel**: long tasks are far less likely to "forget their original goal halfway through"; repeated trial-and-error on one branch doesn't poison the rest; model inputs stay leaner, cutting wasted context tokens.

---

## Biomimetic Timeline Memory System

Memory brings an immediate, tangible relief: **you never have to worry about session context length, and there is no need to compress session context.** No matter how long or sprawling a conversation becomes, history lives naturally on an external memory timeline — recalled only when relevant, keeping the active context window clean.

![Timeline memory and global experience recall](images/feature_memory_recall_en.png)

This is not a hierarchical folder tree, nor a manually linked knowledge graph — it mimics how humans **recall along time**:

| Design | Why it works |
| --- | --- |
| **Session = recall boundary** | Each session is its own growing timeline. **Sessions let users control the recall scope themselves**: vector matching and timeline radiation search *only* the current session's timeline — **never cross-contaminating other timelines**. Separate projects or topics stay cleanly isolated in separate chats. |
| **Time-based association over manual links** | **Items close in time are highly likely to be related**: when vector search hits a "bullseye" memory cue, nearby neighbors immediately before and after it on the timeline are recalled together via "radiation". Associations come directly from timestamps — **no massive pairwise link tables, low space complexity**. Hits return full source text plus all related memory cues (with timestamps to tell newer rules from older ones). |
| **Global experience: full, cross-session, no repeated pitfalls** | Global experience lives outside any single session timeline, capturing reusable practices, preferences, and lessons from failures. It **does not rely on vector matching — it is loaded in full, unconditionally** (with its own protected token budget), accompanying every session so past mistakes aren't repeated. |

- **Visual memory graph page**: a built-in bubble-graph view to explore memories and experiences, with online search, editing, deletion, and full SQLite database import/export (single file up to 256 MB).
- **Clean deletion**: deleting a message, a paired request/response turn, or an entire session cascades to its private memories and vector index, while cross-session global experience is preserved.

---

## Dynamic Skill Loading and Unloading

Capabilities shouldn't be a frozen toolbox. Fongleevis supports **loading, unloading, and updating skills at runtime**:

<table>
  <tr>
    <td width="50%">
      <h4>Hot-swap without restarts</h4>
      <p>Adding or replacing a skill directory is picked up dynamically; unloading clears cached modules so the next invocation loads clean code.</p>
    </td>
    <td width="50%">
      <h4>Protected while running</h4>
      <p>A skill currently executing cannot be forcibly unloaded mid-run; disabled or unloaded dynamic skills are never accidentally triggered.</p>
    </td>
  </tr>
</table>

- **Three capability sources working together**: built-in base tools (file I/O with automatic encoding detection, shell execution, etc.) out of the box; **dynamic skills** for domain-specific capabilities; **MCP external tools** (Model Context Protocol, stdio / JSON-RPC 2.0) to tap into external ecosystems on demand.
- **Foundation for agent-built skills**: plug-and-play skills mean new domain capabilities can be added like plugins, without modifying the core runtime.

---

## Mid-Task Steering and Early Multi-Artifact Delivery

Long tasks don't have to be a black box where you send one prompt, wait ten minutes, and get one big reply. You can interact while it works, and finished pieces can be delivered early.

<table>
  <tr>
    <td width="50%">
      <h4>Send messages mid-task</h4>
      <p>Drop a message while the agent is working — it classifies the message first instead of blindly interrupting everything:</p>
      <ul>
        <li><b>Status check / chat</b>: answered immediately without triggering stray tool runs</li>
        <li><b>Adjust current approach</b> (e.g. "make the accent color dark blue"): adopted in place, subsequent steps follow the new constraint</li>
        <li><b>New independent task</b>: queued cleanly and handled after the current segment, never silently dropped</li>
      </ul>
    </td>
    <td width="50%">
      <h4>Deliver multiple artifacts early</h4>
      <p>Finished pieces don't have to wait for the final answer — the agent can <b>emit several interim deliverables in sequence</b> while still working:</p>
      <ul>
        <li>Outline ready? Get the outline. Draft ready? Get the draft — <b>usable right away</b></li>
        <li>Each item clearly carries a "rest still running" status</li>
        <li>Only confirmed deliverables are committed to memory; unconfirmed work isn't written as history and nothing is lost at wrap-up</li>
      </ul>
    </td>
  </tr>
</table>

---

## Visible Task Tree and Real-Time Interaction

The execution structure is laid out on the web UI rather than hidden behind a spinning spinner: how the task decomposes, which branch is active, and what's done are all visible at a glance.

<table>
  <tr>
    <td align="center" width="50%"><img src="images/tree_model1.png" width="360" alt="Task tree animation example 1"></td>
    <td align="center" width="50%"><img src="images/tree_model2.png" width="360" alt="Task tree animation example 2"></td>
  </tr>
  <tr>
    <td align="center"><b>Non-uniform task tree growing live</b></td>
    <td align="center"><b>Branch progress and live status updates</b></td>
  </tr>
</table>

| Capability | Details |
| --- | --- |
| **Live progress streaming** | SSE-based streaming updates and task tree animation keep execution transparent |
| **Independent verification** | Delivery is checked by an independent verification pass instead of "self-declaring done" |
| **Soft interruption** | Request a stop at any time while preserving progress and context |
| **Dark / light theme** | Modern web UI for different preferences |

---

## More Capabilities

| Area | What's supported |
| --- | --- |
| **Image understanding** | Upload images in chat or pass image URLs for on-demand analysis; built-in SSRF protection against internal network targets |
| **Office document processing** | Local structured parsing of PDF / DOCX / PPTX / XLSX (text, tables, formulas, plus potential-risk hints); generate documents as deliverables |
| **Model media endpoints** | Gateway-level text-to-image, audio transcription, TTS, and video generation interfaces for upper-layer integrations (depends on your model provider) |
| **Safety & protection** | Predefined safety rules (restricted paths, read-only paths, custom rules) + ConfigGuard tamper protection + auto-generated random secrets |
| **Portable deployment** | PyInstaller standalone packages (no Python install required); Windows / Linux; binds to loopback with automatic port fallback |

Safety is designed around **"don't interrupt me"**: use **predefined rules** (restricted directories, read-only directories, or custom safety rules) to specify **what must not be done** — **beyond that, it won't keep nagging you for approvals and will run quietly until the task is done.**

---

## Quick Start

### Option A: Download a Release Package (easiest, no Python needed)

1. Download the archive for your platform from [Releases](https://github.com/x0x0x8x/FongleevisHarness/releases) (`FongleevisHarness-<version>-windows-x64.zip` for Windows, `FongleevisHarness-<version>-linux-x64.tar.gz` for Linux) and extract it.
2. Run `FongleevisHarness.exe` (Windows) or `./FongleevisHarness` (Linux).
   - Starts a local server automatically (binds `127.0.0.1`, default port `5000` with automatic fallback if occupied) and opens your browser.
   - All runtime data is written to the sibling `data/` folder; **uninstalling is just stopping the process and deleting the extracted folder** — no registry keys or Windows services left behind.
3. Add your model API key: edit it in the web Config Manager page, or directly in `data/config.json` (the placeholder key guard lifts automatically once a real key is set, no restart needed).

### Option B: Run from Source with One-Click Scripts

<details>
<summary><b>Click to expand: Windows / Linux startup scripts & manual install commands</b></summary>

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

The one-click scripts create `.venv`, install dependencies, generate random keys in `fastapi_framework/.env`, and start the server.
Then fill in a real model API key in the web Config Manager page (or `fastapi_framework/app/agent/api/config.json`).

To install dependencies manually:

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate     Linux: source .venv/bin/activate
pip install -r requirements_windows.txt   # Linux: requirements_linux.txt
```

</details>

> [!NOTE]
> Local embedding works out of the box with a lightweight built-in hash encoder fallback. For local `bge-m3` semantic embeddings, additionally install CPU PyTorch and `sentence-transformers` into `.venv`.

---

## Pluggable Frontend

The backend exposes one unified [`/agent` frontend protocol](FRONTEND_PROTOCOL.md) and supports a frontend hosted on any independent domain via CORS. It covers session management, SSE-based chat (streamed thinking/progress events with the complete reply in `done.reply`), memory visualization, dynamic skills, and human-in-the-loop interaction, with [TypeScript definitions](protocol.d.ts), a dependency-free [offline verification script](protocol_verify.py), a [case catalog](protocol_cases.json) that grades a third-party frontend on required vs. optional capabilities, and an optional [frontend probe](protocol_probe.js) for deeper response-parsing checks.

Enable Bearer authentication with `SFA_AGENT_API_TOKEN`, or restrict cross-origin access with `SFA_CORS_ALLOW_ALL=0`.

---

## License & Commercial

Fongleevis-agent is licensed under the **GNU Affero General Public License v3.0 (AGPL-3.0)** ([`LICENSE`](LICENSE)).

AGPL-3.0 is intended to keep modifications and network-accessible deployments within the same open-source licensing model.

For proprietary integration, enterprise deployment, custom development, or other use cases that cannot comply with AGPL-3.0, commercial licensing is available.

### Licensing Scope and Version History

Each copy of this software is governed by the license terms stated in the `LICENSE` file and corresponding version (commit) of that specific copy.

Starting from commit `1797f5f` (December 27, 2026) and all subsequent commits, tags, and binary releases (including `v1.0.0`), Fongleevis-agent is distributed under the **GNU Affero General Public License v3.0 (AGPL-3.0)** stated in the root `LICENSE` file.

This change applies prospectively and does not retroactively revoke licenses already granted for earlier copies. Earlier commits or releases obtained with different license terms (such as GPLv3, or an accompanying GPLv3 `LICENSE` file) remain governed by those original terms. For historical commits in this repository where no license file was present, the copyright holder offers the code under AGPL-3.0 as well.

### Commercial Licensing

Available for:

* proprietary integration
* enterprise deployment
* custom feature development
* deployment assistance
* technical support
* training and consulting

**Commercial inquiries:** [476706568@qq.com](mailto:476706568@qq.com)

---

> **Don't make the context bigger. Make the problem smaller.**
>
> **Complexity is not a problem to be solved, but a structure to be organized.**
>
> — Fongleevis
