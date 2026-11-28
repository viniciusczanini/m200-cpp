"""Collect the paths emitted by Clang's single-rule Make depfile."""

import os
from pathlib import Path


TARGET = "m200-replay"


def depfile_flags(path: Path, *, include_system=False) -> list[str]:
    mode = "-MD" if include_system else "-MMD"
    return [mode, "-MF", str(path), "-MT", TARGET]


def read_dependencies(path: Path) -> tuple[Path, ...]:
    """Read prerequisite paths in emitted order without resolving them."""
    text = os.fsdecode(path.read_bytes()).replace("\r\n", "\n")
    target, separator, body = text.partition(":")
    if target != TARGET or not separator or "\x00" in body or "\r" in body:
        raise ValueError("invalid Clang dependency rule")

    dependencies = []
    word = []

    def finish_word():
        if word:
            dependencies.append(Path("".join(word)))
            word.clear()

    position = 0
    while position < len(body):
        char = body[position]
        position += 1
        following = body[position:position + 1]
        if char == "\\" and following in (" ", "\t", "#", "\\", "\n"):
            position += 1
            if following == "\n":
                finish_word()
            else:
                word.append(following)
        elif char == "$" and following == "$":
            position += 1
            word.append("$")
        elif char in ("$", "#"):
            raise ValueError("unescaped Clang dependency syntax")
        elif char in (" ", "\t"):
            finish_word()
        elif char == "\n":
            if body[position:].strip():
                raise ValueError("unexpected second Clang dependency rule")
            break
        else:
            # A backslash before an ordinary character belongs to the path.
            word.append(char)
    finish_word()
    if not dependencies:
        raise ValueError("Clang dependency rule has no prerequisites")
    return tuple(dependencies)
