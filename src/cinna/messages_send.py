"""The mcp-proxy's ``messages_send`` tool: a local coding agent prepares a message.

Nothing is sent from here. A call creates a *draft* on the platform through the
CLI's dedicated draft routes, and the user approves, edits or declines it on
the web, desktop or mobile. The tool answers at once:
``{"status": "pending", "draft_id", "message"}`` or
``{"status": "failed", "message"}`` — never an MCP error, so the model reads the
sentence instead of retrying.

* Offered only when the platform's discovery document says ``messages >= 2``.
* Name, description and input schema come from the kit's
  ``messages.schema.json`` (a copy of kit 1.44.0 ships in ``cinna/protocols``);
  ``reply_to`` is never offered here: no chat in a CLI workspace has an opened
  message.
* Account workspace → ``POST /api/v1/cli/account/messages/drafts`` (account
  token); agent workspace → ``POST /api/v1/cli/agents/{id}/messages/drafts``
  (the agent's CLI token). Multipart: ``payload`` JSON ``{to, title, summary,
  body}`` plus one ``files`` part per file, named by its path.
* Files are checked here before anything is read, with core's rules (core
  checks again): inside the workspace, no symlinks or folders, no secrets,
  ``credentials/``, ``.git``, ``.claude``, ``node_modules`` or ``.cinna``
  (case-insensitive), ``app-data/`` only under ``app-data/storage/``, at most
  20 files, 25 MiB each, 50 MiB in total.

Message content is never logged: the log names the tool, counts and outcome.
"""

from __future__ import annotations

import contextlib
import importlib.resources
import json
import logging
import mimetypes
import os
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import httpx

from cinna.cli_version import DISCOVERY_PATH, platform_origin

logger = logging.getLogger("cinna.messages_send")

SEND_TOOL = "messages_send"
#: The discovery level that brings CLI drafts.
MESSAGES_LEVEL = 2
#: Kit version of the bundled ``messages.schema.json``.
SCHEMA_KIT_VERSION = "1.44.0"

ACCOUNT_DRAFTS_PATH = "/api/v1/cli/account/messages/drafts"
AGENT_DRAFTS_PATH = "/api/v1/cli/agents/{agent_id}/messages/drafts"

MAX_FILES = 20
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_TOTAL_BYTES = 50 * 1024 * 1024
MAX_TITLE = 200
MAX_SUMMARY = 500
MAX_TO = 320
MAX_BODY_BYTES = 200 * 1024
MAX_PATH_LENGTH = 1024

_DISCOVERY_TIMEOUT = httpx.Timeout(5.0, connect=3.0)
# Core reads every file before answering; the same budget as artifact uploads.
_POST_TIMEOUT = httpx.Timeout(300.0, connect=10.0)

NOTHING_SENT = "Nothing was sent."

# Core's file rules (``artifact_ingest.excluded_prefix`` with the message
# send's ``ALLOWED_PREFIXES``), casefolded. ``.cinna`` is the CLI's own: it
# holds the workspace's tokens.
_EXCLUDED_ANY_SEGMENT = frozenset({".git", ".claude", ".cinna"})
_EXCLUDED_DIR_SEGMENTS = frozenset({"credentials", "app-data", "node_modules"})
_EXCLUDED_FILE_NAMES = frozenset({".ds_store"})
_EXCLUDED_SUFFIXES = (".pem", ".key")
_ALLOWED_PREFIXES = ("app-data/storage/",)

# Sentences for the bare codes core puts in ``detail``.
_REFUSALS = {
    "not_owner_run": (
        "Only the owner's own work can prepare messages, and this workspace's token "
        f"isn't allowed to. {NOTHING_SENT}"
    ),
    "building_mode": f"Messages can't be prepared in building mode. {NOTHING_SENT}",
    "recipient_self": (
        f"The user can't send a message to themself; ask who it is for. {NOTHING_SENT}"
    ),
    "recipient_unavailable": (
        f"That person can't receive messages; ask the user whom to send it to. {NOTHING_SENT}"
    ),
    "recipient_required": (
        f"The message needs a recipient; ask the user whom to send it to. {NOTHING_SENT}"
    ),
    "too_many_drafts": (
        "Too many messages are waiting for the user's approval; ask them to send or "
        f"decline some first. {NOTHING_SENT}"
    ),
}


# ── Schema ─────────────────────────────────────────────────────────────────


def load_tool_spec() -> dict[str, Any]:
    """``{"description", "inputSchema"}`` of ``messages_send`` from the bundled kit schema."""
    raw = (
        importlib.resources.files("cinna.protocols")
        .joinpath("messages.schema.json")
        .read_text(encoding="utf-8")
    )
    tool = json.loads(raw)["tools"][SEND_TOOL]
    return {"description": tool["description"], "inputSchema": tool["inputSchema"]}


# ── Discovery ──────────────────────────────────────────────────────────────


def fetch_messages_level(platform_url: str) -> int | None:
    """The platform's ``messages`` discovery level; ``None`` when it can't be read.

    0 when the document answers without the key (an older core).
    """
    url = f"{platform_origin(platform_url)}{DISCOVERY_PATH}"
    try:
        response = httpx.get(url, timeout=_DISCOVERY_TIMEOUT, follow_redirects=True)
    except Exception as exc:  # noqa: BLE001 — the tool is simply not offered
        logger.debug("messages discovery failed (%s): %s", url, exc)
        return None
    if response.status_code != 200:
        logger.debug("messages discovery %s answered %s", url, response.status_code)
        return None
    try:
        value = response.json().get("messages", 0)
    except Exception:  # noqa: BLE001
        return None
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


class MessagesAvailability:
    """Whether to offer ``messages_send``; a readable discovery answer is kept per process."""

    def __init__(self, platform_url: str, fetch: Callable[[str], int | None] | None = None):
        self._platform_url = platform_url
        self._fetch = fetch
        self._level: int | None = None

    def available(self) -> bool:
        if self._level is None:
            fetch = self._fetch or fetch_messages_level
            self._level = fetch(self._platform_url)
        return self._level is not None and self._level >= MESSAGES_LEVEL


# ── Results ────────────────────────────────────────────────────────────────


def result_json(status: str, message: str, draft_id: str | None = None) -> str:
    body: dict[str, Any] = {"status": status, "message": message}
    if draft_id:
        body["draft_id"] = draft_id
    return json.dumps(body, ensure_ascii=False)


def failed(message: str) -> str:
    return result_json("failed", message)


class Refused(Exception):
    """A call refused before anything reached the platform; ``str`` is the sentence."""


# ── Input ──────────────────────────────────────────────────────────────────


def _text(arguments: dict, key: str, *, required_nonempty: bool) -> str:
    value = arguments.get(key)
    if value is None:
        if required_nonempty:
            raise Refused(f"`{key}` is required. {NOTHING_SENT}")
        value = ""
    if not isinstance(value, str):
        raise Refused(f"`{key}` must be text. {NOTHING_SENT}")
    if required_nonempty and not value.strip():
        raise Refused(f"`{key}` is required. {NOTHING_SENT}")
    return value


def message_payload(arguments: dict) -> dict[str, str]:
    """``{to, title, summary, body}`` checked against the schema's limits."""
    unknown = sorted(set(arguments) - {"to", "title", "summary", "body", "files"})
    if unknown:
        raise Refused(f"Unknown argument(s): {', '.join(unknown)}. {NOTHING_SENT}")
    to = _text(arguments, "to", required_nonempty=True).strip()
    title = _text(arguments, "title", required_nonempty=True)
    summary = _text(arguments, "summary", required_nonempty=True)
    body = _text(arguments, "body", required_nonempty=False)
    if len(to) > MAX_TO:
        raise Refused(f"`to` names one person: at most {MAX_TO} characters. {NOTHING_SENT}")
    if len(title) > MAX_TITLE:
        raise Refused(f"The title is longer than {MAX_TITLE} characters; shorten it. {NOTHING_SENT}")
    if len(summary) > MAX_SUMMARY:
        raise Refused(
            f"The summary is longer than {MAX_SUMMARY} characters; shorten it. {NOTHING_SENT}"
        )
    if len(body.encode("utf-8")) > MAX_BODY_BYTES:
        raise Refused(
            "The body is larger than 200 KB; write a brief, and attach long material as a "
            f"file. {NOTHING_SENT}"
        )
    return {"to": to, "title": title, "summary": summary, "body": body}


# ── Files ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Attachment:
    name: str  # what the recipient sees: the path, ``/``-separated
    path: Path  # the local file
    size: int


def excluded_record(name: str) -> str | None:
    """The refused part of ``name`` (``<folder>/`` or the path), or None to allow it."""
    folded = name.lower()
    for prefix in _ALLOWED_PREFIXES:
        if folded.startswith(prefix) and len(name) > len(prefix):
            rest = excluded_record(name[len(prefix):])
            return None if rest is None else name[: len(prefix)] + rest
    segments = name.split("/")
    last = len(segments) - 1
    for i, raw in enumerate(segments):
        segment = raw.casefold()
        is_final = i == last
        if (
            segment in _EXCLUDED_ANY_SEGMENT
            or segment.startswith(".env")
            or (not is_final and segment in _EXCLUDED_DIR_SEGMENTS)
        ):
            return name if is_final else "/".join(segments[: i + 1]) + "/"
    leaf = segments[-1].casefold()
    if leaf in _EXCLUDED_FILE_NAMES or leaf.endswith(_EXCLUDED_SUFFIXES):
        return name
    return None


def _clean_relative(raw: Any) -> str:
    """A ``/``-separated relative path, or :class:`Refused`."""
    if not isinstance(raw, str) or not raw.strip():
        raise Refused(f"Each file must be a path. {NOTHING_SENT}")
    path = unicodedata.normalize("NFC", raw.strip())
    if "\\" in path:
        raise Refused(f"Use / in file paths: {path!r}. {NOTHING_SENT}")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in path):
        raise Refused(f"A file path contains a control character. {NOTHING_SENT}")
    while path.startswith("./"):
        path = path[2:]
    path = path.rstrip("/")
    if len(path) > MAX_PATH_LENGTH:
        raise Refused(f"A file path is longer than {MAX_PATH_LENGTH} characters. {NOTHING_SENT}")
    for segment in path.split("/"):
        if segment in ("", ".", ".."):
            raise Refused(f"{raw!r} is not a path inside your workspace. {NOTHING_SENT}")
    return path


def _first_symlink(base: Path, relative: str) -> str | None:
    """The first component of ``base/relative`` that is a symlink, as a relative path."""
    current = base
    parts = relative.split("/")
    for i, part in enumerate(parts):
        current = current / part
        if current.is_symlink():
            return "/".join(parts[: i + 1])
    return None


def resolve_files(
    files: Any, root: Path, *, files_dir: str | None = None
) -> list[Attachment]:
    """Check the tool's ``files`` and return what to upload; :class:`Refused` otherwise.

    ``root`` is the workspace the proxy serves. ``files_dir`` (an agent
    workspace's ``workspace``) is the folder synced with the container: paths
    may be given relative to the root or to it, and names drop it, so a file
    reads the same as in the cloud (``app-data/storage/…``).
    """
    if files is None:
        return []
    if not isinstance(files, list):
        raise Refused(f"`files` must be a list of paths. {NOTHING_SENT}")
    if len(files) > MAX_FILES:
        raise Refused(f"At most {MAX_FILES} files can be attached. {NOTHING_SENT}")
    root_resolved = root.resolve()
    attachments: list[Attachment] = []
    seen: dict[str, str] = {}
    total = 0
    for raw in files:
        if isinstance(raw, str) and os.path.isabs(raw.strip()):
            absolute = Path(raw.strip())
            try:
                raw = absolute.relative_to(root).as_posix()
            except ValueError:
                try:
                    raw = absolute.resolve().relative_to(root_resolved).as_posix()
                except ValueError:
                    raise Refused(
                        f"{raw.strip()} is outside your workspace; attach files from inside it. "
                        f"{NOTHING_SENT}"
                    ) from None
        relative = _clean_relative(raw)
        if (
            files_dir
            and not (root / relative).exists()
            and not (root / relative).is_symlink()
            and ((root / files_dir / relative).exists() or (root / files_dir / relative).is_symlink())
        ):
            relative = f"{files_dir}/{relative}"
        name = relative
        if files_dir and relative.lower().startswith(files_dir.lower() + "/"):
            name = relative[len(files_dir) + 1:]
        record = excluded_record(name)
        if record is not None:
            raise Refused(
                f"{record} can't be attached: secrets, credentials/, .git, .claude, .cinna, "
                "node_modules and app-data/ outside app-data/storage/ never leave the workspace. "
                f"{NOTHING_SENT}"
            )
        link = _first_symlink(root, relative)
        if link is not None:
            raise Refused(f"{link} is a symlink; attach the file itself. {NOTHING_SENT}")
        path = root / relative
        if not path.exists():
            raise Refused(f"{relative} doesn't exist. {NOTHING_SENT}")
        if path.is_dir():
            raise Refused(f"{relative} is a folder; attach files, not folders. {NOTHING_SENT}")
        if not path.is_file():
            raise Refused(f"{relative} is not a regular file. {NOTHING_SENT}")
        try:
            path.resolve().relative_to(root_resolved)
        except ValueError:
            raise Refused(f"{relative} is outside your workspace. {NOTHING_SENT}") from None
        key = name.casefold()
        if key in seen:
            raise Refused(f"{seen[key]} is attached twice. {NOTHING_SENT}")
        seen[key] = relative
        size = path.stat().st_size
        if size > MAX_FILE_BYTES:
            raise Refused(f"{relative} is larger than 25 MiB. {NOTHING_SENT}")
        total += size
        if total > MAX_TOTAL_BYTES:
            raise Refused(f"The files add up to more than 50 MiB. {NOTHING_SENT}")
        attachments.append(Attachment(name=name, path=path, size=size))
    # Possible on a case-sensitive disk (``Foo`` and ``foo/x``); core refuses it.
    for key, relative in seen.items():
        parts = key.split("/")
        for i in range(1, len(parts)):
            parent = seen.get("/".join(parts[:i]))
            if parent is not None:
                raise Refused(
                    f"{relative} is nested under {parent}, a file of the same name. {NOTHING_SENT}"
                )
    return attachments


# ── Platform ───────────────────────────────────────────────────────────────


def _validation_sentence(detail: list) -> str:
    """FastAPI's 422 list as ``field: problem``; core never echoes the input."""
    parts = []
    for item in detail:
        if not isinstance(item, dict):
            continue
        loc = [str(p) for p in item.get("loc", ()) if p not in ("body",)]
        parts.append(f"{'.'.join(loc) or 'request'}: {item.get('msg', 'invalid')}")
    return "; ".join(parts) or "The message was refused as invalid"


def refusal_sentence(response: httpx.Response) -> str:
    """The sentence the agent acts on for an error response."""
    try:
        detail = response.json().get("detail")
    except Exception:  # noqa: BLE001 — a proxy's HTML page, an empty body
        detail = None
    status = response.status_code
    if isinstance(detail, str) and detail in _REFUSALS:
        return _REFUSALS[detail]
    if status == 401:
        return (
            "This workspace's Cinna sign-in was rejected; ask the user to run "
            f"`cinna account status` or sign in again. {NOTHING_SENT}"
        )
    if status in (404, 405) and (detail in (None, "Not Found", "Method Not Allowed")):
        return (
            "This Cinna server can't prepare messages from the CLI; the user can send it from "
            f"the web or desktop app. {NOTHING_SENT}"
        )
    if status == 413:
        text = detail.strip() if isinstance(detail, str) and detail.strip() else (
            "The files are too large to attach"
        )
        return f"{text.rstrip('.')}. {NOTHING_SENT}"
    if isinstance(detail, list):
        detail = _validation_sentence(detail)
    if not isinstance(detail, str) or not detail.strip():
        detail = f"The Cinna server answered HTTP {status}"
    return f"{detail.strip().rstrip('.')}. {NOTHING_SENT}"


def post_draft(
    client: httpx.Client, path: str, payload: dict[str, str], attachments: list[Attachment]
) -> str:
    """POST the draft; the tool's result JSON."""
    with contextlib.ExitStack() as stack:
        # The payload rides as a part without a filename, so the request is
        # multipart even without files (a plain form would be urlencoded).
        parts: list = [
            ("payload", (None, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json"))
        ]
        for item in attachments:
            mime = mimetypes.guess_type(item.name)[0] or "application/octet-stream"
            parts.append(("files", (item.name, stack.enter_context(open(item.path, "rb")), mime)))
        try:
            response = client.post(
                path,
                files=parts,
                timeout=_POST_TIMEOUT,
            )
        except httpx.TimeoutException:
            logger.warning("%s: the platform did not answer in time", SEND_TOOL)
            return failed(
                "The request timed out; the message may have been prepared for the user to "
                "approve anyway. Nothing has been sent. Don't call messages_send again for this "
                "message; tell the user to check their messages to approve."
            )
        except httpx.RequestError as exc:
            logger.warning("%s: could not reach the platform: %s", SEND_TOOL, type(exc).__name__)
            return failed(f"Could not reach the Cinna server. {NOTHING_SENT}")
    if response.status_code in (200, 201):
        try:
            data = response.json()
            draft_id = str(data["draft_id"])
            message = str(data["message"])
        except Exception:  # noqa: BLE001
            logger.warning("%s: HTTP %s without a draft", SEND_TOOL, response.status_code)
            return failed(f"The Cinna server gave an unexpected answer. {NOTHING_SENT}")
        logger.info("%s: draft %s pending", SEND_TOOL, draft_id)
        return result_json("pending", message, draft_id)
    # Bodies are not logged: a 422 lists the message's own fields.
    logger.warning("%s: refused, HTTP %s", SEND_TOOL, response.status_code)
    return failed(refusal_sentence(response))


def send(
    arguments: dict | None,
    *,
    root: Path,
    client_factory: Callable[[], httpx.Client],
    path: str,
    files_dir: str | None = None,
) -> str:
    """Run one ``messages_send`` call; always the result JSON."""
    arguments = arguments or {}
    try:
        payload = message_payload(arguments)
        attachments = resolve_files(arguments.get("files"), root, files_dir=files_dir)
    except Refused as exc:
        logger.info("%s: refused before posting", SEND_TOOL)
        return failed(str(exc))
    except OSError as exc:
        logger.warning("%s: could not read a file: %s", SEND_TOOL, type(exc).__name__)
        return failed(f"A file could not be read. {NOTHING_SENT}")
    logger.info(
        "%s: posting a draft with %d file(s), %d bytes",
        SEND_TOOL, len(attachments), sum(a.size for a in attachments),
    )
    try:
        with client_factory() as client:
            return post_draft(client, path, payload, attachments)
    except OSError as exc:
        logger.warning("%s: could not read a file: %s", SEND_TOOL, type(exc).__name__)
        return failed(f"A file could not be read. {NOTHING_SENT}")
    except Exception:  # noqa: BLE001 — the tool never answers with an MCP error
        logger.exception("%s: unexpected failure", SEND_TOOL)
        return failed(f"Something went wrong while preparing the message. {NOTHING_SENT}")
