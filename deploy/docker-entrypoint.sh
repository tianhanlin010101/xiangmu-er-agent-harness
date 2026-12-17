#!/bin/sh
set -eu

if [ -f /run/secrets/api_key ]; then
  API_KEY="$(cat /run/secrets/api_key)"; export API_KEY
fi
if [ -f /run/secrets/llm_api_key ]; then
  LLM_API_KEY="$(cat /run/secrets/llm_api_key)"; export LLM_API_KEY
fi
if [ -f /run/secrets/dashscope_api_key ]; then
  DASHSCOPE_API_KEY="$(cat /run/secrets/dashscope_api_key)"; export DASHSCOPE_API_KEY
fi
if [ -f /run/secrets/embedding_api_key ]; then
  EMBEDDING_API_KEY="$(cat /run/secrets/embedding_api_key)"; export EMBEDDING_API_KEY
fi
if [ -f /run/secrets/postgres_dsn ]; then
  POSTGRES_DSN="$(cat /run/secrets/postgres_dsn)"; export POSTGRES_DSN
  CHECKPOINT_DSN="${CHECKPOINT_DSN:-$POSTGRES_DSN}"; export CHECKPOINT_DSN
fi

exec "$@"
