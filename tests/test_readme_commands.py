from pathlib import Path
import re
import shlex
import subprocess
import sys


REPO_ROOT = Path(__file__).resolve().parent.parent
README_PATH = REPO_ROOT / "README.md"
DOCS_INDEX_PATH = REPO_ROOT / "docs" / "index.html"

_VERIFY_BLOCK_RE = re.compile(
    r"<!--\s*verify\s*-->\s*```(?:bash|sh|powershell|pwsh|console|shell)?\s*\n(.*?)```",
    re.DOTALL | re.IGNORECASE,
)
_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")


def _extract_verify_commands(text: str) -> list[str]:
    cmds: list[str] = []
    for block in _VERIFY_BLOCK_RE.findall(text):
        for raw_line in block.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            cmds.append(line)
    return cmds


def _check_furinaos_command(tokens: list[str]) -> None:
    """Verify a furinaos CLI invocation's subcommand and flags exist via --help."""
    # Strip leading `python furinaos.py` or `furinaos`
    if tokens[:2] in (["python", "furinaos.py"], ["python3", "furinaos.py"]):
        args = tokens[2:]
    elif tokens[0] in ("furinaos", "furinaos.py"):
        args = tokens[1:]
    else:
        return

    # Collect subcommand path (up to first flag or positional value)
    # Known two-level subcommands: project add, user add, job <subcmd>, audit <subcmd>
    sub_path: list[str] = []
    flags: list[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok.startswith("-"):
            flags.append(tok.split("=", 1)[0])
            if tok in ("--host", "--port", "--user", "--name", "--test-cmd", "--branch-policy", "--kind", "--params", "--grant", "--cron", "--older-than", "--limit"):
                i += 2
                continue
        elif len(sub_path) == 0:
            sub_path.append(tok)
        elif len(sub_path) == 1 and sub_path[0] in ("project", "user", "job", "audit"):
            sub_path.append(tok)
        i += 1

    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "furinaos.py"), *sub_path, "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, f"Invalid furinaos subcommand {sub_path!r}: {proc.stderr}"
    help_text = proc.stdout + "\n" + proc.stderr
    for fl in flags:
        assert fl in help_text, f"Flag {fl!r} not found in `furinaos {' '.join(sub_path)} --help`:\n{help_text}"


def test_readme_verify_blocks_and_cli_commands_exist():
    text = README_PATH.read_text(encoding="utf-8")
    commands = _extract_verify_commands(text)
    assert len(commands) >= 5, "README.md must contain <!-- verify --> command blocks"

    for line in commands:
        # Strip inline comments
        clean = line.split(" #", 1)[0].strip()
        try:
            tokens = shlex.split(clean, posix=True)
        except ValueError:
            tokens = clean.split()
        if not tokens:
            continue
        if tokens[0] in ("furinaos", "furinaos.py") or tokens[:2] in (
            ["python", "furinaos.py"],
            ["python3", "furinaos.py"],
        ):
            _check_furinaos_command(tokens)
        elif tokens[0] == "pytest":
            proc = subprocess.run(
                [sys.executable, "-m", "pytest", "--help"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            assert proc.returncode == 0


def test_readme_relative_links_and_assets_resolve():
    text = README_PATH.read_text(encoding="utf-8")
    # Remove fenced code blocks before scanning markdown links
    no_code = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
    for raw_target in _MD_LINK_RE.findall(no_code):
        target = raw_target.strip().split()[0]
        if target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        rel_path = target.split("#", 1)[0]
        if not rel_path:
            continue
        resolved = (REPO_ROOT / rel_path).resolve()
        assert resolved.exists(), f"Broken relative link in README.md: {raw_target!r} -> {resolved}"

    # Animated SVG check: under 20 KB and respects prefers-reduced-motion
    banner_svg = REPO_ROOT / "assets" / "banner.svg"
    assert banner_svg.exists(), "assets/banner.svg missing"
    assert banner_svg.stat().st_size < 20 * 1024
    assert "prefers-reduced-motion" in banner_svg.read_text(encoding="utf-8")


def test_docs_index_html_offline_and_interactive():
    assert DOCS_INDEX_PATH.exists(), "docs/index.html missing"
    html = DOCS_INDEX_PATH.read_text(encoding="utf-8")
    assert "prefers-color-scheme" in html
    assert not re.search(r'<script[^>]+src=["\']https?://', html, re.IGNORECASE)
    assert not re.search(r'<link[^>]+href=["\']https?://', html, re.IGNORECASE)
