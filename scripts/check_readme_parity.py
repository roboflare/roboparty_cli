"""Check that README.md and README_cn.md stay structurally aligned.

Both files are edited together, so a missing section, table row or code fence in
one language is a documentation bug. Headings and prose may differ in language;
only the structure is compared.
"""

import pathlib
import re
import sys

PAIRS = (("README.md", "README_cn.md"),)

PATTERNS = {
    "h2": re.compile(r"^## "),
    "h3": re.compile(r"^### "),
    "fence": re.compile(r"^```"),
    "table": re.compile(r"^\|"),
    "bullet": re.compile(r"^- "),
    "back_to_top": re.compile(r'^<div align="right">'),
}


def profile(text):
    return {
        name: sum(1 for line in text.splitlines() if pattern.match(line))
        for name, pattern in PATTERNS.items()
    }


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    root = pathlib.Path(argv[0] if argv else ".")
    failures = []
    for english, chinese in PAIRS:
        left = profile((root / english).read_text(encoding="utf-8"))
        right = profile((root / chinese).read_text(encoding="utf-8"))
        for name in PATTERNS:
            if left[name] != right[name]:
                failures.append("{}: {} has {}, {} has {}".format(
                    name, english, left[name], chinese, right[name]))
    if failures:
        for line in failures:
            print("error: documentation drift: {}".format(line), file=sys.stderr)
        return 1
    print("README.md and README_cn.md are structurally aligned")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
