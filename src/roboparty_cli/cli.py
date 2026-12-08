"""Console entry point for roboparty."""

from __future__ import annotations

import sys

from .commands import build_parser, dispatch_args, parse_command
from .config import Config
from .errors import CliError


def _run_tui(config):
    from .tui import run
    return run(config)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    try:
        if not argv:
            return _run_tui(Config.from_args(parser.parse_args([])))
        args = parse_command(parser, argv)
        config = Config.from_args(args)
        if not getattr(args, "command", None):
            return _run_tui(config)
        return dispatch_args(config, args)
    except CliError as exc:
        print("error: {}".format(exc), file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130
    except (ValueError, OSError) as exc:
        print("error: {}".format(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
