#!/usr/bin/env python3
"""
PreToolUse / pre-push хук проверки кода сайта перед публикацией.

Режимы работы:
1. Antigravity PreToolUse hook (по умолчанию, читает JSON из stdin):
   Срабатывает перед командами публикации (git push, gh api .../contents/, gh api .../pages).
   При ошибках возвращает {"decision": "deny", "reason": "..."} с кодом выхода 0.
2. Автономная проверка (флаг --check <dir>, используется также в .git/hooks/pre-push):
   Печатает отчёт и завершается с кодом 1 при ошибках, 0 если всё чисто.
"""

import ast
import json
import os
import re
import subprocess
import sys
import tempfile
from html.parser import HTMLParser
from pathlib import Path

VOID_ELEMENTS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
}

PUBLISH_PATTERNS = [
    re.compile(r"\bgit\s+push\b"),
    re.compile(r"\bgh\s+api\b.*(?:/contents/|/pages\b)"),
    re.compile(r"\bgh\s+release\s+create\b"),
]

IGNORE_DIRS = {".git", ".agents", "node_modules", "__pycache__", ".venv", "venv"}


class SiteHTMLValidator(HTMLParser):
    """Проверяет баланс тегов, inline JS/CSS и локальные ссылки в HTML."""

    def __init__(self, file_path: Path, root_dir: Path) -> None:
        super().__init__()
        self.file_path = file_path
        self.root_dir = root_dir
        self.stack: list[tuple[str, int]] = []
        self.errors: list[str] = []
        self.scripts: list[tuple[int, str]] = []
        self.styles: list[tuple[int, str]] = []
        self._in_script = False
        self._script_start_line = 0
        self._script_buf: list[str] = []
        self._in_style = False
        self._style_start_line = 0
        self._style_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        line = self.getpos()[0]

        if tag_l not in VOID_ELEMENTS:
            self.stack.append((tag_l, line))

        attr_dict = dict(attrs)
        if tag_l == "script" and not attr_dict.get("src"):
            self._in_script = True
            self._script_start_line = line
            self._script_buf = []
        elif tag_l == "style":
            self._in_style = True
            self._style_start_line = line
            self._style_buf = []

        # Проверка локальных ссылок src / href
        for attr_name in ("src", "href"):
            val = attr_dict.get(attr_name)
            if not val:
                continue
            val = val.strip()
            if val.startswith(("http://", "https://", "//", "#", "mailto:", "tel:", "data:", "javascript:")):
                continue
            clean_path = val.split("?", 1)[0].split("#", 1)[0]
            if not clean_path:
                continue
            target = (self.file_path.parent / clean_path).resolve()
            if not target.exists():
                self.errors.append(
                    f"{self.file_path.name}:{line}: локальный файл '{clean_path}' (атрибут {attr_name}) не найден"
                )

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        line = self.getpos()[0]

        if tag_l == "script" and self._in_script:
            self.scripts.append((self._script_start_line, "".join(self._script_buf)))
            self._in_script = False
        elif tag_l == "style" and self._in_style:
            self.styles.append((self._style_start_line, "".join(self._style_buf)))
            self._in_style = False

        if tag_l in VOID_ELEMENTS:
            return

        if not self.stack:
            self.errors.append(f"{self.file_path.name}:{line}: лишний закрывающий тег </{tag_l}>")
            return

        if self.stack[-1][0] == tag_l:
            self.stack.pop()
        else:
            # Ищем открывающий тег в стеке
            match_idx = next((i for i in range(len(self.stack) - 1, -1, -1) if self.stack[i][0] == tag_l), None)
            if match_idx is None:
                self.errors.append(f"{self.file_path.name}:{line}: неожиданный закрывающий тег </{tag_l}>")
            else:
                for unclosed_tag, unclosed_line in reversed(self.stack[match_idx + 1:]):
                    self.errors.append(
                        f"{self.file_path.name}:{unclosed_line}: незакрытый тег <{unclosed_tag}> перед </{tag_l}> (строка {line})"
                    )
                self.stack = self.stack[:match_idx]

    def handle_data(self, data: str) -> None:
        if self._in_script:
            self._script_buf.append(data)
        elif self._in_style:
            self._style_buf.append(data)

    def finalize(self) -> None:
        for unclosed_tag, unclosed_line in reversed(self.stack):
            self.errors.append(f"{self.file_path.name}:{unclosed_line}: незакрытый тег <{unclosed_tag}>")


def check_js_syntax(code: str, label: str) -> list[str]:
    """Проверяет синтаксис JavaScript через node --check."""
    if not code.strip():
        return []
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tmp:
        tmp.write(code)
        tmp_path = tmp.name
    try:
        proc = subprocess.run(
            ["node", "--check", tmp_path],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0:
            err_lines = [line.strip() for line in proc.stderr.splitlines() if line.strip() and tmp_path not in line]
            detail = " | ".join(err_lines[:3]) or "синтаксическая ошибка JS"
            return [f"{label}: ошибка JavaScript — {detail}"]
        return []
    except FileNotFoundError:
        return []
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def check_css_braces(code: str, label: str) -> list[str]:
    """Проверяет баланс фигурных скобок в CSS (игнорируя комментарии и строки)."""
    cleaned = re.sub(r"/\*.*?\*/", "", code, flags=re.S)
    cleaned = re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'', "", cleaned)
    depth = 0
    for ch in cleaned:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return [f"{label}: лишняя закрывающая скобка '}}' в CSS"]
    if depth != 0:
        return [f"{label}: незакрытая фигурная скобка '{{' в CSS (не хватает {depth} '}}')"]
    return []


def validate_directory(target_dir: Path) -> list[str]:
    """Проверяет все HTML, JS, CSS, JSON и Python файлы в директории."""
    errors: list[str] = []
    if not target_dir.exists():
        return [f"Директория не найдена: {target_dir}"]

    for root, dirs, files in os.walk(target_dir):
        dirs[:] = [d for d in dirs if d not in IGNORE_DIRS]
        for fname in sorted(files):
            fpath = Path(root) / fname
            rel = str(fpath.relative_to(target_dir))
            suffix = fpath.suffix.lower()

            if suffix in (".html", ".htm"):
                text = fpath.read_text(encoding="utf-8", errors="replace")
                if "<!doctype html>" not in text.lower():
                    errors.append(f"{rel}: отсутствует <!DOCTYPE html>")
                parser = SiteHTMLValidator(fpath, target_dir)
                parser.feed(text)
                parser.close()
                parser.finalize()
                errors.extend(parser.errors)
                for line_no, js_code in parser.scripts:
                    errors.extend(check_js_syntax(js_code, f"{rel}:<script> (строка {line_no})"))
                for line_no, css_code in parser.styles:
                    errors.extend(check_css_braces(css_code, f"{rel}:<style> (строка {line_no})"))

            elif suffix == ".js":
                text = fpath.read_text(encoding="utf-8", errors="replace")
                errors.extend(check_js_syntax(text, rel))

            elif suffix == ".css":
                text = fpath.read_text(encoding="utf-8", errors="replace")
                errors.extend(check_css_braces(text, rel))

            elif suffix == ".json":
                try:
                    json.loads(fpath.read_text(encoding="utf-8"))
                except json.JSONDecodeError as exc:
                    errors.append(f"{rel}:{exc.lineno}: ошибка JSON — {exc.msg}")

            elif suffix == ".py":
                try:
                    ast.parse(fpath.read_text(encoding="utf-8"), filename=rel)
                except SyntaxError as exc:
                    errors.append(f"{rel}:{exc.lineno}: ошибка Python — {exc.msg}")

    return errors


def is_publish_command(command: str) -> bool:
    return any(pattern.search(command) for pattern in PUBLISH_PATTERNS)


def run_hook_mode() -> int:
    raw = sys.stdin.read().strip()
    if not raw:
        print(json.dumps({"decision": "allow"}))
        return 0

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        print(json.dumps({"decision": "allow"}))
        return 0

    tool_call = payload.get("toolCall", {})
    args = tool_call.get("args", {}) if isinstance(tool_call, dict) else {}
    command = args.get("CommandLine", "") if isinstance(args, dict) else ""

    if not command or not is_publish_command(command):
        print(json.dumps({"decision": "allow"}))
        return 0

    # Определяем директорию сайта для проверки
    cwd = args.get("Cwd") or payload.get("cwd") or os.getcwd()
    target_dir = Path(cwd)
    default_site_dir = Path("/home/antigravity/thomasbyrne4673-glitch/hello-world")
    if not (target_dir / "index.html").exists() and default_site_dir.exists():
        target_dir = default_site_dir

    errors = validate_directory(target_dir)
    if errors:
        reason = "Публикация заблокирована хуком проверки кода. Найдены ошибки:\n" + "\n".join(
            f"- {err}" for err in errors
        )
        print(json.dumps({"decision": "deny", "reason": reason}, ensure_ascii=False))
        return 0

    print(json.dumps({"decision": "allow"}))
    return 0


def main() -> int:
    if len(sys.argv) >= 2 and sys.argv[1] == "--check":
        target = Path(sys.argv[2]) if len(sys.argv) >= 3 else Path.cwd()
        errors = validate_directory(target)
        if errors:
            print("❌ Проверка кода перед публикацией не пройдена:", file=sys.stderr)
            for err in errors:
                print(f"  - {err}", file=sys.stderr)
            return 1
        print(f"✅ Проверка кода пройдена ({target}): ошибок не найдено.")
        return 0

    return run_hook_mode()


if __name__ == "__main__":
    sys.exit(main())
