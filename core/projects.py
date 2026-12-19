"""Project registry and .gitignore-respecting, language-aware CodeIndexer."""

from dataclasses import asdict, dataclass
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any, Optional

import chromadb

from paths import data_dir
from providers.embeddings import LocalHashEmbeddingFunction

DEFAULT_IGNORED_DIRS = frozenset(
    {".git", "__pycache__", "node_modules", ".venv", "venv", ".pytest_cache", "dist", "build"}
)
CODE_EXTENSIONS = frozenset(
    {".py", ".js", ".ts", ".tsx", ".jsx", ".md", ".txt", ".yaml", ".yml", ".json", ".toml", ".sh"}
)


@dataclass
class ProjectSpec:
    name: str
    path: str
    test_command: str = ""
    branch_policy: str = "feature_branch"


class ProjectRegistry:
    """Persists registered code projects in <data_dir>/projects.json."""

    def __init__(self, registry_path: Optional[Path] = None) -> None:
        self.path = (
            Path(registry_path) if registry_path is not None else (data_dir() / "projects.json")
        )

    def _load(self) -> dict[str, dict[str, Any]]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save(self, data: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def add(
        self,
        project_path: Path | str,
        name: Optional[str] = None,
        test_command: str = "",
        branch_policy: str = "feature_branch",
    ) -> ProjectSpec:
        resolved = Path(project_path).expanduser().resolve()
        if not resolved.exists() or not resolved.is_dir():
            raise ValueError(f"Project path does not exist or is not a directory: {resolved}")
        proj_name = (name or resolved.name).strip()
        spec = ProjectSpec(
            name=proj_name,
            path=str(resolved),
            test_command=test_command.strip(),
            branch_policy=branch_policy.strip() or "feature_branch",
        )
        data = self._load()
        data[proj_name] = asdict(spec)
        self._save(data)
        return spec

    def get(self, name: str) -> Optional[ProjectSpec]:
        raw = self._load().get(name)
        return ProjectSpec(**raw) if raw else None

    def list(self) -> list[ProjectSpec]:
        return [ProjectSpec(**v) for v in self._load().values()]


SECRET_DENYLIST_PATTERNS = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "id_rsa",
    "id_rsa*",
    "*.p12",
    "credentials*",
    "*credentials*.json",
)


def _load_gitignore_spec(project_root: Path):
    gi = project_root / ".gitignore"
    if not gi.exists():
        return None
    lines = gi.read_text(encoding="utf-8", errors="replace").splitlines()
    try:
        import pathspec  # type: ignore

        return pathspec.PathSpec.from_lines("gitignore", lines)
    except ImportError:
        patterns = []
        for line in lines:
            s = line.strip()
            if s and not s.startswith("#"):
                patterns.append(s.rstrip("/"))
        return patterns


def _is_secret_file(rel_path: Path) -> bool:
    name = rel_path.name.lower()
    rel_posix = rel_path.as_posix().lower()
    for pat in SECRET_DENYLIST_PATTERNS:
        if fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(rel_posix, pat):
            return True
    return False


def _is_ignored(rel_path: Path, spec_or_patterns: Any) -> bool:
    if _is_secret_file(rel_path):
        return True
    parts = rel_path.parts
    if any(part in DEFAULT_IGNORED_DIRS for part in parts):
        return True
    rel_posix = rel_path.as_posix()
    if spec_or_patterns is None:
        return False
    if hasattr(spec_or_patterns, "match_file"):
        return bool(spec_or_patterns.match_file(rel_posix))
    for pat in spec_or_patterns:
        if fnmatch.fnmatch(rel_posix, pat) or any(fnmatch.fnmatch(p, pat) for p in parts):
            return True
    return False


def chunk_code_text(
    text: str,
    suffix: str,
    chunk_lines: int = 40,
    overlap_lines: int = 8,
) -> list[str]:
    """Language-aware chunking with overlap."""
    lines = text.splitlines()
    if not lines:
        return []
    if suffix in (".py", ".js", ".ts", ".tsx", ".jsx"):
        boundary_re = re.compile(r"^(?:async\s+def\s+|def\s+|class\s+|function\s+|export\s+)")
        blocks: list[list[str]] = []
        current: list[str] = []
        for line in lines:
            if boundary_re.match(line) and len(current) >= 10:
                blocks.append(current)
                current = current[-overlap_lines:] + [line]
            else:
                current.append(line)
        if current:
            blocks.append(current)
        chunks = ["\n".join(b).strip() for b in blocks if "\n".join(b).strip()]
        if chunks:
            return chunks

    step = max(1, chunk_lines - overlap_lines)
    chunks = []
    for start in range(0, len(lines), step):
        piece = "\n".join(lines[start : start + chunk_lines]).strip()
        if piece:
            chunks.append(piece)
        if start + chunk_lines >= len(lines):
            break
    return chunks


class CodeIndexer:
    """Indexes a registered project into a per-project Chroma collection."""

    def __init__(
        self,
        project: ProjectSpec,
        db_dir: Optional[Path] = None,
        embedding_fn: Any = None,
    ) -> None:
        self.project = project
        self.root = Path(project.path).resolve()
        self.db_dir = Path(db_dir) if db_dir is not None else (data_dir() / "project_indexes")
        self.db_dir.mkdir(parents=True, exist_ok=True)
        self.embedding_fn = embedding_fn or LocalHashEmbeddingFunction()
        safe_name = re.sub(r"[^A-Za-z0-9_-]", "_", project.name)
        self.collection_name = f"project_{safe_name}_code"
        self.client = chromadb.PersistentClient(path=str(self.db_dir))
        self.collection = self.client.get_or_create_collection(
            name=self.collection_name,
            metadata={"project": project.name, "embedding_model_id": self.embedding_fn.name()},
            embedding_function=self.embedding_fn,
        )

    def sync(self) -> dict[str, int]:
        patterns = _load_gitignore_spec(self.root)
        files_indexed = 0
        chunks_indexed = 0
        for path in sorted(self.root.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in CODE_EXTENSIONS:
                continue
            rel = path.relative_to(self.root)
            if _is_ignored(rel, patterns):
                continue
            content = path.read_text(encoding="utf-8", errors="replace")
            chunks = chunk_code_text(content, path.suffix.lower())
            if not chunks:
                continue
            files_indexed += 1
            ids = [
                hashlib.sha256(f"{rel.as_posix()}:{idx}".encode("utf-8")).hexdigest()[:24]
                for idx in range(len(chunks))
            ]
            metas = [{"file": rel.as_posix(), "chunk": idx} for idx in range(len(chunks))]
            self.collection.upsert(ids=ids, documents=chunks, metadatas=metas)
            chunks_indexed += len(chunks)
        return {"files": files_indexed, "chunks": chunks_indexed}
