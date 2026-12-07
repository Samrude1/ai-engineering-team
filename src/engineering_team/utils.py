import ast
from datetime import datetime
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile


GRADIO_VERSION_PIN = "gradio>=5.22.0,<6.0.0"

# PEP 508-compatible package requirement line validator (e.g. "gradio>=5.22.0,<6.0.0", "pydantic[email]>=2.0")
_REQ_SPECIFIER_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
    r"(?:\[[A-Za-z0-9._,\s-]+\])?"
    r"(?:\s*(?:[~=!<>]{1,2})\s*[A-Za-z0-9.*+!_-]+(?:\s*,\s*(?:[~=!<>]{1,2})\s*[A-Za-z0-9.*+!_-]+)*)?$"
)

_FALLBACK_STDLIB = {
    "abc", "argparse", "ast", "asyncio", "base64", "bisect", "collections",
    "contextlib", "copy", "csv", "dataclasses", "datetime", "decimal", "enum",
    "functools", "glob", "hashlib", "heapq", "hmac", "html", "http", " inspect",
    "io", "itertools", "json", "logging", "math", "operator", "os", "pathlib",
    "pickle", "platform", "pprint", "queue", "random", "re", "secrets", "shutil",
    "socket", "sqlite3", "statistics", "string", "subprocess", "sys", "tempfile",
    "textwrap", "threading", "time", "timeit", "traceback", "types", "typing",
    "unittest", "urllib", "uuid", "warnings", "weakref", "xml", "zipfile",
}


def _get_stdlib_names() -> set[str]:
    names = set(getattr(sys, "stdlib_module_names", _FALLBACK_STDLIB))
    names.update({n.strip() for n in _FALLBACK_STDLIB})
    names.add("__future__")
    return {n.lower() for n in names}


def safe_read_file(file_path: str) -> str:
    """Safely reads the content of a file with UTF-8 encoding if it exists."""
    if not os.path.exists(file_path):
        return ""
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            return f.read()
    except Exception:
        return ""


def _extract_raw_text(task_output) -> str:
    """Extracts raw string content from a CrewAI TaskOutput or string."""
    if isinstance(task_output, str):
        return task_output
    if getattr(task_output, "pydantic", None) and hasattr(task_output.pydantic, "code"):
        return str(task_output.pydantic.code)
    return str(getattr(task_output, "raw", task_output))


def unwrap_markdown_document(content: str, is_readme: bool = False) -> str:
    """
    Removes outer LLM markdown code fences (e.g. ```markdown ... ```) from Markdown documents
    while preserving legitimate internal fenced code blocks (e.g. ```bash ... ```).
    """
    if not content:
        return ""

    text = content.strip()
    lines = text.splitlines()

    # Discard short conversational preamble before an outer ```markdown fence
    # e.g. "Here is the README.md for your project:\n```markdown\n# Title..."
    if lines and not lines[0].lstrip().startswith(("#", "```", "---", ">", "*", "-")):
        for idx in range(min(4, len(lines))):
            if re.match(r"^\s*`{3,}\s*(?:markdown|md)\s*$", lines[idx], re.IGNORECASE):
                lines = lines[idx:]
                break

    # Repeatedly unwrap outer markdown wrapper fences if present
    changed = True
    while changed and lines:
        changed = False
        first_line = lines[0].strip()
        last_line = lines[-1].strip()

        is_explicit_md_fence = bool(
            re.match(r"^`{3,}\s*(?:markdown|md|text|txt)\s*$", first_line, re.IGNORECASE)
        )
        is_bare_outer_fence = bool(re.match(r"^`{3,}\s*$", first_line))
        has_closing_fence = bool(re.match(r"^`{3,}\s*$", last_line)) and len(lines) > 1

        if is_explicit_md_fence:
            lines = lines[1:-1] if has_closing_fence else lines[1:]
            changed = True
        elif is_bare_outer_fence and has_closing_fence:
            # Only unwrap a bare ``` fence if the inner content clearly starts a Markdown doc
            inner_non_empty = next((l.strip() for l in lines[1:-1] if l.strip()), "")
            if inner_non_empty.startswith("#"):
                lines = lines[1:-1]
                changed = True

        while lines and not lines[0].strip():
            lines.pop(0)
        while lines and not lines[-1].strip():
            lines.pop()

    cleaned = "\n".join(lines).strip()

    if is_readme and cleaned:
        # Clean common unreplaced git clone placeholders in generated ZIP projects
        cleaned = re.sub(
            r"^\s*git\s+clone\s+<[^>]+>.*\n?",
            "",
            cleaned,
            flags=re.IGNORECASE | re.MULTILINE,
        )
        cleaned = cleaned.replace("<repository-url>", ".").replace("<repo-url>", ".")

    return (cleaned + "\n") if cleaned else ""


def strip_markdown_from_markdown_file(file_path: str, is_readme: bool = False) -> None:
    """Sanitizes a Markdown file on disk, unwrapping any outer ```markdown fences."""
    if not os.path.exists(file_path):
        return
    raw = safe_read_file(file_path)
    cleaned = unwrap_markdown_document(raw, is_readme=is_readme)
    with open(file_path, "w", encoding="utf-8") as f:
        f.write(cleaned)


def clean_python_code(content: str) -> str:
    """
    Extracts pure Python source code from LLM output, removing markdown code fences,
    conversational filler, and shebang/encoding headers without corrupting inner docstrings.
    """
    if not content:
        return ""

    text = content.strip()

    # Remove shebang / encoding lines helper
    def _strip_headers(src: str) -> str:
        kept = [
            line
            for line in src.splitlines()
            if not line.lstrip().startswith(("#!", "# -*- coding:", "# coding:"))
        ]
        return "\n".join(kept).strip()

    # Fast path: if text has no leading fence and already parses as valid Python AST
    if not text.startswith("`"):
        candidate = _strip_headers(text)
        try:
            tree = ast.parse(candidate)
            # Guard against entire file wrapped in a single triple-quoted string literal
            if (
                len(tree.body) == 1
                and isinstance(tree.body[0], ast.Expr)
                and isinstance(tree.body[0].value, ast.Constant)
                and isinstance(tree.body[0].value.value, str)
                and any(kw in tree.body[0].value.value for kw in ("def ", "class ", "import "))
            ):
                return clean_python_code(tree.body[0].value.value)
            if tree.body:
                return candidate + "\n"
        except SyntaxError:
            pass

    lines = text.splitlines()

    # Locate outer code fence if present before actual Python statements
    fence_open_idx = None
    for i, line in enumerate(lines):
        stripped = line.strip()
        if re.match(r"^`{3,}\s*(?:python|py)?\s*$", stripped, re.IGNORECASE):
            fence_open_idx = i
            break
        if stripped.startswith(("import ", "from ", "class ", "def ", "@")):
            break

    if fence_open_idx is not None:
        # Find the last closing fence line so inner docstring backticks don't truncate code
        fence_close_idx = None
        for j in range(len(lines) - 1, fence_open_idx, -1):
            if re.match(r"^`{3,}\s*$", lines[j].strip()):
                fence_close_idx = j
                break
        if fence_close_idx is not None:
            extracted = "\n".join(lines[fence_open_idx + 1 : fence_close_idx])
        else:
            # Truncated output where closing ``` was never reached
            extracted = "\n".join(lines[fence_open_idx + 1 :])
        text = extracted.strip()
    else:
        # Fallback: check for multiple fenced blocks and pick the largest
        blocks = re.findall(r"```(?:python|py)?\s*\n([\s\S]*?)\n```", text, re.IGNORECASE)
        if blocks:
            text = max(blocks, key=len).strip()

    text = _strip_headers(text)

    # Discard leading conversational preamble lines before the first Python token
    lines = text.splitlines()
    conversational_markers = (
        "here is", "here's", "surely", "certainly", "the code below",
        "this module", "below is", "i have implemented", "let me know",
    )
    start_idx = 0
    for i, line in enumerate(lines):
        clean_line = line.strip()
        if not clean_line:
            continue
        if clean_line.startswith(("import ", "from ", "class ", "def ", "#", "@", '"""', "'''")):
            if not any(marker in clean_line.lower() for marker in conversational_markers):
                start_idx = i
                break
        elif re.match(r"^[A-Za-z_][A-Za-z0-9_]*\s*(?::[^=]+)?=", clean_line):
            start_idx = i
            break

    text = "\n".join(lines[start_idx:]).strip()
    if text.endswith("```"):
        text = text[:-3].strip()

    # Check if the extracted body is wrapped in a single outer triple-quoted string
    try:
        tree = ast.parse(text)
        if (
            len(tree.body) == 1
            and isinstance(tree.body[0], ast.Expr)
            and isinstance(tree.body[0].value, ast.Constant)
            and isinstance(tree.body[0].value.value, str)
            and any(kw in tree.body[0].value.value for kw in ("def ", "class ", "import "))
        ):
            text = _strip_headers(tree.body[0].value.value)
    except SyntaxError:
        pass

    return (text + "\n") if text else ""


def normalize_gradio_python_code(code: str, is_frontend_app: bool = False) -> str:
    """
    Normalizes common Gradio compatibility & Windows networking issues in Python code:
    - Replaces deprecated `readonly=True` with `interactive=False`.
    - Replaces hardcoded `server_name="0.0.0.0"` with Windows-friendly `127.0.0.1` env fallback.
    """
    if not code:
        return ""

    code = re.sub(r"\breadonly\s*=\s*True\b", "interactive=False", code)

    if is_frontend_app:
        zero_host_pattern = re.compile(r"""server_name\s*=\s*["']0\.0\.0\.0["']""")
        if zero_host_pattern.search(code):
            code = zero_host_pattern.sub(
                'server_name=os.getenv("GRADIO_SERVER_NAME", "127.0.0.1")',
                code,
            )
            if not re.search(r"^\s*import\s+os\b", code, re.MULTILINE):
                code = "import os\n" + code

    return code


def strip_leaked_gradio_from_backend(code: str) -> str:
    """Removes any leaked Gradio UI imports or launch lines from pure backend logic modules."""
    if not code:
        return ""
    bad_tokens = ("import gradio", "from gradio", "gr.", ".launch(")
    kept = [line for line in code.splitlines() if not any(tok in line.lower() for tok in bad_tokens)]
    return ("\n".join(kept).strip() + "\n") if kept else ""


def ensure_unittest_entrypoint(code: str) -> str:
    """Ensures unittest files end with a standard runnable unittest.main() entrypoint."""
    if not code:
        return ""
    if "unittest" in code and "unittest.main(" not in code:
        try:
            ast.parse(code)
            code = code.rstrip() + '\n\n\nif __name__ == "__main__":\n    unittest.main()\n'
        except SyntaxError:
            pass
    return code


def strip_markdown_from_python(file_path: str) -> None:
    """
    The SuperSanitizer: Ensures that a Python file on disk contains ONLY clean Python code,
    stripped of all LLM-generated markdown fences and conversational filler.
    """
    if not os.path.exists(file_path):
        return
    raw = safe_read_file(file_path)
    is_frontend = os.path.basename(file_path) == "app.py"
    is_test = os.path.basename(file_path).startswith("test_")

    cleaned = clean_python_code(raw)
    cleaned = normalize_gradio_python_code(cleaned, is_frontend_app=is_frontend)
    if is_test:
        cleaned = ensure_unittest_entrypoint(cleaned)

    with open(file_path, "w", encoding="utf-8") as f:
        f.write(cleaned)


def validate_python_syntax(code: str, filename: str = "<generated>") -> tuple[bool, str]:
    """
    Validates that Python source code is non-empty and parses cleanly via `ast.parse`.
    Detects mid-expression truncation (`SyntaxError`) immediately.
    """
    if not code or not code.strip():
        return False, f"{filename} is empty."
    try:
        tree = ast.parse(code, filename=filename)
    except SyntaxError as err:
        line_preview = (err.text or "").strip()
        return (
            False,
            f"SyntaxError in {filename} at line {err.lineno}, offset {err.offset}: {err.msg}. "
            f"Offending line: {line_preview!r}. Ensure the file is complete and not truncated.",
        )
    if not tree.body:
        return False, f"{filename} contains no executable Python statements."
    return True, ""


def _extract_pkg_base_name(req_line: str) -> str:
    """Extracts normalized lowercase package name from a PEP 508 requirement specifier."""
    base = re.split(r"[\s\[~=!<>]", req_line.strip(), maxsplit=1)[0]
    return base.lower().replace("-", "_")


def clean_requirements_content(
    content: str,
    local_module_names: set[str] | None = None,
) -> str:
    """
    Sanitizes and normalizes `requirements.txt` content:
    - Strips ALL markdown code fences (` ``` `) before processing or appending packages.
    - Discards stdlib modules, local module names, prose, and invalid specifier lines.
    - Pins Gradio to `gradio>=5.22.0,<6.0.0` to prevent Gradio 6 breaking API warnings.
    """
    stdlib = _get_stdlib_names()
    excluded = set(stdlib)
    excluded.update({"app", "main", "test", "tests", "pkg_resources", "pip", "setuptools", "wheel"})
    if local_module_names:
        for mod in local_module_names:
            stem = os.path.basename(mod).replace(".py", "").lower().replace("-", "_")
            excluded.add(stem)
            excluded.add(f"test_{stem}")

    # Strip any fenced blocks or stray fence markers first
    unwrapped = unwrap_markdown_document(content or "", is_readme=False)

    valid_packages: dict[str, str] = {}
    for raw_line in unwrapped.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("`"):
            continue
        # Strip markdown list markers (`- pkg`, `* pkg`) and inline comments
        if line.startswith(("- ", "* ")) and not line.startswith(("-r ", "-e ", "--")):
            line = line[2:].strip()
        line = line.split("#", 1)[0].strip().strip("`").strip()
        if not line:
            continue

        if not _REQ_SPECIFIER_RE.match(line):
            continue

        pkg_key = _extract_pkg_base_name(line)
        if pkg_key in excluded:
            continue
        if pkg_key == "gradio":
            # Handled explicitly with version pin below
            continue

        if pkg_key not in valid_packages:
            valid_packages[pkg_key] = line

    ordered_lines = [GRADIO_VERSION_PIN]
    ordered_lines.extend(valid_packages.values())
    return "\n".join(ordered_lines) + "\n"


def strip_markdown_from_requirements(file_path: str, module_name: str = "") -> None:
    """Sanitizes a `requirements.txt` file on disk."""
    if not os.path.exists(file_path):
        return
    raw = safe_read_file(file_path)
    local_mods = {module_name} if module_name else None
    cleaned = clean_requirements_content(raw, local_module_names=local_mods)
    with open(file_path, "w", encoding="utf-8") as f:
        f.write(cleaned)


def is_valid_requirement_line(line: str) -> bool:
    """Returns True if a non-empty requirement line is a valid PEP 508 package specifier."""
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return False
    if "`" in stripped:
        return False
    if not _REQ_SPECIFIER_RE.match(stripped):
        return False
    return _extract_pkg_base_name(stripped) not in _get_stdlib_names()


# ---------------------------------------------------------------------------
# CrewAI Task Guardrails (enforce syntax, completeness, and fence removal)
# ---------------------------------------------------------------------------

def guardrail_design_output(task_output) -> tuple[bool, str]:
    """CrewAI guardrail for design_task Markdown blueprint."""
    raw = _extract_raw_text(task_output)
    cleaned = unwrap_markdown_document(raw, is_readme=False)
    if len(cleaned.strip()) < 40:
        return False, "Architecture blueprint is empty or too short. Provide a complete Markdown design."
    return True, cleaned


def guardrail_backend_code(task_output) -> tuple[bool, str]:
    """CrewAI guardrail for code_task: enforces clean AST-valid Python with no UI leakage."""
    raw = _extract_raw_text(task_output)
    cleaned = clean_python_code(raw)
    cleaned = strip_leaked_gradio_from_backend(cleaned)

    ok, err = validate_python_syntax(cleaned, filename="backend_module.py")
    if not ok:
        return (
            False,
            f"{err} Return ONLY complete, syntactically valid Python code with all classes and methods closed.",
        )

    tree = ast.parse(cleaned)
    has_class = any(isinstance(node, ast.ClassDef) for node in tree.body)
    if not has_class:
        return False, "Backend module must define the requested primary Python class."
    return True, cleaned


def guardrail_frontend_code(task_output) -> tuple[bool, str]:
    """CrewAI guardrail for frontend_task: enforces AST-valid Gradio 5 app without 0.0.0.0 traps."""
    raw = _extract_raw_text(task_output)
    cleaned = clean_python_code(raw)
    cleaned = normalize_gradio_python_code(cleaned, is_frontend_app=True)

    ok, err = validate_python_syntax(cleaned, filename="app.py")
    if not ok:
        return (
            False,
            f"{err} Return ONLY complete, syntactically valid Python code for app.py ending with launch().",
        )
    if "gradio" not in cleaned:
        return False, "app.py must import gradio and build a Gradio interface."
    if ".launch(" not in cleaned:
        return False, "app.py appears truncated or incomplete because `.launch(` is missing."
    return True, cleaned


def guardrail_test_code(task_output) -> tuple[bool, str]:
    """CrewAI guardrail for test_task: detects truncated test suites via AST parsing."""
    raw = _extract_raw_text(task_output)
    cleaned = clean_python_code(raw)
    cleaned = ensure_unittest_entrypoint(cleaned)

    ok, err = validate_python_syntax(cleaned, filename="test_module.py")
    if not ok:
        return (
            False,
            f"{err} Your unit test file was likely truncated due to length. "
            "Write focused, concise, complete unit tests that fit cleanly within output limits "
            'and conclude with `if __name__ == "__main__": unittest.main()`.',
        )

    tree = ast.parse(cleaned)
    test_funcs = [
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_")
    ]
    if not test_funcs:
        return False, "Unit test file must define at least one `test_*` method or function."
    return True, cleaned


def guardrail_readme_output(task_output) -> tuple[bool, str]:
    """CrewAI guardrail for documentation_task: unwraps outer markdown fences and cleans placeholders."""
    raw = _extract_raw_text(task_output)
    cleaned = unwrap_markdown_document(raw, is_readme=True)
    if len(cleaned.strip()) < 40:
        return False, "README.md output is empty or too short. Provide complete Markdown documentation."
    return True, cleaned


def guardrail_requirements_output(task_output) -> tuple[bool, str]:
    """CrewAI guardrail for requirements_task: guarantees clean PEP 508 specifiers with pinned Gradio."""
    raw = _extract_raw_text(task_output)
    cleaned = clean_requirements_content(raw)
    lines = [l for l in cleaned.splitlines() if l.strip()]
    if not lines or not all(is_valid_requirement_line(l) for l in lines):
        return False, "requirements.txt contained invalid package specifiers."
    return True, cleaned


# ---------------------------------------------------------------------------
# Artifact Persistence & End-to-End Project Validation
# ---------------------------------------------------------------------------

def resolve_task_target(
    description: str,
    task_index: int,
    output_dir: str,
    module_name: str,
    task_name: str = "",
) -> tuple[str, str]:
    """
    Deterministically maps a CrewAI task to `(task_type, target_file_path)`.
    Prioritizes explicit `task_name`, then opening-sentence intent, then sequential `task_index`,
    avoiding substring collisions (e.g. 'as designed' or '{module_name}_design.md' in other tasks).
    """
    target_map = {
        "design_task": os.path.join(output_dir, f"{module_name}_design.md"),
        "code_task": os.path.join(output_dir, module_name),
        "frontend_task": os.path.join(output_dir, "app.py"),
        "test_task": os.path.join(output_dir, f"test_{module_name}"),
        "documentation_task": os.path.join(output_dir, "README.md"),
        "requirements_task": os.path.join(output_dir, "requirements.txt"),
    }

    clean_name = (task_name or "").strip()
    if clean_name in target_map:
        return clean_name, target_map[clean_name]

    # Inspect only the opening clause (before sentence-ending '. ' or bullet ' - ')
    # Note: YAML `>` folded scalars join lines with spaces, and filenames contain dots (`app.py`).
    opening_clause = ""
    if description:
        first_non_empty = next((l.strip() for l in description.splitlines() if l.strip()), "")
        opening_clause = re.split(r"(?:\.\s+|\s+-\s+)", first_non_empty.lower(), maxsplit=1)[0]

    if "blueprint" in opening_clause or opening_clause.startswith("analyze the requirements"):
        return "design_task", target_map["design_task"]
    if opening_clause.startswith("implement the"):
        return "code_task", target_map["code_task"]
    if "gradio" in opening_clause and "app.py" in opening_clause:
        return "frontend_task", target_map["frontend_task"]
    if "unittest" in opening_clause or "unit test" in opening_clause:
        return "test_task", target_map["test_task"]
    if "readme.md" in opening_clause:
        return "documentation_task", target_map["documentation_task"]
    if "requirements.txt" in opening_clause:
        return "requirements_task", target_map["requirements_task"]

    index_map = {
        1: "design_task",
        2: "code_task",
        3: "frontend_task",
        4: "test_task",
        5: "documentation_task",
        6: "requirements_task",
    }
    if task_index in index_map:
        t_type = index_map[task_index]
        return t_type, target_map[t_type]

    return "unknown_task", ""


def save_task_artifact(task_output, task_type: str, target_file: str) -> None:
    """
    Extracts, normalizes, sanitizes, and persists task output content to disk.
    Applies fence removal to ALL artifact types (Python, Markdown, and requirements.txt).
    """
    if not target_file:
        return

    content = _extract_raw_text(task_output)
    output_dir = os.path.dirname(target_file)

    if task_type == "requirements_task":
        # Detect sibling local Python modules so they are never treated as PyPI packages
        local_mods = {
            f for f in os.listdir(output_dir) if f.endswith(".py")
        } if os.path.isdir(output_dir) else set()
        cleaned = clean_requirements_content(content, local_module_names=local_mods)
        with open(target_file, "w", encoding="utf-8") as f:
            f.write(cleaned)
        return

    if task_type in ("design_task", "documentation_task") or target_file.endswith(".md"):
        is_readme = (task_type == "documentation_task") or (os.path.basename(target_file).lower() == "readme.md")
        cleaned = unwrap_markdown_document(content, is_readme=is_readme)
        with open(target_file, "w", encoding="utf-8") as f:
            f.write(cleaned)
        return

    if target_file.endswith(".py"):
        cleaned = clean_python_code(content)
        cleaned = normalize_gradio_python_code(cleaned, is_frontend_app=(task_type == "frontend_task"))
        if task_type == "code_task":
            cleaned = strip_leaked_gradio_from_backend(cleaned)
        elif task_type == "test_task":
            cleaned = ensure_unittest_entrypoint(cleaned)
        with open(target_file, "w", encoding="utf-8") as f:
            f.write(cleaned)
        return

    with open(target_file, "w", encoding="utf-8") as f:
        f.write(content)


def _sync_missing_third_party_imports(output_dir: str, module_name: str) -> None:
    """
    Scans generated Python files for third-party imports (if any beyond stdlib & local modules)
    and ensures `requirements.txt` exists and has clean, valid specifiers.
    """
    req_path = os.path.join(output_dir, "requirements.txt")
    existing = safe_read_file(req_path)
    cleaned = clean_requirements_content(existing, local_module_names={module_name})

    # Map common import names that differ from their PyPI distribution name
    import_to_pypi = {
        "pil": "Pillow",
        "cv2": "opencv-python",
        "sklearn": "scikit-learn",
        "yaml": "PyYAML",
        "bs4": "beautifulsoup4",
        "dotenv": "python-dotenv",
    }

    stdlib = _get_stdlib_names()
    local_stems = {
        module_name.replace(".py", "").lower(),
        f"test_{module_name.replace('.py', '').lower()}",
        "app",
    }
    known_pkgs = {_extract_pkg_base_name(l) for l in cleaned.splitlines() if l.strip()}

    discovered_extras: list[str] = []
    for py_name in (module_name, "app.py", f"test_{module_name}"):
        py_path = os.path.join(output_dir, py_name)
        src = safe_read_file(py_path)
        if not src:
            continue
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            top_mod = None
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top_mod = alias.name.split(".")[0]
                    _maybe_collect_import(top_mod, stdlib, local_stems, known_pkgs, import_to_pypi, discovered_extras)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                top_mod = node.module.split(".")[0]
                _maybe_collect_import(top_mod, stdlib, local_stems, known_pkgs, import_to_pypi, discovered_extras)

    if discovered_extras:
        combined = cleaned.rstrip() + "\n" + "\n".join(discovered_extras) + "\n"
        cleaned = clean_requirements_content(combined, local_module_names={module_name})

    with open(req_path, "w", encoding="utf-8") as f:
        f.write(cleaned)


def _maybe_collect_import(
    top_mod: str,
    stdlib: set[str],
    local_stems: set[str],
    known_pkgs: set[str],
    import_to_pypi: dict[str, str],
    discovered_extras: list[str],
) -> None:
    if not top_mod:
        return
    norm = top_mod.lower().replace("-", "_")
    if norm in stdlib or norm in local_stems or norm in known_pkgs or norm == "gradio":
        return
    pypi_name = import_to_pypi.get(norm, top_mod)
    norm_pypi = _extract_pkg_base_name(pypi_name)
    if norm_pypi not in known_pkgs:
        known_pkgs.add(norm_pypi)
        discovered_extras.append(pypi_name)


def sanitize_all_outputs(output_dir: str, module_name: str) -> None:
    """
    Runs post-processing on ALL generated project files (Python, Markdown, and requirements.txt)
    to strip LLM markdown artifacts and normalize dependencies.
    """
    python_files = [
        os.path.join(output_dir, module_name),
        os.path.join(output_dir, "app.py"),
        os.path.join(output_dir, f"test_{module_name}"),
    ]
    for py_file in python_files:
        strip_markdown_from_python(py_file)

    backend_path = os.path.join(output_dir, module_name)
    if os.path.exists(backend_path):
        cleaned_backend = strip_leaked_gradio_from_backend(safe_read_file(backend_path))
        with open(backend_path, "w", encoding="utf-8") as f:
            f.write(cleaned_backend)

    strip_markdown_from_markdown_file(os.path.join(output_dir, f"{module_name}_design.md"), is_readme=False)
    strip_markdown_from_markdown_file(os.path.join(output_dir, "README.md"), is_readme=True)
    _sync_missing_third_party_imports(output_dir, module_name)


def validate_generated_project(
    output_dir: str,
    module_name: str,
    class_name: str = "",
    run_unit_tests: bool = False,
    test_timeout_sec: int = 15,
) -> dict:
    """
    Performs final verification on all generated project artifacts:
    1. Re-sanitizes Python, Markdown, and requirements.txt files.
    2. Parses AST on every generated `.py` file to guarantee zero SyntaxErrors / truncation.
    3. Validates every line of `requirements.txt` against PEP 508 and checks Gradio version pinning.
    4. Checks Markdown files for leaked outer code fences.
    5. Optionally runs generated unit tests in an isolated subprocess if `run_unit_tests=True`.
    """
    sanitize_all_outputs(output_dir, module_name)

    checks: list[str] = []
    errors: list[str] = []

    # 1. Validate Python ASTs
    py_targets = [module_name, "app.py", f"test_{module_name}"]
    for py_name in py_targets:
        py_path = os.path.join(output_dir, py_name)
        if not os.path.exists(py_path):
            errors.append(f"Missing generated Python file: {py_name}")
            continue
        src = safe_read_file(py_path)
        ok, err = validate_python_syntax(src, filename=py_name)
        if ok:
            checks.append(f"AST syntax valid: {py_name}")
            if py_name == module_name and class_name:
                tree = ast.parse(src)
                defined_classes = {n.name for n in tree.body if isinstance(n, ast.ClassDef)}
                if class_name in defined_classes:
                    checks.append(f"Primary class `{class_name}` verified in {module_name}")
        else:
            errors.append(err)

    # 2. Validate requirements.txt
    req_path = os.path.join(output_dir, "requirements.txt")
    if os.path.exists(req_path):
        req_lines = [l.strip() for l in safe_read_file(req_path).splitlines() if l.strip()]
        invalid_reqs = [l for l in req_lines if not is_valid_requirement_line(l)]
        if invalid_reqs:
            errors.append(f"Invalid lines in requirements.txt: {invalid_reqs}")
        elif not any(l.lower().startswith("gradio") and "<" in l for l in req_lines):
            errors.append("Gradio major version pin missing in requirements.txt")
        else:
            checks.append(f"requirements.txt verified ({len(req_lines)} pinned/valid package(s))")
    else:
        errors.append("Missing requirements.txt")

    # 3. Validate Markdown files exist and have no outer fences
    stem = module_name[:-3] if module_name.endswith(".py") else module_name
    design_candidates = [f"{module_name}_design.md", f"{stem}_design.md"]
    design_name = next(
        (c for c in design_candidates if os.path.exists(os.path.join(output_dir, c))),
        design_candidates[0],
    )
    for md_name in (design_name, "README.md"):
        md_path = os.path.join(output_dir, md_name)
        if not os.path.exists(md_path):
            errors.append(f"Missing generated Markdown file: {md_name}")
            continue
        md_text = safe_read_file(md_path).strip()
        if re.match(r"^`{3,}\s*(?:markdown|md)\b", md_text, re.IGNORECASE):
            errors.append(f"Unstripped outer markdown fence in {md_name}")
        else:
            checks.append(f"Markdown formatting verified: {md_name}")

    # 4. Optional unit test execution smoke test (opt-in via RUN_GENERATED_TESTS)
    if run_unit_tests and not errors:
        test_file = f"test_{module_name}"
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "unittest", test_file],
                cwd=output_dir,
                capture_output=True,
                text=True,
                timeout=test_timeout_sec,
            )
            if proc.returncode == 0:
                checks.append(f"Unit tests executed & passed ({test_file})")
            else:
                snippet = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()[-300:]
                errors.append(f"Unit test failures in {test_file}: {snippet}")
        except subprocess.TimeoutExpired:
            errors.append(f"Unit test execution timed out after {test_timeout_sec}s ({test_file})")
        except Exception as exc:
            errors.append(f"Unit test runner error: {exc}")

    return {
        "valid": len(errors) == 0,
        "checks": checks,
        "errors": errors,
    }


def create_project_zip(output_dir="output", zip_name_prefix="engineering_project"):
    """
    Creates a descriptively named ZIP file containing the contents of the output directory.
    """
    if not os.path.exists(output_dir):
        return None

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    clean_prefix = zip_name_prefix.replace(".py", "").replace(" ", "_").lower()
    zip_filename = f"ai_engineered_{clean_prefix}_{timestamp}.zip"

    parent_dir = os.path.dirname(os.path.abspath(output_dir))
    zip_path = os.path.join(parent_dir, zip_filename)

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zipf:
        for root, _, files in os.walk(output_dir):
            for file in files:
                file_path = os.path.join(root, file)
                zipf.write(file_path, os.path.relpath(file_path, output_dir))

    return zip_path


def cleanup_old_sessions(output_base="output", max_age_hours=1):
    """
    Cleans up subdirectories inside output_base and old ZIP files older than max_age_hours.
    """
    if not os.path.exists(output_base):
        os.makedirs(output_base, exist_ok=True)
        return

    now = time.time()
    for item in os.listdir(output_base):
        item_path = os.path.join(output_base, item)
        if os.path.getmtime(item_path) > now - (max_age_hours * 3600):
            continue

        try:
            if os.path.isdir(item_path):
                shutil.rmtree(item_path)
            elif item.endswith(".zip") and item.startswith("ai_engineered_"):
                os.remove(item_path)
        except Exception:
            pass
