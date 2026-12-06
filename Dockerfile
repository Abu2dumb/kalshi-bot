FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    STREAMLIT_BROWSER_GATHER_USAGE_STATS=false

WORKDIR /app

# ca-certificates is required for outbound HTTPS calls (Kalshi, Coinbase, Kraken, Binance, Discord, Upstash)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py .
COPY start.sh .
# strip Windows line endings, then make the start script executable
RUN sed -i 's/\r$//' start.sh && chmod +x start.sh

EXPOSE 8501

CMD ["./start.sh"]
