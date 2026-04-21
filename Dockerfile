FROM python:3.11-slim

# ripgrep — опциональное ускорение поиска (без него сервер работает через Python fallback)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ripgrep \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Копируем локальные файлы в контейнер
COPY mcp_pipe.py .
COPY obsidian_mcp_server.py .

# vault монтируется снаружи как Docker volume
VOLUME /vault

ENV VAULT_PATH=/vault

CMD ["python", "mcp_pipe.py", "obsidian_mcp_server.py"]
