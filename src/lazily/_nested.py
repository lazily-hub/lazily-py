"""Decoding helpers for values that a peer can nest to any depth.

``json.loads`` and ``repr`` recurse once per level, so a frame of a few
kilobytes can exhaust the stack. Everything here walks with explicit stacks.
"""

from __future__ import annotations

import json
import re
from itertools import accumulate
from typing import Any


__all__ = ["PLAIN_DEPTH", "clip", "describe", "loads"]

#: Nesting up to which the recursive standard library functions are used. It is
#: not a limit on the input: anything deeper takes the iterative path.
PLAIN_DEPTH = 100

# A string, terminated or not, so that a match never fails and backs up.
_STRING = re.compile(r'"(?:[^"\\]|\\.)*+"?', re.DOTALL)
_NOT_BRACKET = re.compile(r"[^][{}]+")
_STEP = {"[": 1, "{": 1, "]": -1, "}": -1}
_skip_space = re.compile(r"[ \t\n\r]*").match


class _Clipped:
    """Stands for a container that :func:`clip` removed."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "<nested value>"


_CLIPPED = _Clipped()


def _inner(level: list[Any]) -> list[Any]:
    """The containers held directly by the containers in ``level``."""
    found = {
        id(child): child
        for parent in level
        for child in (parent.values() if isinstance(parent, dict) else parent)
        if isinstance(child, (list, dict))
    }
    return list(found.values())


def clip(value: Any) -> Any:
    """Replace, in place, every container more than :data:`PLAIN_DEPTH` deep.

    No frame field is that deep, so this only shortens fields that decoding
    ignores or refuses, and makes the value safe to name in an error message.
    """
    level = _inner([[value]])
    for _ in range(PLAIN_DEPTH - 1):
        level = _inner(level)
    for parent in level:
        for key, child in list(
            parent.items() if isinstance(parent, dict) else enumerate(parent)
        ):
            if isinstance(child, (list, dict)):
                parent[key] = _CLIPPED
    return value


def describe(value: Any) -> str:
    """``repr(value)``, or a short stand-in when ``value`` nests too deeply."""
    level = _inner([[value]])
    for _ in range(PLAIN_DEPTH):
        if not level:
            return repr(value)
        level = _inner(level)
    return f"<{type(value).__name__} nested more than {PLAIN_DEPTH} deep>"


def _json_depth(text: str) -> int:
    brackets = _NOT_BRACKET.sub("", _STRING.sub("", text))
    return max(accumulate(map(_STEP.__getitem__, brackets)), default=0)


def loads(data: str | bytes | bytearray) -> Any:
    """``json.loads`` for a peer's frame, clipped by :func:`clip`."""
    if isinstance(data, (bytes, bytearray)):
        data = data.decode(json.detect_encoding(data), "surrogatepass")
    if _json_depth(data) <= PLAIN_DEPTH:
        return json.loads(data)
    return clip(_parse(data))


def _parse(text: str) -> Any:
    """Parse JSON of any depth, with the results and errors of ``json.loads``."""
    scan = json.JSONDecoder().raw_decode

    def key_at(at: int) -> tuple[str, int]:
        if text[at : at + 1] != '"':
            raise json.JSONDecodeError(
                "Expecting property name enclosed in double quotes", text, at
            )
        key, at = scan(text, at)
        at = _skip_space(text, at).end()  # type: ignore[union-attr]
        if text[at : at + 1] != ":":
            raise json.JSONDecodeError("Expecting ':' delimiter", text, at)
        return key, _skip_space(text, at + 1).end()  # type: ignore[union-attr]

    # The containers being read, outermost first, and the key each dict is
    # reading a value for.
    parents: list[Any] = []
    keys: list[str] = []
    pos = _skip_space(text, 0).end()  # type: ignore[union-attr]
    while True:
        value: Any
        opening = text[pos : pos + 1]
        if opening in ("[", "{"):
            value = [] if opening == "[" else {}
            pos = _skip_space(text, pos + 1).end()  # type: ignore[union-attr]
            if text[pos : pos + 1] != ("]" if opening == "[" else "}"):
                parents.append(value)
                if opening == "{":
                    key, pos = key_at(pos)
                    keys.append(key)
                continue
            pos += 1
        else:
            value, pos = scan(text, pos)
        while parents:
            parent = parents[-1]
            is_list = isinstance(parent, list)
            if is_list:
                parent.append(value)
            else:
                parent[keys.pop()] = value
            pos = _skip_space(text, pos).end()  # type: ignore[union-attr]
            after = text[pos : pos + 1]
            if after == ",":
                pos = _skip_space(text, pos + 1).end()  # type: ignore[union-attr]
                if not is_list:
                    key, pos = key_at(pos)
                    keys.append(key)
                break
            if after != ("]" if is_list else "}"):
                raise json.JSONDecodeError("Expecting ',' delimiter", text, pos)
            pos += 1
            value = parents.pop()
        else:
            pos = _skip_space(text, pos).end()  # type: ignore[union-attr]
            if pos != len(text):
                raise json.JSONDecodeError("Extra data", text, pos)
            return value
