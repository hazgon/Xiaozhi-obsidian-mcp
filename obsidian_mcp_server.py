#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MCP-сервер доступа к Obsidian vault для агента Xiaozhi.
Транспорт: stdio (запускается через mcp_pipe.py как дочерний процесс).
"""

# ── 1. Импорты стандартной библиотеки ───────────────────────────────────────
import os
import re
import sys
import shutil
import logging
import subprocess
import unicodedata
from datetime import datetime
from pathlib import Path
import math
from typing import Dict, List, Optional, Tuple

# ── 2. Импорты mcp ───────────────────────────────────────────────────────────
from mcp.server.fastmcp import FastMCP

# ── 3. Загрузка .env ────────────────────────────────────────────────────────
from dotenv import load_dotenv
load_dotenv()

# ── 3.1. Опциональный fuzzy-поиск по именам файлов ──────────────────────────
try:
    from rapidfuzz import process, fuzz
    RAPIDFUZZ_AVAILABLE = True
    _RAPIDFUZZ_IMPORT_ERROR = None
except ImportError:
    RAPIDFUZZ_AVAILABLE = False
    _RAPIDFUZZ_IMPORT_ERROR = None
except Exception as e:
    RAPIDFUZZ_AVAILABLE = False
    _RAPIDFUZZ_IMPORT_ERROR = str(e)

# ── 4. Константы из os.environ ──────────────────────────────────────────────
VAULT_PATH = os.environ.get("VAULT_PATH", "")
KEEP_BACKUPS = os.environ.get("KEEP_BACKUPS", "false").lower() == "true"
MAX_FILE_SIZE_KB = int(os.environ.get("MAX_FILE_SIZE_KB", "500"))
MAX_READ_FILES = int(os.environ.get("MAX_READ_FILES", "5"))
CONTENT_LIMIT = int(os.environ.get("CONTENT_LIMIT_CHARS", "8000"))
VAULT_TREE_MAX_DEPTH = int(os.environ.get("VAULT_TREE_MAX_DEPTH", "3"))

# ── 5. Проверка существования VAULT_PATH при старте ─────────────────────────
logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="%(asctime)s [obsidian-mcp] %(levelname)s: %(message)s",
)

log = logging.getLogger("obsidian-mcp")

if not RAPIDFUZZ_AVAILABLE and _RAPIDFUZZ_IMPORT_ERROR:
    log.warning("rapidfuzz import failed unexpectedly: %s", _RAPIDFUZZ_IMPORT_ERROR)

if not VAULT_PATH:
    log.error("Переменная VAULT_PATH не задана. Укажите её в .env или окружении.")
    sys.exit(1)

_VAULT = Path(VAULT_PATH).resolve()
if not _VAULT.exists():
    log.error("VAULT_PATH не существует: %s", _VAULT)
    sys.exit(1)

if not _VAULT.is_dir():
    log.error("VAULT_PATH не является директорией: %s", _VAULT)
    sys.exit(1)

log.info("Vault: %s", _VAULT)
log.info("rapidfuzz доступен: %s", RAPIDFUZZ_AVAILABLE)

_SKIP_DIRS = {".obsidian", ".git", ".trash"}

_SNIPPET_CONTEXT_LINES = 10   # строк контекста вокруг совпадения
_SNIPPET_MAX_CHARS = 1200     # жёсткий cap сниппета в символах
                               # (страховка при очень длинных строках)
_MAX_TREE_DEPTH = 20          # жёсткий потолок глубины обхода для vault_tree

# ── 6. Вспомогательные функции ──────────────────────────────────────────────
def normalize_text(value: str) -> str:
    """Нормализация + Unicode casefold + замена ё→е для устойчивого поиска."""
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return normalized.replace("ё", "е")

def make_yo_regex(token: str) -> str:
    """
    Строит regex-паттерн для ripgrep, где «е» и «ё» взаимозаменяемы.
    «Семён» и «Семен» → «с[её]м[её]н» — rg -i найдёт обе формы.
    """
    escaped = re.escape(normalize_text(token))
    return escaped.replace("е", "[её]")

def validate_path(relative_path: str, require_md: bool = True) -> Path:
    """
    Проверяет путь на path traversal и гарантирует, что он остаётся внутри vault.
    Возвращает абсолютный путь Path.
    """
    if not relative_path or not relative_path.strip():
        raise ValueError("пустой путь недопустим")

    if os.path.isabs(relative_path):
        raise ValueError("путь выходит за пределы vault")

    rel = Path(relative_path)

    if ".." in rel.parts:
        raise ValueError("путь выходит за пределы vault")

    candidate = (_VAULT / rel).resolve()

    try:
        candidate.relative_to(_VAULT)
    except ValueError:
        raise ValueError("путь выходит за пределы vault")

    if require_md and candidate.suffix.lower() != ".md":
        raise ValueError("разрешены только файлы .md")

    return candidate


def is_rg_available() -> bool:
    """Проверяет наличие ripgrep в PATH."""
    return shutil.which("rg") is not None


def get_iso_now() -> str:
    """Возвращает текущее время в ISO-формате без timezone."""
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def get_modified_iso(path: Path) -> str:
    """Возвращает mtime файла в ISO-формате."""
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%dT%H:%M:%S")
    except Exception:
        return ""


def tokenize_query(query: str) -> List[str]:
    """Токены >= 3 символов. Если все короче — возвращает [query] целиком."""
    tokens = [t for t in query.split() if len(t) >= 3]
    return tokens if tokens else [query]


def _rg_get_snippets(anchor: str, file_paths: List[str]) -> Dict[str, str]:
    """
    Извлекает сниппеты через rg для заданного списка файлов.
    Список файлов передаётся через stdin (--files-from -),
    что безопасно при любом количестве файлов (3000–7000).
    Примечание: --type md не используется, т.к. несовместим с --files-from;
    файлы уже отфильтрованы по расширению на шаге поиска совпадений.

    Формат rg с -n и --context:
      совпадение: path:linenum:content
      контекст:   path-linenum-content
    Оба типа обрабатываются и объединяются в сниппет для каждого файла.
    """
    if not file_paths:
        return {}

    files_input = "\n".join(file_paths)

    try:
        proc = subprocess.run(
            [
                "rg",
                "--with-filename",
                "--no-heading",
                "--color", "never",
                "--no-messages",
                "-n",
                "--files-from", "-",
                "-i",
                "--context", str(_SNIPPET_CONTEXT_LINES),
                anchor,
            ],
            input=files_input,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )
    except Exception as exc:
        log.warning("_rg_get_snippets: ошибка запуска rg: %s", exc)
        return {}

    if proc.returncode not in (0, 1):
        log.warning(
            "_rg_get_snippets: rg вернул код %s, stderr: %s",
            proc.returncode,
            (proc.stderr or "")[:1000],
        )
    elif proc.stderr and proc.stderr.strip():
        log.info("_rg_get_snippets: rg stderr: %s", proc.stderr[:1000])

    file_lines: Dict[str, List[str]] = {}

    for line in proc.stdout.splitlines():
        if line == "--":
            continue

        for fpath_str in file_paths:
            if not line.startswith(fpath_str):
                continue
            if len(line) <= len(fpath_str):
                continue

            first_sep = line[len(fpath_str)]
            if first_sep not in (":", "-"):
                continue

            rest = line[len(fpath_str) + 1:]

            # С -n формат такой:
            # match:   path:linenum:content
            # context: path-linenum-content
            second_sep_pos = rest.find(first_sep)
            if second_sep_pos == -1:
                continue

            content_part = rest[second_sep_pos + 1:]
            file_lines.setdefault(fpath_str, []).append(content_part)
            break

    snippets: Dict[str, str] = {}
    for fpath_str, lines in file_lines.items():
        snippets[fpath_str] = "\n".join(lines)[:_SNIPPET_MAX_CHARS]

    return snippets


def get_snippet(content: str, query: str,
                context_lines: int = _SNIPPET_CONTEXT_LINES,
                max_snippet_chars: int = _SNIPPET_MAX_CHARS) -> str:
    """
    Извлекает context_lines строк вокруг первого совпадения query.
    Поиск без учёта регистра, с Unicode-normalization.
    """
    lines = content.splitlines()
    q_norm = normalize_text(query)
    for idx, line in enumerate(lines):
        if q_norm in normalize_text(line):
            start = max(0, idx - context_lines)
            end = min(len(lines), idx + context_lines + 1)
            snippet = "\n".join(lines[start:end])
            return snippet[:max_snippet_chars]
    return ""


def safe_read_text(path: Path) -> str:
    """Читает текстовый файл как UTF-8."""
    return path.read_text(encoding="utf-8")


def iter_markdown_files() -> List[Path]:
    """Возвращает список .md файлов внутри vault, пропуская служебные папки."""
    files: List[Path] = []

    for root, dirs, filenames in os.walk(_VAULT):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        for name in filenames:
            if name.lower().endswith(".md"):
                files.append(Path(root) / name)

    return files


def detect_newline_style(content: str) -> str:
    """Определяет стиль перевода строки в исходном файле."""
    if "\r\n" in content:
        return "\r\n"
    return "\n"


def save_backup_if_needed(path: Path, original: str) -> bool:
    """Сохраняет .bak-копию рядом с файлом, если KEEP_BACKUPS=true. Безопасно глотает ошибки."""
    if not KEEP_BACKUPS:
        return False

    try:
        bak_path = path.with_suffix(path.suffix + ".bak")
        bak_path.write_text(original, encoding="utf-8")
        log.info("Резервная копия сохранена: %s", bak_path)
        return True
    except Exception as exc:
        log.warning("Не удалось создать .bak для %s: %s", path, exc)
        return False


def find_line_occurrence(lines: List[str], target: str, occurrence: int = 1) -> int:
    """
    Ищет индекс N-го точного вхождения строки.
    Возвращает индекс или -1, если не найдено.
    """
    if occurrence < 1:
        occurrence = 1

    count = 0
    for idx, line in enumerate(lines):
        if line == target:
            count += 1
            if count == occurrence:
                return idx

    return -1


def remove_first_line_occurrence(lines: List[str], target: str) -> Tuple[List[str], bool]:
    """Удаляет первое точное вхождение строки и возвращает новый список строк."""
    new_lines = list(lines)
    idx = find_line_occurrence(new_lines, target, 1)
    if idx == -1:
        return new_lines, False

    del new_lines[idx]
    return new_lines, True


def fuzzy_filename_search(query: str, candidates: List[str], limit: int = 10) -> List[Tuple[str, float, int]]:
    """Возвращает fuzzy-совпадения имён файлов через RapidFuzz."""
    if not RAPIDFUZZ_AVAILABLE or not candidates:
        return []

    return process.extract(
        query,
        candidates,
        scorer=fuzz.WRatio,
        limit=limit,
        processor=normalize_text,
    )


def search_text_python(query: str, max_results: int) -> Tuple[List[Dict], int]:
    """Fallback-поиск по содержимому без ripgrep. Возвращает (результаты, total_found до среза)."""
    results: List[Dict] = []
    total_found: int = 0
    tokens = tokenize_query(query)
    anchor = tokens[0]

    for fpath in iter_markdown_files():
        try:
            if fpath.stat().st_size > MAX_FILE_SIZE_KB * 1024:
                continue
            file_content = fpath.read_text(encoding="utf-8", errors="ignore")
            content_norm = normalize_text(file_content)
            if not all(normalize_text(t) in content_norm for t in tokens):
                continue
            total_found += 1
            if len(results) < max_results:
                results.append({
                    "path": str(fpath.relative_to(_VAULT)),
                    "title": fpath.stem,
                    "snippet": get_snippet(file_content, anchor),
                    "modified": get_modified_iso(fpath),
                })
        except Exception:
            continue

    return results, total_found


def search_text_rg(query: str, max_results: int) -> Tuple[List[Dict], int]:
    """
    Поиск по содержимому через ripgrep.
    Использует AND-логику: файл должен содержать все токены запроса.
    Возвращает (результаты, total_found до среза).
    """
    try:
        tokens = tokenize_query(query)
        anchor = tokens[0]

        matched: Optional[set] = None
        for token in tokens:
            token_rg = make_yo_regex(token)  # ← ё→е перед передачей в rg
            proc = subprocess.run(
                ["rg", "--type", "md", "-l", "-i", token_rg, str(_VAULT)],
                capture_output=True,
                text=True,
                timeout=15,
            )
            files = {f for f in proc.stdout.splitlines() if f.strip()}
            matched = files if matched is None else matched & files

        matched_files = sorted(
            matched or set(),
            key=lambda p: Path(p).stat().st_mtime,
            reverse=True,
        )

        total_found = len(matched_files)

        if not matched_files:
            return [], 0

        snippet_files = matched_files[:max_results]
        snippets = _rg_get_snippets(make_yo_regex(anchor), snippet_files)

        results: List[Dict] = []
        for fpath_str in snippet_files:
            fpath = Path(fpath_str)
            if not fpath.exists():
                continue

            snippet = snippets.get(fpath_str, "")

            # Защитный fallback:
            # если rg нашёл файл, но не смог собрать сниппет,
            # дочитываем файл Python-ом и строим сниппет локально.
            if not snippet:
                try:
                    file_content = fpath.read_text(encoding="utf-8", errors="ignore")
                    snippet = get_snippet(file_content, anchor)
                    if snippet:
                        log.info(
                            "search_text_rg: для %s использован Python fallback сниппета",
                            fpath_str,
                        )
                except Exception as exc:
                    log.warning(
                        "search_text_rg: не удалось построить fallback-сниппет для %s: %s",
                        fpath_str,
                        exc,
                    )

            results.append({
                "path": str(fpath.relative_to(_VAULT)),
                "title": fpath.stem,
                "snippet": snippet,
                "modified": get_modified_iso(fpath),
            })

        return results, total_found

    except Exception as exc:
        log.warning("ripgrep завершился с ошибкой: %s — переключаемся на Python-поиск", exc)
        return search_text_python(query, max_results)


# ── 7. mcp = FastMCP("obsidian-vault") ──────────────────────────────────────
mcp = FastMCP("obsidian-vault")


# ── 8. Определения инструментов ─────────────────────────────────────────────
@mcp.tool()
def search_notes(
    query: str,
    max_results: int = 20,
    path_prefix: str = "",
) -> dict:
    """
    Поиск заметок по тексту И имени файла одновременно (AND-логика).
    Запрос может быть многословным: «встреча Карпухин апрель» — ищутся
    файлы, содержащие ВСЕ слова. ASR-искажения в именах файлов
    обрабатываются автоматически через нечёткий поиск.

    path_prefix — фильтрация по папке (например, «Джарвис/Сценарии/»).
    Пустой query + непустой path_prefix = листинг всех .md файлов папки.
    """
    try:
        # ── Листинг папки ────────────────────────────────────────────────
        if not query or not query.strip():
            if not path_prefix:
                return {"success": False, "error": "поисковый запрос пустой"}
            # Вернуть все .md в папке, отсортированные по mtime desc
            prefix_norm = path_prefix.rstrip("/") + "/"
            listing = []
            for fpath in iter_markdown_files():
                rel = str(fpath.relative_to(_VAULT)).replace("\\", "/")
                if rel.startswith(prefix_norm):
                    listing.append({
                        "path": rel,
                        "title": fpath.stem,
                        "snippet": "",
                        "modified": get_modified_iso(fpath),
                    })
            listing.sort(key=lambda x: x["modified"], reverse=True)
            return {
                "success": True,
                "query": "",
                "path_prefix": path_prefix,
                "count": len(listing),
                "total_found": len(listing),
                "results": listing,
            }

        if max_results <= 0:
            return {"success": False, "error": "max_results должен быть больше нуля"}

        tokens = tokenize_query(query)

        # ── Text-поиск ───────────────────────────────────────────────────
        # Запрашиваем max_results * 5, чтобы после фильтрации path_prefix
        # хватило результатов даже при специфичных папках на vault 3000–7000.
        if is_rg_available():
            text_results, total_found_text = search_text_rg(query, max_results * 5)
        else:
            text_results, total_found_text = search_text_python(query, max_results * 5)

        # ВАЖНО: нормализуем разделители путей к forward slash.
        # search_text_rg/python возвращают пути без нормализации —
        # на Windows это backslash, что сломает merge с fname_map.
        text_map: Dict[str, Dict] = {}
        for r in text_results:
            r_copy = dict(r)
            r_copy["path"] = r_copy["path"].replace("\\", "/")
            text_map[r_copy["path"]] = r_copy

        # ── Filename-поиск: точный ───────────────────────────────────────
        fname_map: Dict[str, Dict] = {}
        for fpath in iter_markdown_files():
            rel = str(fpath.relative_to(_VAULT)).replace("\\", "/")
            if all(normalize_text(t) in normalize_text(fpath.stem) for t in tokens):
                fname_map[rel] = {
                    "path": rel,
                    "title": fpath.stem,
                    "snippet": "",
                    "modified": get_modified_iso(fpath),
                }

        # ── Filename-поиск: fuzzy fallback ───────────────────────────────
        # Только если точных совпадений в именах нет И rapidfuzz доступен.
        if not fname_map and RAPIDFUZZ_AVAILABLE:
            file_paths = iter_markdown_files()
            candidates: List[str] = []
            candidate_map: Dict[str, List[Path]] = {}
            for f in file_paths:
                candidates.append(f.stem)
                candidate_map.setdefault(f.stem, []).append(f)

            fuzzy_matches = fuzzy_filename_search(query, candidates, limit=max(max_results, 30))
            seen_paths: set = set()
            for matched_name, score, _ in fuzzy_matches:
                if score < 60:
                    continue
                for fpath in candidate_map.get(matched_name, []):
                    rel = str(fpath.relative_to(_VAULT)).replace("\\", "/")
                    if rel in seen_paths:
                        continue
                    seen_paths.add(rel)
                    fname_map[rel] = {
                        "path": rel,
                        "title": fpath.stem,
                        "snippet": "",
                        "modified": get_modified_iso(fpath),
                        "match_score": round(score, 1),
                    }

        # ── Merge с полем match_source ────────────────────────────────────
        all_paths = set(text_map) | set(fname_map)
        merged: List[Dict] = []
        for rel in all_paths:
            in_text = rel in text_map
            in_fname = rel in fname_map
            entry = text_map[rel] if in_text else fname_map[rel]
            entry = dict(entry)  # копия, чтобы не мутировать оригинал
            if in_text and in_fname:
                entry["match_source"] = "both"
            elif in_fname:
                entry["match_source"] = "filename"
            else:
                entry["match_source"] = "content"
            merged.append(entry)

        # Сортировка: both → filename → content
        order = {"both": 0, "filename": 1, "content": 2}
        merged.sort(key=lambda x: order.get(x.get("match_source", "content"), 2))

        # ── Фильтрация по path_prefix ─────────────────────────────────────
        if path_prefix:
            prefix_norm = path_prefix.rstrip("/") + "/"
            merged = [r for r in merged if r["path"].startswith(prefix_norm)]

        # ВАЖНО: total_found отражает финальное количество совпадений
        # в текущей области поиска (после path_prefix-фильтрации).
        total_found = len(merged)
        results = merged[:max_results]

        response: Dict = {
            "success": True,
            "query": query,
            "count": len(results),
            "total_found": total_found,
            "results": results,
        }

        # Подсказка агенту при усечении выборки в текущей области поиска
        if total_found > len(results):
            response["hint"] = (
                "Показаны %d из %d найденных файлов. "
                "Уточните запрос или увеличьте max_results."
            ) % (len(results), total_found)
        # Подсказка при полностью пустом результате
        elif not results and query.strip():
            if len(tokens) > 1:
                response["hint"] = (
                    "AND-поиск по тексту и именам файлов не дал результатов. "
                    "Попробуйте один ключевой термин или проверьте path_prefix."
                )

        if path_prefix:
            response["path_prefix"] = path_prefix
        if not RAPIDFUZZ_AVAILABLE:
            response["fuzzy_available"] = False
            response["fuzzy_hint"] = (
                "Для нечёткого поиска по именам установите rapidfuzz: pip install rapidfuzz"
            )
        return response

    except Exception as exc:
        log.exception("search_notes упал с неожиданной ошибкой")
        return {"success": False, "error": "неожиданная ошибка поиска: %s" % exc}




@mcp.tool()
def read_notes(paths: List[str], page: int = 1) -> dict:
    """
    Читает заметки по относительным путям от VAULT_PATH. Макс. 5 файлов за вызов.
    page — номер страницы (нумерация с 1). Размер страницы задаётся CONTENT_LIMIT_CHARS.
    Если has_more=true — вызовите снова с page+1 для следующей части файла.
    total_chars — размер файла в Unicode-символах (не байтах).
    """
    try:
        if len(paths) > MAX_READ_FILES:
            return {
                "success": False,
                "error": (
                    "слишком много файлов: передано %d, максимум %d. "
                    "Разбейте запрос на несколько вызовов read_notes."
                ) % (len(paths), MAX_READ_FILES),
            }

        notes: List[Dict] = []
        errors: List[Dict] = []

        for rel_path in paths:
            try:
                abs_path = validate_path(rel_path)

                if not abs_path.exists():
                    raise FileNotFoundError

                file_size_kb = abs_path.stat().st_size / 1024
                if file_size_kb > MAX_FILE_SIZE_KB:
                    errors.append({
                        "path": rel_path,
                        "error": (
                            "файл слишком большой (%.1f KB > %d KB), пропущен"
                        ) % (file_size_kb, MAX_FILE_SIZE_KB),
                    })
                    continue

                raw = safe_read_text(abs_path)
                total_chars = len(raw)

                total_pages = math.ceil(total_chars / CONTENT_LIMIT) if total_chars > 0 else 1

                if page < 1 or page > total_pages:
                    errors.append({
                        "path": rel_path,
                        "error": (
                            "страница %d не существует. "
                            "Файл содержит %d страниц (по %d символов). "
                            "Запросите page от 1 до %d."
                        ) % (page, total_pages, CONTENT_LIMIT, total_pages),
                    })
                    continue

                start = (page - 1) * CONTENT_LIMIT
                end = page * CONTENT_LIMIT
                content = raw[start:end]
                has_more = page < total_pages

                if has_more:
                    content += (
                        "\n\n[...конец страницы %d из %d. "
                        "Для продолжения вызовите: read_notes([\"%s\"], page=%d)]"
                    ) % (page, total_pages, rel_path, page + 1)

                notes.append({
                    "path": rel_path,
                    "title": abs_path.stem,
                    "content": content,
                    "total_chars": total_chars,
                    "page": page,
                    "total_pages": total_pages,
                    "has_more": has_more,
                    "modified": get_modified_iso(abs_path),
                })

            except FileNotFoundError:
                errors.append({"path": rel_path, "error": "файл не найден: %s" % rel_path})
            except PermissionError:
                errors.append({"path": rel_path, "error": "нет прав доступа к файлу: %s" % rel_path})
            except UnicodeDecodeError:
                errors.append({"path": rel_path, "error": "файл не является текстом UTF-8: %s" % rel_path})
            except ValueError:
                errors.append({"path": rel_path, "error": "путь выходит за пределы vault"})
            except Exception as exc:
                log.exception("Ошибка чтения файла: %s", rel_path)
                errors.append({"path": rel_path, "error": "неожиданная ошибка: %s" % exc})

        return {
            "success": True,
            "requested": len(paths),
            "loaded": len(notes),
            "notes": notes,
            "errors": errors,
        }

    except Exception as exc:
        log.exception("read_notes упал с неожиданной ошибкой")
        return {"success": False, "error": "неожиданная ошибка чтения: %s" % exc}


@mcp.tool()
def create_note(path: str, content: str) -> dict:
    """Создаёт новую заметку. Не перезаписывает существующую. Добавляет frontmatter если его нет."""
    try:
        abs_path = validate_path(path)

        if abs_path.exists():
            return {"success": False, "error": "файл уже существует"}

        abs_path.parent.mkdir(parents=True, exist_ok=True)

        final_content = content
        if not content.startswith("---"):
            created = get_iso_now()
            final_content = "---\ncreated: %s\n---\n\n%s" % (created, content)

        abs_path.write_text(final_content, encoding="utf-8")
        created_ts = get_iso_now()

        return {
            "success": True,
            "path": path,
            "absolute_path": str(abs_path),
            "created": created_ts,
        }

    except ValueError:
        return {"success": False, "error": "путь выходит за пределы vault"}
    except FileNotFoundError:
        return {"success": False, "error": "файл не найден: %s" % path}
    except PermissionError:
        return {"success": False, "error": "нет прав доступа к файлу: %s" % path}
    except UnicodeDecodeError:
        return {"success": False, "error": "файл не является текстом UTF-8: %s" % path}
    except Exception as exc:
        log.exception("create_note упал с неожиданной ошибкой")
        return {"success": False, "error": "неожиданная ошибка создания: %s" % exc}


@mcp.tool()
def append_to_note(path: str, content: str) -> dict:
    """Добавляет текст в конец существующей заметки."""
    try:
        abs_path = validate_path(path)

        if not abs_path.exists():
            return {"success": False, "error": "файл не найден: %s" % path}

        existing = safe_read_text(abs_path)

        prefix = ""
        if existing and not existing.endswith("\n"):
            prefix = "\n"

        new_content = existing + prefix + content
        abs_path.write_text(new_content, encoding="utf-8")

        return {
            "success": True,
            "path": path,
            "appended_chars": len(content),
            "new_size_chars": len(new_content),
        }

    except ValueError:
        return {"success": False, "error": "путь выходит за пределы vault"}
    except FileNotFoundError:
        return {"success": False, "error": "файл не найден: %s" % path}
    except PermissionError:
        return {"success": False, "error": "нет прав доступа к файлу: %s" % path}
    except UnicodeDecodeError:
        return {"success": False, "error": "файл не является текстом UTF-8: %s" % path}
    except Exception as exc:
        log.exception("append_to_note упал с неожиданной ошибкой")
        return {"success": False, "error": "неожиданная ошибка добавления: %s" % exc}


@mcp.tool()
def replace_in_note(path: str, old_text: str, new_text: str) -> dict:
    """Заменяет первое точное вхождение old_text на new_text (с учётом регистра)."""
    try:
        abs_path = validate_path(path)

        if not abs_path.exists():
            return {"success": False, "error": "файл не найден: %s" % path}

        original = safe_read_text(abs_path)

        if old_text not in original:
            return {
                "success": False,
                "error": "текст не найден",
                "file_preview": original[:1000],
            }

        backup_created = save_backup_if_needed(abs_path, original)
        occurrences = original.count(old_text)
        modified = original.replace(old_text, new_text, 1)
        abs_path.write_text(modified, encoding="utf-8")

        return {
            "success": True,
            "path": path,
            "occurrences_found": occurrences,
            "backup_created": backup_created,
        }

    except ValueError:
        return {"success": False, "error": "путь выходит за пределы vault"}
    except FileNotFoundError:
        return {"success": False, "error": "файл не найден: %s" % path}
    except PermissionError:
        return {"success": False, "error": "нет прав доступа к файлу: %s" % path}
    except UnicodeDecodeError:
        return {"success": False, "error": "файл не является текстом UTF-8: %s" % path}
    except Exception as exc:
        log.exception("replace_in_note упал с неожиданной ошибкой")
        return {"success": False, "error": "неожиданная ошибка замены: %s" % exc}


@mcp.tool()
def overwrite_note(path: str, content: str) -> dict:
    """Полностью перезаписывает существующую заметку. Паттерн: read_notes → правка → overwrite_note."""
    try:
        abs_path = validate_path(path)

        if not abs_path.exists():
            return {"success": False, "error": "файл не найден: %s" % path}

        original = safe_read_text(abs_path)
        backup_created = save_backup_if_needed(abs_path, original)

        abs_path.write_text(content, encoding="utf-8")

        return {
            "success": True,
            "path": path,
            "overwritten_chars": len(content),
            "previous_size_chars": len(original),
            "backup_created": backup_created,
            "modified": get_modified_iso(abs_path),
        }

    except ValueError:
        return {"success": False, "error": "путь выходит за пределы vault"}
    except FileNotFoundError:
        return {"success": False, "error": "файл не найден: %s" % path}
    except PermissionError:
        return {"success": False, "error": "нет прав доступа к файлу: %s" % path}
    except UnicodeDecodeError:
        return {"success": False, "error": "файл не является текстом UTF-8: %s" % path}
    except Exception as exc:
        log.exception("overwrite_note упал с неожиданной ошибкой")
        return {"success": False, "error": "неожиданная ошибка полной перезаписи: %s" % exc}


@mcp.tool()
def rewrite_note_block(
    path: str,
    delete_lines: List[str],
    insert_after_line: str,
    new_content: str,
    anchor_occurrence: int = 1,
) -> dict:
    """Точечная правка: удаляет строки из delete_lines, вставляет new_content после одиночной строки-якоря insert_after_line. Якорь — точное совпадение одной строки файла."""
    try:
        abs_path = validate_path(path)

        if not abs_path.exists():
            return {"success": False, "error": "файл не найден: %s" % path}

        original = safe_read_text(abs_path)
        newline = detect_newline_style(original)
        original_lines = original.splitlines()
        working_lines = list(original_lines)

        if not isinstance(delete_lines, list):
            return {"success": False, "error": "delete_lines должен быть списком строк"}

        clean_delete_lines = [str(line).strip("\r\n") for line in delete_lines]
        clean_insert_after = str(insert_after_line).strip("\r\n")

        if "\n" in clean_insert_after or "\r" in clean_insert_after:
            return {
                "success": False,
                "error": (
                    "insert_after_line должен быть одной строкой, а не блоком. "
                    "Выберите одну уникальную строку из файла как якорь. "
                    "Для сложных правок используйте read_notes → overwrite_note."
                ),
            }

        removed_lines: List[str] = []
        missing_lines: List[str] = []

        for line_to_delete in clean_delete_lines:
            updated_lines, removed = remove_first_line_occurrence(working_lines, line_to_delete)
            if removed:
                working_lines = updated_lines
                removed_lines.append(line_to_delete)
            else:
                missing_lines.append(line_to_delete)

        if missing_lines:
            return {
                "success": False,
                "error": "не удалось удалить одну или несколько строк: точные совпадения не найдены",
                "missing_lines": missing_lines,
                "removed_lines": removed_lines,
                "file_preview": original[:1000],
            }

        anchor_index = find_line_occurrence(working_lines, clean_insert_after, anchor_occurrence)
        if anchor_index == -1:
            return {
                "success": False,
                "error": "строка-якорь не найдена",
                "anchor": clean_insert_after,
                "anchor_occurrence": anchor_occurrence,
                "removed_lines": removed_lines,
                "file_preview": newline.join(working_lines[:50])[:1000],
            }

        insert_lines = new_content.splitlines()
        insert_position = anchor_index + 1
        final_lines = working_lines[:insert_position] + insert_lines + working_lines[insert_position:]
        final_content = newline.join(final_lines)

        if original.endswith(("\n", "\r\n")):
            final_content += newline

        backup_created = save_backup_if_needed(abs_path, original)
        abs_path.write_text(final_content, encoding="utf-8")

        return {
            "success": True,
            "path": path,
            "deleted_count": len(removed_lines),
            "deleted_lines": removed_lines,
            "inserted_lines": len(insert_lines),
            "insert_after_line": clean_insert_after,
            "anchor_occurrence": anchor_occurrence,
            "backup_created": backup_created,
            "new_size_chars": len(final_content),
        }

    except ValueError:
        return {"success": False, "error": "путь выходит за пределы vault"}
    except FileNotFoundError:
        return {"success": False, "error": "файл не найден: %s" % path}
    except PermissionError:
        return {"success": False, "error": "нет прав доступа к файлу: %s" % path}
    except UnicodeDecodeError:
        return {"success": False, "error": "файл не является текстом UTF-8: %s" % path}
    except Exception as exc:
        log.exception("rewrite_note_block упал с неожиданной ошибкой")
        return {"success": False, "error": "неожиданная ошибка редактирования: %s" % exc}



@mcp.tool()
def vault_tree(max_depth: int = VAULT_TREE_MAX_DEPTH) -> dict:
    """
    Возвращает топологию vault: все папки с количеством .md файлов
    (накопительный подсчёт — каждая папка включает файлы из всех обследованных подпапок).
    Ключ "" (пустая строка) = корневая директория vault.
    При truncated == [] значение tree[""] является точным суммарным числом .md файлов.
    Используется для первичной ориентации перед навигацией по хранилищу.
    Примечание: не использует iter_markdown_files() — намеренно, т.к. нужен
    контроль над dirs на каждом шаге для логики truncated.
    """
    try:
        max_depth = max(0, min(int(max_depth), _MAX_TREE_DEPTH))
        counts: Dict[str, int] = {}
        truncated: List[str] = []
        max_depth_seen: int = 0

        for root, dirs, filenames in os.walk(_VAULT):
            # Шаг a: фильтруем служебные папки
            dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]

            # Шаг b: нормализуем rel_root
            rel_root = str(Path(root).relative_to(_VAULT)).replace("\\", "/")
            if rel_root == ".":
                rel_root = ""

            # Шаг c: глубина текущей папки
            depth = len(Path(rel_root).parts) if rel_root else 0

            # Шаг d: защитный guard — не обновляет max_depth_seen намеренно
            if depth > max_depth:
                dirs[:] = []
                continue

            # Шаг e: обновляем максимальную реально обследованную глубину
            max_depth_seen = max(max_depth_seen, depth)

            # Шаг f: считаем .md файлы в текущей папке
            md_count = sum(1 for f in filenames if f.lower().endswith(".md"))

            # Шаг g: накапливаем у всех предков включая саму папку и корень
            if md_count > 0:
                path_parts = Path(rel_root).parts if rel_root else ()
                for i in range(len(path_parts) + 1):
                    ancestor = "/".join(path_parts[:i]) if i > 0 else ""
                    counts[ancestor] = counts.get(ancestor, 0) + md_count

            # Шаг h: на глубине max_depth — фиксируем необследованные подпапки и останавливаем рекурсию
            if depth == max_depth:
                for d in dirs:
                    child = (rel_root + "/" + d) if rel_root else d
                    truncated.append(child + "/")
                dirs[:] = []

        # Формируем tree: только папки с .md файлами
        # Ключ "" = корень vault (пустая строка, без слэша); остальные ключи с суффиксом "/"
        tree: Dict[str, int] = {}
        for key, cnt in counts.items():
            if cnt > 0:
                display_key = (key + "/") if key else ""
                tree[display_key] = cnt

        tree = dict(sorted(tree.items()))

        depth_reached = max_depth_seen

        hint = None
        if truncated:
            truncated_sorted = sorted(set(truncated))
            hint = (
                f"Обход ограничен глубиной {max_depth}. "
                f'Счётчик корня tree[""] ({tree.get("", 0)}) не учитывает файлы '
                f"в подпапках глубже {max_depth} (если они там есть). "
                f"У следующих папок могут быть необследованные подпапки: {', '.join(truncated_sorted)}. "
                f"Файлы непосредственно в этих папках учтены в счётчиках, "
                f"но их подпапки не обходились — там могут быть ещё .md файлы. "
                f"Увеличь max_depth или используй search_notes('', path_prefix='Папка/') для точного листинга."
            )

        return {
            "success": True,
            "max_depth": max_depth,
            "depth_reached": depth_reached,
            "tree": tree,
            "truncated": sorted(set(truncated)),
            "hint": hint,
        }

    except Exception as exc:
        log.exception("vault_tree упал с неожиданной ошибкой")
        return {"success": False, "error": str(exc)}

# ── 9. if __name__ == "__main__": mcp.run() ────────────────────────────────
if __name__ == "__main__":
    log.info("obsidian-mcp запущен, vault: %s", _VAULT)
    mcp.run()
