#!/usr/bin/env sh
# 容器冒烟:证明镜像不只"能构建",还"能跑"。
#
#   sh scripts/smoke_container.sh did-ai-agent:ci 8099
#
# 检查三件事:healthz 返回 ok、/chat 会请求钱包执行工具、/resume 能把结果送回去。
set -eu

image="${1:-did-ai-agent:ci}"
port="${2:-8099}"
name="did-ai-agent-smoke-$$"
base="http://127.0.0.1:${port}"

cleanup() {
    docker rm -f "$name" >/dev/null 2>&1 || true
}
trap cleanup EXIT INT TERM

fail() {
    echo "smoke failed: $1" >&2
    docker logs "$name" >&2 || true
    exit 1
}

docker run -d --name "$name" -e DID_AI_INTEL_BOOTSTRAP=0 -p "${port}:8099" "$image" >/dev/null

ready=0
for _ in $(seq 1 30); do
    if curl -fsS "${base}/healthz" >/dev/null 2>&1; then
        ready=1
        break
    fi
    sleep 1
done
[ "$ready" = 1 ] || fail "service did not become ready within 30s"

health=$(curl -fsS "${base}/healthz")
echo "healthz: ${health}"
printf '%s' "$health" | grep -q '"ok":true' || fail "healthz did not report ok"
printf '%s' "$health" | grep -q '"checkpointer":"SqliteSaver"' || fail "unexpected checkpointer"

chat=$(curl -fsS -X POST "${base}/chat" \
    -H 'content-type: application/json' \
    -d '{"session_id":"smoke","message":"看看我的凭证"}')
echo "chat: ${chat}"
printf '%s' "$chat" | grep -q '"type":"tool_request"' || fail "chat did not request a tool"

request_id=$(printf '%s' "$chat" | sed -n 's/.*"request_id":"\([^"]*\)".*/\1/p')
[ -n "$request_id" ] || fail "tool_request carried no request_id"

resume=$(curl -fsS -X POST "${base}/resume" \
    -H 'content-type: application/json' \
    -d "{\"session_id\":\"smoke\",\"request_id\":\"${request_id}\",\"result\":[{\"type\":\"A\"}]}")
echo "resume: ${resume}"
printf '%s' "$resume" | grep -q '"type":"done"' || fail "resume did not finish"
printf '%s' "$resume" | grep -q '"type":"text"' || fail "resume produced no answer text"

risk=$(curl -fsS -X POST "${base}/risk/analyze" \
    -H 'content-type: application/json' \
    -d '{"tx_hash":"0xapprove01"}')
echo "risk: ${risk}"
printf '%s' "$risk" | grep -q '"level":"high"' || fail "risk analysis did not flag the demo approval"

echo "smoke ok"
