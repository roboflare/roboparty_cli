"""Extract and validate the release notes from the top debian/changelog entry.

`bump_version.sh` writes a placeholder bullet ("Bump version to ..."), so the
release workflow refuses to publish until the entry describes the release.
"""

import argparse
import pathlib
import re
import sys

BOILERPLATE = re.compile(r"^\s*\*\s+Bump version to\b")
HEADER = "\n\nroboparty-cli ("


def first_entry(text):
    """The top changelog entry, without the following releases."""
    return text.split(HEADER, 1)[0]


def release_notes(text):
    """The bullets of the top entry, without header or signature."""
    lines = [line for line in first_entry(text).splitlines()
             if not line.startswith(" -- ")]
    return "\n".join(lines[2:]).rstrip() + "\n"


def has_real_notes(text):
    bullets = [line for line in release_notes(text).splitlines()
               if line.strip().startswith("*")]
    return any(not BOILERPLATE.match(line) for line in bullets)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="release_notes",
        description="Print or check the release notes from debian/changelog.",
    )
    parser.add_argument("--changelog", default="debian/changelog")
    parser.add_argument("--output", help="write the notes to this file instead of stdout")
    parser.add_argument("--check", action="store_true",
                        help="fail when the top entry is still the version-bump placeholder")
    args = parser.parse_args(argv)

    text = pathlib.Path(args.changelog).read_text(encoding="utf-8")
    if args.check:
        if not has_real_notes(text):
            print("error: the top debian/changelog entry has no release notes",
                  file=sys.stderr)
            return 1
        return 0
    body = release_notes(text)
    if args.output:
        pathlib.Path(args.output).write_text(body, encoding="utf-8")
    else:
        sys.stdout.write(body)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
