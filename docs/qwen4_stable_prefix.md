# Qwen4 稳定系统请求与重放基准

仅 `qwen/Qwen4-35B-A3B` 的普通 agent 请求使用此布局。首条 system 保留角色策略，将其中的 `{workspace}` 引用改为指向接下来的 `[Runtime workspace]` 运行时通知；通知位于全部会话历史和用户内容之前。真实路径仍只由当前 `AgentRuntime` 注入，工具的 workspace、会话存储和权限不变。此转换不落盘到会话历史；切换到别的模型仍使用原布局。上下文整理的专用模型请求不变。仅 Qwen4 的请求副本按函数名排序并递归固定 JSON 对象键顺序，不改变 schema 值或数组顺序。不会用预热快照覆盖实际运行工具。

## 生成 replay JSON（不接触模型）

分别在各自部署树使用 Web 同款 Python 运行；若 Web 用 `CHAT_AI_CONFIG` 指向别的文件，传同一个 `--config`。分别用 `--variant A` 和 `--variant B` 输出换尾对照：

```sh
# 宿主：在 /home/zhong/mydisk/tools/chat_ai 中
/home/zhong/mydisk/miniconda3/envs/chat-ai-py313/bin/python -B -m agent.cli.qwen4_baselines --site host --variant A --output /tmp/qwen4-host-replay
# KVM：在 /home/zhong/chat_ai 中
/home/zhong/miniforge3/envs/chat-ai-py313/bin/python -B -m agent.cli.qwen4_baselines --site kvm --variant A --output /tmp/qwen4-kvm-replay
```

脚本用临时存储建立空白主、子运行时，通过应用本身装配模板、时间通知和启用工具（包含本地 MCP initialize/list_tools），共用正式 OpenAI body 构造器。它不读取现有会话，也不执行工具或请求模型。路径、时间和末条用户输入均是合成数据；不含网关凭据。不覆盖已有输出。当前唯一通过审阅的 MCP 集合是 web 的三个工具；若不可用、有新增工具或 schema 内容变化，导出拒绝。要预热变化后的根，应首先审核部署模板和真实 schema 无私有信息，再更新审阅摘要并重导，两站不能用一套猜测 schema 代替实际发现。运行时工具随可用性或后续 `enable_mcp` 变化时，缓存根也可能变化。

## 预热与验收边界

将文件原样发给该站已有授权的 `/v1/chat/completions` 可做文本预热/验收；文件流式输出且仅请求 1 个生成 token。若要测试仅首条 system+工具的预热请求，对文件使用 `jq '.messages = .messages[:1]'`（不要改工具、工具顺序、system 或模板参数）。不要用 `tool_choice: none` 试图禁止工具：该字段会使 Strata 去掉工具定义；本流程只记录响应，不执行响应中的任何工具调用。主/子及 A/B 要保持服务器 tokenizer/模板和有效 reasoning effort 一致；请求遵循部署的既有 effort 默认值，不写死。不要把缓存根等同于权限隔离，也不要把同进程 live 追加、tokenizer 缓存或首个 SSE 帧当成模型前缀命中。真正命中及是否可用于带图请求需用已授权的模型实测/引擎日志验证。

**不热更新**：这是一组 Python 源代码改动，独立导出立即可用，已运行 Uvicorn 仍用旧代码。下次获准维护时，等待在途请求/子任务结束，于宿主和 KVM 各运行 `systemctl --user restart chat_ai.service`，检查 `systemctl --user is-active chat_ai.service` 及新 `MainPID`。不需要改动或重启模型、网关或 SSH 隧道。不要在承载当前会话时重启其 Web 进程。
