"""Error types and process exit codes used by the CLI and TUI."""

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_AUTH = 3
EXIT_LEASE = 4
EXIT_STOPPED = 5
EXIT_TRANSPORT = 6
EXIT_PROTO = 7
EXIT_BOARD = 8


class CliError(Exception):
    """Base error carrying a process exit code."""

    exit_code = 1


class UsageError(CliError):
    exit_code = EXIT_USAGE


class AuthError(CliError):
    exit_code = EXIT_AUTH


class LeaseError(CliError):
    exit_code = EXIT_LEASE


class StoppedError(LeaseError):
    exit_code = EXIT_STOPPED


class TransportError(CliError):
    exit_code = EXIT_TRANSPORT


class ProtoDependencyError(CliError):
    exit_code = EXIT_PROTO


class BoardSdkError(CliError):
    exit_code = EXIT_BOARD


SERVER_ERRORS = {
    "CONTROL_BUSY": LeaseError,
    "CONTROL_STOPPED": StoppedError,
    "LEASE_REQUIRED": LeaseError,
    "INVALID_TOKEN": AuthError,
    "UNAUTHORIZED": AuthError,
    "AUTH_FAILED": AuthError,
    # Pairing grants read+control only, so an admin-only command such as
    # `reset` fails with FORBIDDEN; that is an authorization failure, not a
    # transport one.
    "FORBIDDEN": AuthError,
}


def server_error(code, message):
    """Build the appropriate Python error for a server error code."""
    code = str(code or "SERVER_ERROR")
    cls = SERVER_ERRORS.get(code, TransportError)
    return cls("{}: {}".format(code, message))
