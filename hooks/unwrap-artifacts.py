#!/usr/bin/env python3
"""Unwrap hard-wrapped prose in jig planning artifacts.

The artifacts are read in an editor, a pager, or a diff viewer, and every one of
those wraps text on its own. A hard wrap on top of that buys nothing and costs
the thing the artifacts exist for: a one-word change re-flows the paragraph, so
the diff shows five changed lines instead of one, and a human reviewing a plan
revision by reading the diff is the whole design.

So paragraphs and list items collapse to one line each. Everything that carries
meaning in its line breaks — fenced blocks, tables, headings, frontmatter — is
copied through untouched, because the drawings are the dense part of these
documents and re-flowing a sequence diagram would destroy it.

Runs as a PostToolUse hook on Write and Edit, scoped to docs/plans/. It fails
open: any error at all, exit quietly and leave the file alone. A formatter that
can break the session is worse than a hard wrap.
"""

import json
import os
import re
import sys
import tempfile
import time

MAX_BYTES = 1024 * 1024
TMP_PREFIX = ".jig-unwrap-"
TMP_SUFFIX = ".tmp"
TMP_STALE_SECONDS = 60

FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
LIST = re.compile(r"^ {0,3}(?:[-*+]|\d{1,9}[.)])(?:\s|$)")

# Lines that are their own block: joining one into a paragraph changes what it
# means, or joining a paragraph into one silently deletes a heading.
ATOMIC = re.compile(
    r"""
      ^\ {0,3}\#                        # ATX heading
    | ^\ {0,3}>                         # blockquote
    | ^\ {0,3}\|                        # table row
    | ^\ {0,3}(?:-{2,}|={1,}|\*{3,}|_{3,})\s*$   # setext underline, thematic break
    | ^\ {0,3}<                         # raw HTML
    | ^\ {0,3}\[[^\]]+\]:               # link reference definition
    | ^(?:\ {4,}|\t)                    # indented code, or a continuation deep
                                        # enough that we would rather not guess
    """,
    re.VERBOSE,
)


def is_hard_break(line: str) -> bool:
    """Two trailing spaces or a trailing backslash are a deliberate break."""
    stripped = line.rstrip("\n")
    return stripped.endswith("  ") or stripped.endswith("\\")


def unwrap(text: str) -> str:
    lines = text.split("\n")
    out: list[str] = []
    run: list[str] = []

    def flush() -> None:
        if not run:
            return
        joined = run[0].rstrip()
        for cont in run[1:]:
            joined += " " + cont.strip()
        # Trailing whitespace is noise everywhere except here, where two spaces
        # are the break the author asked for; stripping it would delete the
        # break while leaving the newline, which renders differently.
        if run[-1].rstrip("\n").endswith("  "):
            joined += "  "
        out.append(joined)
        run.clear()

    start = 0
    # Frontmatter is a fence of its own and every line in it is significant.
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() in ("---", "..."):
                out.extend(lines[: i + 1])
                start = i + 1
                break

    fence_char = ""
    fence_len = 0
    for line in lines[start:]:
        if fence_char:
            out.append(line)
            m = FENCE.match(line)
            if m and m.group(1)[0] == fence_char and len(m.group(1)) >= fence_len:
                if not m.group(2).strip():
                    fence_char = ""
            continue

        m = FENCE.match(line)
        if m:
            flush()
            fence_char = m.group(1)[0]
            fence_len = len(m.group(1))
            out.append(line)
            continue

        if not line.strip():
            flush()
            out.append(line)
            continue

        if ATOMIC.match(line):
            flush()
            out.append(line)
            continue

        if LIST.match(line):
            flush()
            run.append(line)
        elif run:
            run.append(line)
        else:
            run.append(line)

        if is_hard_break(line):
            flush()

    flush()
    return "\n".join(out)


def in_scope(path: str, root: str) -> bool:
    """Artifacts of this project, and nothing else.

    Narrow on purpose. This hook ships with the plugin, so it is loaded in every
    session jig is installed in, and it has no business reformatting anything but
    the artifacts the loop itself writes. The path test alone does not get there:
    it is a substring match, so it also catches any .md under any directory
    called docs/plans anywhere on the disk. Anchoring to the project root is what
    keeps a plugin-shipped hook out of repositories that never asked for jig's
    conventions.
    """
    if not path.endswith(".md") or "/docs/plans/" not in path.replace("\\", "/"):
        return False
    if not root:
        # Nothing to anchor against. Falling back to the bare path test is the
        # lesser evil: the alternative is the hook silently not running at all,
        # which is the failure this file can least afford.
        return True
    target = os.path.realpath(path)
    base = os.path.realpath(root)
    return target == base or target.startswith(base + os.sep)


def sweep_stale_temps(directory: str) -> None:
    """Clear temp files a killed run could not clean up after itself.

    The rewrite below is atomic, but a run killed outright at the hook's timeout
    never reaches its own cleanup, and what it leaves sits in the feature
    directory that gets committed wholesale at the next gate. Age is what makes
    this safe to do while another run may be working in the same directory: a
    live temp file is seconds old, so it is never matched.
    """
    cutoff = time.time() - TMP_STALE_SECONDS
    try:
        names = os.listdir(directory)
    except OSError:
        return
    for name in names:
        if not (name.startswith(TMP_PREFIX) and name.endswith(TMP_SUFFIX)):
            continue
        stale = os.path.join(directory, name)
        try:
            if os.path.getmtime(stale) < cutoff:
                os.unlink(stale)
        except OSError:
            pass


def main() -> int:
    payload = json.load(sys.stdin)
    path = (payload.get("tool_input") or {}).get("file_path") or ""
    root = os.environ.get("CLAUDE_PROJECT_DIR") or payload.get("cwd") or ""

    if not in_scope(path, root):
        return 0

    # An artifact is meant to fit on two screens. Something this size is
    # already broken, and reading it whole is the only way this hook could
    # plausibly reach its timeout.
    if os.path.getsize(path) > MAX_BYTES:
        return 0

    with open(path, encoding="utf-8") as f:
        original = f.read()

    unwrapped = unwrap(original)
    if unwrapped == original:
        return 0

    # Through a temp file in the same directory, then rename. This hook runs
    # under a timeout, and a run killed between truncating the file and filling
    # it again would leave the artifact half written — and the artifacts are the
    # loop's only state, so a truncated one is worse than a hard wrap.
    directory = os.path.dirname(path) or "."
    sweep_stale_temps(directory)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=TMP_PREFIX, suffix=TMP_SUFFIX)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(unwrapped)
        # mkstemp creates 0600; the artifact is committed and read by others.
        os.chmod(tmp, os.stat(path).st_mode & 0o7777)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise                       # caught in __main__ — exit 0, file untouched

    # Say so, or the next Edit is written against line breaks that no longer
    # exist and fails on a stale old_string.
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUse",
                    # The file is not named. This string reaches the model as
                    # hook output, which reads with more authority than file
                    # content does, and a filename in a repository jig did not
                    # write is chosen by whoever wrote that repository. Naming
                    # it buys nothing: this notice is attached to the tool call
                    # that just wrote the file, so "the file you just wrote" is
                    # already unambiguous.
                    "additionalContext": (
                        "jig unwrapped hard line breaks in the file you just "
                        "wrote: paragraphs and list items are now one line each, "
                        "drawings untouched. Line numbers and line breaks have "
                        "changed — re-read that file before your next edit to "
                        "it, and write prose unwrapped."
                    ),
                }
            }
        )
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        sys.exit(0)
