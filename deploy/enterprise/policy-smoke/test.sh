#!/bin/bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
K=(/usr/local/bin/k3s kubectl)
KN=("${K[@]}" -n gvisor-pilot-policy)
# The two checks must be sequential on the private guest; do not touch existing objects.
existing=$("${K[@]}" get namespace gvisor-pilot-policy --ignore-not-found -o name)
[[ -z $existing ]]
existing=$("${K[@]}" get runtimeclass gvisor-pilot --ignore-not-found -o name)
[[ -z $existing ]]
trap '"${K[@]}" delete namespace gvisor-pilot-policy --ignore-not-found --timeout=45s; "${K[@]}" delete runtimeclass gvisor-pilot --ignore-not-found' EXIT
"${K[@]}" create -f fixture.yaml
"${KN[@]}" wait --for=condition=Ready pod/fixture pod/probe --timeout=40s
fixture=$("${KN[@]}" get pod fixture -o jsonpath='{.status.podIP}')
[[ $fixture == 10.42.* ]]
url="http://$fixture:8080/index.html"
probe() { "${KN[@]}" exec probe -- wget -T 2 -qO- "$url"; }
[[ $(probe) == policy-smoke-fixture ]]
printf 'BASELINE_ALLOWED: gVisor-to-gVisor HTTP fixture %s returned marker\n' "$fixture"
"${KN[@]}" apply -f deny.yaml
blocked=false
for _ in $(seq 1 7); do
  if ! probe; then blocked=true; break; fi
  sleep 2
done
[[ $blocked == true ]]
if probe; then echo 'ERROR: blocked request succeeded on recheck'; exit 12; fi
[[ $("${KN[@]}" exec fixture -- wget -T 2 -qO- http://127.0.0.1:8080/index.html) == policy-smoke-fixture ]]
printf 'POLICY_BLOCKED: two probe failures; fixture still served marker locally\n'
"${KN[@]}" delete -f deny.yaml
restored=false
for _ in $(seq 1 7); do
  if [[ $(probe 2>/dev/null || true) == policy-smoke-fixture ]]; then restored=true; break; fi
  sleep 2
done
[[ $restored == true ]]
printf 'POLICY_REMOVED_ALLOWED: original remote probe again returned marker\n'
