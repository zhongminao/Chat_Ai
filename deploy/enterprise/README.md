# 可选企业 Web 组件

这是同一应用的可选部署集成，不是独立版本，也不是某台 VM 的安装目录。

- [OIDC 入口](oidc/README.md)：在可信同源入口验证身份，再进入应用的账户与会话授权。
- [gVisor Runner](runner/README.md)：可选执行器；使用专用集群、受限 broker 和逐会话工作区。未启用时不开放沙箱文件与 Bash 工具，执行失败不回退宿主。
- [本地兼容性、账户与访问边界](../../docs/enterprise_bootstrap.md)：配置、测试与验收范围。

配置从独立的 `CHAT_AI_CONFIG` 加载；`providers_file` 指向企业实例专用模型目录。模型目录可使用 `restrict_models: true` 限定允许的模型，`fallback_providers` 指定有序回退。地址与模型凭据由部署方维护；凭据不进入工作 Pod。不要复用日用实例的存储、工作区或工具配置。企业模式不继承日用 MCP 或恢复旧会话动态 MCP。启用沙箱后，游客、成员和管理员都可使用部署方显式允许的企业专用 MCP。

`enterprise.guests` 默认关闭。启用后使用独立限时游客身份；游客的文件操作和 Bash 限定在配置的 gVisor 沙箱内，不开放宿主文件访问。过期、退出或登录切换时立即撤权，停止旧游客回合，回收沙箱后删除会话目录（含事件、附件和产物记录）与数据库索引。清理失败会重试，Web 重启也会继续清理上次遗留的游客会话。不会删除成员或管理员的会话，不涵盖备份、下游服务或用户已下载的文件。

## 按实例开启文件和 MCP

```yaml
enterprise:
  # 在原先的身份和 sandbox 配置中添加：
  file_uploads: true
  mcp:
    documentation:
      url: https://tools.example.invalid/mcp
      tools: [lookup]
```

两项默认关闭，均需已配置沙箱。启用文件后，游客、成员和管理员都可向自己的会话发送普通文件：单个 4 MiB、每会话最多 20 个且合计不超过 20 MiB。不开放文件夹和内联图片/视频。发送消息或引导时，附件复制到该会话 Pod 的 `/workspace/.uploads/`。

助手可用 `[下载](./result.txt)` 生成下载链接。下载只读当前会话仍在运行的 Pod（单个 4 MiB；不跟随链接，不回退宿主，不创建新 Pod），以附件下载，不同源运行 HTML。Pod 回收后不能继续下载其产物；登录账号的会话和原上传附件不因游客清理而删除。部署时须确认入口允许这条上传路由的有界请求，保留其余游客 API 的小请求限制，并监控速率和总存储。

此版本更改了 Runner 代码。升级 Web 前用候选提交生成并更新 Runner ConfigMap，按实例的维护窗口处理旧 Pod，在隔离 VM 验证三种角色的文件上传、下载和游客回收后再切流。不要给工作 Pod 放开网络。

MCP URL 和工具白名单由管理员配置，不能由模型或用户追加 URL。客户端只注册列出的工具，不把 MCP 接入工作 Pod 网络。部署方必须使用隔离的服务与身份、核对它的下游权限及数据处理；不接入能读宿主文件、访问日用数据库、执行命令或任意出网的通用 MCP。真实端点不写进仓库。

## 网页搜索重排（不含 Skill 检索）

复用日用版的网页证据处理与 BGE 重排代码，但企业只能使用自己的 MCP 和重排地址。部署方审核服务后，可在 `enterprise` 中配置：

```yaml
enterprise:
  # 保留原有身份和 sandbox 配置。
  mcp:
    web:
      url: https://web-mcp.example.invalid/mcp
      tools: [search, fetch_search_pages]
  web_rerank_url: http://127.0.0.1:8779/rerank
```

别名固定为 `web`，仅白名单里的 `search` 走此流程。SearXNG 需要同服务的 `fetch_search_pages` 提供正文；自带正文的 DeepSeek 可仅列 `search`，保留上游顺序并用 BGE 选取证据片段。未配置重排地址时不启用企业网页后处理；重排服务发生超时或结果无效时仍返回有效网页证据，不应用 BGE 排序。

重排地址只能由部署配置指定，可用企业实例回环 HTTP 或由部署方审核的 HTTPS。需确保 Web 进程（不是工作 Pod）可达该服务。企业网页 MCP 仅应搜索、抓取公开网页；抓取端须阻止私网、回环、主机元数据与重定向绕过。重排端会收到搜索词和网页正文，须独立审核其访问与数据保留策略，不连接日用实例。

## 发布制品边界

企业模式不提供 `search_skills`，不使用 `skill_search` 的嵌入或重排配置，部署时也不要通过企业 MCP 转接日用 Skill 检索。使用 `bash deploy/enterprise/archive.sh <源码工作树> <候选提交或树>` 生成企业源码 tar 流；它不含 Skill 检索模块、本机 Skill 原文或 `skill_index.sqlite3`，但保留网页检索流程和 [BGE 重排服务源码](../../services/bge_reranker/README.md)；不打包权重、GPU 依赖或嵌入服务，也不自动安装或启动重排服务。日用实例使用完整源码和自己的本机索引。

真实环境的发布脚本、访问拓扑、模型配置、私有制品和现场审计记录留在本机运维目录，不进入 Git。
