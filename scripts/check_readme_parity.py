"""Check that README.md and README_cn.md stay strictly aligned.

Both files are edited together, so a missing section, table row, list item or code
block in one language is a documentation bug. Headings and prose may differ in
language, but the order and shape of the blocks must match, every fenced block must
have the same number of lines and run the same commands, and every table must have
the same number of rows and columns.

Run it from the repository root: ``python3 scripts/check_readme_parity.py``.
"""

import pathlib
import re
import sys

PAIRS = (("README.md", "README_cn.md"),)

HEADING = re.compile(r"^(#{1,6})\s")
FENCE = re.compile(r"^```")
TABLE_ROW = re.compile(r"^\|")
BULLET = re.compile(r"^([ \t]*)[-*+]\s")
QUOTE = re.compile(r"^>")
BACK_TO_TOP = re.compile(r'^<div\s+align="right"')
PLACEHOLDER = re.compile(r"<[^<>]*>")
# Quoted placeholders may contain '<' or '>' themselves (e.g. ">= 32 chars").
QUOTED_PLACEHOLDER = re.compile(r"'<[^']*>'")
TRAILING_COMMENT = re.compile(r"\s{2,}#.*$")


class Drift(Exception):
    """A structural difference that makes the two files unmaintainable."""


def normalise_code(lines):
    """Compare commands, not translations: drop comments and placeholder text."""
    normalised = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("#"):
            normalised.append("#")
            continue
        command = QUOTED_PLACEHOLDER.sub("'<>'", stripped)
        normalised.append(PLACEHOLDER.sub("<>", TRAILING_COMMENT.sub("", command)))
    return normalised


def parse_blocks(text):
    """Reduce the document to an ordered list of blocks.

    Each block is ``(kind, payload, section)``; ``payload`` carries what has to
    match: a heading level, a code block's normalised lines, a table's rows and
    columns, or a list/blockquote size.
    """
    blocks = []
    lines = text.splitlines()
    index = 0
    section = ""
    while index < len(lines):
        line = lines[index]
        heading = HEADING.match(line)
        if heading:
            section = line.strip()
            blocks.append(("heading", len(heading.group(1)), section))
            index += 1
        elif FENCE.match(line):
            body = []
            index += 1
            while index < len(lines) and not FENCE.match(lines[index]):
                body.append(lines[index])
                index += 1
            if index >= len(lines):
                raise Drift("unclosed code fence in section {!r}".format(section))
            blocks.append(("code", (len(body), normalise_code(body)), section))
            index += 1
        elif BACK_TO_TOP.match(line):
            while index < len(lines) and "</div>" not in lines[index]:
                index += 1
            blocks.append(("back_to_top", None, section))
            index += 1
        elif TABLE_ROW.match(line):
            rows = 0
            columns = 0
            while index < len(lines) and TABLE_ROW.match(lines[index]):
                if rows == 0:
                    columns = len(lines[index].split("|")) - 2
                rows += 1
                index += 1
            blocks.append(("table", (rows, columns), section))
        elif BULLET.match(line):
            items = []
            while index < len(lines) and BULLET.match(lines[index]):
                items.append(len(BULLET.match(lines[index]).group(1)))
                index += 1
                # A wrapped list item continues on indented, marker-less lines.
                while (index < len(lines) and lines[index][:1] in (" ", "\t")
                       and lines[index].strip() and not BULLET.match(lines[index])):
                    index += 1
            blocks.append(("list", tuple(items), section))
        elif QUOTE.match(line):
            paragraphs = 0
            while index < len(lines) and QUOTE.match(lines[index]):
                if not paragraphs or not lines[index][1:].strip():
                    paragraphs += 1
                index += 1
            blocks.append(("quote", paragraphs, section))
        elif not line.strip():
            index += 1
        else:
            while (index < len(lines) and lines[index].strip()
                   and not HEADING.match(lines[index]) and not FENCE.match(lines[index])
                   and not TABLE_ROW.match(lines[index])
                   and not BULLET.match(lines[index]) and not QUOTE.match(lines[index])
                   and not BACK_TO_TOP.match(lines[index])):
                index += 1
            blocks.append(("prose", None, section))
    return blocks


def describe(block):
    kind, payload, _ = block
    if kind == "heading":
        return "heading level {}".format(payload)
    if kind == "code":
        return "code block of {} lines".format(payload[0])
    if kind == "table":
        return "table of {} rows x {} columns".format(payload[0], payload[1])
    if kind == "list":
        return "list of {} items".format(len(payload))
    if kind == "quote":
        return "blockquote of {} paragraphs".format(payload)
    return kind.replace("_", " ")


def compare(english, chinese, left_name, right_name):
    left = parse_blocks(english)
    right = parse_blocks(chinese)
    failures = []
    if len(left) != len(right):
        failures.append("{} has {} blocks, {} has {}".format(
            left_name, len(left), right_name, len(right)))
    for number, (a, b) in enumerate(zip(left, right)):
        where = "block {} in {!r}".format(number + 1, a[2])
        if a[0] != b[0]:
            failures.append("{}: expected {}, found {}".format(where, describe(a), describe(b)))
            continue
        if a[1] == b[1]:
            continue
        if a[0] == "heading":
            failures.append("{}: {} vs {}".format(where, describe(a), describe(b)))
            continue
        if a[0] == "code":
            failures.append("{}: {} in {}, {} in {}; commands differ".format(
                where, describe(a), left_name, describe(b), right_name))
            for before, after in zip(a[1][1], b[1][1]):
                if before != after:
                    failures.append("    {!r} != {!r}".format(before, after))
            continue
        failures.append("{}: {} vs {}".format(where, describe(a), describe(b)))
    return failures


def count_images(text):
    return text.count("![")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    root = pathlib.Path(argv[0] if argv else ".")
    failures = []
    for english, chinese in PAIRS:
        left = (root / english).read_text(encoding="utf-8")
        right = (root / chinese).read_text(encoding="utf-8")
        try:
            failures.extend("{}: {}".format(english, failure)
                            for failure in compare(left, right, english, chinese))
        except Drift as exc:
            failures.append("{}: {}".format(english, exc))
        if count_images(left) != count_images(right):
            failures.append("{}: {} has {} images, {} has {}".format(
                english, english, count_images(left), chinese, count_images(right)))
    if failures:
        for line in failures:
            print("error: documentation drift: {}".format(line), file=sys.stderr)
        return 1
    print("README.md and README_cn.md are structurally aligned")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
