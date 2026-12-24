# 企业版：离线 gVisor 试验

本目录是**独立试验 VM**里的验证材料，不是 Chat AI 企业版部署。不要在宿主机、旧 `chat-ai-vm` 或共享集群运行；不需要外网、凭据、公网监听或加网卡。若要验证可选 Agent 执行，见 [runner](runner/README.md)。

## 前置条件

- VM `chat-ai-enterprise-vm` 中的 K3s API 只在回环监听，节点处于 Ready；命令在该 VM 串口内运行。
- 已从离线介质配置 containerd `runsc` handler，并导入固定 digest 的 BusyBox 镜像及 K3s pause 镜像。清单使用 `imagePullPolicy: Never`，缺镜像时直接失败。
- 当次验证使用 Ubuntu 24.04.5、K3s `v1.37.4+k3s1`、containerd `2.3.8-k3s1`、gVisor `release-20261224.0`。仅依赖这些组件和清单，不需要安装包加入仓库。宿主机这次的离线制品及来源校验保存在 `/home/zhong/mydisk/services/kvm-enterprise/artifacts/bundle/`，串口记录在同级 `audit/`。不要把 `access/` 或 VM 磁盘复制进仓库。

## 重跑

用离线介质把 `gvisor-smoke.yaml` 复制到试验 VM；从清单所在目录以普通登录用户运行以下命令（需要在该 VM 内有 `sudo`）。清单创建专用 namespace `gvisor-pilot-smoke` 和集群级 RuntimeClass `gvisor-pilot`；遇到同名资源先停，不复用或删除其他试验。

```bash
set -eu
k() { sudo k3s kubectl "$@"; }
ns=gvisor-pilot-smoke
rc=gvisor-pilot
k get --raw=/readyz; printf '\n'
k wait --for=condition=Ready node/chat-ai-enterprise-vm --timeout=30s
existing=$(k get namespace "$ns" --ignore-not-found -o name)
test -z "$existing"
existing=$(k get runtimeclass "$rc" --ignore-not-found -o name)
test -z "$existing"
trap 'k delete namespace "$ns" --ignore-not-found --timeout=50s; k delete runtimeclass "$rc" --ignore-not-found' EXIT
k create -f gvisor-smoke.yaml
k -n "$ns" wait --for=condition=Ready pod/runsc-smoke --timeout=65s
cid=$(k -n "$ns" get pod/runsc-smoke -o 'jsonpath={.status.containerStatuses[0].containerID}')
containers=$(sudo k3s ctr -n k8s.io containers ls)
printf '%s\n' "$containers" | awk -v cid="${cid#containerd://}" \
  '$1 == cid && $NF == "io.containerd.runsc.v1" { print; ok=1 } END { exit !ok }'
k -n "$ns" wait --for=jsonpath='{.status.phase}'=Succeeded pod/runsc-smoke --timeout=150s
logs=$(k -n "$ns" logs runsc-smoke)
printf '%s\n' "$logs"
printf '%s\n' "$logs" | grep -F 'SMOKE STARTED: uid=65532; no service-account token'
printf '%s\n' "$logs" | grep -E '^Linux [^ ]*-gvisor '
```

遇到 Pending 或无法启动，从试验 VM 查 Pod 事件（`k3s kubectl -n gvisor-pilot-smoke describe pod runsc-smoke`，可在脚本限时等待期间从另一个 VM 终端查看），并核对离线镜像、handler 和节点状态，不改宿主机代理或 VM 网络。脚本退出会删除本次试验资源，保留 K3s 服务。

## 额外探针

同样只在私有 VM 内运行。把本目录按原结构复制到 VM，**串行**重跑（各探针使用同一个 RuntimeClass，结束时会删除本次资源）：

```bash
sudo bash extended-smoke/test.sh
sudo bash policy-smoke/test.sh
```

- `extended-smoke`：非 root 容器只写 `/workspace`，另一次 `kubectl exec` 读回同一标记，根文件系统不可写。用 VM 本地 Python 分配 PTY，`kubectl exec -it` 里的 `test -t 0` 和 `test -t 1` 均成功。原始记录 `audit/extended-smoke.txt`。核对的 workspace 是 `emptyDir`，同一个 Pod 内可共享，Pod 删除后不保留；不验证 Agent 的 Ctrl+C、窗口尺寸变化或跨回合进程续接。
- `policy-smoke`：同一 gVisor 测试 Pod IP，策略前探针可达，默认拒绝出站后连续两次失败（容器本地 HTTP 仍正常），移除策略后原探针恢复。原始记录 `audit/policy-smoke.txt`。这验证本试验节点的 **Pod 间**出站策略；不等于验证所有目的地、节点控制平面、跨节点或多租户隔离。HTTP fixture 不建 Service，不在 VM 外监听。

## 验证边界

实际记录 `audit/runtime-smoke.txt` 显示 sandbox 与 payload 都使用 `io.containerd.runsc.v1`；`audit/runtime-verify-final.txt` 显示 Pod 成功退出、UID `65532`、无 service-account token、内核 `4.19.0-gvisor`，并确认 VM 无 IPv4/IPv6 默认路由。无默认路由**不代表**已经验证 Kubernetes NetworkPolicy，需见上面的策略对照。三项探针均未验证执行器与 Agent 集成、跨账户访问或持久卷恢复。见 [企业版访问边界](../../docs/enterprise_bootstrap.md)。
