"""Custom exceptions for cinna CLI.

Every error the CLI raises on purpose is a ``click.ClickException`` so Click
renders it (``Error: …`` on stderr) and exits non-zero. ``CinnaExit`` adds the
two things a *driver* process (Cinna Desktop spawning ``cinna`` with no TTY)
needs on top of the human message: a **stable process exit code** and a
**machine-readable error code**. The entry point in ``cinna.main`` maps any
other ``ClickException`` onto ``CinnaExit`` so the contract holds for every
command, not only the ones that raise ``CinnaExit`` directly.

Exit codes (see ``docs/features/bootstrap_onboarding``):

  0   success
  1   any other error — ``code`` says which (``needs_input``,
      ``workspace_exists``, ``mutagen_missing``, ``mutagen_mismatch``, …)
  10  setup token invalid / expired / already used (the exchange's 4xx)
  11  the exchanged token belongs to a different account than the workspace
  12  the platform could not be reached, or answered 5xx
"""

import errno
import shutil

import click

from cinna.mutagen_names import MUTAGEN_BIN_ENV, mutagen_binary, mutagen_override
from cinna.platform_compat import mutagen_missing_hint, mutagen_upgrade_hint

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_SETUP_TOKEN = 10
EXIT_ACCOUNT_MISMATCH = 11
EXIT_NETWORK = 12


class CinnaError(click.ClickException):
    """Base exception — all cinna errors are Click exceptions so they display nicely."""


class CinnaExit(CinnaError):
    """An error with a stable process exit code and a machine-readable code.

    ``exit_code`` is what the process exits with; ``code`` is the short
    snake_case identifier a driver switches on; ``detail`` (== ``message``) is
    the human text. In ``--json`` mode ``show()`` prints the final
    ``{"result": "error", "code": …, "detail": …}`` line on stdout instead of
    the ``Error: …`` line on stderr; ``extra`` fields are merged into it.
    """

    def __init__(
        self,
        exit_code: int,
        code: str,
        detail: str,
        *,
        extra: dict | None = None,
    ):
        super().__init__(detail)
        self.exit_code = exit_code
        self.code = code
        self.detail = detail
        self.extra = dict(extra or {})

    def as_json(self) -> dict:
        payload = {"result": "error", "code": self.code, "detail": self.detail}
        payload.update(self.extra)
        return payload

    def show(self, file=None) -> None:
        from cinna import console

        if console.json_mode:
            console.emit_json(self.as_json())
            return
        super().show(file=file)

    @classmethod
    def from_click(cls, exc: click.ClickException) -> "CinnaExit":
        """Wrap a plain ClickException so it carries a code + exit code."""
        if isinstance(exc, cls):
            return exc
        if isinstance(exc, click.UsageError):
            # Click's own exit code for bad invocations; keep it distinct so a
            # driver can tell "you called me wrong" from "the operation failed".
            return cls(EXIT_USAGE, "usage", exc.format_message())
        return cls(
            getattr(exc, "exit_code", EXIT_ERROR) or EXIT_ERROR,
            getattr(exc, "code", None) or "error",
            exc.format_message(),
        )


class NeedsInputError(CinnaExit):
    """A prompt was required but ``--no-input`` (or CINNA_NO_INPUT=1) is set."""

    def __init__(self, prompt: str):
        super().__init__(
            EXIT_ERROR,
            "needs_input",
            f"Input required but --no-input is set: {prompt}",
        )


class NetworkError(CinnaExit):
    """The platform could not be reached (DNS / connect / timeout / TLS)."""

    def __init__(self, target: str, exc: BaseException | str):
        super().__init__(EXIT_NETWORK, "network", f"Could not reach {target}: {exc}")


class SetupTokenError(CinnaExit):
    """The setup-token exchange was refused (invalid / expired / already used)."""

    def __init__(self, detail: str, status_code: int | None = None):
        super().__init__(
            EXIT_SETUP_TOKEN,
            "setup_token_invalid",
            f"Account setup failed: {detail}",
            extra={"http_status": status_code} if status_code else None,
        )


class AccountMismatchError(CinnaExit):
    """A refreshed token belongs to a different account than the workspace."""

    def __init__(self, detail: str):
        super().__init__(EXIT_ACCOUNT_MISMATCH, "account_mismatch", detail)


class WorkspaceExistsError(CinnaExit):
    """The target directory already holds a workspace of the requested kind."""

    def __init__(self, detail: str):
        super().__init__(EXIT_ERROR, "workspace_exists", detail)


class ConfigNotFoundError(CinnaExit):
    """No .cinna/config.json found. User needs to run setup."""

    def __init__(self):
        super().__init__(
            EXIT_ERROR,
            "not_a_workspace",
            "Not in a cinna workspace. Run the setup command from the platform UI first.",
        )


class NotConnectedError(CinnaExit):
    """The folder was disconnected, or got another agent, after the command started."""

    def __init__(self, folder, agent_name: str, reason: str):
        super().__init__(
            EXIT_ERROR,
            "not_connected",
            f"{folder} is no longer connected to {agent_name}: {reason} in the meantime. "
            "No sync was started.",
        )


class RegistryError(CinnaExit):
    """``~/.cinna/agents.json`` cannot be read or changed. Never taken as empty."""

    def __init__(self, path, reason: str):
        super().__init__(
            EXIT_ERROR,
            "registry_unreadable",
            f"The list of agents on this computer, {path}, cannot be used: {reason}\n"
            "The file was left as it is. If it is damaged, move it away and run "
            "'cinna sync push' in each agent's folder to add the agent again.",
        )


class AccountConfigNotFoundError(CinnaExit):
    """No .cinna/account.json found. User needs to run account setup."""

    def __init__(self):
        super().__init__(
            EXIT_ERROR,
            "not_an_account_workspace",
            "Not in a cinna account workspace. Run the account setup command "
            "from the platform UI (Settings → Local Development) first.",
        )


class AuthenticationError(CinnaExit):
    """CLI token rejected by the platform."""

    def __init__(self, detail: str = ""):
        msg = "Authentication failed. Your session may have expired."
        if detail:
            msg += f" ({detail})"
        msg += "\nRun the setup command again from the platform UI."
        super().__init__(EXIT_ERROR, "auth_failed", msg)


class PlatformError(CinnaExit):
    """Backend returned an unexpected error.

    5xx answers map to exit ``12`` (the platform is up but broken — from the
    driver's point of view the same as unreachable: retry later); 4xx keep
    exit ``1`` with the backend detail verbatim.
    """

    def __init__(self, status_code: int, detail: str):
        is_server_error = status_code >= 500
        super().__init__(
            EXIT_NETWORK if is_server_error else EXIT_ERROR,
            "platform_unavailable" if is_server_error else "platform_error",
            f"Platform error ({status_code}): {detail}",
            extra={"http_status": status_code},
        )
        self.status_code = status_code


class CodedRefusal(CinnaExit):
    """A platform refusal whose ``detail`` body carried a machine code.

    Most routes answer ``{"detail": "<sentence>"}``; some answer
    ``{"detail": {"code": …, "message": …}}`` instead, so a client can branch
    (the skills catalog does: ``no_environment`` and ``skill_contains_secrets``
    need different next steps, and prose cannot be switched on). This carries
    both halves through: the server's own sentence becomes the message — the
    CLI never re-words a refusal it did not author — and the server's code
    becomes the CLI's machine code, so a ``--json`` driver switches on the same
    identifier the web UI does.
    """

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        paths: list[str] | None = None,
    ):
        detail = message
        if paths:
            detail += "\n  " + "\n  ".join(paths)
        extra: dict = {"http_status": status_code}
        if paths:
            extra["paths"] = list(paths)
        super().__init__(
            EXIT_NETWORK if status_code >= 500 else EXIT_ERROR,
            code or "platform_error",
            detail,
            extra=extra,
        )
        self.status_code = status_code
        self.paths = list(paths or [])


class ComponentRefusal(CinnaExit):
    """A dashboard-component route refused: ``{"error": {code, message, …}}``.

    cinna-core's agent-component and tile routes answer every refusal with
    that body (not ``detail``). The server's sentence is kept as the message
    and its code as the machine code; ``retry_after_s`` and ``field`` ride
    along for the caller (``cinna dashboards`` adds its remedy on top).

    Exit codes: ``invalid_input`` is a usage error (2) — the caller passed a
    value the component refuses; ``env_unavailable`` is the platform's
    "try again" (12); every other code is an ordinary failure (1), including
    ``call_failed`` (502): that is the agent's own script failing, not the
    platform being down.
    """

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        retry_after_s: int | None = None,
        field: str | None = None,
    ):
        if code == "invalid_input":
            exit_code = EXIT_USAGE
        elif code == "env_unavailable":
            exit_code = EXIT_NETWORK
        else:
            exit_code = EXIT_ERROR
        extra: dict = {"http_status": status_code}
        if retry_after_s is not None:
            extra["retry_after_s"] = retry_after_s
        if field:
            extra["field"] = field
        super().__init__(exit_code, code or "platform_error", message, extra=extra)
        self.status_code = status_code
        self.sentence = message
        self.retry_after_s = retry_after_s
        self.field = field

    def with_remedy(self, remedy: str) -> "ComponentRefusal":
        """The same refusal with the CLI's next step on a line of its own."""
        if remedy:
            self.detail = f"{self.sentence}\n{remedy}"
            # ClickException renders ``self.message``; keep both in step.
            self.message = self.detail
        return self


class MutagenNotFoundError(CinnaExit):
    """Mutagen is not installed or not on PATH, or ``CINNA_MUTAGEN_BIN`` is wrong."""

    def __init__(self, required_version: str | None = None):
        override = mutagen_override()
        if override:
            msg = f"{MUTAGEN_BIN_ENV} does not point to a working Mutagen: {override}"
            hint = (
                "Set it to the full path of the mutagen program, or remove it to use "
                "the mutagen on PATH."
            )
        else:
            msg = "Mutagen is required but was not found on PATH."
            hint = mutagen_missing_hint(required_version)
        if required_version:
            msg += f" (required version: {required_version})"
        msg += f"\n{hint}"
        super().__init__(
            EXIT_ERROR,
            "mutagen_missing",
            msg,
            extra={"required_version": required_version} if required_version else None,
        )


def mutagen_start_error(exc: OSError) -> Exception:
    """What to raise or show when starting ``mutagen_binary()`` gave ``exc``:
    ``MutagenNotFoundError`` when there is no such program, or ``CINNA_MUTAGEN_BIN``
    names a file that can't run here, else ``exc`` itself (a missing working folder,
    for one, gives the same ``FileNotFoundError``)."""
    program = mutagen_binary()
    if shutil.which(program) is None:
        return MutagenNotFoundError()
    # The second and third: made for another processor (Windows, macOS).
    cannot_run = exc.errno in (errno.ENOEXEC, errno.EINVAL, getattr(errno, "EBADARCH", 86))
    if mutagen_override() and exc.filename in (None, program):
        # A script whose interpreter is missing: "not found", with the script's name.
        no_interpreter = isinstance(exc, FileNotFoundError) and exc.filename == program
        if cannot_run or no_interpreter or isinstance(exc, PermissionError):
            return MutagenNotFoundError()
    return exc


class MutagenVersionMismatchError(CinnaExit):
    """Installed Mutagen version does not match what the platform requires."""

    def __init__(self, installed: str, required: str):
        super().__init__(
            EXIT_ERROR,
            "mutagen_mismatch",
            f"Mutagen version mismatch: installed {installed}, platform requires {required}.\n"
            + mutagen_upgrade_hint(required),
            extra={"installed_version": installed, "required_version": required},
        )


class CapabilityKindsUnsupportedError(CinnaExit):
    """An older core refused kinds it does not know (knowledge, agent) with a 422.

    Not retried without them: the user asked for those kinds.
    """

    def __init__(self, kinds: list[str]):
        super().__init__(
            EXIT_ERROR,
            "capability_kinds_unsupported",
            f"This server does not support kinds {', '.join(kinds)}; "
            "supported here: plugin, skill, mcp",
            extra={"http_status": 422, "kinds": list(kinds)},
        )


class CapabilitySearchUnsupportedError(CinnaExit):
    """The platform has no capability-search route (a core older than it).

    Both search paths answer 404 on such a server: the agent route does not
    exist, and the api-proxy mirrors the inner route's 404. One sentence for
    both, so a driver switches on one code whichever workspace it ran in.
    """

    def __init__(self):
        super().__init__(
            EXIT_ERROR,
            "capability_search_unsupported",
            "This server doesn't support capability search yet. "
            "Update cinna-core, or browse addons in the web app.",
            extra={"http_status": 404},
        )
