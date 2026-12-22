#!/usr/bin/env python3
"""Check relative links and heading anchors in tracked Markdown files.

Usage: dev/check_doc_links.py [FILE ...]
Without arguments, every Markdown file tracked by git is checked.
"""

import re
import subprocess
import sys
from functools import cache
from pathlib import Path
from urllib.parse import unquote


LINK = re.compile(r"!?\[(?:[^\[\]]|\[[^\]]*\])*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
HEADING = re.compile(r"^#{1,6}\s+(.*?)\s*#*\s*$")
EXPLICIT_ANCHOR = re.compile(r"\{#([^}]+)\}\s*$")
FENCE = re.compile(r"^\s*(```|~~~)")
INLINE_CODE = re.compile(r"`[^`]*`")
SKIP_SCHEMES = ("http://", "https://", "mailto:", "tel:", "data:")


def strip_code(text: str) -> list[tuple[int, str]]:
    """Return (line number, line) pairs outside fenced code blocks, inline code removed."""
    lines = []
    in_fence = False
    for number, line in enumerate(text.splitlines(), 1):
        if FENCE.match(line):
            in_fence = not in_fence
            continue
        if not in_fence:
            lines.append((number, INLINE_CODE.sub("", line)))
    return lines


def slugify(heading: str) -> str:
    heading = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", heading)
    heading = re.sub(r"<[^>]+>", "", heading).strip().lower()
    heading = re.sub(r"[^\w\- ]", "", heading)
    return heading.replace(" ", "-")


@cache
def anchors(path: Path) -> frozenset[str]:
    found: set[str] = set()
    counts: dict[str, int] = {}
    for _, line in strip_code(path.read_text(encoding="utf-8")):
        match = HEADING.match(line)
        if not match:
            continue
        title = match.group(1)
        explicit = EXPLICIT_ANCHOR.search(title)
        if explicit:
            found.add(explicit.group(1))
            title = EXPLICIT_ANCHOR.sub("", title)
        slug = slugify(title)
        seen = counts.get(slug, 0)
        counts[slug] = seen + 1
        found.add(slug if seen == 0 else f"{slug}-{seen}")
    for match in re.finditer(r"<a\s+(?:name|id)=\"([^\"]+)\"", path.read_text(encoding="utf-8")):
        found.add(match.group(1))
    return frozenset(found)


def check_file(path: Path, root: Path) -> list[str]:
    errors = []
    for number, line in strip_code(path.read_text(encoding="utf-8")):
        for match in LINK.finditer(line):
            target = match.group(1)
            if target.startswith(SKIP_SCHEMES) or target.startswith("/"):
                continue
            file_part, _, anchor = target.partition("#")
            destination = (path.parent / unquote(file_part)).resolve() if file_part else path.resolve()
            where = f"{path.relative_to(root)}:{number}"
            if not destination.exists():
                errors.append(f"{where}: missing target {target}")
            elif (
                anchor
                and destination.suffix == ".md"
                and destination.is_file()
                and anchor not in anchors(destination)
                and not re.fullmatch(r"L\d+(-L\d+)?", anchor)
            ):
                errors.append(f"{where}: missing anchor #{anchor} in {target}")
    return errors


def main() -> int:
    root = Path(subprocess.check_output(["git", "rev-parse", "--show-toplevel"], text=True).strip())
    if len(sys.argv) > 1:
        files = [Path(arg).resolve() for arg in sys.argv[1:]]
    else:
        tracked = subprocess.check_output(["git", "ls-files", "-z", "--", "*.md"], cwd=root, text=True)
        files = [root / name for name in tracked.split("\0") if name and (root / name).is_file()]
    errors = [error for path in files for error in check_file(path, root)]
    print("\n".join(errors) or f"Checked links in {len(files)} Markdown files.")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
