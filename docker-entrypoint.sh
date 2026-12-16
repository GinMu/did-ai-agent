#!/bin/sh
set -e

if [ "${DID_AI_INTEL_BOOTSTRAP:-1}" = "1" ]; then
    python -m did_ai_agent.intel.bootstrap
fi

exec "$@"
