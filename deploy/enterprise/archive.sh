#!/usr/bin/env bash
# Write only the enterprise app source to stdout. Do not read instance files.
set -euo pipefail
exec git -C "$1" -c core.attributesFile=/dev/null archive "$2" -- \
    agent prompts deploy/enterprise/oidc deploy/enterprise/runner \
    services/bge_reranker/server.py services/bge_reranker/README.md \
    ':(exclude)prompts/memory.md' \
    ':(exclude)agent/workflows/skill_search' \
    ':(glob,exclude,icase)**/skills/**' ':(glob,exclude,icase)**/skills_back/**' \
    ':(glob,exclude,icase)**/SKILL.md' ':(glob,exclude,icase)**/skill_index.sqlite3*'
