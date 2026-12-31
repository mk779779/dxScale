"""Shared static input contracts for managed source builds."""

import re

PYTHON_SOURCE_EXECUTABLES = frozenset({"python", "python3"})
MAX_PYTHON_REQUIREMENTS_BYTES = 256 * 1024
_PYTHON_REQUIREMENT = re.compile(
    r"([A-Za-z0-9][A-Za-z0-9_.-]*)==[A-Za-z0-9][A-Za-z0-9_.+!-]*"
    r"(?:\s+--hash=sha256:[a-f0-9]{64})+"
)


def valid_source_entrypoint_args(entrypoint: object) -> bool:
    return (
        isinstance(entrypoint, (list, tuple))
        and 1 <= len(entrypoint) <= 16
        and all(isinstance(arg, str) and 1 <= len(arg) <= 256 and "\x00" not in arg
                for arg in entrypoint)
    )


def validate_python_source_requirements(raw: bytes) -> None:
    """Validate lock declarations for the managed offline wheel recipe."""
    if len(raw) > MAX_PYTHON_REQUIREMENTS_BYTES:
        raise ValueError(f"requirements.txt exceeds {MAX_PYTHON_REQUIREMENTS_BYTES} bytes")
    try:
        text = re.sub(r"\\\r?\n[ \t]*", " ", raw.decode("utf-8"))
    except UnicodeError:
        raise ValueError("requirements.txt must use UTF-8") from None
    names = set()
    for number, line in enumerate(text.splitlines(), 1):
        declaration = line.strip()
        if not declaration or declaration.startswith("#"):
            continue
        match = _PYTHON_REQUIREMENT.fullmatch(declaration)
        if not match:
            raise ValueError(
                f"requirements.txt logical line {number} needs an exact version and SHA-256 hash"
            )
        name = re.sub(r"[-_.]+", "-", match[1]).lower()
        if name in names:
            raise ValueError(f"requirements.txt logical line {number} repeats a normalized package name")
        names.add(name)
