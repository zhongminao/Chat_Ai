# 企业 Agent 试验执行器

**只在独立 KVM 试验机或同等隔离的专用集群使用。** 现阶段不开放公网，不切换正式服务，不使用已有生产模型网关、数据库、工作区或密钥。企业模式默认不执行，需同时配置可信 [OIDC 入口](../oidc/README.md)、模型与执行器。

## 准备 K3s 和 Web

1. 确认本机 K3s `runsc` handler 已验收、网络策略控制器启用。离线导入约定的 Python ≥3.11/Bash 镜像；镜像需支持非 root、PTY、`stty`、只读根文件系统。用**导入的不可变 digest**配置镜像，试验执行器不会拉镜像。私有试验机没有网卡，请保持现状。本机已离线构建并导入：

   ```text
   localhost/enterprise/python-bash@sha256:63ae491d8e32165fcdc2f3775798c2c964f50664b1f0d5d71a7f0af0ec5a1258
   ```

   这是从试验 VM 里已有的 Ubuntu 24.04 软件包裁出的执行镜像（Python 3.12.3、Bash 5.2.21），不含 Web 应用或凭据。制品来源、构建脚本和包清单见宿主机 `/home/zhong/mydisk/services/kvm-enterprise/audit/python-runtime/`。
2. 集群管理员在该 VM 的项目根目录准备专用 namespace、RuntimeClass、默认拒绝 Ingress/Egress 的网络策略、Pod 配额、执行代理账号和只读代码卷：

   ```bash
   sudo k3s kubectl apply -f deploy/enterprise/runner/cluster.yaml
   python3 -B deploy/enterprise/runner/code-map.py | sudo k3s kubectl apply -f -
   ```

   仅由管理员管理 ConfigMap、RuntimeClass、网络策略和配额。不要往 `chat-ai-exec` 放任何别的服务、用户 Pod 或 Secret。Broker RBAC 仅限该 namespace，但具有创建/查看/删除 Pod 和 exec 的权限，必须视为可信凭据，不能泄露给终端用户或挂进 Pod。Restricted Pod Security 与固定清单不是整个集群内的准入策略；对其他客户或不可信 Web 进程不授予该角色。`automountServiceAccountToken: false` 禁止把身份自动挂给 Pod。
3. 由试验管理员用该 namespace 的 `web-broker` ServiceAccount 短时 TokenRequest 生成专用 kubeconfig（K3s API 为 `https://127.0.0.1:6443`，设置正确 CA，**不**关闭 TLS 校验；只把这一身份的 token 写到 Web 专用 0600 文件，部署时安全续期）。不要使用集群管理员 kubeconfig、预创建带长期 token 的 Secret 或运行 Web 为 root。将会话状态放独立目录，只允许一个 Web 进程使用。
4. 在企业 Web 配置的原有 `enterprise` 段添加：

   ```yaml
   sandbox:
     image: registry.example/pilot/python-bash@sha256:<固定镜像摘要>
     kubeconfig: /private/chat-ai/broker.kubeconfig
     k3s: /usr/local/bin/k3s
   ```

   `sandbox` 的层级与 `issuer` 同级。模型目录要指向专用测试模型/测试凭据，不使用仓库默认的宿主机正式地址。Web 在该 VM 用项目要求的 Python/SQLite 和构建过的前端，通过 OIDC 工厂入口运行。VM 无路由时不能连组织 IdP 或外部模型；真实联调需独立讨论私有入口和最小网络访问。不要为测试给工作 Pod 增加出站能力。

## 验证与边界

在私有 VM 项目根目录使用上面的**受限** kubeconfig：

```bash
python3 -B -m deploy.enterprise.runner.smoke '<image@sha256:digest>' /private/chat-ai/broker.kubeconfig
```

本机记录 `audit/chat-ai-broker-smoke.utBjBV.txt`：使用真正的受限 ServiceAccount，验证两个 gVisor Pod 的文件隔离、文件工具共用工作区、PTY 调尺寸与 Ctrl+C、后台续接、退出码、跨沙箱拒绝和 Pod 丢失不重放；试验资源已清理。没有运行整个 Web 服务或连接实时模型。

- 执行器按需为每条会话分配一个 gVisor Pod，`bash`、`write_stdin`、`read_file`、`write_file`、`edit_file` 共用 `/workspace`。同 Pod 的 Bash 会话可跨轮续接。工具请求/结果有大小上限；限制 CPU、内存、临时存储和 Pod 数，Pod 最长 8 小时。在后台运行期间停止 Agent 回合不会自动杀已交出的进程；可从进程列表单独停止。RPC 途中取消或传输失败时会收回整个 Pod，避免不确定的命令被重放；同会话不重建沙箱，须开始新会话。
- Pod、Web 重启后不尝试恢复进程；若 Pod 丢失，续接返回中断，旧会话历史仍可读。工作区是 `emptyDir`，**不持久化**、不与 Web 工作区共享。因此暂不导入附件到沙箱，也不把沙箱文件作为 Web 下载。取消、停用账号及删除会话尝试清理相关 Pod；限时游客身份到期、登录切换或退出会另外回收该游客的 Pod，不影响成员或管理员的沙箱；若碰到 broker/K3s 故障，管理员应在专用 namespace 确认孤儿 Pod 并清理，执行器不收编它们。
- 首期单用户回合、可有多个独立账号/会话，不开放委派、动态 MCP、Skills 网络搜索或宿主 `read_image`。保留经账号授权的历史、报告、账户管理及基本对话；`full_access` 仅跳过框架审批，不改变 KVM/K3s/gVisor 隔离和权限。
- 试验验证不等于多租户生产上线。仍需验证真实租户/OIDC、Web/模型全链路、策略对节点/control plane 的限制、耐久存储策略、容量及故障与备份演练。
