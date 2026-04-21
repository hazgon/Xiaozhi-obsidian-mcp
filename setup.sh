#!/usr/bin/env bash
# setup.sh — установка Xiaozhi MCP-сервера для Obsidian vault
set -euo pipefail

INSTALL_DIR="$HOME/mcp-obsidian"
VENV="$INSTALL_DIR/venv"
SERVICE_DIR="$HOME/.config/systemd/user"
SERVICE_FILE="$SERVICE_DIR/obsidian-mcp.service"
MCP_CALC_REPO="https://github.com/78/mcp-calculator"

# ── Определяем среду ────────────────────────────────────────────────────────
IS_TERMUX=false
if echo "${PREFIX:-}" | grep -qi "termux"; then
    IS_TERMUX=true
fi

echo ""
echo "╔══════════════════════════════════════════════════════════╗"
echo "║    Установка Xiaozhi MCP-сервера для Obsidian vault      ║"
if $IS_TERMUX; then
echo "║    Режим: Termux (Android)                               ║"
else
echo "║    Режим: Linux                                          ║"
fi
echo "╚══════════════════════════════════════════════════════════╝"
echo ""

# ── Проверка зависимостей ───────────────────────────────────────────────────
check_cmd() {
    if ! command -v "$1" &>/dev/null; then
        echo "ОШИБКА: команда '$1' не найдена."
        if $IS_TERMUX; then
            echo "  Установите: pkg install $2"
        else
            echo "  Установите: sudo apt install $2  (или аналог для вашего дистрибутива)"
        fi
        exit 1
    fi
}

check_cmd python3 python
check_cmd git git

if $IS_TERMUX; then
    if ! command -v rg &>/dev/null; then
        echo "ПРЕДУПРЕЖДЕНИЕ: ripgrep не найден (поиск будет медленнее)."
        echo "  Для ускорения: pkg install ripgrep"
        echo ""
    fi
fi

# ── Создаём рабочую директорию ──────────────────────────────────────────────
echo "[1/6] Создаём директорию $INSTALL_DIR..."
mkdir -p "$INSTALL_DIR"

# ── Клонируем mcp_pipe.py ───────────────────────────────────────────────────
echo "[2/6] Загружаем mcp_pipe.py из $MCP_CALC_REPO..."
TMP_CALC="$(mktemp -d)"
if ! git clone --depth=1 "$MCP_CALC_REPO" "$TMP_CALC/mcp-calc" 2>&1; then
    echo ""
    echo "ОШИБКА: не удалось клонировать репозиторий $MCP_CALC_REPO"
    echo "Проверьте подключение к интернету и попробуйте снова."
    rm -rf "$TMP_CALC"
    exit 1
fi

cp "$TMP_CALC/mcp-calc/mcp_pipe.py" "$INSTALL_DIR/mcp_pipe.py"
rm -rf "$TMP_CALC"
echo "  mcp_pipe.py скопирован."

# ── Создаём виртуальное окружение ───────────────────────────────────────────
echo "[3/6] Создаём виртуальное окружение..."
python3 -m venv "$VENV"

# ── Устанавливаем зависимости ───────────────────────────────────────────────
echo "[4/6] Устанавливаем зависимости (mcp, python-dotenv)..."
"$VENV/bin/pip" install --upgrade pip --quiet
"$VENV/bin/pip" install mcp python-dotenv --quiet
echo "  Зависимости установлены."

# ── Копируем скрипт сервера (если есть рядом) ───────────────────────────────
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -f "$SCRIPT_DIR/obsidian_mcp_server.py" ] && [ "$SCRIPT_DIR" != "$INSTALL_DIR" ]; then
    echo "[4b] Копируем obsidian_mcp_server.py в $INSTALL_DIR..."
    cp "$SCRIPT_DIR/obsidian_mcp_server.py" "$INSTALL_DIR/obsidian_mcp_server.py"
fi

# Записываем requirements.txt
cat > "$INSTALL_DIR/requirements.txt" << 'REQEOF'
mcp>=1.8.1
python-dotenv>=1.0.0
REQEOF

# ── Создаём .env (если не существует) ───────────────────────────────────────
echo "[5/6] Настраиваем конфигурацию..."
ENV_FILE="$INSTALL_DIR/.env"
if [ ! -f "$ENV_FILE" ]; then
    cat > "$ENV_FILE" << 'ENVEOF'
MCP_ENDPOINT=wss://api.xiaozhi.me/mcp/?token=ВСТАВЬ_ТОКЕН_СЮДА
VAULT_PATH=/ВСТАВЬ/ПУТЬ/К/VAULT
KEEP_BACKUPS=false
MAX_FILE_SIZE_KB=500
MAX_READ_FILES=5
CONTENT_LIMIT_CHARS=8000
ENVEOF
    echo ""
    echo "Отредактируйте ~/mcp-obsidian/.env перед запуском"
    echo ""
else
    echo "  .env уже существует, пропускаем создание."
fi

# ── Функция создания start.sh ───────────────────────────────────────────────
create_start_script() {
    cat > "$INSTALL_DIR/start.sh" << LAUNCHEOF
#!/usr/bin/env bash
set -a
source "$INSTALL_DIR/.env"
set +a
exec "$VENV/bin/python" "$INSTALL_DIR/mcp_pipe.py" "$INSTALL_DIR/obsidian_mcp_server.py"
LAUNCHEOF
    chmod +x "$INSTALL_DIR/start.sh"
}

# ── Systemd-сервис (только Linux с systemctl, не Termux) ───────────────────
echo "[6/6] Настраиваем автозапуск..."
if ! $IS_TERMUX && command -v systemctl &>/dev/null; then
    mkdir -p "$SERVICE_DIR"
    cat > "$SERVICE_FILE" << 'SVCEOF'
[Unit]
Description=Xiaozhi MCP — доступ к Obsidian vault
After=network.target

[Service]
Type=simple
WorkingDirectory=%h/mcp-obsidian
EnvironmentFile=%h/mcp-obsidian/.env
ExecStart=%h/mcp-obsidian/venv/bin/python %h/mcp-obsidian/mcp_pipe.py %h/mcp-obsidian/obsidian_mcp_server.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
SVCEOF

    create_start_script

    if systemctl --user daemon-reload 2>/dev/null && \
       systemctl --user enable obsidian-mcp.service 2>/dev/null; then
        echo "  systemd user service создан и включён."
        echo ""
        echo "╔══════════════════════════════════════════════════════════╗"
        echo "║  Установка завершена!                                    ║"
        echo "╠══════════════════════════════════════════════════════════╣"
        echo "║  1. Отредактируйте: ~/mcp-obsidian/.env                  ║"
        echo "║  2. Запуск:  systemctl --user start obsidian-mcp         ║"
        echo "║  3. Статус:  systemctl --user status obsidian-mcp        ║"
        echo "║  4. Логи:    journalctl --user -u obsidian-mcp -f        ║"
        echo "╚══════════════════════════════════════════════════════════╝"
    else
        echo "  ПРЕДУПРЕЖДЕНИЕ: systemctl --user недоступен."
        echo "  Для ручного запуска используйте: bash ~/mcp-obsidian/start.sh"
        echo ""
        echo "╔══════════════════════════════════════════════════════════╗"
        echo "║  Установка завершена!                                    ║"
        echo "╠══════════════════════════════════════════════════════════╣"
        echo "║  1. Отредактируйте: ~/mcp-obsidian/.env                  ║"
        echo "║  2. Запуск:  bash ~/mcp-obsidian/start.sh                ║"
        echo "╚══════════════════════════════════════════════════════════╝"
    fi
else
    create_start_script
    echo ""
    echo "╔══════════════════════════════════════════════════════════╗"
    echo "║  Установка завершена!                                    ║"
    echo "╠══════════════════════════════════════════════════════════╣"
    echo "║  1. Отредактируйте: ~/mcp-obsidian/.env                  ║"
    echo "║  2. Запуск:  bash ~/mcp-obsidian/start.sh                ║"
    if $IS_TERMUX; then
    echo "║  3. Фоновый режим в Termux: nohup bash start.sh &        ║"
    fi
    echo "╚══════════════════════════════════════════════════════════╝"
fi

echo ""
