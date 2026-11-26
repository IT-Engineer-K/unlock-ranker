"""Confidentiality and sanitization gate tests for the repository."""

from __future__ import annotations

import os
import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

SKIP_DIRS = {
    ".git",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".venv",
    "venv",
    "dist",
    "build",
}

SKIP_SUFFIXES = {
    ".pyc",
    ".pyo",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".pdf",
    ".sqlite3",
    ".db",
}


def _build_forbidden_patterns() -> list[tuple[str, re.Pattern[str]]]:
    patterns: list[tuple[str, re.Pattern[str]]] = []
    extra_terms = os.environ.get("SANITIZATION_FORBIDDEN_TERMS", "")
    for raw_term in extra_terms.split(","):
        token = raw_term.strip()
        if token:
            patterns.append((f"forbidden_term:{len(token)}", re.compile(re.escape(token), re.IGNORECASE)))

    # Programmatically constructed URL / URI / PII patterns.
    url_scheme = "https?" + "://"
    s3_scheme = "s3" + "://"
    jp_phone = r"(?<!\d)0\d{1,4}-\d{1,4}-\d{4}(?!\d)"
    jp_invoice_id = r"\b" + chr(84) + r"\d{13}\b"

    patterns.append(("http_url", re.compile(url_scheme, re.IGNORECASE)))
    patterns.append(("s3_uri", re.compile(s3_scheme, re.IGNORECASE)))
    patterns.append(("jp_phone", re.compile(jp_phone)))
    patterns.append(("jp_invoice_id", re.compile(jp_invoice_id)))
    return patterns


def _iter_repo_text_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for path in sorted(root.rglob("*")):
        if any(part in SKIP_DIRS or part.endswith(".egg-info") for part in path.parts):
            continue
        if not path.is_file():
            continue
        if path.suffix.lower() in SKIP_SUFFIXES:
            continue
        files.append(path)
    return files


class TestRepositorySanitization(unittest.TestCase):
    def test_no_forbidden_patterns_in_repo(self) -> None:
        patterns = _build_forbidden_patterns()
        repo_files = _iter_repo_text_files(REPO_ROOT)
        self.assertGreater(len(repo_files), 0, "Expected repository files to scan")

        findings: list[str] = []
        for file_path in repo_files:
            try:
                content = file_path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            rel = file_path.relative_to(REPO_ROOT)
            for line_no, line in enumerate(content.splitlines(), start=1):
                for label, regex in patterns:
                    if regex.search(line):
                        findings.append(f"{rel}:{line_no} matched {label}")

        self.assertEqual(findings, [], "Sanitization violations found:\n" + "\n".join(findings))


if __name__ == "__main__":
    unittest.main()
