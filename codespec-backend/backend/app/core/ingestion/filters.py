from pathlib import Path

IGNORED_DIRECTORIES = {
    ".git", "node_modules", "__pycache__", ".venv", "venv",
    "dist", "build", "coverage", ".next", ".nuxt", "vendor",
    "target", "bin", "obj", ".idea", ".vscode"
}

IGNORED_FILES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml",
    "poetry.lock", "Pipfile.lock", ".DS_Store", "Thumbs.db"
}

SUPPORTED_EXTENSIONS = {
    ".py", ".js", ".jsx", ".ts", ".tsx", ".java", ".go", ".cs"
}

STATIC_TEXT_EXTENSIONS = {
    ".css", ".json", ".html"
}

IGNORED_STATIC_SUFFIXES = (
    ".min.css", ".min.js", ".map"
)


def should_ignore(path: Path) -> bool:
    if path.name in IGNORED_FILES:
        return True
    return any(part in IGNORED_DIRECTORIES for part in path.parts)


def is_indexable_static_file(path: Path) -> bool:
    """Return True for safe, non-minified static config/style/markup files."""
    if should_ignore(path):
        return False
    lower_name = path.name.lower()
    if any(lower_name.endswith(suffix) for suffix in IGNORED_STATIC_SUFFIXES):
        return False
    return path.suffix.lower() in STATIC_TEXT_EXTENSIONS