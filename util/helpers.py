import re

_NATURAL_TOKEN_RE = re.compile(r"(\d+)")


def natural_sort(path_str: str) -> tuple[list[int | str], str]:
    """Return a sort key for human-friendly ordering (e.g., test2.jpg before test10.jpg)."""
    parts: list[int | str] = [
        int(token) if token.isascii() and token.isdigit() else token.lower()
        for token in _NATURAL_TOKEN_RE.split(path_str)
        if token
    ]
    return (parts, path_str.lower())
