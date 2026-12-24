#!/bin/bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
K=(/usr/local/bin/k3s kubectl)
KN=("${K[@]}" -n gvisor-pilot-workspace)
# The two checks must be sequential on the private guest; do not touch existing objects.
existing=$("${K[@]}" get namespace gvisor-pilot-workspace --ignore-not-found -o name)
[[ -z $existing ]]
existing=$("${K[@]}" get runtimeclass gvisor-pilot --ignore-not-found -o name)
[[ -z $existing ]]
trap '"${K[@]}" delete namespace gvisor-pilot-workspace --ignore-not-found --timeout=50s; "${K[@]}" delete runtimeclass gvisor-pilot --ignore-not-found' EXIT
"${K[@]}" create -f workspace-pty.yaml
"${KN[@]}" wait --for=condition=Ready pod/workspace-pty --timeout=45s
"${KN[@]}" exec workspace-pty -- /bin/sh -ec 'test "$PWD" = /workspace; test "$(id -u)" = 65532; test ! -e /var/run/secrets/kubernetes.io/serviceaccount/token; test "$(stat -c %g .)" = 65532; umask 077; echo pilot-workspace-probe > ./probe.txt; if touch /rootfs-should-not-be-writable 2>/dev/null; then exit 11; fi; printf "Read-only rootfs verified\n"'
"${KN[@]}" exec workspace-pty -- /bin/sh -ec 'test "$(cat /workspace/probe.txt)" = pilot-workspace-probe; printf "Workspace write/read across exec sessions verified\n"'
python3 pty-test.py
