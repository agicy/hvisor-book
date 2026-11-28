#!/usr/bin/env python3
"""Check or apply Pangu spacing in hvisor-book Markdown files."""

from __future__ import annotations

import argparse
import difflib
import re
import sys
from pathlib import Path

try:
    from pangu import space_text
except ImportError as exc:
    raise SystemExit(
        "pangu is not installed. Run: "
        "python3 -m pip install -r tools/requirements-pangu.txt"
    ) from exc

ROOT = Path(__file__).resolve().parents[1]
PUA = 0xE000


def markdown_files() -> list[Path]:
    return sorted(p for p in ROOT.rglob("*.md") if ".git" not in p.parts)


def mask_line(line: str) -> tuple[str, list[str]]:
    """Hide Markdown/HTML syntax from Pangu, preserving it for restore."""
    masked: list[str] = []
    pieces: list[str] = []

    def stash(match: re.Match[str]) -> str:
        token = match.group(0)
        if not token:
            return token
        idx = len(masked)
        masked.append(token)
        return chr(PUA + idx)

    # Inline code, HTML tags, link destinations, URLs, emphasis markers.
    pattern = re.compile(
        r"(`[^`]*`)"
        r"|<[^>]*>"
        r"|\]\([^)]*\)"
        r"|\bhttps?://[^\s)]+"
        r"|\[[ xX]\]"
        r"|\*\*|__|\*|_"
    )
    text = pattern.sub(stash, line)
    return text, masked


def unmask_line(text: str, masked: list[str]) -> str:
    for idx, token in enumerate(masked):
        text = text.replace(chr(PUA + idx), token)
    return text


def space_markdown(text: str) -> str:
    out: list[str] = []
    in_fence = False
    for line in text.splitlines(keepends=True):
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            out.append(line)
            continue
        if in_fence:
            out.append(line)
            continue
        masked, tokens = mask_line(line)
        out.append(unmask_line(space_text(masked), tokens))
    return "".join(out)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--write", action="store_true", help="write changes")
    parser.add_argument("--max-diff", type=int, default=20)
    args = parser.parse_args()

    changed: list[tuple[Path, str, str]] = []
    for path in markdown_files():
        old = path.read_text(encoding="utf-8")
        new = space_markdown(old)
        if new != old:
            changed.append((path, old, new))

    for path, old, new in changed:
        rel = path.relative_to(ROOT)
        print(f"{rel}")
        if args.write:
            path.write_text(new, encoding="utf-8")
            continue
        diff = list(
            difflib.unified_diff(
                old.splitlines(),
                new.splitlines(),
                fromfile=str(rel),
                tofile=str(rel),
                lineterm="",
            )
        )
        print("\n".join(diff[: args.max_diff]))
        if len(diff) > args.max_diff:
            print(f"... ({len(diff) - args.max_diff} more diff lines)")

    print(f"\n{len(changed)} file(s) need Pangu spacing", file=sys.stderr)
    if args.write:
        return 0
    return 1 if changed else 0


if __name__ == "__main__":
    raise SystemExit(main())
