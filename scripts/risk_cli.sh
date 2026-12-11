#!/usr/bin/env sh
# 本地命令行测试风险分析的各种情况。
#
#   BASE=http://127.0.0.1:8099 sh scripts/risk_cli.sh all
#   sh scripts/risk_cli.sh tx 0x5c92e44c...      # 已上链交易(需要 rpc 源)
#   sh scripts/risk_cli.sh unsigned-approve     # 待签无限授权(需要 rpc 源)
#   sh scripts/risk_cli.sh errors               # 404/422/400
set -eu

BASE="${BASE:-http://127.0.0.1:8099}"
JQ="${JQ:-jq}"
CHAIN="${CHAIN:-1}"
TOKEN="${TOKEN:-0xA0b86991c6218b36c1d19d4a2e9eb0ce3606eb48}"  # USDC:真实合约
SENDER="${SENDER:-0x3333333333333333333333333333333333333333}"
SPENDER="${SPENDER:-0x2222222222222222222222222222222222222222}"
NFT="${NFT:-0xBC4CA0EdA7647A8aB7C2061c2E118A18a936f13D}"  # BAYC:已知合约,用于 operator 演示
# Chainalysis 制裁名单里的地址;需要先跑 scripts/update_intel.py,可用 DANGEROUS=... 覆盖
DANGEROUS="${DANGEROUS:-0x0330070fd38ec3bb94f58fa55d40368271e9e54a}"
ORIGIN="${ORIGIN:-}"

post() { curl -sS -X POST "$BASE/risk/analyze" -H 'content-type: application/json' -d "$1"; }
chat_post() { curl -sS -N -X POST "$BASE/chat" -H 'content-type: application/json' -d "$1"; }
show_sse() {
    while IFS= read -r line; do
        case "$line" in
            data:*) printf '%s\n' "${line#data: }" | "$JQ" -c '{type, text, tool, kind, error}' 2>/dev/null || echo "$line" ;;
        esac
    done
}
origin_field() { [ -n "${ORIGIN:-}" ] && printf ',"origin":"%s"' "$ORIGIN" || true; }
show() { "$JQ" . 2>/dev/null || cat; }
section() { printf '\n=== %s\n' "$1"; }
pad_address() { printf '%064s' "${1#0x}" | tr ' ' '0'; }
word() { printf '%064x' "$1"; }
max_word() { printf 'f%.0s' $(seq 1 64); }

health() { section health; curl -sS "$BASE/healthz" | show; }
chains() { section chains; curl -sS "$BASE/risk/chains" | show; }
intel() { section intel; curl -sS "$BASE/risk/intel" | show; }
metrics() { section metrics; curl -sS "$BASE/metrics" | head -40; }

tx() {
    [ $# -ge 1 ] || { echo "usage: $0 tx <hash> [chain_id]" >&2; exit 2; }
    section "on-chain tx $1"
    post "{\"tx_hash\":\"$1\",\"chain_id\":${2:-$CHAIN}$(origin_field)}" | show
}

fixtures() {
    for item in approve01 drain01 swap01 receipt01; do
        section "fixture 0x$item"
        post "{\"tx_hash\":\"0x$item\",\"chain_id\":$CHAIN$(origin_field)}" | show
    done
}

unsigned_approve() {
    # approve(spender,uint256 max):selector 0x095ea7b3
    padded_spender=$(printf '%064s' "${SPENDER#0x}" | tr ' ' '0')
    max=$(printf 'f%.0s' $(seq 1 64))
    section "unsigned approve(unlimited) from $SENDER"
    post "{\"chain_id\":$CHAIN$(origin_field),\"unsigned_tx\":{\"from\":\"$SENDER\",\"to\":\"$TOKEN\",\"data\":\"0x095ea7b3${padded_spender}${max}\"}}" | show
}

transfer_dangerous() {
    # transfer(DANGEROUS, 1):selector 0xa9059cbb
    section "unsigned transfer(1) to dangerous address $DANGEROUS"
    post "{\"chain_id\":$CHAIN$(origin_field),\"unsigned_tx\":{\"from\":\"$SENDER\",\"to\":\"$TOKEN\",\"data\":\"0xa9059cbb$(pad_address "$DANGEROUS")$(word 1)\"}}" | show
}

approve_dangerous() {
    # approve(DANGEROUS, max):selector 0x095ea7b3
    section "unsigned approve(unlimited) to dangerous address $DANGEROUS"
    post "{\"chain_id\":$CHAIN$(origin_field),\"unsigned_tx\":{\"from\":\"$SENDER\",\"to\":\"$TOKEN\",\"data\":\"0x095ea7b3$(pad_address "$DANGEROUS")$(max_word)\"}}" | show
}

dangerous_address() {
    # 真正走 /risk/analyze:用一笔转账探测这个地址是不是危险地址
    section "risk_analyze: transfer(1) to $DANGEROUS"
    transfer_dangerous
}

intel_lookup() {
    section "intel lookup: $DANGEROUS"
    curl -sS "$BASE/risk/intel/lookup?address=$DANGEROUS&chain_id=$CHAIN" | show
}

unsigned_operator() {
    # setApprovalForAll(operator,true):selector 0xa22cb465
    padded_operator=$(printf '%064s' "${SPENDER#0x}" | tr ' ' '0')
    approved=$(printf '%064x' 1)
    section "unsigned setApprovalForAll(${SPENDER}, true) on $NFT"
    post "{\"chain_id\":$CHAIN$(origin_field),\"unsigned_tx\":{\"from\":\"$SENDER\",\"to\":\"$NFT\",\"data\":\"0xa22cb465${padded_operator}${approved}\"}}" | show
}

unsigned_transfer() {
    # transfer(recipient,1):selector 0xa9059cbb,金额 1
    padded_to=$(printf '%064s' "${SPENDER#0x}" | tr ' ' '0')
    amount=$(printf '%064x' 1)
    section "unsigned transfer(1) to ${SPENDER}"
    post "{\"chain_id\":$CHAIN$(origin_field),\"unsigned_tx\":{\"from\":\"$SENDER\",\"to\":\"$TOKEN\",\"data\":\"0xa9059cbb${padded_to}${amount}\"}}" | show
}

agent_unsigned() {
    # 走 /chat:钱包上下文带 unsigned_tx,Agent 内部调用 analyze_transaction
    padded_spender=$(pad_address "$SPENDER")
    max=$(max_word)
    body="{\"session_id\":\"cli-agent-$$\",\"message\":\"这笔待签交易有风险吗?\",\"context\":{\"chain_id\":$CHAIN$(origin_field),\"unsigned_tx\":{\"from\":\"$SENDER\",\"to\":\"$TOKEN\",\"data\":\"0x095ea7b3${padded_spender}${max}\"}}}"
    section "agent unsigned tx (chat)"
    chat_post "$body" | show_sse
}

phishing_origin() {
    ORIGIN="${ORIGIN:-claim-paws.community}"
    section "unsigned approve from phishing origin $ORIGIN"
    unsigned_approve
}

errors() {
    section "unknown tx -> 404"
    post '{"tx_hash":"0xdeadbeef"}' | show
    section "both tx_hash and unsigned_tx -> 422"
    post "{\"tx_hash\":\"0xapprove01\",\"unsigned_tx\":{\"from\":\"$SENDER\"}}" | show
    section "unsupported chain -> 400"
    post '{"tx_hash":"0xapprove01","chain_id":999}' | show
}

case "${1:-help}" in
    health) health ;;
    chains) chains ;;
    intel) intel ;;
    metrics) metrics ;;
    tx) shift; tx "$@" ;;
    fixtures) fixtures ;;
    unsigned-approve) unsigned_approve ;;
    unsigned-operator) unsigned_operator ;;
    phishing-origin) phishing_origin ;;
    agent-unsigned) agent_unsigned ;;
    transfer-dangerous) transfer_dangerous ;;
    approve-dangerous) approve_dangerous ;;
    dangerous-address) dangerous_address ;;
    intel-lookup) intel_lookup ;;
    unsigned-transfer) unsigned_transfer ;;
    errors) errors ;;
    all)
        health
        chains
        intel
        fixtures
        unsigned_approve
        unsigned_operator
        transfer_dangerous
        approve_dangerous
        phishing_origin
        agent_unsigned
        errors
        ;;
    *)
        cat <<EOF
usage: BASE=http://127.0.0.1:8099 sh $0 <command>

  health | chains | intel | metrics
  fixtures              # 4 个离线样例(fixture 源)
  tx <hash> [chain]     # 已上链交易(rpc 源)
  unsigned-approve      # 待签无限授权(rpc 源)
  unsigned-operator     # 待签 setApprovalForAll 给 EOA(rpc 源,稳定判 High)
  phishing-origin       # 待签授权 + 钓鱼 origin(rpc 源,预期 Critical)
  agent-unsigned        # 走 /chat + 钱包上下文,Agent 内部调用风险工具
  dangerous-address     # 用转账探测危险地址(实际调用 /risk/analyze)
  transfer-dangerous    # 待签转账给危险地址(rpc 源,需情报库)
  intel-lookup          # 只查情报库(调试用,不走 analyze)
  approve-dangerous     # 待签无限授权给危险地址(rpc 源,需情报库)
  unsigned-transfer     # 待签转账(rpc 源)
  errors                # 404 / 422 / 400
  all                   # 依次跑一遍
EOF
        ;;
esac
