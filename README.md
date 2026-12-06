# codex-mcp-bridge

基于 **`uv` + Python 3.12 + 官方 `mcp` (`MCPServer`) SDK** 构建的轻量 MCP `stdio` 桥接服务，用于将本地 OpenAI `codex app-server`（JSON-RPC 2.0）安全、干净地接入 Antigravity、Claude Code 或其他支持 MCP 的客户端。

## 核心特性

- **抗噪音输出**：自动吞掉 `item/agentMessage/delta`、`item/commandExecution/outputDelta` 等流式刷屏日志，只向主控 Agent 返回 `thread_id`、`status`、`final_message`、`changed_files`、命令执行摘要（仅失败命令附带末尾 25 行输出）与审批拦截原因。
- **完整的线程与轮次控制**：
  - `codex_start`：开启干净的 Codex 线程执行独立子任务（支持同步等待或 `wait_seconds=0` 异步启动）
  - `codex_continue`：在单任务返工闭环内自动 `thread/resume` 并继续上下文
  - `codex_fork`：基于现有线程分叉试错，不污染原上下文
  - `codex_steer`：对运行中的任务中途纠偏插话（`turn/steer`）
  - `codex_interrupt`：优雅打断当前轮次（`turn/interrupt`）
  - `codex_status` / `codex_list_threads`：查询任务进度与恢复历史线程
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

### 3. （可选）配置主控 Agent 协作规则

参考 [`examples/antigravity_orchestrator_rule.md`](examples/antigravity_orchestrator_rule.md)，将其加入你的全局或项目规则文件（如 `AGENTS.md` / `.agents/rules/` / `CLAUDE.md`），让主控 Agent 专注把控方向、调用 `codex-bridge` 编码并在验收真实 `git diff` 与测试后向你汇报。

---

## 模型与推理强度

| MCP 工具 | `model` | `effort` |
| --- | --- | --- |
| `codex_start` | 指定新线程及首轮使用的模型，省略时使用桥接默认值 | 指定首轮的推理强度，省略时使用桥接默认值 |
| `codex_continue` | 覆盖继续执行时使用的模型，省略时沿用线程设置 | 覆盖本轮的推理强度，省略时沿用线程设置 |
| `codex_fork` | 覆盖分叉线程及其首轮使用的模型，省略时沿用源线程设置 | 覆盖分叉后首轮的推理强度，省略时沿用源线程设置 |

可通过 `--model` 或 `CODEX_DEFAULT_MODEL` 设置默认模型，通过 `--effort` 或
`CODEX_DEFAULT_EFFORT` 设置默认推理强度。命令行参数优先于对应的环境变量。
这些默认值用于 `codex_start`，两项均可单独设置。若某项未配置，Codex 会使用自身设置。

工具会去掉 `model` 和 `effort` 两端的空白字符，并拒绝空字符串或纯空白字符串。
`effort` 的取值包括 `none`、`minimal`、`low`、`medium`、`high` 和 `xhigh`，
具体支持的取值取决于所用模型。

## 本地测试

```bash
uv run python -m unittest discover -s tests -v
```
