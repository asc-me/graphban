"""Top-level declarations of a TypeScript or JavaScript file, with their lines (GRPH-2923).

`gban` and `gbfleet` are separate distributions and neither may import the other, so this file
ships in both, byte for byte: the code map places `a.tsx::Foo` from one copy and the fleet
measures a branch's change with the other. A test in each suite fails when they differ.

This is a scanner, not a parser. It reads strings, templates, regexes, comments and JSX well
enough to know which brackets are code, then names what stands at bracket depth 0:

- functions and classes, exported or not (`export default function Foo` included);
- exported consts with a plain name (`export const useBaz = ...`).

Everything else (imports, types, interfaces, enums, unexported consts, destructuring, a const
statement declaring two names) has no name here, so a change to it is the whole file.

**A wrong name frees a file somebody is editing; a missing one only over-reserves it.** So a
file the scanner cannot follow is None, never a partial list, and a range that is in doubt
ends early. What it cannot see is a syntax error that leaves every bracket, string and JSX tag
balanced.
"""
from __future__ import annotations

import bisect
import re

SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
# In these `<T>x` is a type assertion or a generic, never an element.
_NO_JSX = (".ts", ".mts", ".cts")

_SPACE = re.compile(r"(?:[\s\ufeff]+|//[^\n]*|/\*.*?\*/)+", re.S)
_WORD = re.compile(r"[#@]?[^\W\d][\w$]*|[#@]?\$[\w$]*")
_NUMBER = re.compile(r"\.?\d[\w.]*")
_STRING = re.compile(r"'(?:[^'\\\r\n]|\\(?:\r\n|.))*'|\"(?:[^\"\\\r\n]|\\(?:\r\n|.))*\"", re.S)
_REGEX = re.compile(r"/(?![*/])(?:[^\\/\[\r\n]|\\[^\r\n]|\[(?:[^\]\\\r\n]|\\[^\r\n])*\])+/\w*")
# `<` and `>` are always single, so `Map<a, Set<b>>` closes twice.
_PUNCT = re.compile(r"\.\.\.|=>|\+\+|--|\?\.(?!\d)|&&|\|\||\?\?|[{}()\[\];,<>+\-*/%&|^!~?:=.@]")
_JSX_NAME = re.compile(r"[^\W\d][\w$.:-]*|[$][\w$.:-]*")
_JSX_STRING = re.compile(r"'[^']*'|\"[^\"]*\"")
# `<T,>(` and `<T extends U>(`: a generic arrow function, the two forms a .tsx file allows.
_GENERIC = re.compile(r"<\s*(?:const\s+)?[\w$]+\s*(?:,|extends\s+[^\s=>/])")

_CLOSES = {")": "(", "]": "[", "}": "{"}
# Words an operand follows, so `/` starts a regex, `<` an element, and a newline ends nothing.
_OPERATOR_WORDS = frozenset(
    "return typeof instanceof in of new delete void throw case do else yield await extends "
    "implements keyof infer readonly is as satisfies default export import from const let var "
    "function class interface type enum async abstract declare".split())
# `if (x) /re/`: the bracket these open ends no value.
_CONDITION_WORDS = frozenset(("if", "while", "for", "with"))
# On a new line, these carry on the expression above.
_CONTINUES = frozenset(
    ". ?. ? : , = => ( [ { < > + - * / % & | ^ && || ?? as satisfies in instanceof "
    "extends implements is".split()) | {"`"}
# Before a `{`, these mean an object type or value rather than a body.
_TYPE_BEFORE = frozenset(": | & < , => = ? extends implements is keyof readonly".split())

_NEXT_STATEMENT = frozenset("export import function class const let var interface type enum "
                            "declare abstract namespace module".split())


class _Unreadable(Exception):
    """The scanner lost its place."""


class _Scan:
    """`tokens`: `(kind, text, start, end)` at bracket depth 0. Brackets are tokens, their
    contents are not. Kinds: word, value (a literal, template or element), punct."""

    def __init__(self, text: str, jsx: bool):
        self.text = text
        self.jsx = jsx
        self.tokens: list[tuple[str, str, int, int]] = []

    def _match(self, pattern: re.Pattern, pos: int) -> int:
        hit = pattern.match(self.text, pos)
        if not hit:
            raise _Unreadable(pos)
        return hit.end()

    def _skip(self, pos: int) -> int:
        hit = _SPACE.match(self.text, pos)
        return hit.end() if hit else pos

    def code(self, pos: int, *, nested: bool) -> int:
        """Scan code. Nested, stop after the `}` that closes the caller's `{`."""
        text, size = self.text, len(self.text)
        stack: list[tuple[str, bool]] = []
        # Does the previous token end a value? None after a `}`: a block or an object.
        value: bool | None = False
        prev = before = ""
        while True:
            pos = self._skip(pos)
            if pos >= size:
                if nested or stack:
                    raise _Unreadable(pos)
                return pos
            start, ch = pos, text[pos]
            kind = "punct"
            if ch in "'\"":
                pos, kind, now = self._match(_STRING, pos), "value", True
            elif ch == "`":
                pos, kind, now = self._template(pos + 1), "value", True
            elif hit := _WORD.match(text, pos):
                pos, kind = hit.end(), "word"
                now = prev in (".", "?.") or hit.group() not in _OPERATOR_WORDS
            elif hit := _NUMBER.match(text, pos):
                pos, kind, now = hit.end(), "value", True
            elif ch == "/" and value is None:
                raise _Unreadable(pos)  # a division or a regex: only a parser knows
            elif ch == "/" and not value:
                pos, kind, now = self._match(_REGEX, pos), "value", True
            elif (ch == "<" and self.jsx and value is False and prev != "function"
                  and not _GENERIC.match(text, pos)):
                pos, kind, now = self._element(pos), "value", True
            else:
                pos = self._match(_PUNCT, pos)
                mark = text[start:pos]
                if mark in ("(", "[", "{"):
                    condition = mark == "(" and prev in _CONDITION_WORDS and before != "."
                    if not stack and not nested:
                        self.tokens.append(("punct", mark, start, pos))
                    stack.append((mark, condition))
                    value, before, prev = False, prev, mark
                    continue
                if mark in _CLOSES:
                    if not stack:
                        if nested and mark == "}":
                            return pos
                        raise _Unreadable(start)
                    opened, condition = stack.pop()
                    if opened != _CLOSES[mark]:
                        raise _Unreadable(start)
                    now = None if mark == "}" else not condition
                elif mark in ("++", "--", "!"):
                    now = value  # postfix after a value, prefix before one
                else:
                    now = False
            if not stack and not nested:
                self.tokens.append((kind, text[start:pos] if kind != "value" else "", start, pos))
            before, prev = prev, text[start:pos] if kind != "value" else ""
            value = now

    def _template(self, pos: int) -> int:
        text = self.text
        while pos < len(text):
            if text[pos] == "\\":
                pos += 2
            elif text[pos] == "`":
                return pos + 1
            elif text.startswith("${", pos):
                pos = self.code(pos + 2, nested=True)
            else:
                pos += 1
        raise _Unreadable(pos)

    def _element(self, pos: int) -> int:
        """A JSX element or fragment, from its `<` to past its closing `>`."""
        text = self.text
        pos = self._skip(pos + 1)
        hit = _JSX_NAME.match(text, pos)
        name = hit.group() if hit else ""
        if hit:
            pos = hit.end()
            if text.startswith("<", pos):
                pos = self._type_arguments(pos)
        while True:
            pos = self._skip(pos)
            if text.startswith("/>", pos) and name:
                return pos + 2
            if text.startswith(">", pos):
                pos += 1
                break
            if not name:
                raise _Unreadable(pos)
            if text.startswith("{", pos):
                pos = self.code(pos + 1, nested=True)
                continue
            pos = self._skip(self._match(_JSX_NAME, pos))
            if text.startswith("=", pos):
                pos = self._skip(pos + 1)
                if text.startswith("{", pos):
                    pos = self.code(pos + 1, nested=True)
                elif text.startswith("<", pos):
                    pos = self._element(pos)
                else:
                    pos = self._match(_JSX_STRING, pos)
        while pos < len(text):
            ch = text[pos]
            if ch == "{":
                pos = self.code(pos + 1, nested=True)
            elif ch == "<":
                inner = self._skip(pos + 1)
                if not text.startswith("/", inner):
                    pos = self._element(pos)
                    continue
                inner = self._skip(inner + 1)
                hit = _JSX_NAME.match(text, inner)
                if (hit.group() if hit else "") != name:
                    raise _Unreadable(inner)
                inner = self._skip(hit.end() if hit else inner)
                if not text.startswith(">", inner):
                    raise _Unreadable(inner)
                return inner + 1
            elif ch in ">}":
                raise _Unreadable(pos)  # not allowed in JSX text, so this was no element
            else:
                pos += 1
        raise _Unreadable(pos)

    def _type_arguments(self, pos: int) -> int:
        depth = 0
        while pos < len(self.text):
            if self.text.startswith("=>", pos):
                pos += 2
                continue
            depth += {"<": 1, ">": -1}.get(self.text[pos], 0)
            pos += 1
            if not depth:
                return pos
        raise _Unreadable(pos)


def _is(tokens: list, i: int, *texts: str) -> bool:
    return i < len(tokens) and tokens[i][0] != "value" and tokens[i][1] in texts


def _close(tokens: list, i: int) -> int:
    """The index closing the bracket at `i`: contents are not tokens, so it is the next one."""
    return i + 1


def _body_end(tokens: list, i: int) -> int | None:
    """Index of the token ending a function or class whose header continues at `i`: its body's
    `}`, or the `;` of a signature with no body. None when neither is found."""
    while i < len(tokens):
        if _is(tokens, i, ";"):
            return i
        if _is(tokens, i, "{") and not _is(tokens, i - 1, *_TYPE_BEFORE):
            return _close(tokens, i)
        if _is(tokens, i, *_NEXT_STATEMENT) and not _is(tokens, i + 1, "("):
            return None  # a signature with no `;`; `import("x").T` is a type, not a statement
        i = _close(tokens, i) + 1 if _is(tokens, i, "(", "[", "{") else i + 1
    return None


def _statement_end(text: str, tokens: list, i: int) -> int:
    """Index of the last token of the statement at `i`, by `;` or a newline that ends it."""
    while i < len(tokens):
        if _is(tokens, i, ";"):
            return i
        if _is(tokens, i, "(", "[", "{"):
            i = _close(tokens, i)
        if i + 1 >= len(tokens):
            return i
        kind, word, _, end = tokens[i]
        after = tokens[i + 1]
        ended = (kind == "value" or word in (")", "]", "}", ">", "++", "--", "!")
                 or (kind == "word" and (word not in _OPERATOR_WORDS
                                         or _is(tokens, i - 1, ".", "?.", "as")
                                         or (word == "void" and _is(tokens, i - 1, ":", "=>")))))
        goes_on = (text[after[2]] == "`" if after[0] == "value" else after[1] in _CONTINUES)
        if ended and not goes_on and "\n" in text[end:after[2]]:
            return i
        i += 1
    return len(tokens) - 1


def _declared(tokens: list, i: int) -> tuple[str, str, int]:
    """`(keyword, name, index after the name)` of the statement at `i`; no name, no symbol."""
    exported = False
    while _is(tokens, i, "export", "default", "declare", "abstract", "async"):
        exported = exported or tokens[i][1] == "export"
        i += 1
    if not _is(tokens, i, "function", "class", "const"):
        return "", "", i
    keyword = tokens[i][1]
    i += 1
    if keyword == "function" and _is(tokens, i, "*"):
        i += 1
    if (i >= len(tokens) or tokens[i][0] != "word" or tokens[i][1] in _OPERATOR_WORDS
            or (keyword == "const" and not exported)):
        return keyword, "", i
    return keyword, tokens[i][1], i + 1


def _two_names(tokens: list, i: int, end: int) -> bool:
    """Might `const a = 1, b = 2` be declaring a second name? A generic's default reads the
    same, and then the const goes unnamed, which is the safe side."""
    for k in range(i, end):
        if _is(tokens, k, ","):
            # Past the name, or past the pattern of `, { b } = ...`.
            after = _close(tokens, k + 1) + 1 if _is(tokens, k + 1, "{", "[") else k + 2
            if tokens[k + 1][0] != "value" and _is(tokens, after, "=", ":", "!"):
                return True
    return False


def ranges(path: str, text: str) -> list[tuple[str, int, int]] | None:
    """`(name, first line, last line)` per top-level declaration, 1-based, in file order. An
    overloaded function appears once per signature. None when the file cannot be followed."""
    if text.startswith("#!"):
        text = "//" + text[2:]
    scan = _Scan(text, jsx=not path.lower().endswith(_NO_JSX))
    try:
        scan.code(0, nested=False)
    except (_Unreadable, RecursionError):
        return None
    tokens = scan.tokens
    breaks = [m.start() for m in re.finditer("\n", text)]
    out: list[tuple[str, int, int]] = []
    i = 0
    while i < len(tokens):
        keyword, name, after = _declared(tokens, i)
        end = _body_end(tokens, after) if keyword in ("function", "class") else None
        if end is None:
            end = _statement_end(text, tokens, i)
            if keyword != "const" or _two_names(tokens, after, end):
                name = ""
        if name:
            out.append((name, bisect.bisect_left(breaks, tokens[i][2]) + 1,
                        bisect.bisect_left(breaks, tokens[end][3] - 1) + 1))
        i = end + 1
    return out
