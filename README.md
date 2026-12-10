# codex-mcp-bridge

基于 **`uv` + Python 3.12 + 官方 `mcp` (`MCPServer`) SDK** 构建的轻量 MCP `stdio` 桥接服务，用于将本地 OpenAI `codex app-server`（JSON-RPC 2.0）安全、干净地接入 Antigravity、Claude Code 或其他支持 MCP 的客户端。

## 核心特性

- **抗噪音输出**：自动吞掉 `item/agentMessage/delta`、`item/commandExecution/outputDelta` 等流式刷屏日志；默认精简 `commands_run`（单行预览 ≤160 字符，失败命令仅保留末尾 10 行报错；排错时可传 `include_command_bodies=True` 展开完整命令与输出），只向主控 Agent 返回 `thread_id`、`status`、`final_message`、`changed_files`、轻量化 `diff_stat`（改动文件与 `+增/-删` 行数统计）与审批拦截原因。
- **完整的线程与轮次控制**：
  - `codex_start`：开启干净的 Codex 线程执行独立子任务（支持同步等待或 `wait_seconds=0` 异步启动）
  - `codex_continue`：在单任务返工闭环内自动 `thread/resume` 并继续上下文，支持 `sandbox` 与 `approval_policy` 按轮次覆盖
  - `codex_fork`：基于现有线程分叉试错，支持 `sandbox` 与 `approval_policy` 覆盖，不污染原上下文
  - `codex_steer`：对运行中的任务中途纠偏插话（`turn/steer`）
  - `codex_interrupt`：优雅打断当前轮次（`turn/interrupt`）
  - `codex_status` / `codex_list_threads`：查询任务进度与恢复历史线程（返回 `status` 及本进程追踪的 `active_turn_status`）
- **双向审批保护**：内置 `ApprovalGuard`（`workspace_auto` / `auto_all` / `strict`），拦截高危命令、工作区外写入和未经授权的权限升级，并将拦截细节透传给编排 Agent。

---

## 前置要求

1. 已安装并登录 OpenAI Codex CLI（支持 `codex app-server --listen stdio://`）
2. 已安装 [`uv`](https://docs.astral.sh/uv/)（用于自动管理 Python 3.12+ 与依赖环境）

---

## 部署步骤

### 1. 克隆并初始化环境

```bash
git clone https://github.com/coxine/codex-mcp-bridge codex-mcp-bridge
cd codex-mcp-bridge
uv sync
```

`uv sync` 会自动根据 `.python-version` 与 `uv.lock` 准备 Python 3.12 环境及 `mcp` SDK。

### 2. 配置 MCP Host

默认情况下，桥接器会自动按以下顺序查找 `codex` 可执行文件：
1. 环境变量 `CODEX_BIN` 或参数 `--codex-bin`
2. 系统 `PATH` 中的 `codex`
3. `~/.local/bin/codex`

将以下配置添加到你的 MCP 配置文件（例如 Antigravity 的 `~/.gemini/config/mcp_config.json`，参见 [`examples/mcp_config.snippet.json`](examples/mcp_config.snippet.json)），并将其中的 `/path/to/codex-mcp-bridge` 替换为你的实际克隆目录：

```json
{
  "mcpServers": {
    "codex-bridge": {
      "command": "uv",
      "args": [
        "run",
        "--no-sync",
        "--directory",
        "/path/to/codex-mcp-bridge",
        "codex-mcp-bridge",
        "--approval-mode",
        "workspace_auto",
        "--sandbox",
        "workspace-write",
        "--wait-seconds",
        "120"
      ]
    }
  }
}
```

> 如果你的 `codex` 不在默认 `PATH` 或 `~/.local/bin/codex` 下，可在 `"args"` 中追加 `"--codex-bin", "/path/to/codex"`，或通过 `"env": { "CODEX_BIN": "/path/to/codex" }` 指定。

### 3. （可选）配置主控 Agent 协作规则与 `AGENTS.md`

* **主控侧协作规则**：参考 [`examples/antigravity_orchestrator_rule.md`](examples/antigravity_orchestrator_rule.md)，将其加入你的全局或项目规则文件（如 `.agents/rules/` / `CLAUDE.md` / 全局 Skill），让主控 Agent 专注把控方向、调用 `codex-bridge` 编码并在验收真实 `git diff` 与测试后向你汇报。
* **仓库级双端契约（`AGENTS.md` 参考模板）**：参考 [`examples/AGENTS.md`](examples/AGENTS.md)，可直接复制到业务仓库根目录作为 `AGENTS.md`。模板沉淀了多智能体协作中的核心工程实践：
  * **角色与不变量分工**：主控给出问题现象、系统级不变量与反例约束，不替 Codex 拍板局部改法；Codex 负责全链路实现、单测补全并在遇阻时如实上浮，禁止越权 `git push` 或绕过沙箱。
  * **Worktree 隔离与独立验收**：一功能一 `git worktree`；同一任务内用 `codex_continue` 返工收敛（≤ 2～3 轮），跨任务/试错用 `codex_start` 或 `codex_fork`；完成后先看 `diff_stat`，再由独立只读 reviewer 核对真实 `git diff` 与全量测试。
  * **阶段性提权**：日常保持 `workspace-write` + `on-request`；仅在需要短时真机/环境冒烟验证时，通过 `codex_continue` 显式放宽 `sandbox` 与 `approval_policy` 并限定白名单边界。
  * **单任务与多路并发调度**：单任务直接等待或长轮询 `codex_status`；多路并行先建独立 `worktree`，再用带 MCP 权限的 subagent 各自托管等待（遇 `denied_approvals` / `pending_user_input` 立即上报），且**调度与最终验收分离**。

---

## 参数说明（模型、推理强度、沙箱与精简输出）

| MCP 工具 | `model` / `effort` | `sandbox` / `approval_policy` | 摘要与排查参数 |
| --- | --- | --- | --- |
| `codex_start` | 指定新线程及首轮的模型/推理强度 | 指定新线程默认沙箱与审批策略 | 默认返回 `diff_stat` 与单行命令摘要；可选 `include_diff`、`include_command_bodies` |
| `codex_continue` | 覆盖本轮的模型/推理强度 | 按轮次覆盖沙箱策略与审批策略（已加载线程直接透传 `turn/start`） | 同上 |
| `codex_fork` | 覆盖分叉线程及首轮的模型/推理强度 | 覆盖分叉线程的沙箱策略与审批策略 | 同上 |
| `codex_status` | — | — | 支持 `wait_seconds` 长等待，可选 `include_diff`、`include_command_bodies` |
| `codex_list_threads` | — | — | 返回服务端 `status` 与本进程活跃轮次 `active_turn_status` |

* 可通过 `--model` / `CODEX_DEFAULT_MODEL` 与 `--effort` / `CODEX_DEFAULT_EFFORT` 设置默认值（CLI 参数优先于环境变量）。
* 工具会去掉 `model` 和 `effort` 两端的空白字符，并拒绝空字符串或纯空白字符串；`effort` 取值包括 `none`、`minimal`、`low`、`medium`、`high`、`xhigh`。
* 若客户端对单次 MCP 调用有超时限制（如 180s），建议将 `wait_seconds` 保持在 `<= 150` 秒，超长任务配合 `codex_status(wait_seconds=120)` 或在主控侧用子智能体（subagent）并行托管。

## 本地测试

```bash
uv run python -m unittest discover -s tests -v
```
