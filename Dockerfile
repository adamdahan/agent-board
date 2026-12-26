FROM python:3.12-slim

WORKDIR /app

COPY server.py mcp_handler.py mcp_stdio.py claude_bridge.py index.html ./

ENV HOST=0.0.0.0 \
    PORT=8787 \
    DB_PATH=/data/board.db \
    PYTHONUNBUFFERED=1

EXPOSE 8787

CMD ["python3", "server.py"]
