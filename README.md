# Xiaozhi obsidian-mcp

MCP-сервер для доступа агента [Xiaozhi](https://xiaozhi.me) к личной базе знаний [Obsidian](https://obsidian.md).

Позволяет агенту искать, читать, создавать и редактировать заметки напрямую через файловую систему — без запуска Obsidian-приложения и без внешних сервисов.

## Как это работает

```
Xiaozhi cloud (WebSocket)
       ↕  wss://api.xiaozhi.me/mcp/?token=...
  mcp_pipe.py          ← адаптер stdio ↔ WebSocket
       ↕  stdin/stdout
obsidian_mcp_server.py ← MCP-сервер (8 инструментов)
       ↕  os.walk / subprocess(rg) / pathlib
  ~/vault/             ← папка Obsidian (монтируется как Docker volume)
```

Obsidian vault — это обычная папка с `.md` файлами. Никакого приложения Obsidian на сервере не нужно.

## Требования

- Python 3.9+
- `ripgrep` (опционально, ускоряет поиск; без него используется Python fallback)
- `rapidfuzz` (опционально, добавляет нечёткий поиск по именам файлов)

## Быстрый старт

### Нативно (Linux / Termux)

```bash
git clone https://github.com/YOUR_USERNAME/obsidian-mcp
cd obsidian-mcp
bash setup.sh
```

Скрипт создаст `~/mcp-obsidian/`, настроит виртуальное окружение и (на Linux с systemd) установит user-сервис.

После установки отредактируйте `~/mcp-obsidian/.env`:

```env
MCP_ENDPOINT=wss://api.xiaozhi.me/mcp/?token=YOUR_TOKEN_HERE
VAULT_PATH=/home/user/Documents/ObsidianVault
```

### Docker

```bash
git clone https://github.com/YOUR_USERNAME/obsidian-mcp
cd obsidian-mcp
docker build -t obsidian-mcp .

# Только чтение
docker run -d \
  --name obsidian-mcp \
  -e MCP_ENDPOINT="wss://api.xiaozhi.me/mcp/?token=..." \
  -v /home/user/MyVault:/vault:ro \
  obsidian-mcp

# Чтение + запись
docker run -d \
  --name obsidian-mcp \
  -e MCP_ENDPOINT="wss://api.xiaozhi.me/mcp/?token=..." \
  -v /home/user/MyVault:/vault:rw \
  obsidian-mcp
```

## Настройка (.env)

Скопируйте `.env.example` в `.env` и заполните значения:

| Переменная | По умолчанию | Описание |
|---|---|---|
| `MCP_ENDPOINT` | — | WebSocket endpoint Xiaozhi MCP |
| `VAULT_PATH` | — | Абсолютный путь к папке vault |
| `KEEP_BACKUPS` | `false` | Сохранять `.bak` перед изменением файлов |
| `MAX_FILE_SIZE_KB` | `500` | Пропускать файлы крупнее N KB |
| `MAX_READ_FILES` | `5` | Максимум файлов за один вызов `read_notes` |
| `CONTENT_LIMIT_CHARS` | `8000` | Размер одной страницы чтения (Unicode-символы) |
| `VAULT_TREE_MAX_DEPTH` | `3` | Глубина обхода для `vault_tree` (0 = только корень) |

> ⚠️ **Никогда не коммитьте `.env`** — он содержит токен. В репозитории хранится только `.env.example`.

## Инструменты (8 штук)

| Инструмент | Назначение |
|---|---|
| `search_notes` | Поиск по содержимому и именам файлов (AND-логика, fuzzy fallback) |
| `read_notes` | Чтение одной или нескольких заметок с пагинацией |
| `create_note` | Создание новой заметки (с автогенерацией frontmatter) |
| `append_to_note` | Дописать текст в конец заметки |
| `replace_in_note` | Заменить первое точное вхождение текста |
| `overwrite_note` | Полностью перезаписать существующую заметку |
| `rewrite_note_block` | Точечная правка по строкам (удалить + вставить) |
| `vault_tree` | Карта папок vault с числом `.md` файлов |

### Примеры использования

```
# Найти заметки с двумя словами одновременно
search_notes("docker compose")

# Прочитать несколько заметок за раз
read_notes(["DevOps/compose.md", "Projects/home-server.md"])

# Обзор структуры vault
vault_tree()

# Листинг конкретной папки
search_notes("", path_prefix="Inbox/")

# Добавить запись в конец заметки
append_to_note("Inbox/ideas.md", "\n## 2026-04-11\n- Попробовать Podman")

# Точечно заменить текст
replace_in_note("Projects/plan.md", "дедлайн: апрель", "дедлайн: май 2026")
```

## Проверка работоспособности

```bash
echo '{"jsonrpc":"2.0","method":"tools/list","id":1}' \
  | VAULT_PATH=~/vault python obsidian_mcp_server.py
```

Ожидается JSON с массивом из 8 инструментов.

## Структура проекта

```
obsidian-mcp/
├── obsidian_mcp_server.py   # MCP-сервер (главный файл)
├── mcp_pipe.py              # Адаптер stdio ↔ WebSocket
│                            # (источник: github.com/78/mcp-calculator, MIT License)
├── requirements.txt         # Python-зависимости
├── Dockerfile               # Docker-образ
├── setup.sh                 # Установка на Linux / Termux
├── .env.example             # Шаблон конфигурации
└── .gitignore
```

## Целевые среды

| Среда | Способ запуска |
|---|---|
| Любой Linux | `python3` + `venv` + systemd user service |
| Docker / Podman | `docker run -v ~/vault:/vault obsidian-mcp` |
| Termux (Android) | `pkg install python ripgrep git` + `pip install` |

## Лицензия

MIT

`mcp_pipe.py` заимствован из [github.com/78/mcp-calculator](https://github.com/78/mcp-calculator) (MIT License).
