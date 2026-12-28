# chat_ai

一个同时提供 CLI 与 Web 的 Agent 框架，支持模型与工具循环、主子 Agent、工具审批、运行中引导、图像输入和自动上下文整理。
CLI 与 Web 共用运行时、状态更新和事件协议；模型推理、MCP 服务及网络代理独立部署。

## 项目结构

```text
agent/core/       Agent 装配、会话运行时、取消与子任务监控
agent/workflows/turn/  LangGraph 单轮流程（graph.py 装配，nodes.py 执行与分支）
agent/model/      模型目录、provider、HTTP 客户端与请求消息组装
agent/agentsessionstate/   状态类型与更新、历史恢复、上下文整理、配置
agent/tools/      本地工具、统一路由、审批、输出落盘与 MCP 客户端
agent/storage/    SQLite 会话摘要与图片元数据、JSONL 事件、附件与报告
agent/cli/        命令行交互
agent/web/        FastAPI、SSE 与 React/TypeScript 前端
services/model_gateway/  独立 GPT / DeepSeek API 网关（可选）
prompts/         主 Agent、子 Agent、上下文整理提示词
config.example.yaml  CLI/Web 配置示例
deploy/enterprise/  可选的 OIDC 入口与隔离执行集成
local/           本机运维目录（Git 忽略，非项目依赖）
```

保持代码简洁、职责清晰；简单状态操作集中管理，复杂变更单独成模块。界面逻辑不进入核心，不为拆分增加无必要的封装。

单轮执行由 LangGraph 编排，主、子 Agent 共用同一张图。模型流式事件、顺序工具批次、用户引导和历史存储继续使用现有运行层；单轮图不启用 checkpoint。

## 仓库与部署边界

同一套代码可运行本地 CLI/Web 或隔离的企业 Web，不需要维护两套应用。
Git 跟踪源码、依赖声明、通用模板、合成测试和使用说明。实际的模型目录、账号与权限配置、密钥、数据库、日志、构建制品，以及绑定主机的发布、隧道、systemd 和回滚手册留在实例目录或本机忽略的 `local/`，不随代码推送。`deploy/` 不是某台服务器的备份。

可选组件：[企业 Web 与执行隔离](deploy/enterprise/README.md)、[云模型网关](services/model_gateway/README.md)、[BGE 嵌入](services/bge_embedding/README.md)、[BGE 重排](services/bge_reranker/README.md)、[MCP 客户端](agent/tools/mcp/README.md)。企业 Web 不继承本地实例工具；可由部署方为登录账号按白名单启用企业 MCP 与隔离文件发送。

## 安装与运行

可使用 Conda Python 3.13；SQLite 必须 >= 3.51.3。前端需要 Node.js 20.19+ 或 22.12+。
在项目根目录执行：

```bash
conda create -n chat-ai-py313 python=3.13.2 'sqlite>=3.51.3' pip
conda activate chat-ai-py313
python -m pip install -e .
cp -n config.example.yaml config.yaml
cp -n agent/model/providers/providers.example.yaml agent/model/providers/providers.yaml
```

编辑本地 `providers.yaml`，填入已授权的模型端点和模型 ID；如果需要凭据，只通过环境注入。示例域名不会连接真实模型。

### Web 使用

首次启动 Web 先构建前端，再回到项目根目录启动后端：

```bash
conda activate chat-ai-py313
cd agent/web/frontend
npm ci
npm run build
cd ../../..
python -m uvicorn agent.web.app:app --host 127.0.0.1 --port 8764
```

服务正常运行时使用一次 Ctrl+C（或 SIGTERM）即可退出，即使浏览器仍保持 SSE
连接。请保留 uvicorn 默认的 lifespan（不要传 `--lifespan off`）：应用启动时会
转发并保留服务器原有信号处理，同时通知 SSE 结束，再由 uvicorn 正常排空请求。
嵌入非主线程的 ASGI 服务应由宿主负责取消长连接；若部署环境还包含可能阻塞的
第三方请求，可额外设置 `--timeout-graceful-shutdown 10` 作为退出时间上限。
退出回归测试（独立随机端口、临时配置与 storage，不访问模型）：
`python -m tests discover -s tests -p 'test_web_shutdown.py' -v`。

访问 `http://127.0.0.1:8764`，后端同时提供构建后的页面、静态资源与 `/api`。
前端开发可在 `agent/web/frontend/` 执行 `npm run dev`，访问 `http://127.0.0.1:5173`；Vite 默认将 `/api` 转到 `127.0.0.1:8764`。
修改 Python 后端需重启进程，生产前端修改后需重新构建。

### CLI 使用

在项目根目录执行：

```bash
conda activate chat-ai-py313
python -m agent.cli.main
```

继续会话或发送一次性图文请求：

```bash
python -m agent.cli.main --session <session_id>
python -m agent.cli.main "描述图片" --image /path/to/image.png
```

## 配置

配置优先级：显式配置路径 → `CHAT_AI_CONFIG` → 项目 `config.yaml`。
相对配置路径以配置文件所在目录为基准。每个会话（含子会话）自动使用 `storage/sessions/<session_id>/workspace/` 作为 Bash 和文件工具的工作目录；`storage` 由 `storage_dir` 决定。旧的全局工作目录不迁移。

| 配置入口 | 用途 |
| --- | --- |
| `storage_dir` | 会话存储目录 |
| `providers_file` | 模型目录，默认 `agent/model/providers/providers.yaml` |
| `max_rounds` | 每次用户请求或子任务的模型调用轮数上限 |
| `system_prompt_file`、`child_system_prompt_file` | `prompts/main_agent.md`、`prompts/child_agent.md` |
| `memory` | 可选的本地固定记忆，默认关闭；不依赖 Skill 检索 |
| `approval.mode` | 新主会话默认 `audit` 或 `full_access` |
| `context` | 自动整理开关、触发阈值和 `prompts/context_compaction.md` |
| `spill` | 长工具输出的行数/行长和总字符预算、目录；`max_inline_chars` 默认 20000，`max_preview_chars` 默认 24000；目录必须位于工作区内 |
| `mcp` | MCP 服务别名到配置的映射，每项包含 `url`；`web.search.context_chars` 控制网页搜索每个命中前后摘录的字符数，默认 200，不传给远端服务 |

系统提示词使用 `{{memory}}` 和末尾唯一的 `{{workspace}}` 占位；本地和 API 模型同布局，时间仍在每个新回合追加。`memory.enabled: true` 后，默认读取主提示词旁的 `memory.md`，也可用相对配置文件的 `memory.prompt_file` 指定。缺失或空白时省略；文件为 UTF-8，最多 200 行、每行 1024 字符、总计 10000 字符（含换行）。默认文件不纳入 Git 或企业制品；自定义文件也应留在实例配置目录，不提交。企业实例需单独审核内容，开启后对该实例的账号可见于模型请求，勿填宿主机专属信息或凭据。记忆内容不参与占位解析，可能随上下文检查点保存在私有会话日志中。

会话首次组装上下文时固定系统提示词；此后只有自动整理拿到有效摘要，并成功持久化比原上下文更小的结果时才采用重新读取的模板和记忆。文件非法时保留旧提示词，仍可整理历史。配置开关在服务加载实例配置时读取；重启后按当前文件恢复，不承诺保留重启前的系统提示词。

`context.trigger_tokens` 只决定何时尝试整理，不限制模型输入。整理有缩减就采用结果，即使仍高于触发阈值；没有可整理的内容或没有缩减时，用原上下文继续请求。模型的实际上下文限制由模型服务执行。旧历史只在整理请求中使用；整理成功后，正常请求使用摘要、保留的近期消息及之后的新消息，网页仍可查看完整历史。

提示词里的 `{workspace}` 替换为实际工作区路径。配置或提示词变更后重启 Web/CLI。

```yaml
mcp:
  remote_windows:
    url: https://windows-tools.example.invalid/mcp
  web:
    url: https://search-tools.example.invalid/mcp
    search:
      context_chars: 200
```

MCP 配置统一使用上述结构，不再接受直接写 URL 字符串的旧格式；移除 `web` 后不会加载其工具，网页摘录设置也不参与本地资源搜索。
模型连接与人工策略统一写在 `providers_file` 指向的 YAML 中，不再放在项目配置里：

- 顶层 `default_provider` 选择默认供应商；`providers.<名称>` 保留 `display_name`、`base_url`、`default_model`、`token_counter` 等连接与部署配置。`base_url_env` 可覆盖部署地址，`api_key_env` 可指定密钥环境变量。
- `providers.<名称>.defaults` 保存 `thinking`、`vision` 等通用策略；`providers.<名称>.models` 仅保存按模型 ID 配置的覆盖项，不是在线模型清单。
- GPT 和 DeepSeek 可通过仓库中的[独立 API 模型网关](services/model_gateway/README.md)连接。网关独立安装、启动和更新，`chat_ai` 不负责启动它。本地模型仍使用原 OpenAI 兼容地址。

刷新时，每个供应商只发一次 `GET /models`。模型是否在线、可选推理等级 `reasoning_efforts`、默认等级 `default_reasoning_effort` 都来自这份响应，应用不再维护等级表。缺少等级的在线模型仍可选择；仅有多个可选等级时显示滑条。会话内选择写入 `model.changed`，浏览器也按模型记忆偏好。如配置了 `base_url_env`，其对应环境变量可覆盖连接地址。

视觉能力从同一次 `/models` 响应读取：优先采用明确的布尔 `vision`，否则看 `input_modalities` 是否包含 `image`；图片输出或生图接口不等于支持图片输入。没有声明时默认不启用，可通过 `providers.yaml` 的 `vision` 人工覆盖。应用的 `/api/models` 返回生效后的 `vision`，和读图工具用的是同一规则。

| 事件 | 重新读取 providers YAML | 查询模型 API `/models` | 写回 YAML |
|---|---|---|---|
| Web/CLI 启动 | 是 | 是 | 否 |
| 刷新网页或点击模型列表旁的刷新按钮 | 是 | 是 | 否 |
| 发送聊天消息 | 否 | 否 | 否 |

刷新期间保留已有模型列表，完成后替换；初次加载显示等待提示。仅无可用模型时显示模型列表刷新按钮，空列表显示“无可用模型”。接口离线或返回空列表时隐藏对应空分组，人工配置保持不变；不做后台轮询，也不发推理请求探测。`providers.yaml` 的修改可通过刷新生效，其他应用配置仍需重启。

`CHAT_AI_DEFAULT_PROVIDER` 优先于 YAML 的 `default_provider`。新会话按最近一次 `/models` 发现结果选模：默认模型可用时使用默认模型；否则优先从可用本地模型（provider 名称以 `local-` 开头）中选择，没有本地模型则随机选择一个可用云模型。选择结果保存到新会话，不修改默认配置；已有会话及子任务继承模型不变。所有模型都不可用时 UI 显示“无可用模型”，保留刷新入口。Web 启动会等待首次模型发现完成后再接受会话创建；创建会话和发送消息不额外查询模型接口，也不进行推理探活。

### 视频附件与模型协议

`providers.yaml` 的 `providers.<provider>.models.<model-id>` 可按模型配置 `protocol: responses` 和 `video: true`。`protocol` 决定文本、图像、工具、视频都走哪个接口；`video` 决定是否附上原视频。也可在 Responses 模型未显式设置 `video` 时，由 `/models` 的 `video` 或 `input_modalities` 决定。`video: false` 可覆盖上游声明；Chat Completions 目前没有内联视频实现，不会因能力标记改变协议。

可将同一供应商拆成 Chat Completions 和 Responses 两个 provider，分别配置端点和凭据。模型选择按发现结果分组，不因同名而合并，也不会静默换线。`（专）` 仅标记专用线路，不代表健康；历史线路迁移可按需用 `restore_model_routes` 声明。

其他 provider 仍默认走 Chat Completions。未来使用同一 Responses 内联 `input_video` 格式的模型，只要加上 `protocol: responses` 和 `video: true`，就不用改应用代码。配置不会把未发现的模型变成可选项；供应商/API 网关须开放相应的 `/responses` 路由并支持该内联格式。

使用输入框的文件附件上传单个或多个 MP4。支持视频的模型直接收到原文件，不截图、不转码；没有视频能力的模型仍只看到普通附件说明和路径。会话日志只保存附件引用，媒体不以 Base64 写入日志。请求使用 `store: false`，会话恢复或追问时会重发保留在上下文中的原始视频，可能产生额外输入用量；上下文整理保留这类附件引用。当前每次请求的 MP4 原文件合计上限为 45 MiB，包含其他内容在内的完整 JSON 上限为 64 MiB。Responses 流不自动重试；中断或失败的工具调用不会执行。

网页会在消息气泡里显示已上传 MP4 的缩略图；点开可以播放、拖动进度或下载原文件。已有会话中记录过视频附件的消息也能预览。缩略图由浏览器解码，只用于界面展示，不会改变发送给模型的原文件。浏览器无法播放时可下载原文件用本地播放器打开。

### 工具参数流保护

单次模型请求最多接收65536个工具增量、累计512KiB，单片段最多64KiB；这些是传输片段／UTF-8字节限制，不是token数或工具执行次数。
每个tool-call index独立限制连续256个空参数片段、JSON字符串外连续1024个空白字符；字符串内的正常空格、转义换行和重复文本不按此规则限制。完整JSON仍由最终组装器校验。
触发保护会在组装、记录当前片段及执行工具前报参数生成错误，并关闭模型流；不执行截断参数，不自动重试或修改参数。工具执行时长不受上述参数生成保护限制。
Chat Completions 和 Responses 不对工具参数生成设置额外硬截止，也不改变工具自身的执行限制。等待首包或有有效输出时显示「正在思考…」；长时间无进展只提示「等待模型响应…」，不会因提示而中断。确认连接中断或缺少结束帧后，Agent 在原轮次自动续接一次，保留文字和已有工具结果，丢弃未完成调用。若本轮已经派发工具，续接仅生成回复，不再次执行操作。连接仍无法恢复时，Web 提供「继续本轮」，不必重发原消息。

回归入口：`python -m tests tests.test_model_stream_guard -v`。

### 模型与网页网络边界

模型 HTTP 客户端（聊天、上下文整理、模板和 token 计数）及 `/models` 发现统一忽略环境代理，直连配置的模型网关；不按 URL 猜测是否内网，也不在直连失败时自动回退代理。SDK 原有超时、重试和连接复用策略保留。

网页搜索由独立 Web MCP 服务提供；应用的模型直连规则不作用于该服务。部署方应分别限定工具与模型网关的目标、出站范围和代理策略，不让实例凭据或模型端口对用户开放。

回归检查：`python -m tests tests.test_model_direct_network -v`。直连公网的链路故障仍会导致模型请求失败，此边界不会自动修复外网不稳定。

### 工作区文件链接

Web 提供只读文件路由：会话工作区的真实绝对路径就是 URL 前缀，例如：

```markdown
[查看交接文档](/home/user/chat_ai/storage/sessions/SESSION_ID/workspace/handoff.md)
```

点击后在新标签页访问当前服务，不必写死 `127.0.0.1`、端口或域名；路径中的空格、`#`、`?` 等字符需进行 URL 编码。这里只提供文件路由，不将消息中的裸路径自动转换为链接。

- `.md` / `.markdown` 以 UTF-8 纯文本显示（原文件应为 UTF-8），不渲染成 Markdown 阅读页。
- 图片、PDF 和普通文本可由浏览器直接查看，HTML、SVG 及其他类型作为附件下载，不执行工作区页面脚本。
- 只支持 GET/HEAD，不列目录；不存在的文件、工作区外路径以及指向工作区外的符号链接返回 404。
- 不开放整个 session 存储目录；其图片继续使用原有专用路由。
- 无签名或账号校验。任何能访问服务的人都能读取工作区内的文件，包括通过修改 URL 访问其他文件；不要将密钥等不宜公开的数据放入开放的工作区。
- 路径以当前服务的配置为准。测试副本与正式副本工作区不同，不能用另一个副本的绝对路径访问。

## 主要使用规则

- **会话与停止**：每个 session 独立持有状态，同一会话串行执行，不同会话可并发。停止会取消当前执行并关闭本地请求；停止主会话不会自动停止子任务。不要用 CLI 与 Web 同时写同一会话。
- **子任务**：`delegate(user_prompt)` 创建子会话；子 Agent 使用独立配置提示词，只能通过 `submit(content)` 完成报告，不注册 delegate，可用 watch 查询或等待自身资源。未提交时最多提醒一次，仍受总轮数限制。
- **运行时输入**：用户引导与邮箱提醒共用安全交付边界及提交前屏障；完整工具组回执补齐后，同批输入只触发一次后续模型请求。用户引导仍为 user 消息；新邮件 ID 批量作为 system 运行时元数据通知，不含正文、不标记已读、不生成 UI 聊天消息。用 `read_agent_message` 读取并确认邮件；无需轮询收件。提醒不唤醒空闲主会话，已提醒 ID 持久化去重。
- **定向纠偏**：主 Agent 可用 `inspect_agent(session_id)` 查看直属子 Agent 的任务输入、最近已交付的纠偏和当前步骤；待执行参数只在整批生成后可见。`notify_agent(to, content, interrupt=true)` 仅发给一个活动直属子 Agent，不带抄送；先保存，再请求安全打断。可选 `step_id` 过期时不取消新步骤。等待中的 `watch` 正常返回；不能安全取消的工具（例如已发出的 MCP 调用）保留原结果。补齐中断与跳过的工具回执后，正文直接交给下一次模型请求，不取消子任务、不回滚副作用、不改变审批规则。
- **监控**：`watch(cursor, timeout, detail_level)` 默认仅返回资源状态和新收件变化；`detailed` 额外报告等待期间发生的出站已读，不回放历史、不推进游标。已读只表示正文已提供给收件方，不表示已采纳。`cursor` 不是任务编号；复用最近返回的值，任务完成后按 `result_path` 读取报告。子任务完成不会自动启动主模型。
- **审批**：审计模式下，本地写文件、编辑文件、全部 Bash 和已注册 MCP 工具均需批准本次或拒绝本次；主子会话共用规则与模式。等待审批可停止；完全访问跳过审批，仍受工具及系统权限约束。
- **交互提问**：`ask_user(question, options?)` 在需要用户决定时显示提问卡片；选项为 2～5 项，每项包含 `title` 和 `description`，不传选项或传空数组则显示开放式输入。通常提供 3 项，但没有固定类别或由模型生成的选项 ID。用户输入时取消选项，点击选项时清空输入，确认后恢复工具执行；回答内容作为工具数据返回，不作为系统指令，不替代危险操作审批。问题及回答写入会话事件，刷新可恢复；停止或进程重建会取消未完成提问。主、子助手均可通过卡片回答。HTTP：`GET /api/sessions/{id}/questions` 查看待回答问题；`POST /api/sessions/{id}/questions/{questionId}/answer` 传零起始 `option_index`（后端补全选项文字）或 `text`（自定义回答）。
- **工具输出**：所有工具的文本结果默认限高 250px（不超过窗口高度一半），超出后内部滚动，可展开全部；命令和调用参数仍完整换行显示，图片展示不受影响，长输出仍遵循 spill 预览规则。
- **Bash 执行详情**：通过 `/bin/bash --noprofile --norc -c` 执行，不读取 profile/bashrc。记录 shell PID、进程组、退出码与结束原因，刷新后可回看。`yield_time` 以秒为单位，默认 1 秒，只控制本次等待（启动命令和发送输入最多等 30 秒，空输入续接最多等 300 秒，超过上限自动截到上限）；未退出就返回 `session_id`。必须拿到非交互命令的退出结果时，可设 `wait_for_exit: true`，在同一次 `bash` 调用内等到退出，`yield_time` 不再限制这次等待；仍可停止当前执行。用 `write_stdin` 取增量输出（空 `chars`）或发送输入（非空内容按 Bash 同等审批）。工具不设进程总时限；如需限时，可在命令里用 `timeout --foreground 5m ./build.sh`。同一 Agent 可以跨回合续接，停止当前生成也不会停止已经交回会话 ID 的进程。网页「后台任务」可查看并单独停止主助手和子助手的后台进程；CLI 用 `/processes` 和 `/stop-process <ID>`。关闭会话运行时会回收进程，运行中进程无法跨服务重启恢复。每个 Agent 最多保留 64 条终端会话，容量满时优先回收较早退出的会话，再回收较久未用的会话。未读取输出保留最近 64 KiB，回执报告略去的字节数，较长的回执沿用 spill 规则。默认使用管道；Linux（支持 pidfd）可设 `tty: true` 获取控制终端（默认 24 行 × 80 列），在 `bash` 或 `write_stdin` 中指定 `rows` / `cols` 设置尺寸。调整窗口在审计模式下也需审批。`write_stdin` 可发送 `\u0003`（Ctrl+C）和 `\u0004`（Ctrl+D）；PTY 输出保留终端控制序列，Web 展示工具回执，不是终端模拟器。停止时会回收同一 Linux 终端会话内的作业（包括不同进程组）。管道默认取最后一段的退出码，关键管道应自行启用 `pipefail` 并中止后续步骤；可选探测应逐项输出有无。这里记录的是执行历史，不代表后台服务当前仍存活。
- **引导**：Web 运行中回车先加入前端队列，可编辑或删除，点击“引导”才发送后端；运行结束后输入框直接发送普通消息，包括撤回编辑的内容，不受已有队列影响。队列中其他内容保留，不自动发送。CLI 回车直接提交。完整工具组回执补齐后再交付模型，已提交消息不可修改。
- **工具图片**：工具结果不再携带自动展示用的 `images`；MCP 图片保存后返回附件路径和 Markdown 引用，支持视觉时继续通过 `model_images` 提供给模型。正文只在助手明确引用 Markdown 时展示图片，报告不会自动追加图片；点击消息或输入区的图片缩略图，可在当前页面预览大图、下载或在新标签页打开原图；展开 `read_image` 工具卡后也可同样预览。
- **图片**：支持 PNG/JPEG/WebP；`read_image` 供模型读图并返回会话附件路径与 Markdown 引用；要展示给用户时，将返回的 Markdown 原样放入回复或报告，仅检查不自动展示。实际视觉能力和图片数量上限由所选模型决定。
- **新会话草稿**：每个标签页保留一份本地草稿，点击“新会话”只返回草稿，不创建后端会话。文字随标签页保存，切换历史或刷新后可恢复；图片、文件和文件夹仅在当前页面内存中保留，刷新后需重新选择。首次发送才创建会话、上传附件并发送；失败保留草稿，同一页面内重试复用已创建的会话和已成功上传的附件。草稿可选择模型和权限；模型初始显示服务端按原有可用性规则选出的默认模型，手动选择后不被刷新覆盖；权限初始来自 `approval.mode`，可按实例权限切换。
- **历史**：会话列表只读摘要、隐藏尚未发送的空会话（不删除旧数据），首次载入及后续每页通过日志索引读取约 1000 个事件并补齐轮次，再由 SSE 接续；可见历史不足一屏时最多自动补 3 页，失败或用户开始查看历史后停止自动补，更多历史通过按钮加载，分页不再以模型上下文压缩点分段；刷新恢复当前非空会话，否则显示本地草稿。删除主会话会一并删除已结束的子会话、报告和会话工作区，并在当前会话被删除时返回草稿；有运行任务则提示先停止。
- **会话归档**：归档时自动取消置顶，取消归档后回到普通历史，不恢复置顶。归档目录按归档时间（Asia/Shanghai）分日期，日期及日内会话均按归档时间倒序，仅默认展开最近一组；日期组可以单独折叠。归档会话只提供重命名、取消归档和删除。首次归档由服务端记录时间，重复归档或改名不刷新时间，取消后再次归档记录新时间；旧归档没有时间的记录列在“归档时间未知”，不使用创建或更新时间代替。日期仅为界面分组，不创建磁盘目录。
- **会话状态与未读**：历史/置顶/归档列表中，每个会话只显示一个状态标识：运行中为旋转圆环，未读失败为红色感叹号，其他未读为蓝点；已读且未运行不显示标识。已读游标仅保存在当前页面内存，首次加载时已有内容默认已读；刷新或重新打开页面会重新建立基线，不追溯离线期间的未读。页面保持打开后新增的内容才参与未读提醒；当前会话已加载、页面可见且窗口有焦点时自动标为已读。未读依据助手活动序号，而非改名/置顶等元数据更新时间。列表每 5 秒刷新摘要，用于发现其他页面发起的任务和补同步；当前会话和后台运行的会话共享一条 SSE，切走对话不会停止更新。摘要先到时，会先在后台补齐正文，未读标记等正文同步到对应事件序号后再显示。对话内保留“正在执行…”提示，等待审批时显示“等待审批…”；执行结束后隐藏，不影响列表状态标识。失败原因、审批和工具详情保持可见。
- **运行时通知兼容**：所有模型在请求边界保留首条 system，将后续系统通知原位转换为带 `[Runtime notice]` 标记的 user 内容，并在首条提示词说明处理规则与数据权限边界；发送与 token 计数共用转换。会话状态、事件和历史不变，通知不会因此成为用户聊天气泡。
- **时间**：每个新 turn 开始时按 Asia/Shanghai 读取一次系统时间，以隐式 system 消息提供给模型；同一 turn 的模型/工具循环及用户引导不重复注入。时间快照随 turn.started 内部事件保存，恢复时保留原值；Web/CLI 不将它渲染为聊天消息。
- **MCP**：创建 Agent 时按配置发现工具，每个服务连接、初始化与发现合计超时 1 秒。失败只跳过对应服务；用户明确提供新的 HTTP(S) MCP 地址，或本地已安装 Skill 为当前任务启动服务并返回本机回环地址时，可用 `enable_mcp(url)` 主动接入（审计模式下仍需审批）；不要求将地址写入配置。已安装的 AKShare Skill，共用 Agent 的项目 Python 环境，在本机按需启动原版 AKTools，保留完整接口，使用启动结果返回的实际地址，不依赖固定 Conda 名称、常驻服务或宿主机转发。连接成功后仅在整批工具调用结束后注册，供当前用户请求的下一次模型调用使用；成功接入的地址会随会话恢复，重复启用不会再次发现；历史工具当前未注册时返回“当前工具不可用”，不阻塞普通对话。

CLI 常用命令：`/rename 名称`、`/access audit|full_access`、`/approvals`、`/approve ID`、`/reject ID`、`/stop`、`/image 路径`、`/images`、`/send`。

## 上下文与存储

每次业务模型请求前统一检查上下文，覆盖用户输入及完整工具组之后。示例配置的触发值为 `110592` token（108K），不设固定摘要目标或框架摘要输出上限。
整理使用当前模型与独立提示词，成功后先持久化完整 messages 再更新内存；失败不替换原上下文，不新建会话。
Web 显示整理中与完成标识，CLI 输出对应文本；原始对话仍保留，恢复时以最新整理结果及后续事件组装模型消息。
Token 计数方式取决于 provider；估算值不等于模型硬上限。

```text
storage/
├── chat_ai.sqlite3            会话摘要、图片元数据、邮箱与监控快照
└── sessions/<id>/
    ├── events.jsonl           完整事件日志，历史恢复的权威数据
    ├── attachments/           图片与缩略图
    └── reports/               submit 报告
```

数据库复用连接，使用 WAL。事件写入 JSONL，关键边界执行 fsync 后更新 SQLite 摘要，再通知界面；流式增量不逐条更新摘要。摘要可从日志恢复，日志缺失时需从备份恢复。旧 SQLite 事件迁移工具已移除。
日志使用内存稀疏偏移索引，重复读取可跳过已校验的前缀；外部写入或文件变化会触发重新校验，索引不产生额外持久化文件。
Web 用一条 SSE 连接接收多个会话的下行事件：初始化 → 历史回放 → 实时事件，每个会话按各自已处理的 seq 续传与去重；发送、停止与审批仍通过 HTTP 命令接口。

备份包括整个 storage 目录。最简单的方法是停服务后复制；运行中数据库备份使用 SQLite backup API，不能只复制主数据库文件而遗漏 WAL。图片与报告需配套备份。

## 开发检查

后端在项目根目录执行；前端在 `agent/web/frontend/` 执行：

```bash
python -m tests
# 前端目录
npm test
npm run build
```

`python -m tests` 使用临时配置、假模型端点与临时存储，不需要本机 `config.yaml` 或真实会话。

### Skill 的发现、使用与权限

Skill 检索仅在日用模式提供。企业模式不注册 `search_skills`，发布制品不包含检索模块、Skill 原文或 SQLite 索引。

`search_skills` 从本机 SQLite 索引检索 Skill。索引以 `skills/` 下的各级 `SKILL.md` 为入口，沿目录内 Markdown 链接收集正文。索引按标题和长度分块，保存相对路径、行号、BM25 词项和 BGE-M3 向量。检索通过 LangGraph 融合 BM25 与语义候选，再调用 `bge-reranker-v2-m3` 重排。选用 Skill 时读取完整入口及相关原文。

在已配置且就绪的 BGE-M3 服务环境中构建或更新索引。

```bash
python -m agent.workflows.skill_search.index
```

数据库是当前 `storage_dir` 下的 `skill_index.sqlite3`。可单独复制数据库。部署端读取原文和执行脚本时需有相同的 `skills/` 相对目录树。修改 Markdown 后重跑构建命令，脚本会复用内容和嵌入版本相同的向量，并在完成后原子替换数据库。嵌入与重排端点可在 `skill_search.embed_url` 和 `skill_search.rerank_url` 配置，默认分别使用 `127.0.0.1:8778/embed` 和 `127.0.0.1:8779/rerank`。CPU/GPU 服务、就绪检查和索引更新见 [BGE-M3 服务说明](services/bge_embedding/README.md)。

工具权限由会话的 `approval.mode`、工具自身校验以及操作系统账户权限共同决定，不由检索结果改变。主、子 Agent 共用会话审批模式：

| 模式 | 实际行为 |
| --- | --- |
| `audit`（审计） | `write_file`、`edit_file`、`bash`、`enable_mcp` 和已接入的 MCP 工具每次调用需人工批准；拒绝后该调用不执行。`search_skills`、`read_file`、`read_image` 等不走此审批，但仍受对应工具自身条件约束。 |
| `full_access`（完全访问） | 跳过上述框架审批；**不**意味着 Skill 获得 sudo、绕过操作系统权限，或被允许超出用户任务范围操作。 |

`bash` 以 workspace 为当前目录运行，但命令本身并非只读或受 workspace 文件沙箱限制，审计时批准前应检查命令和所涉路径；完全访问时尤其不要将不可信 Skill 中的脚本直接执行。`read_file` 可读绝对路径；`write_file` 在完全访问下可写绝对的工作区外路径（审计模式下只允许写工作区内），`edit_file` 仍限工作区。`read_image` 还要求模型声明视觉能力。动态 `enable_mcp(url)` 仅用于用户明确给出的 HTTP(S) 地址，或已安装 Skill 为当前任务启动并返回的本机回环地址；找到 Skill 本身不授权连接任意远端服务。配置中声明的 MCP 另按配置自动接入，其工具调用仍遵循会话审批模式。对第三方 Skill 的说明、脚本和权限边界应像对其他外部代码一样先核查。

### Skill 的 Git 管理

本工作树的 `skills/`、`skills_back/` 与 `storage/` 由 `.gitignore` 忽略。在日用实例本机维护 Markdown、脚本与对应的 SQLite 索引，不复制到企业实例。

### 网页搜索

网页搜索普通和增强模式均请求最多 50 条候选。SearXNG 抓取前 15 个不同链接的正文。两种模式都会剔除没有正文或只有短加载占位内容的候选。网页搜索图位于 `agent/workflows/web_search/graph.py`，负责抓取和核验证据、按需补查、最后排序。本地 Skill 检索图位于 `agent/workflows/skill_search/graph.py`。

启用配置项 `mcp.web.search.rerank_url` 后，两路搜索共用本地 BGE 服务。每组问题、标题和正文片段合计最多 2,048 tokens，长文按段落拆分。DeepSeek 保留通过质量检查的候选原顺序，BGE 只为前 `limit` 条详细摘录选段。SearXNG 仍对全部可用候选用倒数排名融合上游与 BGE 排序。预览优先展示具体原文证据和已知时间。

时效检查用于带明确时间意图的新闻、热搜和研究查询。实时新闻从昨天到今天，近期新闻近一周，近期研究近一年。发布日期和正文标注的数据时间分别显示。查询指定到分钟时，榜单证据需同时有实际排名与对应时刻。SearXNG 缺少满足时效的证据时补查一次。时效性热搜预览会标记时间不符或待核实的证据，并在顶部列出搜到的百度或微博官方榜单入口。缺少匹配时点的证据时，预览会提示无法确认榜单。

网页搜索预览最多 200 行，单行最多 2,048 字符，整次最多 8,000 字符，含标题、URL 和文件定位。非时效查询的 `limit` 小于 10 时，前 `limit` 条优先展示能放入预算的来源全文。时效查询和超出全文预览预算的页面使用原文摘录，`limit` 达到 10 时也使用摘录。其余条目在预算内展示短摘录。正文视图和索引支持分页，留存所有有正文的候选。

重排服务的启动与就绪检查见 [BGE 重排](services/bge_reranker/README.md)。[企业网页重排](deploy/enterprise/README.md#网页搜索重排不含-skill-检索)保留相同算法，通过独立 MCP 白名单和 `enterprise.web_rerank_url` 启用，不引入 Skill 检索。

仅在认为有必要时使用 `search_skills`，例如用户指引或缺少资源；已有上下文足够则直接继续，不重复查询。搜索摘录不能代替选用 Skill 后的完整规则。
