#!/bin/bash
set -e

# Start the trading engine separately from the dashboard.
RUN_ENGINE_ONLY=1 python -u app.py &
ENGINE_PID=$!
echo "[START] trading engine launched (pid=${ENGINE_PID})"

# Fly injects PORT; Streamlit must listen on all interfaces.
exec streamlit run app.py \
  --server.port="${PORT:-8501}" \
  --server.address=0.0.0.0 \
  --server.headless=true \
  --browser.serverAddress=0.0.0.0
