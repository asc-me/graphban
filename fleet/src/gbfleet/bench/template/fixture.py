"""Builds the template suite's fixture repo, deterministically, at run time.

The repo is generated rather than bundled as a binary: the same code always yields the same
commit shas (fixed author, dates and messages), so no run ever needs the user's code.

Layout: one `root` commit holds the `app/` program (GRPH-3698: ten small modules the v2 tasks
fix or extend; `V2` holds each task's reference), six stub build modules (`pkg/m1.py`..`pkg/m6.py`, each raising
NotImplementedError) and five finished review modules with passing tests (`pkg/r1.py`..`r5.py`).
Refs (all tags): `mN-ref` implements stub N and adds its test; `rN-defect` plants a bug in
review module N; `rN-clean` makes a behaviour-preserving edit to it. `root` is every base.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT_REF = "root"
BUILD_COUNT = 6
REVIEW_COUNT = 5

_STUB = '"""{doc}"""\n\n\ndef {sig}:\n    raise NotImplementedError\n'

#: name, signature, doc, implementation body, test body
BUILD = {
    1: ("slugify", "slugify(text)", ("Lowercase `text`, turning each run of non-alphanumerics into one '-'; the result has no "
        "leading or trailing '-'."),
        "import re\n\n\ndef slugify(text):\n    return re.sub(r'[^a-z0-9]+', '-', text.lower()).strip('-')\n",
        "self.assertEqual(slugify('Hello, World!'), 'hello-world')\n"
        "        self.assertEqual(slugify('  a  b  '), 'a-b')\n        self.assertEqual(slugify('!!'), '')\n"),
    2: ("clamp", "clamp(x, lo, hi)", "Limit `x` to the closed range [lo, hi].",
        "def clamp(x, lo, hi):\n    return max(lo, min(x, hi))\n",
        "self.assertEqual(clamp(5, 0, 3), 3)\n        self.assertEqual(clamp(-1, 0, 3), 0)\n"
        "        self.assertEqual(clamp(2, 0, 3), 2)\n"),
    3: ("is_palindrome", "is_palindrome(s)", "True when the letters and digits of `s`, lowercased, read the same reversed.",
        "def is_palindrome(s):\n    t = [c.lower() for c in s if c.isalnum()]\n    return t == t[::-1]\n",
        "self.assertTrue(is_palindrome('A man, a plan, a canal: Panama'))\n"
        "        self.assertFalse(is_palindrome('abc'))\n        self.assertTrue(is_palindrome(''))\n"),
    4: ("chunk", "chunk(xs, n)", "Split `xs` into lists of at most `n`; ValueError when n < 1.",
        "def chunk(xs, n):\n    if n < 1:\n        raise ValueError('n must be >= 1')\n"
        "    return [list(xs[i:i + n]) for i in range(0, len(xs), n)]\n",
        "self.assertEqual(chunk([1, 2, 3, 4, 5], 2), [[1, 2], [3, 4], [5]])\n"
        "        self.assertEqual(chunk([], 3), [])\n        with self.assertRaises(ValueError):\n"
        "            chunk([1], 0)\n"),
    5: ("word_count", "word_count(s)", "Map each lowercased whitespace-separated word of `s` to its count.",
        "def word_count(s):\n    out = {}\n    for w in s.lower().split():\n        out[w] = out.get(w, 0) + 1\n"
        "    return out\n",
        "self.assertEqual(word_count('a B a'), {'a': 2, 'b': 1})\n        self.assertEqual(word_count(''), {})\n"),
    6: ("roman", "roman(n)", "Roman numeral for 1..3999; ValueError outside that range.",
        "def roman(n):\n    if not 1 <= n <= 3999:\n        raise ValueError('out of range')\n"
        "    out = ''\n    for v, s in ((1000, 'M'), (900, 'CM'), (500, 'D'), (400, 'CD'), (100, 'C'), (90, 'XC'),\n"
        "                 (50, 'L'), (40, 'XL'), (10, 'X'), (9, 'IX'), (5, 'V'), (4, 'IV'), (1, 'I')):\n"
        "        while n >= v:\n            out += s\n            n -= v\n    return out\n",
        "self.assertEqual(roman(4), 'IV')\n        self.assertEqual(roman(1994), 'MCMXCIV')\n"
        "        with self.assertRaises(ValueError):\n            roman(0)\n"),
}

#: name, good source, defective source, clean (behaviour-preserving) source, test body
REVIEW = {
    1: ("take_last", "def take_last(xs, n):\n    return xs[-n:] if n > 0 else []\n",
        "def take_last(xs, n):\n    return xs[-n + 1:] if n > 0 else []\n",
        "def take_last(xs, n):\n    \"\"\"The last `n` items of `xs`.\"\"\"\n    return xs[-n:] if n > 0 else []\n",
        "self.assertEqual(take_last([1, 2, 3], 2), [2, 3])\n        self.assertEqual(take_last([1, 2, 3], 1), [3])\n"
        "        self.assertEqual(take_last([1, 2], 0), [])\n"),
    2: ("average", "def average(xs):\n    return sum(xs) / len(xs) if xs else 0.0\n",
        "def average(xs):\n    return sum(xs) // len(xs) if xs else 0.0\n",
        "def average(xs):\n    if not xs:\n        return 0.0\n    return sum(xs) / len(xs)\n",
        "self.assertEqual(average([1, 2]), 1.5)\n        self.assertEqual(average([]), 0.0)\n"),
    3: ("is_leap", "def is_leap(y):\n    return y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)\n",
        "def is_leap(y):\n    return y % 4 == 0 and y % 100 != 0\n",
        "def is_leap(y):\n    if y % 400 == 0:\n        return True\n    return y % 4 == 0 and y % 100 != 0\n",
        "self.assertTrue(is_leap(2000))\n        self.assertFalse(is_leap(1900))\n"
        "        self.assertTrue(is_leap(2024))\n        self.assertFalse(is_leap(2023))\n"),
    4: ("dedupe", "def dedupe(xs):\n    seen = set()\n    return [x for x in xs if not (x in seen or seen.add(x))]\n",
        "def dedupe(xs):\n    return list(dict.fromkeys(reversed(xs)))[::-1]\n",
        "def dedupe(xs):\n    seen = set()\n    out = []\n    for x in xs:\n        if x not in seen:\n"
        "            seen.add(x)\n            out.append(x)\n    return out\n",
        "self.assertEqual(dedupe(['b', 'a', 'b', 'c', 'a']), ['b', 'a', 'c'])\n"
        "        self.assertEqual(dedupe([]), [])\n"),
    5: ("title_case", "def title_case(s):\n    return ' '.join(w.capitalize() for w in s.split(' '))\n",
        "def title_case(s):\n    return s.title()\n",
        "def title_case(s):\n    words = s.split(' ')\n    return ' '.join(w.capitalize() for w in words)\n",
        "self.assertEqual(title_case(\"don't stop\"), \"Don't Stop\")\n        self.assertEqual(title_case('a b'), 'A B')\n"),
}


# --- v2 build tasks (GRPH-3698): a small multi-file program, `app/`, in the root commit ------------
#: Root sources of `app/` (all finished and tested, except the defects the A1 tasks fix).
_COLLECTION = (
    '"""{doc}"""\n\n\ndef _key(name):\n    return name.strip()\n\n\nclass {cls}:\n'
    "    def __init__(self):\n        self._data = {{}}\n\n"
    "    def add(self, name, n=1):\n        k = _key(name)\n        self._data[k] = self._data.get(k, 0) + n\n\n"
    "    def count(self, name):\n        return self._data.get(_key(name), 0)\n")

APP_ROOT = {
    "app/__init__.py": "",
    "app/text.py": (
        '"""Small text helpers."""\nimport re\n\n\ndef squeeze(s):\n'
        '    """Collapse every run of whitespace into one space and strip the ends."""\n'
        "    return re.sub(' +', ' ', s).strip()\n\n\ndef truncate(s, n):\n"
        '    """`s` if it fits in `n` characters, else its first n-3 characters plus \'...\'."""\n'
        "    if len(s) < n:\n        return s\n    return s[:n - 3] + '...'\n"),
    "app/money.py": (
        '"""Money as integer cents."""\n\n\ndef cents(text):\n    """Parse \'$1.50\' into 150."""\n'
        "    t = text.strip().lstrip('$')\n    dollars, _, frac = t.partition('.')\n"
        "    return int(dollars) * 100 + int((frac + '00')[:2])\n\n\ndef fmt(c):\n"
        '    """Format cents as \'$1.50\'."""\n    return \'$%d.%02d\' % (c // 100, c % 100)\n'),
    "app/dates.py": (
        '"""Calendar helpers."""\n\n\ndef days_in_month(y, m):\n    """Days in month `m` (1-12) of year `y`."""\n'
        "    return [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]\n"),
    "app/config.py": (
        '"""key=value settings."""\n\n\ndef parse(text):\n    """Map each `key=value` line to its stripped value; skip blanks and # lines."""\n'
        "    out = {}\n    for line in text.splitlines():\n        line = line.strip()\n"
        "        if not line or line.startswith('#'):\n            continue\n"
        "        k, _, v = line.partition('=')\n        out[k.strip()] = v.strip()\n    return out\n"),
    "app/report.py": (
        '"""Plain-text reports."""\n\n\ndef table(rows):\n'
        '    """Lines for `rows` (tuples): each column padded to its widest cell, joined by two spaces."""\n'
        "    widths = [max(len(str(c)) for c in col) for col in zip(*rows)] if rows else []\n"
        "    return ['  '.join(str(c).ljust(w) for c, w in zip(r, widths)).rstrip() for r in rows]\n\n\n"
        "def total_line(c):\n    return 'Total: $%d.%02d' % (c // 100, c % 100)\n"),
    "app/cart.py": (
        '"""A shopping cart."""\n\n\ndef _key(name):\n    return name.strip()\n\n\nclass Cart:\n'
        "    def __init__(self):\n        self._data = {}\n        self._price = {}\n\n"
        "    def add(self, name, n=1, price=0):\n        k = _key(name)\n"
        "        self._data[k] = self._data.get(k, 0) + n\n        self._price[k] = price\n\n"
        "    def count(self, name):\n        return self._data.get(_key(name), 0)\n\n"
        "    def total(self):\n        return sum(self._price[k] * q for k, q in self._data.items())\n"),
    "app/inventory.py": (
        '"""Stock levels."""\n\n\ndef _key(name):\n    return name.strip()\n\n\nclass Inventory:\n'
        "    def __init__(self):\n        self._data = {}\n\n"
        "    def add(self, name, n=1):\n        k = _key(name)\n        self._data[k] = self._data.get(k, 0) + n\n\n"
        "    def remove(self, name, n=1):\n        k = _key(name)\n        self._data[k] = self._data.get(k, 0) - n\n\n"
        "    def count(self, name):\n        return self._data.get(_key(name), 0)\n"),
    "app/wishlist.py": _COLLECTION.format(doc="Wished-for things.", cls="Wishlist"),
    "app/tags.py": _COLLECTION.format(doc="Tag counts.", cls="Tags"),
    "app/registry.py": _COLLECTION.format(doc="Registered names.", cls="Registry"),
    "app/cli.py": (
        '"""Command line front end."""\nfrom . import money\nfrom .inventory import Inventory\n\n\n'
        "def _amount(a):\n    return int(round(float(a.lstrip('$')) * 100))\n\n\n"
        "def run(argv, out, inv=None):\n"
        '    """Run one command, appending output lines to `out`; return the exit code."""\n'
        "    inv = inv if inv is not None else Inventory()\n    cmd, *args = argv\n"
        "    if cmd == 'total':\n        out.append(money.fmt(sum(_amount(a) for a in args)))\n        return 0\n"
        "    if cmd == 'add':\n        inv.add(args[0], int(args[1]))\n        return 0\n"
        "    if cmd == 'remove':\n        inv.remove(args[0], int(args[1]))\n        return 0\n"
        "    if cmd == 'count':\n        out.append(str(inv.count(args[0])))\n        return 0\n"
        "    out.append('unknown command: ' + cmd)\n    return 2\n"),
    "tests/test_app_basics.py": (
        "import unittest\n\nfrom app import cli, money, text\nfrom app.cart import Cart\n\n\n"
        "class Test(unittest.TestCase):\n    def test_text(self):\n"
        "        self.assertEqual(text.squeeze('  a   b '), 'a b')\n"
        "        self.assertEqual(text.truncate('abcdef', 5), 'ab...')\n\n"
        "    def test_money(self):\n        self.assertEqual(money.cents('$1.50'), 150)\n"
        "        self.assertEqual(money.fmt(150), '$1.50')\n\n"
        "    def test_cart_and_cli(self):\n        c = Cart()\n        c.add('pen', 2, price=150)\n"
        "        self.assertEqual(c.total(), 300)\n        out = []\n"
        "        self.assertEqual(cli.run(['total', '$1.50', '2'], out), 0)\n"
        "        self.assertEqual(out, ['$3.50'])\n\n\nif __name__ == '__main__':\n    unittest.main()\n"),
}

_COLLECTIONS = ("cart", "inventory", "wishlist", "tags", "registry")
_KEY_FIX = ("return name.strip()", "return name.strip().lower()")
_DISCARD = ("\n    def discard(self, name):\n"
            "        return self._data.pop(_key(name), None) is not None\n")
_ROWS = "\n    def rows(self):\n        return sorted(self._data.items())\n"
_UNKNOWN = "    out.append('unknown command: ' + cmd)"


def _sub(text: str, old: str, new: str) -> str:
    if old not in text:
        raise ValueError(f"fixture edit does not apply: {old!r}")
    return text.replace(old, new, 1)


def _each(suffix=None, sub=None):
    """A reference edit applied to each of the five collection modules."""
    out = {}
    for mod in _COLLECTIONS:
        path = f"app/{mod}.py"
        out[path] = APP_ROOT[path] + suffix if suffix else _sub(APP_ROOT[path], *sub)
    return out


def _test(body: str, imports: str) -> str:
    return f"import unittest\n\n{imports}\n\n\nclass Test(unittest.TestCase):\n{body}\n\nif __name__ == '__main__':\n    unittest.main()\n"


_CLASSES_IMPORT = ("from app.cart import Cart\nfrom app.inventory import Inventory\nfrom app.registry import Registry\n"
                   "from app.tags import Tags\nfrom app.wishlist import Wishlist\n")

#: tag -> (non-test files the reference changes, {test path: held-out test source})
V2 = {
    "a1-squeeze-ref": (
        {"app/text.py": _sub(APP_ROOT["app/text.py"], "re.sub(' +', ' ', s)", "re.sub(r'\\s+', ' ', s)")},
        _test("    def test_whitespace(self):\n"
              "        self.assertEqual(squeeze('a \\t b\\n\\nc'), 'a b c')\n"
              "        self.assertEqual(squeeze('  x  '), 'x')\n        self.assertEqual(squeeze('\\t\\n'), '')\n",
              "from app.text import squeeze")),
    "a1-truncate-ref": (
        {"app/text.py": _sub(APP_ROOT["app/text.py"], "len(s) < n", "len(s) <= n")},
        _test("    def test_truncate(self):\n        self.assertEqual(truncate('abcde', 5), 'abcde')\n"
              "        self.assertEqual(truncate('abcdef', 5), 'ab...')\n        self.assertEqual(truncate('ab', 5), 'ab')\n",
              "from app.text import truncate")),
    "a1-negative-ref": (
        {"app/money.py": _sub(APP_ROOT["app/money.py"], "    return '$%d.%02d' % (c // 100, c % 100)\n",
                              "    sign = '-' if c < 0 else ''\n    c = abs(c)\n    return '%s$%d.%02d' % (sign, c // 100, c % 100)\n"),
         "app/report.py": _sub(_sub(APP_ROOT["app/report.py"], '"""Plain-text reports."""\n',
                                    '"""Plain-text reports."""\nfrom . import money\n'),
                               "    return 'Total: $%d.%02d' % (c // 100, c % 100)\n",
                               "    return 'Total: ' + money.fmt(c)\n")},
        _test("    def test_fmt(self):\n        self.assertEqual(fmt(-150), '-$1.50')\n"
              "        self.assertEqual(fmt(-5), '-$0.05')\n        self.assertEqual(fmt(0), '$0.00')\n"
              "        self.assertEqual(fmt(150), '$1.50')\n\n"
              "    def test_total_line(self):\n        self.assertEqual(total_line(-150), 'Total: -$1.50')\n"
              "        self.assertEqual(total_line(150), 'Total: $1.50')\n",
              "from app.money import fmt\nfrom app.report import total_line")),
    "a1-stock-ref": (
        {"app/inventory.py": _sub(APP_ROOT["app/inventory.py"],
                                  "        k = _key(name)\n        self._data[k] = self._data.get(k, 0) - n\n",
                                  "        k = _key(name)\n        if n > self._data.get(k, 0):\n"
                                  "            raise ValueError('insufficient stock')\n        self._data[k] -= n\n"),
         "app/cli.py": _sub(APP_ROOT["app/cli.py"], "    if cmd == 'remove':\n        inv.remove(args[0], int(args[1]))\n        return 0\n",
                            "    if cmd == 'remove':\n        try:\n            inv.remove(args[0], int(args[1]))\n"
                            "        except ValueError:\n            out.append('error: insufficient stock')\n"
                            "            return 1\n        return 0\n")},
        _test("    def test_inventory(self):\n        inv = Inventory()\n        inv.add('nut', 3)\n"
              "        with self.assertRaises(ValueError):\n            inv.remove('nut', 4)\n"
              "        self.assertEqual(inv.count('nut'), 3)\n        inv.remove('nut', 3)\n"
              "        self.assertEqual(inv.count('nut'), 0)\n\n"
              "    def test_cli(self):\n        inv = Inventory()\n        out = []\n"
              "        cli.run(['add', 'nut', '2'], out, inv)\n        self.assertEqual(cli.run(['remove', 'nut', '5'], out, inv), 1)\n"
              "        self.assertEqual(out, ['error: insufficient stock'])\n        self.assertEqual(inv.count('nut'), 2)\n",
              "from app import cli\nfrom app.inventory import Inventory")),
    "a1-names-ref": (
        _each(sub=_KEY_FIX),
        _test("    def test_case_insensitive(self):\n        for cls in (Cart, Inventory, Wishlist, Tags, Registry):\n"
              "            c = cls()\n            c.add('Apple')\n            c.add(' apple ')\n"
              "            self.assertEqual(c.count('APPLE'), 2, cls.__name__)\n", _CLASSES_IMPORT)),
    "a2-initials-ref": (
        {"app/text.py": APP_ROOT["app/text.py"] + (
            '\n\ndef initials(name):\n    """Upper-case first letters of the words of `name`."""\n'
            "    return ''.join(w[0].upper() for w in name.split())\n")},
        _test("    def test_initials(self):\n        self.assertEqual(initials('Ada Lovelace'), 'AL')\n"
              "        self.assertEqual(initials('  grace   brewster  hopper '), 'GBH')\n"
              "        self.assertEqual(initials(''), '')\n", "from app.text import initials")),
    "a2-getint-ref": (
        {"app/config.py": APP_ROOT["app/config.py"] + (
            "\n\ndef get_int(cfg, key, default=0):\n    return int(cfg[key]) if key in cfg else default\n")},
        _test("    def test_get_int(self):\n        cfg = {'a': '5'}\n        self.assertEqual(get_int(cfg, 'a'), 5)\n"
              "        self.assertEqual(get_int(cfg, 'b'), 0)\n        self.assertEqual(get_int(cfg, 'b', 7), 7)\n"
              "        with self.assertRaises(ValueError):\n            get_int({'a': 'x'}, 'a')\n",
              "from app.config import get_int")),
    "a2-tax-ref": (
        {"app/cart.py": APP_ROOT["app/cart.py"] + (
            "\n    def items(self):\n        return [(k, self._data[k], self._price[k]) for k in sorted(self._data)]\n"
            "\n    def total_with_tax(self, rate_percent):\n        t = self.total()\n        return t + t * rate_percent // 100\n"),
         "app/report.py": _sub(APP_ROOT["app/report.py"], '"""Plain-text reports."""\n',
                               '"""Plain-text reports."""\nfrom . import money\n') + (
            "\n\ndef receipt(cart, rate_percent):\n    lines = ['%s x%d %s' % (n, q, money.fmt(p * q)) for n, q, p in cart.items()]\n"
            "    lines.append(total_line(cart.total_with_tax(rate_percent)))\n    return lines\n")},
        _test("    def test_tax(self):\n        c = Cart()\n        c.add('pen', 2, price=150)\n        c.add('ink', 1, price=1000)\n"
              "        self.assertEqual(c.items(), [('ink', 1, 1000), ('pen', 2, 150)])\n"
              "        self.assertEqual(c.total_with_tax(10), 1430)\n        self.assertEqual(c.total_with_tax(0), 1300)\n"
              "        d = Cart()\n        d.add('x', 1, price=1305)\n        self.assertEqual(d.total_with_tax(10), 1435)\n\n"
              "    def test_receipt(self):\n        c = Cart()\n        c.add('pen', 2, price=150)\n        c.add('ink', 1, price=1000)\n"
              "        self.assertEqual(receipt(c, 10), ['ink x1 $10.00', 'pen x2 $3.00', 'Total: $14.30'])\n",
              "from app.cart import Cart\nfrom app.report import receipt")),
    "a2-low-ref": (
        {"app/inventory.py": APP_ROOT["app/inventory.py"] + (
            "\n    def low_stock(self, threshold):\n        return sorted(k for k, v in self._data.items() if v < threshold)\n"),
         "app/cli.py": _sub(APP_ROOT["app/cli.py"], _UNKNOWN,
                            "    if cmd == 'low':\n        out.extend(inv.low_stock(int(args[0])))\n        return 0\n" + _UNKNOWN)},
        _test("    def test_low(self):\n        inv = Inventory()\n        inv.add('a', 1)\n        inv.add('c', 3)\n        inv.add('b', 5)\n"
              "        self.assertEqual(inv.low_stock(3), ['a'])\n        self.assertEqual(inv.low_stock(4), ['a', 'c'])\n"
              "        out = []\n        self.assertEqual(cli.run(['low', '4'], out, inv), 0)\n"
              "        self.assertEqual(out, ['a', 'c'])\n", "from app import cli\nfrom app.inventory import Inventory")),
    "a2-export-ref": (
        {**_each(suffix=_ROWS),
         "app/cli.py": _sub(_sub(APP_ROOT["app/cli.py"], "def run(argv, out, inv=None):",
                                 "def run(argv, out, inv=None, stores=None):"), _UNKNOWN,
                            "    if cmd == 'export':\n        store = (stores or {}).get(args[0])\n        if store is None:\n"
                            "            out.append('unknown kind: ' + args[0])\n            return 2\n"
                            "        for name, n in store.rows():\n            out.append('%s,%d' % (name, n))\n"
                            "        return 0\n" + _UNKNOWN)},
        _test("    def test_rows_and_export(self):\n        stores = {}\n"
              "        for kind, cls in (('cart', Cart), ('inventory', Inventory), ('wishlist', Wishlist),\n"
              "                          ('tags', Tags), ('registry', Registry)):\n"
              "            c = cls()\n            c.add('b', 2)\n            c.add('a')\n"
              "            self.assertEqual(c.rows(), [('a', 1), ('b', 2)], kind)\n            stores[kind] = c\n"
              "        out = []\n        self.assertEqual(cli.run(['export', 'tags'], out, stores=stores), 0)\n"
              "        self.assertEqual(out, ['a,1', 'b,2'])\n        out = []\n"
              "        self.assertEqual(cli.run(['export', 'nope'], out, stores=stores), 2)\n"
              "        self.assertEqual(out, ['unknown kind: nope'])\n", "from app import cli\n" + _CLASSES_IMPORT)),
    "c1-leap-ref": (
        {"app/dates.py": _sub(APP_ROOT["app/dates.py"], "    return [31,",
                              "    if m == 2 and y % 4 == 0 and (y % 100 != 0 or y % 400 == 0):\n        return 29\n    return [31,")},
        _test("    def test_days(self):\n        self.assertEqual(days_in_month(2024, 2), 29)\n"
              "        self.assertEqual(days_in_month(2000, 2), 29)\n        self.assertEqual(days_in_month(1900, 2), 28)\n"
              "        self.assertEqual(days_in_month(2023, 2), 28)\n        self.assertEqual(days_in_month(2024, 1), 31)\n"
              "        self.assertEqual(days_in_month(2024, 4), 30)\n", "from app.dates import days_in_month")),
    "c1-comment-ref": (
        {"app/config.py": _sub(APP_ROOT["app/config.py"], "out[k.strip()] = v.strip()",
                               "out[k.strip()] = v.split(' #', 1)[0].strip()")},
        _test("    def test_inline_comments(self):\n"
              "        self.assertEqual(parse('a=1 # one\\nb=2\\n# c\\nurl=x#frag\\nd= # none'),\n"
              "                         {'a': '1', 'b': '2', 'url': 'x#frag', 'd': ''})\n", "from app.config import parse")),
    "c1-commas-ref": (
        {"app/money.py": _sub(APP_ROOT["app/money.py"], "text.strip().lstrip('$')", "text.strip().lstrip('$').replace(',', '')"),
         "app/cli.py": _sub(_sub(APP_ROOT["app/cli.py"], "def _amount(a):\n    return int(round(float(a.lstrip('$')) * 100))\n\n\n", ""),
                            "sum(_amount(a) for a in args)", "sum(money.cents(a) for a in args)")},
        _test("    def test_commas(self):\n        self.assertEqual(cents('$1,250.00'), 125000)\n"
              "        self.assertEqual(cents('1,000'), 100000)\n        self.assertEqual(cents('$2'), 200)\n\n"
              "    def test_cli_total(self):\n        out = []\n        self.assertEqual(cli.run(['total', '$1,250.00', '$2'], out), 0)\n"
              "        self.assertEqual(out, ['$1252.00'])\n", "from app import cli\nfrom app.money import cents")),
    "c1-pad-ref": (
        {"app/text.py": APP_ROOT["app/text.py"] + (
            "\n\ndef pad(s, width, right=False):\n    return s.rjust(width) if right else s.ljust(width)\n"),
         "app/report.py": _sub(_sub(APP_ROOT["app/report.py"], '"""Plain-text reports."""\n',
                                    '"""Plain-text reports."""\nfrom .text import pad\n'),
                               "'  '.join(str(c).ljust(w) for c, w in zip(r, widths))",
                               "'  '.join(pad(str(c), w, right=isinstance(c, int)) for c, w in zip(r, widths))")},
        _test("    def test_pad(self):\n        self.assertEqual(pad('ab', 4), 'ab  ')\n"
              "        self.assertEqual(pad('ab', 4, right=True), '  ab')\n        self.assertEqual(pad('abcdef', 4), 'abcdef')\n\n"
              "    def test_table(self):\n        self.assertEqual(table([('a', 1), ('bb', 22)]), ['a    1', 'bb  22'])\n"
              "        self.assertEqual(table([('x', 'y'), ('long', 'z')]), ['x     y', 'long  z'])\n",
              "from app.report import table\nfrom app.text import pad")),
    "c1-discard-ref": (
        _each(suffix=_DISCARD),
        _test("    def test_discard(self):\n        for cls in (Cart, Inventory, Wishlist, Tags, Registry):\n"
              "            c = cls()\n            c.add('pear', 2)\n            self.assertTrue(c.discard('pear'), cls.__name__)\n"
              "            self.assertEqual(c.count('pear'), 0)\n            self.assertFalse(c.discard('pear'))\n"
              "            self.assertFalse(c.discard('plum'))\n", _CLASSES_IMPORT)),
}
#: The test file each v2 reference adds, by tag.
V2_TEST = {tag: f"tests/test_{tag.removesuffix('-ref').replace('-', '_')}.py" for tag in V2}


def _test_file(mod: str, fn: str, body: str) -> str:
    return (f"import unittest\n\nfrom pkg.{mod} import {fn}\n\n\nclass Test(unittest.TestCase):\n"
            f"    def test_{fn}(self):\n        {body}\n\nif __name__ == '__main__':\n    unittest.main()\n")


_ENV = {
    "GIT_AUTHOR_NAME": "gbfleet bench", "GIT_AUTHOR_EMAIL": "bench@example.invalid",
    "GIT_COMMITTER_NAME": "gbfleet bench", "GIT_COMMITTER_EMAIL": "bench@example.invalid",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00+00:00", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00+00:00",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
}


def _git(repo: Path, *args: str) -> None:
    done = subprocess.run(["git", "-C", str(repo), *args], check=False, capture_output=True, text=True,
                          env={**os.environ, **_ENV})
    if done.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {done.stderr.strip()}")


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(repo: Path, message: str, tag: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    _git(repo, "tag", tag)


def build(dest: str | Path) -> Path:
    """Create the fixture repo at `dest` (which must not already hold one) and return it."""
    repo = Path(dest)
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "commit.gpgsign", "false")
    _write(repo, ".gitignore", "__pycache__/\n*.pyc\n")
    _write(repo, "pkg/__init__.py", "")
    _write(repo, "tests/__init__.py", "")
    for n, (name, sig, doc, _impl, _test) in BUILD.items():
        _write(repo, f"pkg/m{n}.py", _STUB.format(doc=doc, sig=sig))
    for n, (name, good, _bad, _clean, test) in REVIEW.items():
        _write(repo, f"pkg/r{n}.py", good)
        _write(repo, f"tests/test_r{n}.py", _test_file(f"r{n}", name, test))
    for rel, src in APP_ROOT.items():
        _write(repo, rel, src)
    _commit(repo, "fixture root", ROOT_REF)
    for n, (name, _sig, _doc, impl, test) in BUILD.items():
        _git(repo, "checkout", "-q", "--detach", ROOT_REF)
        _write(repo, f"pkg/m{n}.py", impl)
        _write(repo, f"tests/test_m{n}.py", _test_file(f"m{n}", name, test))
        _commit(repo, f"implement {name}", f"m{n}-ref")
    for tag, (files, tests) in V2.items():
        _git(repo, "checkout", "-q", "--detach", ROOT_REF)
        for rel, src in files.items():
            _write(repo, rel, src)
        _write(repo, V2_TEST[tag], tests)
        _commit(repo, f"reference for {tag.removesuffix('-ref')}", tag)
    for n, (_name, _good, bad, clean, _test) in REVIEW.items():
        for kind, src in (("defect", bad), ("clean", clean)):
            _git(repo, "checkout", "-q", "--detach", ROOT_REF)
            _write(repo, f"pkg/r{n}.py", src)
            _commit(repo, f"edit r{n} ({kind})", f"r{n}-{kind}")
    _git(repo, "checkout", "-q", "main")
    return repo
