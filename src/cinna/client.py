"""HTTP client for platform API. All backend communication goes through here."""

import json
import logging
from typing import Iterator
from urllib.parse import quote

import httpx

from cinna.config import CinnaConfig
from cinna.auth import get_auth_headers
from cinna.errors import EXIT_ERROR, AuthenticationError, CinnaExit, CodedRefusal, PlatformError

logger = logging.getLogger("cinna.client")

DEFAULT_TIMEOUT = httpx.Timeout(30.0, connect=10.0)
DOWNLOAD_TIMEOUT = httpx.Timeout(300.0, connect=10.0)
# A file route may first wake the environment (120 s), then wait 600 s for its data.
FILES_TIMEOUT = httpx.Timeout(780.0, connect=10.0)
# Exec streams can be long-running — disable read timeout so idle output doesn't abort.
EXEC_STREAM_TIMEOUT = httpx.Timeout(None, connect=10.0)

# Marker header the account api-proxy sets ONLY on a mirrored inner-API
# response. Its absence means the escape hatch itself refused the call (policy
# denial / rate limit / size cap) rather than the target route answering.
PROXY_MARKER_HEADER = "x-cinna-proxied"


def _coded_refusal(response: httpx.Response) -> CodedRefusal | None:
    """Build a :class:`CodedRefusal` from a ``{"detail": {code, message}}`` body.

    Returns ``None`` when the body is not that shape, so the caller can fall
    back to the ordinary ``PlatformError`` rendering rather than inventing a
    code for a route that never sent one.

    A **bare** ``{"code", "message"}`` body counts too: the skills-install
    route answers its 409 that way rather than nesting under ``detail``, and a
    ``already_installed`` the client could not switch on would reach the user
    as a JSON dump — the one rendering this whole path exists to avoid.
    """
    try:
        body = response.json()
    except Exception:
        return None
    if not isinstance(body, dict):
        return None
    detail = body.get("detail")
    if not isinstance(detail, dict) and body.get("code"):
        detail = body
    if not isinstance(detail, dict) or not detail.get("code"):
        return None
    return CodedRefusal(
        response.status_code,
        str(detail["code"]),
        str(detail.get("message") or detail["code"]),
        paths=[str(p) for p in (detail.get("paths") or [])],
    )


def _capability_refusal(response: httpx.Response) -> CodedRefusal | None:
    """A coded 422 / 429 from the capability-request route, with its extras.

    422: core's ``errors`` (``[{type, loc, msg}]``) and ``expected`` (field →
    shape string) are appended to the sentence and kept on ``extra``. 429: the
    ``Retry-After`` seconds ride as ``retry_after_s``.
    """
    refusal = _coded_refusal(response)
    if refusal is None:
        return None
    try:
        detail = response.json().get("detail")
    except Exception:
        detail = None
    detail = detail if isinstance(detail, dict) else {}
    lines = [refusal.detail]
    errors = [e for e in detail.get("errors") or [] if isinstance(e, dict)]
    expected = detail.get("expected") if isinstance(detail.get("expected"), dict) else None
    if errors:
        refusal.extra["errors"] = errors
        lines.append("Errors:")
        for err in errors:
            loc = ".".join(str(p) for p in err.get("loc") or [] if p != "body") or "body"
            lines.append(f"  {loc}: {err.get('msg') or err.get('type') or '?'}")
    if expected:
        refusal.extra["expected"] = expected
        lines.append("Expected fields:")
        for key, shape in expected.items():
            lines.append(f"  {key}: {shape}")
    if response.status_code == 429:
        raw = response.headers.get("Retry-After")
        try:
            seconds = int(float(raw)) if raw is not None else None
        except ValueError:
            seconds = None
        if seconds is not None:
            refusal.extra["retry_after_s"] = seconds
            lines.append(f"Retry after {seconds}s.")
    refusal.detail = "\n".join(lines)
    refusal.message = refusal.detail
    return refusal


def _body_detail(response: httpx.Response) -> str:
    """The ``detail`` of an error body, else its text."""
    try:
        parsed = response.json()
        if isinstance(parsed, dict):
            return str(parsed.get("detail", response.text))
    except Exception:
        pass
    return response.text


_NEWER_CAPABILITY_KINDS = ("knowledge", "agent")


def _raise_if_kinds_unsupported(kinds: list[str] | None, detail: str) -> None:
    """422 about ``kinds`` from an older core, when the user asked for newer kinds."""
    from cinna.errors import CapabilityKindsUnsupportedError

    unsupported = [k for k in (kinds or []) if k in _NEWER_CAPABILITY_KINDS]
    if unsupported and "kinds" in detail.lower():
        raise CapabilityKindsUnsupportedError(unsupported)


class DashboardsUnsupported(CinnaExit):
    """The server has no dashboard components (it predates cinna-core C2)."""

    def __init__(self):
        super().__init__(
            EXIT_ERROR,
            "dashboards_unsupported",
            "This Cinna server does not support dashboard components (it "
            "predates them). Ask its admin to update cinna-core.",
        )


def drop_token(data):
    """Remove every ``token`` field from an agent-api access payload.

    The core never sends a key value on the account CLI routes; this is the
    belt to that braces, applied to the top level and to every nested key
    record, so no rendering or ``--json`` dump can carry one.
    """
    if isinstance(data, dict):
        data.pop("token", None)
        for value in data.values():
            drop_token(value)
    elif isinstance(data, list):
        for item in data:
            drop_token(item)
    return data


class PlatformClient:
    """HTTP client wrapping httpx with CLI token authentication."""

    def __init__(self, config: CinnaConfig):
        self.config = config
        self.base_url = config.platform_url.rstrip("/")
        self._client = httpx.Client(
            base_url=self.base_url,
            headers=get_auth_headers(config),
            timeout=DEFAULT_TIMEOUT,
            follow_redirects=True,
        )

    def _handle_response(self, response: httpx.Response) -> httpx.Response:
        """Check response status. Raise typed exceptions for known error codes."""
        logger.debug(
            "%s %s -> %s (%d bytes)",
            response.request.method,
            response.request.url,
            response.status_code,
            len(response.content),
        )
        if response.status_code == 401:
            detail = ""
            try:
                detail = response.json().get("detail", "")
            except Exception:
                pass
            logger.error("Authentication failed: %s", detail)
            raise AuthenticationError(detail)
        if response.status_code == 404:
            logger.error("Resource not found: %s", response.request.url)
            raise PlatformError(404, "Agent not found. It may have been deleted.")
        if response.status_code >= 400:
            try:
                detail = response.json().get("detail", response.text)
            except Exception:
                detail = response.text
            logger.error(
                "Platform error %s: %s (url: %s, body: %.500s)",
                response.status_code,
                detail,
                response.request.url,
                response.text,
            )
            raise PlatformError(response.status_code, detail)
        return response

    # --- Setup (no auth) ---

    def exchange_setup_token(
        self, token: str, machine_name: str, machine_info: str
    ) -> dict:
        """POST /api/cli-setup/{token} — exchange setup token for bootstrap payload."""
        response = httpx.post(
            f"{self.base_url}/api/cli-setup/{token}",
            json={"machine_name": machine_name, "machine_info": machine_info},
            timeout=DEFAULT_TIMEOUT,
        )
        return self._handle_response(response).json()

    # --- Workspace (initial clone only; Mutagen owns it afterwards) ---

    def download_workspace(self, agent_id: str, exclude: list[str] | None = None) -> bytes:
        """GET /api/v1/cli/agents/{id}/workspace — one-shot archive for the first clone.

        ``exclude`` patterns are applied by the server when it can (it then sends
        ``X-Cinna-Scope-Applied``). Callers filter on extract either way.
        """
        response = self._client.get(
            f"/api/v1/cli/agents/{agent_id}/workspace",
            params={"exclude": exclude} if exclude else None,
            timeout=FILES_TIMEOUT,
        )
        self._handle_response(response)
        logger.info("clone scope applied: %s", response.headers.get("x-cinna-scope-applied"))
        return response.content

    # --- Wake and workspace files (cinna-core with sync scope) ---

    def wake(self, agent_id: str) -> bool:
        """POST …/wake — blocks until the environment runs. False: no such route."""
        response = self._client.post(f"/api/v1/cli/agents/{agent_id}/wake", timeout=FILES_TIMEOUT)
        if response.status_code in (404, 405) and _coded_refusal(response) is None:
            return False
        self._files_response(response)
        return True

    def _files_response(self, response: httpx.Response) -> httpx.Response:
        """Errors of the file routes: the server's code, with a remedy."""
        if response.status_code < 400:
            return response
        refusal = _coded_refusal(response)
        if refusal is None:
            if response.status_code in (404, 405):
                raise CodedRefusal(
                    response.status_code, "server_too_old", "This command needs a newer server."
                )
            if response.status_code == 413:  # a proxy's own HTML answer
                raise CodedRefusal(413, "too_large", "The server refused the size.")
            return self._handle_response(response)
        detail = response.json().get("detail")
        for key in ("total_size", "total_files", "max_bytes"):
            if isinstance(detail, dict) and detail.get(key) is not None:
                refusal.extra[key] = detail[key]
        if refusal.code == "environment_update_required":
            refusal.detail += "\nRebuild the environment: cinna agent rebuild-env <agent>"
            refusal.message = refusal.detail
        raise refusal

    def list_workspace(
        self,
        agent_id: str,
        path: str = "",
        depth: int = 1,
        since: str | None = None,
        exclude: list[str] | None = None,
    ) -> dict:
        """GET …/workspace/entries — remote files with recursive folder sizes."""
        params: dict = {"path": path, "depth": depth}
        if since:
            params["since"] = since
        if exclude:
            params["exclude"] = exclude
        response = self._client.get(
            f"/api/v1/cli/agents/{agent_id}/workspace/entries",
            params=params,
            timeout=FILES_TIMEOUT,
        )
        return self._files_response(response).json()

    def download_workspace_path(
        self,
        agent_id: str,
        path: str,
        target,
        since: str | None = None,
        max_bytes: int | None = None,
        exclude: list[str] | None = None,
    ) -> None:
        """GET …/workspace/archive — a zip of one file or folder, into ``target``
        (a binary file)."""
        params: dict = {"path": path}
        if since:
            params["since"] = since
        if max_bytes is not None:
            params["max_bytes"] = max_bytes
        if exclude:
            params["exclude"] = exclude
        with self._client.stream(
            "GET",
            f"/api/v1/cli/agents/{agent_id}/workspace/archive",
            params=params,
            timeout=FILES_TIMEOUT,
        ) as response:
            if response.status_code >= 400:
                response.read()
                self._files_response(response)
            for chunk in response.iter_bytes():
                target.write(chunk)

    def upload_workspace_file(self, agent_id: str, source, path: str, overwrite: bool) -> dict:
        """PUT …/workspace/file — write one file from ``source`` (a binary file)."""
        response = self._client.put(
            f"/api/v1/cli/agents/{agent_id}/workspace/file",
            params={"path": path, "overwrite": "true" if overwrite else "false"},
            content=source,
            headers={"Content-Type": "application/octet-stream"},
            timeout=FILES_TIMEOUT,
        )
        return self._files_response(response).json()

    # --- Git versioning coordinates ---

    def get_git_coordinates(self) -> dict:
        """GET /api/v1/cli/git-coordinates — the agent's git source coordinates.

        The path has **no** ``{agent_id}``: the backend derives the agent from
        the per-agent CLI token. Returns ``CliGitCoordinates``::

            {vcs_enabled, repo_url, subdir, ref, sync_direction,
             last_synced_commit, auth_hint}

        A backend too old to expose the route answers 404; that is treated as
        "not git-versioned" (``{"vcs_enabled": False}``) rather than an error,
        so the CLI degrades to Mutagen-only behavior transparently.
        """
        response = self._client.get("/api/v1/cli/git-coordinates")
        if response.status_code == 404:
            logger.debug("git-coordinates route not available (404); vcs disabled")
            return {"vcs_enabled": False}
        return self._handle_response(response).json()

    # --- Building Context ---

    def get_building_context(self, agent_id: str) -> dict:
        """GET /api/v1/cli/agents/{id}/building-context — assembled prompt + settings."""
        response = self._client.get(
            f"/api/v1/cli/agents/{agent_id}/building-context",
            timeout=DOWNLOAD_TIMEOUT,
        )
        return self._handle_response(response).json()

    # --- Knowledge ---

    def search_knowledge(
        self, agent_id: str, query: str, topic: str | None = None
    ) -> dict:
        """POST /api/v1/cli/agents/{id}/knowledge/search — search knowledge base."""
        payload: dict = {"query": query}
        if topic:
            payload["topic"] = topic
        response = self._client.post(
            f"/api/v1/cli/agents/{agent_id}/knowledge/search",
            json=payload,
        )
        return self._handle_response(response).json()

    # --- Capability discovery ---

    def search_capabilities(
        self,
        agent_id: str,
        q: str,
        kinds: list[str] | None = None,
        limit: int | None = None,
    ) -> dict:
        """POST /api/v1/cli/agents/{id}/capabilities/search — what this agent can add.

        Answers core's ``CapabilitySearchPublic`` (``{data, count, policy,
        warnings}``) with ``installed_state`` set for this agent. ``kinds``
        omitted means core's default set. A 404 here is an older core without
        the route, not a missing agent: the token would have been refused first.
        """
        from cinna.errors import CapabilitySearchUnsupportedError

        payload: dict = {"q": q}
        if kinds:
            payload["kinds"] = list(kinds)
        if limit is not None:
            payload["limit"] = limit
        response = self._client.post(
            f"/api/v1/cli/agents/{agent_id}/capabilities/search",
            json=payload,
        )
        if response.status_code == 404:
            logger.info("capability search: no route on this server (404)")
            raise CapabilitySearchUnsupportedError()
        if response.status_code == 422:
            _raise_if_kinds_unsupported(kinds, response.text)
        return self._handle_response(response).json()

    # --- Live Sync Runtime ---

    def get_sync_runtime(self, agent_id: str) -> dict:
        """GET /api/v1/cli/agents/{id}/sync-runtime — required Mutagen version + hash."""
        response = self._client.get(
            f"/api/v1/cli/agents/{agent_id}/sync-runtime",
        )
        return self._handle_response(response).json()

    # --- Remote exec (SSE stream) ---

    def stream_exec(
        self, agent_id: str, command: str, timeout: int | None = None
    ) -> Iterator[dict]:
        """POST /api/v1/cli/agents/{id}/exec — stream command output events.

        Yields parsed event dicts. Known shapes:
          {"type": "exec_id", "exec_id": "<uuid>"}
          {"type": "tool_result_delta", "content": "...", "metadata": {...}}
          {"type": "done", "exit_code": N, "duration_seconds": F}
          {"type": "interrupted", "exit_code": -1}
          {"type": "error", "content": "..."}

        The caller is responsible for interpreting `done`/`interrupted` and
        mapping to a process exit code.

        ``timeout`` (seconds) bounds the remote command's wall-clock run
        time on the platform side. When omitted, the platform applies its
        default.
        """
        url = f"/api/v1/cli/agents/{agent_id}/exec"
        payload: dict = {"command": command}
        if timeout is not None:
            payload["timeout"] = timeout
        logger.info(
            "stream_exec open: agent=%s timeout=%s cmd=%.200s",
            agent_id,
            timeout,
            command,
        )
        with self._client.stream(
            "POST", url, json=payload, timeout=EXEC_STREAM_TIMEOUT
        ) as response:
            if response.status_code >= 400:
                # Read the body so _handle_response can surface the error.
                response.read()
                self._handle_response(response)
                return

            logger.debug(
                "stream_exec connected: agent=%s status=%s",
                agent_id,
                response.status_code,
            )
            event_count = 0
            for line in response.iter_lines():
                if not line:
                    continue
                if line.startswith("data: "):
                    data_str = line[6:]
                    try:
                        event_count += 1
                        yield json.loads(data_str)
                    except json.JSONDecodeError:
                        logger.warning("Could not parse SSE event: %s", data_str[:200])
            logger.debug(
                "stream_exec closed: agent=%s events=%d", agent_id, event_count
            )

    def close(self):
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class AccountClient:
    """HTTP client for the account-scoped CLI routes (`/api/v1/cli/account/*`).

    Authenticates with the account CLI token from ``.cinna/account.json``.
    The account token only works on the account route group — per-agent
    sync/exec calls keep going through ``PlatformClient`` with the per-agent
    child token.
    """

    def __init__(self, account_config):
        self.config = account_config
        self.base_url = account_config.platform_url.rstrip("/")
        self._client = httpx.Client(
            base_url=self.base_url,
            headers={"Authorization": f"Bearer {account_config.account_token}"},
            timeout=DEFAULT_TIMEOUT,
            follow_redirects=True,
        )

    def _handle_response(
        self, response: httpx.Response, coded: bool = False
    ) -> httpx.Response:
        """Check response status, surfacing backend error details verbatim.

        ``coded=True`` for a route that answers refusals as
        ``{"detail": {"code", "message"}}``: such a refusal is raised as a
        :class:`CodedRefusal` carrying the server's code and sentence; any other
        error body falls through to the ordinary rendering.
        """
        logger.debug(
            "%s %s -> %s (%d bytes)",
            response.request.method,
            response.request.url,
            response.status_code,
            len(response.content),
        )
        if response.status_code >= 400:
            if coded and response.status_code != 401:
                refusal = _coded_refusal(response)
                if refusal is not None:
                    raise refusal
            try:
                detail = response.json().get("detail", response.text)
            except Exception:
                detail = response.text
            if response.status_code == 401:
                logger.error("Account token rejected: %s", detail)
                raise AuthenticationError(detail)
            logger.error(
                "Platform error %s: %s (url: %s)",
                response.status_code,
                detail,
                response.request.url,
            )
            raise PlatformError(response.status_code, detail)
        return response

    # --- Account-scoped routes (account token auth) ---

    def list_account_agents(self) -> dict:
        """GET /api/v1/cli/account/agents — accessible agents with can_build flags."""
        response = self._client.get("/api/v1/cli/account/agents")
        return self._handle_response(response).json()

    def mint_agent_token(
        self, agent_id: str, machine_name: str, machine_info: str | None
    ) -> dict:
        """POST /api/v1/cli/account/agents/{id}/mint — mint a per-agent child token."""
        response = self._client.post(
            f"/api/v1/cli/account/agents/{agent_id}/mint",
            json={"machine_name": machine_name, "machine_info": machine_info},
        )
        return self._handle_response(response).json()

    def create_agent(
        self,
        name: str,
        description: str | None = None,
        user_workspace_id: str | None = None,
        engine: str | None = None,
    ) -> dict:
        """POST /api/v1/cli/account/agents — create an agent (thin client).

        Sends only user-specified fields; the backend applies all defaults
        (AI credentials, env template, environment creation) and returns the
        full agent record. ``user_workspace_id`` targets the account's active
        user workspace (``None`` = Default).

        ``engine`` is a Local Agent Kit ``runtime.engine`` preference
        (``opencode``, ``claude``, ``codex``, …), sent raw: the backend maps it
        to the environment's SDK and runs an engine it does not support on
        OpenCode. It is sent only when set — an older backend ignores the
        unknown field, so sending it is backward compatible.
        """
        body: dict = {"name": name}
        if description is not None:
            body["description"] = description
        if user_workspace_id is not None:
            body["user_workspace_id"] = user_workspace_id
        if engine is not None:
            body["engine"] = engine
        response = self._client.post("/api/v1/cli/account/agents", json=body)
        return self._handle_response(response).json()

    # --- User workspaces ---

    def list_user_workspaces(self) -> dict:
        """GET /api/v1/cli/account/user-workspaces — the user's own workspaces.

        Catalogue for ``cinna account user-workspace list`` / activation. The
        *active* workspace is a client-side setting in ``.cinna/account.json``;
        the backend keeps no active-workspace state.
        """
        response = self._client.get("/api/v1/cli/account/user-workspaces")
        return self._handle_response(response).json()

    # --- Credentials (drafts only — never secret values) ---

    def list_credential_types(self) -> dict:
        """GET /api/v1/cli/account/credentials/types — type + required-field map."""
        response = self._client.get("/api/v1/cli/account/credentials/types")
        return self._handle_response(response).json()

    def list_credentials(self, user_workspace_id: str | None = None) -> dict:
        """GET /api/v1/cli/account/credentials — metadata-only credential listing.

        ``user_workspace_id``: ``None`` = all, ``""`` = Default workspace, a UUID
        string = that workspace.
        """
        params = (
            None
            if user_workspace_id is None
            else {"user_workspace_id": user_workspace_id}
        )
        response = self._client.get("/api/v1/cli/account/credentials", params=params)
        return self._handle_response(response).json()

    def create_credential(
        self,
        name: str,
        cred_type: str,
        notes: str | None = None,
        service_uri: str | None = None,
        allow_sharing: bool = False,
        user_workspace_id: str | None = None,
    ) -> dict:
        """POST /api/v1/cli/account/credentials — create a draft credential.

        No secret value is ever sent — the credential is created empty and the
        user fills it in the UI. Returns ``{credential, required_fields,
        setup_url}``.
        """
        body: dict = {"name": name, "type": cred_type, "allow_sharing": allow_sharing}
        if notes is not None:
            body["notes"] = notes
        if service_uri is not None:
            body["service_uri"] = service_uri
        if user_workspace_id is not None:
            body["user_workspace_id"] = user_workspace_id
        response = self._client.post("/api/v1/cli/account/credentials", json=body)
        return self._handle_response(response).json()

    def update_credential(self, credential_id: str, fields: dict) -> dict:
        """PUT /api/v1/cli/account/credentials/{id} — metadata-only update.

        ``fields`` may contain name / notes / service_uri / allow_sharing /
        allow_template_sharing. Never a secret value.
        """
        response = self._client.put(
            f"/api/v1/cli/account/credentials/{credential_id}", json=fields
        )
        # coded: a shared row answers 403 {"detail": {"code": "not_owner", …}}.
        return self._handle_response(response, coded=True).json()

    def delete_credential(self, credential_id: str, force: bool = False) -> dict:
        """DELETE /api/v1/cli/account/credentials/{id} — tier-gated delete."""
        params = {"force": True} if force else None
        response = self._client.delete(
            f"/api/v1/cli/account/credentials/{credential_id}", params=params
        )
        return self._handle_response(response, coded=True).json()

    def share_credential_with_agent(self, credential_id: str, agent_id: str) -> dict:
        """POST /api/v1/cli/account/credentials/{id}/share-with-agent — attach."""
        response = self._client.post(
            f"/api/v1/cli/account/credentials/{credential_id}/share-with-agent",
            json={"agent_id": agent_id},
        )
        return self._handle_response(response).json()

    def connect_agent_api(
        self,
        producer_agent_id: str,
        consumer_agent_id: str,
        credential_label: str | None = None,
        read_only_override: bool = False,
        scopes: list[str] | None = None,
    ) -> dict:
        """POST /api/v1/cli/account/connect/agent-api — one-click REST wire.

        ``scopes`` are the connection's own scopes: anyone calling through it
        gets them on top of their own grant. Refusals are coded
        (``unknown_scope`` names the producer's declared scopes,
        ``not_a_connection``, ``not_owner``, ``not_found``,
        ``producer_removed``).
        """
        body: dict = {
            "producer_agent_id": producer_agent_id,
            "consumer_agent_id": consumer_agent_id,
        }
        if credential_label is not None:
            body["credential_label"] = credential_label
        if read_only_override:
            body["read_only_override"] = True
        if scopes:
            body["scopes"] = list(scopes)
        response = self._client.post("/api/v1/cli/account/connect/agent-api", json=body)
        return drop_token(self._handle_response(response, coded=True).json())

    def set_connection_scopes(
        self, producer_agent_id: str, credential_id: str, scopes: list[str]
    ) -> dict:
        """PUT agents/{producer}/agent-api/connections/{cred}/scopes (via the
        account api-proxy) — set a connection's scopes; ``[]`` clears them.

        Producer owner only (``not_owner``); unknown values → ``unknown_scope``.
        Answers ``{credential_id, producer_agent_id, token_id, scopes}``.
        """
        return self._proxy_json(
            "PUT",
            f"agents/{producer_agent_id}/agent-api/connections/{credential_id}/scopes",
            json_body={"scopes": list(scopes)},
            coded=True,
        )

    def list_discoverable_mcp(self, consumer_agent_id: str | None = None) -> dict:
        """GET /api/v1/cli/account/connect/mcp/discoverable — a2a connector picker."""
        params = {"consumer_agent_id": consumer_agent_id} if consumer_agent_id else None
        response = self._client.get(
            "/api/v1/cli/account/connect/mcp/discoverable", params=params
        )
        return self._handle_response(response).json()

    def connect_mcp(
        self,
        connector_id: str,
        consumer_agent_id: str,
        mcp_mode_conversation: bool = True,
        mcp_mode_building: bool = True,
        label: str | None = None,
    ) -> dict:
        """POST /api/v1/cli/account/connect/mcp — wire an agent2agent MCP connector."""
        body: dict = {
            "connector_id": connector_id,
            "consumer_agent_id": consumer_agent_id,
        }
        if not mcp_mode_conversation:
            body["mcp_mode_conversation"] = False
        if not mcp_mode_building:
            body["mcp_mode_building"] = False
        if label is not None:
            body["label"] = label
        response = self._client.post("/api/v1/cli/account/connect/mcp", json=body)
        return self._handle_response(response).json()

    # --- Agent REST API producer management ---

    def set_agent_api_enabled(self, agent_id: str, enabled: bool = True) -> dict:
        """POST /api/v1/cli/account/agent-api/enable — toggle the producer API.

        Returns the resulting agent-api status (``agent_api_enabled``, ``state``,
        ``spec_available``, ``last_error``, ...), so the caller can verify the
        toggle took effect in one round-trip.
        """
        response = self._client.post(
            "/api/v1/cli/account/agent-api/enable",
            json={"agent_id": agent_id, "enabled": enabled},
        )
        return self._handle_response(response).json()

    def refresh_agent_api(self, agent_id: str) -> dict:
        """POST /api/v1/cli/account/agent-api/refresh — force a spec re-harvest.

        Re-imports the producer's ``agent_api/`` modules and re-parses
        ``policy.yaml``, then returns the status (``last_error`` reflects a
        harvest failure — the call never raises on one).
        """
        response = self._client.post(
            "/api/v1/cli/account/agent-api/refresh",
            json={"agent_id": agent_id},
        )
        return self._handle_response(response).json()

    def get_agent_api_spec(self, agent_id: str) -> dict:
        """GET /api/v1/cli/account/agent-api/spec — the harvested OpenAPI spec."""
        response = self._client.get(
            "/api/v1/cli/account/agent-api/spec",
            params={"agent_id": agent_id},
        )
        return self._handle_response(response).json()

    def call_agent_api(
        self,
        agent_id: str,
        method: str,
        path: str,
        query: dict | None = None,
        json_body=None,
    ) -> dict:
        """POST /api/v1/cli/account/agent-api/call — owner-side endpoint smoke test.

        Invokes one endpoint on the producer's own REST API (query params ARE
        forwarded) and returns the buffered response
        ``{status_code, headers, body, is_json}``.
        """
        body: dict = {"agent_id": agent_id, "method": method, "path": path}
        if query:
            body["query"] = query
        if json_body is not None:
            body["json_body"] = json_body
        response = self._client.post("/api/v1/cli/account/agent-api/call", json=body)
        return self._handle_response(response).json()

    # --- Agent REST API access: issued keys and scopes ---
    #
    # No key value ever crosses these routes (the core strips it); the client
    # still drops any ``token`` field defensively, and nothing here logs a
    # response body.

    _ACCESS_PREDATES = (
        "This platform predates API access from the CLI "
        "(needs cinna-core with issued keys)."
    )

    def _access_response(self, response: httpx.Response) -> dict:
        """Shared handling for the four ``agent-api/access`` routes.

        A bare ``{"detail": "Not Found"}`` 404 is FastAPI's unknown-route answer:
        the platform is older than these routes, which deserves a sentence the
        user can act on rather than "Not Found".
        """
        if response.status_code == 404:
            try:
                detail = response.json().get("detail")
            except Exception:
                detail = None
            if detail == "Not Found":
                raise PlatformError(404, self._ACCESS_PREDATES)
        data = self._handle_response(response, coded=True).json()
        return drop_token(data)

    def list_agent_api_access(self, agent_id: str) -> dict:
        """GET /api/v1/cli/account/agent-api/access — people, scopes and keys.

        ``AccountAgentApiAccess``: ``data`` (one entry per person: ``user``,
        ``grant_id``, ``scopes``, ``keys``), ``count``,
        ``external_access_enabled``, ``identity_enabled``, ``scope_catalog``,
        ``manage_url``. Terminal keys are included.
        """
        response = self._client.get(
            "/api/v1/cli/account/agent-api/access",
            params={"agent_id": agent_id},
        )
        return self._access_response(response)

    def issue_agent_api_key(
        self,
        agent_id: str,
        *,
        issued_to_email: str | None = None,
        scopes: list[str] | None = None,
        expires_in_days: int | None = None,
        service_uri: str | None = None,
        label: str | None = None,
        read_only: bool = False,
    ) -> dict:
        """POST /api/v1/cli/account/agent-api/keys — issue a key to a person.

        ``issued_to_email`` ``None`` = the caller; ``scopes`` ``None`` leaves the
        grant as is, ``[]`` sets an explicit empty grant. The response carries
        the key's public fields plus ``service_uri``, ``issued_to_self``,
        ``credential_url`` (self-issue only) and ``unknown_scopes`` — never the
        key value (a stray ``token`` is dropped here regardless).
        """
        body: dict = {"agent_id": agent_id, "read_only": bool(read_only)}
        for key, value in (
            ("issued_to_email", issued_to_email),
            ("scopes", scopes),
            ("expires_in_days", expires_in_days),
            ("service_uri", service_uri),
            ("label", label),
        ):
            if value is not None:
                body[key] = value
        response = self._client.post("/api/v1/cli/account/agent-api/keys", json=body)
        return self._access_response(response)

    def revoke_agent_api_key(self, agent_id: str, key_id: str) -> dict:
        """POST /api/v1/cli/account/agent-api/keys/revoke — revoke one key.

        Idempotent: an already revoked key answers 200 with
        ``status: "revoked_by_issuer"``. The person's grant is untouched.
        """
        response = self._client.post(
            "/api/v1/cli/account/agent-api/keys/revoke",
            json={"agent_id": agent_id, "key_id": key_id},
        )
        return self._access_response(response)

    def set_agent_api_scopes(
        self, agent_id: str, user_email: str | None, scopes: list[str] | None
    ) -> dict:
        """PUT /api/v1/cli/account/agent-api/access/scopes — set or clear a grant.

        ``user_email`` ``None`` = the caller. A ``scopes`` list sets the grant
        to exactly that list; ``None`` removes it. Answers
        ``{entry, unknown_scopes}`` (``entry`` null when the person has neither
        grant nor keys afterwards).
        """
        body: dict = {"agent_id": agent_id, "scopes": scopes}
        if user_email is not None:
            body["user_email"] = user_email
        response = self._client.put(
            "/api/v1/cli/account/agent-api/access/scopes", json=body
        )
        return self._access_response(response)

    # --- Agent API connections (consumer side: per agent, metadata only) ---
    #
    # The connections an agent holds to other agents' REST APIs. Core answers
    # with metadata and the URLs the agent's *environment* calls; it never sends
    # a token, and the client drops a stray one regardless. Capability requests
    # are filed by core with the linked connection, so no key leaves the server.

    def _connections_path(self, agent_id: str, credential_id: str | None = None) -> str:
        path = f"/api/v1/cli/account/agents/{agent_id}/agent-api-connections"
        if credential_id is not None:
            path += f"/{credential_id}"
        return path

    def list_agent_api_connections(self, agent_id: str) -> dict:
        """GET agents/{id}/agent-api-connections — ``{data, count}``.

        One row per ``agent_api`` credential linked to the agent (owned or
        shared): producer, env-origin URLs, key status, scopes, ``usable``,
        ``unavailable_reason`` and ``sdk_lookup``.
        """
        response = self._client.get(self._connections_path(agent_id))
        return drop_token(self._handle_response(response, coded=True).json())

    def get_agent_api_connection_spec(self, agent_id: str, credential_id: str) -> dict:
        """GET …/agent-api-connections/{cred}/spec — the producer's spec as seen
        through this connection. Can wake the producer's environment, so the
        read timeout is long."""
        response = self._client.get(
            self._connections_path(agent_id, credential_id) + "/spec",
            timeout=httpx.Timeout(180.0, connect=10.0),
        )
        return self._handle_response(response, coded=True).json()

    def list_capability_requests(self, agent_id: str, credential_id: str) -> dict:
        """GET …/{cred}/capability-requests — the caller's own requests on that
        producer, newest first: ``{data, count}``."""
        response = self._client.get(
            self._connections_path(agent_id, credential_id) + "/capability-requests"
        )
        return self._handle_response(response, coded=True).json()

    def file_capability_request(self, agent_id: str, credential_id: str, body: dict) -> dict:
        """POST …/{cred}/capability-requests — file one; 201 → the public request.

        A 422 ``invalid_capability_request`` keeps core's ``errors`` and
        ``expected`` on the refusal (``extra``) and in its sentence, so a caller
        sees what was wrong and the shape to send. A 429 carries
        ``retry_after_s`` from ``Retry-After``.
        """
        response = self._client.post(
            self._connections_path(agent_id, credential_id) + "/capability-requests",
            json=body,
        )
        if response.status_code in (422, 429):
            refusal = _capability_refusal(response)
            if refusal is not None:
                raise refusal
        return self._handle_response(response, coded=True).json()

    # --- Team library (/api/v1/library; git itself goes to /git/<repo_id>.git) ---

    _LIBRARY_PREDATES = (
        "This platform has no team library yet (it needs a cinna-core with the "
        "team library)."
    )

    def _library_response(self, response: httpx.Response) -> dict:
        """Shared handling for the library routes.

        Refusals pass through with the server's code (``coded=True``). A bare
        ``{"detail": "Not Found"}`` 404 is FastAPI's unknown-route answer, so
        the platform predates the library: that gets its own code,
        ``library_unavailable``, rather than "Not Found".
        """
        if response.status_code == 404:
            try:
                detail = response.json().get("detail")
            except Exception:
                detail = None
            if detail == "Not Found":
                raise CodedRefusal(404, "library_unavailable", self._LIBRARY_PREDATES)
        return self._handle_response(response, coded=True).json()

    def list_library(self) -> dict:
        """GET /api/v1/library — ``{agents: LibraryAgent[], mirrors: LibraryMirror[]}``.

        ``LibraryAgent``: ``repo_id, slug, name, description, clone_url,
        default_branch, head_sha, updated_at, access, maintainers, manifest,
        cloud_install_id``. Only repositories the caller may read are listed.
        """
        return self._library_response(self._client.get("/api/v1/library"))

    def create_library_agent(
        self, slug: str, name: str, description: str | None
    ) -> dict:
        """POST /api/v1/library/agents — an empty repository; the caller maintains it."""
        response = self._client.post(
            "/api/v1/library/agents",
            json={"slug": slug, "name": name, "description": description or ""},
        )
        return self._library_response(response)

    def get_library_agent(self, repo_id: str) -> dict:
        """GET /api/v1/library/agents/{repo_id} — one ``LibraryAgent``."""
        return self._library_response(
            self._client.get(f"/api/v1/library/agents/{quote(repo_id, safe='')}")
        )

    def set_library_grants(self, repo_id: str, grants: list[dict]) -> dict:
        """PUT /api/v1/library/agents/{repo_id}/grants — ``[{principal, access}]``.

        The body is the full grant list; maintainers only.
        """
        response = self._client.put(
            f"/api/v1/library/agents/{quote(repo_id, safe='')}/grants", json=grants
        )
        return self._library_response(response)

    def suggest_library_change(self, repo_id: str, patch: str, message: str) -> dict:
        """POST /api/v1/library/agents/{repo_id}/suggestions — a patch for the maintainers."""
        response = self._client.post(
            f"/api/v1/library/agents/{quote(repo_id, safe='')}/suggestions",
            json={"patch": patch, "message": message},
        )
        return self._library_response(response)

    def restart_agent_env(self, agent_id: str) -> dict:
        """POST /api/v1/cli/account/agents/{id}/restart-env — restart the env.

        Blocks until the container is back; returns
        ``{environment_id, status, status_message}``.
        """
        response = self._client.post(
            f"/api/v1/cli/account/agents/{agent_id}/restart-env"
        )
        return self._handle_response(response).json()

    def rebuild_agent_env(self, agent_id: str) -> dict:
        """POST /api/v1/cli/account/agents/{id}/rebuild-env — rebuild the env.

        Not a louder restart: this replaces the container's ``/app/core`` from
        the template, which is the only way a container built before a feature
        gains that feature's routes. Blocks for the whole rebuild (minutes);
        returns ``{environment_id, status, status_message, was_running}``.
        """
        response = self._client.post(
            f"/api/v1/cli/account/agents/{agent_id}/rebuild-env",
            # A rebuild recreates the container and re-runs setup. The default
            # client timeout is nowhere near that, and a timeout here would
            # abandon a rebuild that is still running server-side.
            timeout=1800.0,
        )
        return self._handle_response(response).json()

    def inspect_agent(self, agent_id: str) -> dict:
        """GET /api/v1/cli/account/agents/{id}/inspect — effective config.

        Returns the agent's prompts, enabled features, connected credential
        metadata (name + type only), and live agent-api status when enabled.
        """
        response = self._client.get(f"/api/v1/cli/account/agents/{agent_id}/inspect")
        return self._handle_response(response).json()

    def update_agent_config(self, agent_id: str, fields: dict) -> dict:
        """PUT agents/{id} through the escape hatch — the bulk prompt write.

        ``fields`` is the documented prompt subset (``description``,
        ``workflow_prompt``, ``entrypoint_prompt``, ``refiner_prompt``,
        ``router_trigger_prompt``, ``example_prompts``); omitted keys are left
        unchanged. There is no dedicated account route for this — the
        authoring-agent-prompts guide drives it with
        ``cinna api PUT agents/<id> --data @prompts.json``, and this method is
        the same call made from Python (see the account CLI workspace doc,
        "Authoring Agent Prompts").
        """
        return self._proxy_json("PUT", f"agents/{agent_id}", json_body=fields)

    def get_agent(self, agent_id: str) -> dict:
        """GET agents/{id} through the escape hatch — the full agent record.

        The exact stored prompt text (``workflow_prompt``, ``entrypoint_prompt``,
        ``refiner_prompt``, ``router_trigger_prompt``, ``example_prompts``,
        ``description``) — what ``cinna agent prompts pull`` writes to files.
        ``inspect`` truncates nothing either, but carries no router trigger,
        examples or description.
        """
        return self._proxy_json("GET", f"agents/{agent_id}")

    def sync_agent_prompts(self, agent_id: str) -> dict:
        """POST agents/{id}/sync-prompts — push the doc prompts into the env now.

        Rewrites the running environment's ``docs/*.md`` from the database.
        Requires a running environment; without one the prompts reach it on
        its next start anyway.
        """
        return self._proxy_json("POST", f"agents/{agent_id}/sync-prompts")

    def list_agent_credentials(self, agent_id: str) -> dict:
        """GET agents/{id}/credentials — the credentials linked to one agent.

        ``{data: [CredentialPublic], count}``: metadata only (``service_uri``,
        ``is_placeholder``, ``status``, ``type``, ``id``), never a secret. The
        one listing that answers "which slot does this agent's credential
        fill" — ``inspect`` carries name and type alone.
        """
        return self._proxy_json("GET", f"agents/{agent_id}/credentials")

    def get_environment_health(self, environment_id: str) -> dict:
        """GET environments/{id}/health — does the container's server answer.

        ``{status: "healthy", message, timestamp, …}`` when the agent server in
        the container responds. Distinct from the environment row's ``status``,
        which can read ``running`` before the server inside is listening.
        """
        return self._proxy_json("GET", f"environments/{environment_id}/health")

    def get_environment(self, environment_id: str) -> dict:
        """GET environments/{id} — one environment's settings and model health.

        Carries both modes' ``agent_sdk_*``, ``model_override_*``,
        ``use_default_ai_credentials``, ``*_ai_credential_id`` and a computed
        ``model_health: {has_warning, modes: [{mode, model, status, cause,
        suggested_model, cta}]}``, whose ``model`` is the effective one — the
        override, or the catalog default.
        """
        return self._proxy_json("GET", f"environments/{environment_id}")

    def reconfigure_environment(self, environment_id: str, settings: dict) -> dict:
        """POST environments/{id}/reconfigure — store per-mode SDK/model/credentials.

        ``settings`` must carry every field: the route resets what is left out
        (a missing ``model_override_*`` clears the override, a missing
        ``use_default_ai_credentials`` turns account defaults back on). Always
        sent with ``rebuild: false``: with a rebuild the route blocks for
        minutes, far past the escape hatch's 30 s inner timeout. Apply the
        stored change with ``rebuild_agent_env``.
        """
        return self._proxy_json(
            "POST",
            f"environments/{environment_id}/reconfigure",
            json_body={**settings, "rebuild": False},
        )

    # --- Schedules (full CRUD via dedicated account verbs) ---

    def list_schedules(self, agent_id: str) -> dict:
        """GET /account/agents/{id}/schedules — the agent's schedules."""
        response = self._client.get(f"/api/v1/cli/account/agents/{agent_id}/schedules")
        return self._handle_response(response).json()

    def generate_schedule(
        self,
        agent_id: str,
        natural_language: str,
        timezone: str,
        schedule_type: str = "static_prompt",
    ) -> dict:
        """POST /account/agents/{id}/schedules/generate — NL → cron preview.

        Stateless: returns ``{success, cron_string, description, next_execution}``
        (or ``{success: false, error}``); nothing is persisted.
        """
        response = self._client.post(
            f"/api/v1/cli/account/agents/{agent_id}/schedules/generate",
            json={
                "natural_language": natural_language,
                "timezone": timezone,
                "schedule_type": schedule_type,
            },
        )
        return self._handle_response(response).json()

    def create_schedule(self, agent_id: str, body: dict) -> dict:
        """POST /account/agents/{id}/schedules — create a schedule.

        ``body`` carries name / cron_string / timezone / description / prompt /
        enabled / schedule_type / command. 403 on a foreign install.
        """
        response = self._client.post(
            f"/api/v1/cli/account/agents/{agent_id}/schedules", json=body
        )
        return self._handle_response(response).json()

    def update_schedule(self, agent_id: str, schedule_id: str, body: dict) -> dict:
        """PUT /account/agents/{id}/schedules/{sid} — partial update / toggle.

        Only the keys present in ``body`` are changed (the backend applies
        ``exclude_unset`` semantics). On a foreign install only ``enabled`` may
        change (else 403).
        """
        response = self._client.put(
            f"/api/v1/cli/account/agents/{agent_id}/schedules/{schedule_id}",
            json=body,
        )
        return self._handle_response(response).json()

    def delete_schedule(self, agent_id: str, schedule_id: str) -> dict:
        """DELETE /account/agents/{id}/schedules/{sid} — delete (403 on foreign)."""
        response = self._client.delete(
            f"/api/v1/cli/account/agents/{agent_id}/schedules/{schedule_id}"
        )
        return self._handle_response(response).json()

    def run_schedule(self, agent_id: str, schedule_id: str) -> dict:
        """POST /account/agents/{id}/schedules/{sid}/run — Run now.

        Returns ``{message}`` (env-state-aware). Allowed on foreign installs.
        """
        response = self._client.post(
            f"/api/v1/cli/account/agents/{agent_id}/schedules/{schedule_id}/run"
        )
        return self._handle_response(response).json()

    def schedule_logs(self, agent_id: str, schedule_id: str) -> dict:
        """GET /account/agents/{id}/schedules/{sid}/logs — last 50 execution logs."""
        response = self._client.get(
            f"/api/v1/cli/account/agents/{agent_id}/schedules/{schedule_id}/logs"
        )
        return self._handle_response(response).json()

    # --- Status (access / refresh / set pre-command) ---

    def get_agent_status(self, agent_id: str, force_refresh: bool = False) -> dict:
        """GET /account/agents/{id}/status — snapshot + configured pre-command.

        ``force_refresh=True`` wakes a suspended env, runs the pre-command, and
        re-reads STATUS.md (cache fallback on failure — never raises). Returns
        ``{status, status_refresh_command}``.
        """
        response = self._client.get(
            f"/api/v1/cli/account/agents/{agent_id}/status",
            params={"force_refresh": "true"} if force_refresh else None,
        )
        return self._handle_response(response).json()

    def set_status_refresh_command(self, agent_id: str, command: str | None) -> dict:
        """POST /account/agents/{id}/status/refresh-command — set the pre-command.

        ``command`` is a raw shell/Python string or a ``/run:<name>`` reference;
        empty string is a deliberate opt-out. Returns ``{status,
        status_refresh_command}``.
        """
        response = self._client.post(
            f"/api/v1/cli/account/agents/{agent_id}/status/refresh-command",
            json={"command": command},
        )
        return self._handle_response(response).json()

    def api_proxy(
        self,
        method: str,
        path: str,
        query: dict | None = None,
        json_body=None,
    ) -> httpx.Response:
        """POST /api/v1/cli/account/api-proxy — generic escape hatch.

        Returns the raw response: the backend mirrors the inner route's status
        and body 1:1, so non-2xx is normal output here, not an exception. Only
        a 401 (invalid account token) raises.
        """
        body: dict = {"method": method, "path": path}
        if query:
            body["query"] = query
        if json_body is not None:
            body["json_body"] = json_body
        response = self._client.post("/api/v1/cli/account/api-proxy", json=body)
        if response.status_code == 401:
            try:
                detail = response.json().get("detail", "")
            except Exception:
                detail = response.text
            logger.error("Account token rejected: %s", detail)
            raise AuthenticationError(detail)
        logger.debug(
            "api-proxy %s %s -> %s (%d bytes)",
            method,
            path,
            response.status_code,
            len(response.content),
        )
        return response

    # --- Conversation sessions (routed through the api-proxy) ---
    #
    # `cinna chat` drives a real platform session so the message runs through
    # the exact production path (permission checks, agent-env calls, model/SDK
    # selection). All of these are plain JSON control-plane calls, so they ride
    # the buffered api-proxy. Streaming is replaced by polling: send the message
    # (the /stream route returns a JSON ack immediately, the agent turn runs
    # asynchronously), then poll `get_messages` + `get_streaming_status`.

    def _proxy_json(
        self,
        method: str,
        path: str,
        query: dict | None = None,
        json_body=None,
        coded: bool = False,
    ) -> dict:
        """Call ``api_proxy`` and return parsed JSON, raising on any failure.

        Distinguishes a hatch refusal (marker header absent → policy / rate
        limit / size cap) from a mirrored inner-route error, and raises a typed
        ``PlatformError`` either way so callers get a clean exception instead of
        a raw response to interpret.

        ``coded=True`` for a route that answers refusals as
        ``{"detail": {"code", "message"}}`` (the skills catalog): the mirrored
        error is raised as a ``CodedRefusal`` carrying the server's own code and
        sentence, instead of a ``PlatformError`` whose message would be the
        repr of a dict.
        """
        response = self.api_proxy(method, path, query=query, json_body=json_body)
        if PROXY_MARKER_HEADER not in response.headers:
            raise PlatformError(
                response.status_code,
                f"escape hatch refused {method} {path}: {_body_detail(response)}",
            )
        if response.status_code >= 400:
            if coded:
                refusal = _coded_refusal(response)
                if refusal is not None:
                    raise refusal
            raise PlatformError(response.status_code, _body_detail(response))
        if not response.content:
            return {}
        return response.json()

    def create_session(
        self, agent_id: str, mode: str = "conversation", title: str | None = None
    ) -> dict:
        """POST /api/v1/sessions/ — create a session, return the SessionPublic."""
        body: dict = {"agent_id": agent_id, "mode": mode}
        if title:
            body["title"] = title
        return self._proxy_json("POST", "sessions/", json_body=body)

    def get_session(self, session_id: str) -> dict:
        """GET /api/v1/sessions/{id} — fetch a session (SessionPublicExtended)."""
        return self._proxy_json("GET", f"sessions/{session_id}")

    def get_messages(self, session_id: str, limit: int = 100, offset: int = 0) -> dict:
        """GET /api/v1/sessions/{id}/messages — ``{data: [...], count: N}``.

        Messages are ordered ascending by ``sequence_number``; ``offset`` is the
        natural polling cursor (number already consumed). The in-progress
        assistant message carries ``message_metadata.streaming_in_progress``.
        """
        return self._proxy_json(
            "GET",
            f"sessions/{session_id}/messages",
            query={"limit": str(limit), "offset": str(offset)},
        )

    def send_message(
        self,
        session_id: str,
        content: str,
        file_ids: list[str] | None = None,
        answers_to_message_id: str | None = None,
        page_context: str | None = None,
        dashboard_context: str | None = None,
    ) -> dict:
        """POST /api/v1/sessions/{id}/messages/stream — enqueue a user message.

        Returns the JSON ack (``{status, session_id, streaming|pending|...}``);
        the agent turn runs asynchronously and is observed by polling.
        ``dashboard_context`` is the dashboard chat's ``<dashboard_context>``
        JSON (a string); core keeps it only on a session opened from a
        dashboard and dedupes it by hash, so sending it every turn is fine.
        """
        body: dict = {"content": content}
        if file_ids:
            body["file_ids"] = file_ids
        if answers_to_message_id:
            body["answers_to_message_id"] = answers_to_message_id
        if page_context:
            body["page_context"] = page_context
        if dashboard_context:
            body["dashboard_context"] = dashboard_context
        return self._proxy_json(
            "POST", f"sessions/{session_id}/messages/stream", json_body=body
        )

    def get_streaming_status(self, session_id: str) -> dict:
        """GET /api/v1/sessions/{id}/messages/streaming-status — ``{is_streaming}``."""
        return self._proxy_json(
            "GET", f"sessions/{session_id}/messages/streaming-status"
        )

    def interrupt_message(self, session_id: str) -> dict:
        """POST /api/v1/sessions/{id}/messages/interrupt — stop the current turn."""
        return self._proxy_json("POST", f"sessions/{session_id}/messages/interrupt")

    # --- Durable delegations (routed through the api-proxy) ---

    def get_delegation_capabilities(self) -> dict:
        """GET /api/v1/tasks/delegation-capabilities — ``{version, …}``.

        Older servers answer 404/405; the caller turns that into a clean
        "not supported" message.
        """
        return self._proxy_json("GET", "tasks/delegation-capabilities")

    def create_delegated_task(self, body: dict) -> dict:
        """POST /api/v1/tasks/ — create a task carrying ``delegation_metadata``."""
        return self._proxy_json("POST", "tasks/", json_body=body)

    def get_task_detail(self, task_id: str) -> dict:
        """GET /api/v1/tasks/{id}/detail — task incl. ``delegation_result``."""
        return self._proxy_json("GET", f"tasks/{task_id}/detail")

    def put_delegation_result(self, task_id: str, body: dict) -> dict:
        """PUT /api/v1/tasks/{id}/delegation-result — record a structured report."""
        return self._proxy_json(
            "PUT", f"tasks/{task_id}/delegation-result", json_body=body
        )

    def post_delegation_reply(self, task_id: str, result_id: str, message: str) -> dict:
        """POST /api/v1/tasks/{id}/delegation-reply — answer one open question."""
        return self._proxy_json(
            "POST",
            f"tasks/{task_id}/delegation-reply",
            json_body={"result_id": result_id, "message": message},
        )

    # --- Artifacts ---
    #
    # The JSON verbs ride the api-proxy. Publishing (multipart), the zip
    # download (binary) and link creation (the one-time token, which the proxy
    # refuses to relay) have dedicated account routes.

    def get_artifacts_capabilities(self) -> dict:
        """GET /api/v1/artifacts/capabilities — ``{version, limits}``.

        Older servers answer 404/405; the caller turns that into a clean
        "not supported" message.
        """
        return self._proxy_json("GET", "artifacts/capabilities")

    def list_artifacts(self, scope: str = "mine", skip: int = 0, limit: int = 200) -> dict:
        """GET /api/v1/artifacts — ``{data: [...], count: N}``, newest change first."""
        return self._proxy_json(
            "GET",
            "artifacts",
            query={"scope": scope, "skip": str(skip), "limit": str(limit)},
        )

    def get_artifact(self, artifact_id: str) -> dict:
        """GET /api/v1/artifacts/{id} — detail; owners also get revisions, grants, links.

        Link codes arrive blanked: the proxy redacts ``links[*].code``.
        """
        return self._proxy_json("GET", f"artifacts/{artifact_id}")

    def update_artifact(self, artifact_id: str, body: dict) -> dict:
        """PATCH /api/v1/artifacts/{id} — title, description, entry_path, visibility."""
        return self._proxy_json("PATCH", f"artifacts/{artifact_id}", json_body=body)

    def delete_artifact(self, artifact_id: str) -> dict:
        """DELETE /api/v1/artifacts/{id} — rows, files and every link, at once."""
        return self._proxy_json("DELETE", f"artifacts/{artifact_id}")

    def replace_artifact_grants(self, artifact_id: str, grants: list[dict]) -> list:
        """PUT /api/v1/artifacts/{id}/grants — the full list of people who can view."""
        return self._proxy_json(
            "PUT", f"artifacts/{artifact_id}/grants", json_body=grants
        )

    def revoke_artifact_link(self, artifact_id: str, link_id: str) -> dict:
        """DELETE /api/v1/artifacts/{id}/links/{link_id}."""
        return self._proxy_json("DELETE", f"artifacts/{artifact_id}/links/{link_id}")

    # --- Dashboards (routed through the api-proxy) ---
    #
    # Agent components (`agents/{id}/dashboards/…`), the owner's dashboards and
    # blocks (`dashboards/…`), tile operations
    # (`dashboards/{id}/blocks/{block}/component/…`), the dashboard chat and
    # component references. The component and tile routes refuse with
    # `{"error": {code, message, retry_after_s?, field?}}`; the dashboard CRUD
    # and chat routes with the usual `{"detail": …}`. Never the `…/frame`
    # routes: a frame URL is a 12-hour credential and the CLI has no use for it.

    def _dashboards_json(
        self,
        method: str,
        path: str,
        query: dict | None = None,
        json_body=None,
    ):
        """``_proxy_json`` that understands the component routes' error body.

        A coded ``{"error": …}`` becomes a ``ComponentRefusal``, a
        ``{"detail": {code, …}}`` a ``CodedRefusal``, anything else the
        ordinary ``PlatformError``. Whether the server has dashboards at all is
        decided once, up front, by ``get_dashboards_capabilities()``.
        """
        from cinna.errors import ComponentRefusal

        response = self.api_proxy(method, path, query=query, json_body=json_body)
        if PROXY_MARKER_HEADER not in response.headers:
            raise PlatformError(
                response.status_code,
                f"escape hatch refused {method} {path}: {_body_detail(response)}",
            )
        if response.status_code < 400:
            if not response.content:
                return {}
            return response.json()
        try:
            body = response.json()
        except Exception:
            body = None
        error = body.get("error") if isinstance(body, dict) else None
        if isinstance(error, dict) and error.get("code"):
            retry = error.get("retry_after_s")
            raise ComponentRefusal(
                response.status_code,
                str(error["code"]),
                str(error.get("message") or error["code"]),
                retry_after_s=int(retry) if isinstance(retry, (int, float)) else None,
                field=error.get("field") or None,
            )
        refusal = _coded_refusal(response)
        if refusal is not None:
            raise refusal
        raise PlatformError(response.status_code, _body_detail(response))

    def get_dashboards_capabilities(self) -> dict | None:
        """GET dashboards/capabilities — ``{version, contract_version, limits, chat, component_refs}``.

        None when the server has no such route: 404/405, or 422 on a server
        whose ``dashboards/{dashboard_id}`` route takes the path and fails the
        UUID check. Either way it has no (usable) dashboard components.
        """
        response = self.api_proxy("GET", "dashboards/capabilities")
        if PROXY_MARKER_HEADER not in response.headers:
            # The escape hatch itself refused (its rate limit, a policy change):
            # that says nothing about the server's dashboards.
            raise PlatformError(
                response.status_code,
                f"escape hatch refused GET dashboards/capabilities: {_body_detail(response)}",
            )
        if response.status_code in (404, 405, 422):
            return None
        if response.status_code >= 400:
            raise PlatformError(response.status_code, _body_detail(response))
        try:
            body = response.json()
        except Exception:
            return None
        return body if isinstance(body, dict) else None

    def list_agent_components(self, agent_id: str, fresh: bool = False) -> dict:
        """GET agents/{id}/dashboards/ — ``{components: [...]}`` with findings and placements.

        ``fresh`` asks core to skip its per-worker list cache (10 s), so a
        check right after a sync push sees the edit. A core that does not know
        the flag ignores it.
        """
        query = {"fresh": "true"} if fresh else None
        return self._dashboards_json("GET", f"agents/{agent_id}/dashboards/", query=query)

    def get_agent_component(
        self, agent_id: str, name: str, skill: str | None = None, fresh: bool = False
    ) -> dict:
        """GET agents/{id}/dashboards/{name}[?skill=&fresh=] — one component."""
        query: dict = {}
        if skill:
            query["skill"] = skill
        if fresh:
            query["fresh"] = "true"
        return self._dashboards_json(
            "GET", f"agents/{agent_id}/dashboards/{quote(name, safe='')}", query=query or None
        )

    def run_agent_component(self, agent_id: str, name: str, body: dict) -> dict:
        """POST agents/{id}/dashboards/{name}/run — ``{value, fetched_at, notice, params_resolved}``."""
        return self._dashboards_json(
            "POST", f"agents/{agent_id}/dashboards/{quote(name, safe='')}/run", json_body=body
        )

    def resolve_component_refs(self, refs: list[str]) -> dict:
        """POST dashboards/component-refs/resolve — ``{results: [{ref, status, …}]}``."""
        return self._dashboards_json(
            "POST", "dashboards/component-refs/resolve", json_body={"refs": refs}
        )

    def list_dashboards(self, origin: str = "web") -> list:
        """GET dashboards/?origin= — the owner's dashboards with their blocks."""
        return self._dashboards_json("GET", "dashboards/", query={"origin": origin})

    def get_dashboard(self, dashboard_id: str) -> dict:
        """GET dashboards/{id} — one dashboard (any origin) with its blocks."""
        return self._dashboards_json("GET", f"dashboards/{dashboard_id}")

    def create_dashboard(self, name: str, description: str | None = None) -> dict:
        """POST dashboards/ — a web dashboard (the CLI never creates a desktop one)."""
        body: dict = {"name": name}
        if description:
            body["description"] = description
        return self._dashboards_json("POST", "dashboards/", json_body=body)

    def add_dashboard_block(self, dashboard_id: str, body: dict) -> dict:
        """POST dashboards/{id}/blocks — a block (an ``agent_component`` tile)."""
        return self._dashboards_json("POST", f"dashboards/{dashboard_id}/blocks", json_body=body)

    def update_dashboard_block(self, dashboard_id: str, block_id: str, body: dict) -> dict:
        """PUT dashboards/{id}/blocks/{block_id}."""
        return self._dashboards_json(
            "PUT", f"dashboards/{dashboard_id}/blocks/{block_id}", json_body=body
        )

    def delete_dashboard_block(self, dashboard_id: str, block_id: str) -> dict:
        """DELETE dashboards/{id}/blocks/{block_id}."""
        return self._dashboards_json("DELETE", f"dashboards/{dashboard_id}/blocks/{block_id}")

    def _tile_path(self, dashboard_id: str, block_id: str, leaf: str) -> str:
        return f"dashboards/{dashboard_id}/blocks/{block_id}/component/{leaf}"

    def get_tile_data(self, dashboard_id: str, block_id: str) -> dict:
        """GET …/component/data — cached data; never wakes the environment."""
        return self._dashboards_json("GET", self._tile_path(dashboard_id, block_id, "data"))

    def refresh_tile(self, dashboard_id: str, block_id: str, reason: str = "manual") -> dict:
        """POST …/component/refresh {reason}."""
        return self._dashboards_json(
            "POST", self._tile_path(dashboard_id, block_id, "refresh"), json_body={"reason": reason}
        )

    def set_tile_params(self, dashboard_id: str, block_id: str, params: dict) -> dict:
        """PUT …/component/params {params} — the WHOLE set; omitted keys go back to the default."""
        return self._dashboards_json(
            "PUT", self._tile_path(dashboard_id, block_id, "params"), json_body={"params": params}
        )

    def call_tile_endpoint(
        self, dashboard_id: str, block_id: str, endpoint: str, params: dict
    ) -> dict:
        """POST …/component/call {endpoint, params} — ``{value}``."""
        return self._dashboards_json(
            "POST",
            self._tile_path(dashboard_id, block_id, "call"),
            json_body={"endpoint": endpoint, "params": params},
        )

    def open_dashboard_chat(self, dashboard_id: str, agent_id: str, new: bool = False) -> dict:
        """POST dashboards/{id}/chat {agent_id, new} — ``{session}``, created when missing."""
        return self._dashboards_json(
            "POST",
            f"dashboards/{dashboard_id}/chat",
            json_body={"agent_id": agent_id, "new": new},
        )

    def search_users(self, query: str, limit: int = 25) -> dict:
        """GET /api/v1/users/search — ``{data: [{id, email, full_name}], count}``.

        Fuzzy over name and email; 25 is the server's cap per call.
        """
        return self._proxy_json(
            "GET",
            "users/search",
            query={"q": query, "limit": str(limit), "include_self": "true"},
        )

    def publish_artifact(
        self, archive_path, fields: dict, artifact_id: str | None = None
    ) -> dict:
        """POST /cli/account/artifacts (or ``…/{id}/revisions``) — one zip, multipart.

        The archive is streamed from disk (httpx reads the file object in
        chunks). Returns ``ArtifactPublished``.
        """
        url = "/api/v1/cli/account/artifacts"
        if artifact_id:
            url += f"/{artifact_id}/revisions"
        data = {k: v for k, v in fields.items() if v is not None}
        with open(archive_path, "rb") as fh:
            response = self._client.post(
                url,
                data=data,
                files={"archive": ("artifact.zip", fh, "application/zip")},
                timeout=DOWNLOAD_TIMEOUT,
            )
        return self._handle_response(response).json()

    def download_artifact(self, artifact_id: str, destination, rev: int | None = None) -> None:
        """GET /cli/account/artifacts/{id}/download — stream the zip into ``destination``."""
        params = {"rev": rev} if rev is not None else None
        with self._client.stream(
            "GET",
            f"/api/v1/cli/account/artifacts/{artifact_id}/download",
            params=params,
            timeout=DOWNLOAD_TIMEOUT,
        ) as response:
            if response.status_code >= 400:
                response.read()
                self._handle_response(response)
            with open(destination, "wb") as fh:
                for chunk in response.iter_bytes():
                    fh.write(chunk)

    def create_artifact_link(self, artifact_id: str, body: dict) -> dict:
        """POST /cli/account/artifacts/{id}/links — the token is in this response only."""
        response = self._client.post(
            f"/api/v1/cli/account/artifacts/{artifact_id}/links", json=body
        )
        return self._handle_response(response).json()

    @staticmethod
    def error_detail(response: httpx.Response) -> str:
        """The backend's ``detail`` for an error response, else the raw text.

        Same extraction ``_handle_response`` uses, for callers that talk to a
        route outside this client (the cloud executor's agent-token routes).
        """
        try:
            return response.json().get("detail", response.text)
        except Exception:
            return response.text

    def download_file(self, file_id: str) -> httpx.Response:
        """GET /api/v1/files/{id}/download — raw bytes via the api-proxy.

        The proxy buffers the response, so this is bounded by the hatch's
        response size cap (8 MiB). Returns the raw httpx response; the caller
        reads ``.content``. Raises ``PlatformError`` on a hatch refusal or a
        non-2xx inner status.
        """
        response = self.api_proxy("GET", f"files/{file_id}/download")
        if PROXY_MARKER_HEADER not in response.headers:
            detail = response.text
            try:
                detail = response.json().get("detail", detail)
            except Exception:
                pass
            raise PlatformError(
                response.status_code,
                f"escape hatch refused file download: {detail} "
                "(files larger than the 8 MiB proxy cap cannot be fetched this way)",
            )
        if response.status_code >= 400:
            raise PlatformError(
                response.status_code, f"file download failed: {file_id}"
            )
        return response

    def upload_file(self, path) -> dict:
        """POST /api/v1/cli/account/files/upload — multipart upload, returns File.

        A dedicated account route (not the api-proxy, which is JSON-only): the
        account token authenticates it directly. Returns ``FileUploadPublic``
        whose ``id`` is referenced in a message's ``file_ids``.
        """
        import mimetypes
        from pathlib import Path

        p = Path(path)
        mime = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        with open(p, "rb") as fh:
            response = self._client.post(
                "/api/v1/cli/account/files/upload",
                files={"file": (p.name, fh, mime)},
                timeout=DOWNLOAD_TIMEOUT,
            )
        return self._handle_response(response).json()

    def search_knowledge(self, query: str, topic: str | None = None) -> dict:
        """POST /api/v1/cli/account/knowledge/search — user-scoped knowledge search.

        The account-level analogue of the per-agent
        ``/agents/{id}/knowledge/search``: searches the account user's
        accessible knowledge sources (public + own private), with no agent and
        no workspace filter. Used by the account workspace's MCP proxy to serve
        ``knowledge_query`` tool calls from the local orchestrator agent.
        """
        payload: dict = {"query": query}
        if topic:
            payload["topic"] = topic
        response = self._client.post(
            "/api/v1/cli/account/knowledge/search",
            json=payload,
        )
        return self._handle_response(response).json()

    def search_capabilities(
        self,
        q: str,
        kinds: list[str] | None = None,
        limit: int | None = None,
    ) -> dict:
        """GET /capabilities/search through the api-proxy — what the account can add.

        The user-scoped search: no agent, so every row's ``installed_state``
        is ``null``. Answers ``{data, count, policy, warnings}`` verbatim. A
        mirrored 404 is an older core without the route.
        """
        from cinna.errors import CapabilitySearchUnsupportedError

        query: dict = {"q": q}
        if kinds:
            query["kinds"] = ",".join(kinds)
        if limit is not None:
            query["limit"] = str(limit)
        response = self.api_proxy("GET", "capabilities/search", query=query)
        if PROXY_MARKER_HEADER in response.headers and response.status_code == 404:
            logger.info("capability search: no route on this server (404)")
            raise CapabilitySearchUnsupportedError()
        if PROXY_MARKER_HEADER not in response.headers:
            raise PlatformError(
                response.status_code,
                f"escape hatch refused GET capabilities/search: {_body_detail(response)}",
            )
        if response.status_code == 422:
            _raise_if_kinds_unsupported(kinds, response.text)
        if response.status_code >= 400:
            raise PlatformError(response.status_code, _body_detail(response))
        return response.json()

    def download_context_package(self) -> bytes:
        """GET /api/v1/cli/account/context-package — orchestrator context tarball.

        Returns the gzip tarball bytes (all members under a top-level
        ``context/`` prefix). Extracted into the account workspace root by
        `cinna account setup` / `cinna account refresh-context`.
        """
        response = self._client.get(
            "/api/v1/cli/account/context-package",
            timeout=DOWNLOAD_TIMEOUT,
        )
        return self._handle_response(response).content

    # --- Agent addons + skills catalog (routed through the api-proxy) ---
    #
    # These are ordinary platform routes (`/agents/…`, `/skills/…`), not
    # `/cli/account/*` verbs, so they ride the same buffered escape hatch
    # `cinna chat` uses. They have to: an account token's `sub` is the CLIToken
    # row id, not a user id, so it can never satisfy `CurrentUser` on a platform
    # route directly. The proxy re-dispatches as the owning user, and neither
    # `agents` nor `skills` is on its denylist (credentials / users / admin /
    # cli / auth), so every downstream ownership and role check still applies —
    # unchanged, just reached through the hatch.

    def get_agent_addons(self, agent_id: str) -> dict:
        """GET /api/v1/agents/{id}/addons — plugins + skills as one list.

        Returns ``AgentAddonsPublic``: ``addons[]`` (each with ``kind``,
        ``source``, ``name``, ``status``, ``published_package_id``, …),
        ``counts``, ``skills_error`` and ``can_add``. Cache-only server-side, so
        it never wakes a sleeping environment — that case comes back as the
        plugin half plus a ``skills_error``, not as a failure.
        """
        return self._proxy_json("GET", f"agents/{agent_id}/addons")

    def get_skill_publish_preview(self, agent_id: str, name: str) -> dict:
        """GET /api/v1/agents/{id}/skills/{name}/publish-preview — what a publish would do.

        ``SkillPublishPreview``: the ``version`` and reverse-DNS ``package_id``
        the publish would take (computed by the same code that will take them),
        plus ``header_version`` (``version:`` as ``SKILL.md`` stands now),
        ``latest_published_version``, ``package_id_disambiguated``,
        ``is_republish`` and ``next_revision_number``.

        Nothing here is a promise. The values are re-derived inside the publish
        lock, so a concurrent publish can still move the revision number; and
        the preview runs the authorization gate and the workspace lookup but
        **not** the three content checks (secrets, malformed skill, budget), so
        a preview that answers is not a publish that will.
        """
        return self._proxy_json(
            "GET",
            f"agents/{agent_id}/skills/{quote(name, safe='')}/publish-preview",
            coded=True,
        )

    def publish_agent_skill(
        self,
        agent_id: str,
        name: str,
        version: str | None = None,
        release_notes: str | None = None,
        visibility: str | None = None,
        grant_emails: list[str] | None = None,
        package_id: str | None = None,
    ) -> dict:
        """POST /api/v1/agents/{id}/skills/{name}/publish — publish to the catalog.

        Returns the new ``SkillPackageRevisionPublic`` (``package_id`` is the
        package's UUID, ``revision_number``, ``version``, …). Refusals arrive as
        ``CodedRefusal`` with the server's code (``not_developer``,
        ``foreign_install``, ``no_environment``, ``workspace_unavailable``,
        ``skill_contains_secrets``, …) and its own sentence.

        ``version`` is normally omitted: the platform derives it from the
        skill's own ``SKILL.md`` header (the header's version, else the
        successor of the newest release, else ``1.0.0``) and writes the
        resolved value back into that file before the snapshot is taken. An
        explicit value wins verbatim and is never de-duplicated — two revisions
        may legitimately carry one version — and must be a single line of at
        most 64 characters, since it is interpolated into a frontmatter block.

        Only the fields the caller supplied go into the body. For the nullable
        ones (``version``, ``release_notes``, ``visibility``, ``package_id``)
        that is presentation, not semantics — the server treats an explicit
        ``null`` and an omission identically, so a re-publish naming no
        ``visibility`` leaves the package's visibility alone either way.

        For ``grant_emails`` the guard is load-bearing: the field is
        ``list[str] = Field(default=[], max_length=50)`` — **not** nullable — so
        sending ``null`` is a 422. It must be omitted when empty, never sent as
        ``None``.
        """
        body: dict = {}
        if version is not None:
            body["version"] = version
        if release_notes is not None:
            body["release_notes"] = release_notes
        if visibility is not None:
            body["visibility"] = visibility
        if grant_emails:
            # Not `is not None`: see the docstring — the field rejects null.
            body["grant_emails"] = list(grant_emails)
        if package_id is not None:
            body["package_id"] = package_id
        # Defensive only. A skill name is validated against
        # `^[a-z0-9]+(-[a-z0-9]+)*$`, so nothing that can exist server-side has a
        # character this would encode; the quoting is here so a future widening
        # of that shape cannot turn a name into a path injection unnoticed.
        return self._proxy_json(
            "POST",
            f"agents/{agent_id}/skills/{quote(name, safe='')}/publish",
            json_body=body,
            coded=True,
        )

    def get_skill_package(self, package_id: str) -> dict:
        """GET /api/v1/skills/packages/{id} — one package + its revisions.

        ``SkillPackageDetailPublic``: the human ``display_name``, the
        reverse-DNS ``package_id`` string, ``visibility``, ``latest_version``
        and ``revisions[]``.
        """
        return self._proxy_json("GET", f"skills/packages/{package_id}", coded=True)

    # --- Skills lifecycle: install / upgrade / uninstall (the plugin-link half)
    #
    # A catalog install is stored as a *plugin link* — one row tying one
    # package revision to one agent — so everything after `install` is a plugin
    # verb addressed by link id, on a different route prefix. That is a
    # platform detail, not a user-facing one: `cinna skills` resolves the link
    # id out of the addons listing so a name is the only thing anyone types.

    def install_skill_on_agent(
        self,
        agent_id: str,
        package_id: str,
        revision_number: int | None = None,
        conversation_mode: bool = True,
        building_mode: bool = True,
    ) -> dict:
        """POST /api/v1/agents/{id}/skills/install — install a catalog package.

        ``SkillInstallRequest``: ``package_id`` is the package's **UUID** (not
        the reverse-DNS string — the CLI resolves one to the other), an omitted
        ``revision_number`` takes the newest release, and the two mode flags
        decide where the installed skill is offered. Both default to true
        server-side and are always sent, so a caller that turns one off is not
        relying on a default it cannot see.

        Installing what the agent already carries answers **409
        ``already_installed``** — a refusal with a next step (upgrade), which
        is why this route is ``coded``.
        """
        body: dict = {
            "package_id": package_id,
            "conversation_mode": conversation_mode,
            "building_mode": building_mode,
        }
        if revision_number is not None:
            body["revision_number"] = revision_number
        return self._proxy_json(
            "POST", f"agents/{agent_id}/skills/install", json_body=body, coded=True
        )

    def uninstall_agent_plugin(self, agent_id: str, link_id: str) -> dict:
        """DELETE /api/v1/llm-plugins/agents/{id}/plugins/{link_id} — remove a link.

        Removing the link is what "uninstall" means for a catalog skill; the
        package and its revisions are untouched, and re-installing is a fresh
        link rather than an undo.
        """
        return self._proxy_json(
            "DELETE", f"llm-plugins/agents/{agent_id}/plugins/{link_id}", coded=True
        )

    def upgrade_agent_plugin(self, agent_id: str, link_id: str) -> dict:
        """POST /api/v1/llm-plugins/agents/{id}/plugins/{link_id}/upgrade.

        Moves the link to the package's newest revision. Nothing to send: the
        target is whatever the catalog now calls latest, which is why the CLI
        cannot promise a version before the call returns.
        """
        return self._proxy_json(
            "POST",
            f"llm-plugins/agents/{agent_id}/plugins/{link_id}/upgrade",
            coded=True,
        )

    def update_agent_plugin(
        self,
        agent_id: str,
        link_id: str,
        enabled: bool | None = None,
        conversation_mode: bool | None = None,
        building_mode: bool | None = None,
    ) -> dict:
        """PUT /api/v1/llm-plugins/agents/{id}/plugins/{link_id} — link settings.

        ``AgentPluginLinkUpdate`` is ``{conversation_mode?, building_mode?,
        disabled?}`` — the switch is stored **negatively**, so the caller's
        ``enabled`` is inverted here rather than at the call sites: a body
        carrying ``enabled`` is not a validation error, it is a field the
        server ignores, and the link would come back unchanged while the CLI
        reported success.

        Only the switches the caller named are sent. That is load-bearing
        rather than tidy: the body is a partial update, so an ``--enable`` that
        also carried the two mode defaults would quietly reset a link whose
        author had turned building mode off.
        """
        body: dict = {}
        if enabled is not None:
            body["disabled"] = not enabled
        if conversation_mode is not None:
            body["conversation_mode"] = conversation_mode
        if building_mode is not None:
            body["building_mode"] = building_mode
        return self._proxy_json(
            "PUT",
            f"llm-plugins/agents/{agent_id}/plugins/{link_id}",
            json_body=body,
            coded=True,
        )

    def refresh_agent_skills(self, agent_id: str) -> dict:
        """POST /api/v1/agents/{id}/skills/refresh — re-read the skill index.

        The addons route is cache-only, so this is the one verb that actually
        talks to the environment. It is the remedy for a ``skills_error`` and
        for a version the cache has not backfilled.
        """
        return self._proxy_json("POST", f"agents/{agent_id}/skills/refresh")

    def refresh_agent_addons(self, agent_id: str) -> dict:
        """POST /api/v1/agents/{id}/addons/refresh — re-read the plugin half."""
        return self._proxy_json("POST", f"agents/{agent_id}/addons/refresh")

    # --- Skills catalog: browsing, revisions, sharing ---

    def list_skill_catalog(self) -> dict:
        """GET /api/v1/skills/catalog — the packages this account may see.

        The route takes **no parameters** — it answers the whole visible
        catalogue — so the ``--search`` / ``--mine`` narrowing is done by the
        caller on the rows. Sending them as query parameters would look like
        filtering and silently do nothing.

        Visibility is the server's business: a private package someone else
        owns is simply not in the answer.
        """
        return self._proxy_json("GET", "skills/catalog", coded=True)

    def get_skill_revision_content(self, package_id: str, revision_number: int) -> dict:
        """GET /api/v1/skills/packages/{id}/revisions/{n}/content — the SKILL.md."""
        return self._proxy_json(
            "GET",
            f"skills/packages/{package_id}/revisions/{revision_number}/content",
            coded=True,
        )

    def get_skill_revision_files(self, package_id: str, revision_number: int) -> dict:
        """GET /api/v1/skills/packages/{id}/revisions/{n}/files — what it ships."""
        return self._proxy_json(
            "GET",
            f"skills/packages/{package_id}/revisions/{revision_number}/files",
            coded=True,
        )

    def list_skill_grants(self, package_id: str) -> dict:
        """GET /api/v1/skills/packages/{id}/grants — who was named on it.

        A grant only *does* anything on a ``users`` package: every other
        visibility ignores the list. The listing is still real on a private
        package, which is why `cinna skills grants` prints the visibility
        beside it rather than the rows alone.
        """
        return self._proxy_json(
            "GET", f"skills/packages/{package_id}/grants", coded=True
        )

    def grant_skill_access(self, package_id: str, email: str) -> dict:
        """POST /api/v1/skills/packages/{id}/grants — name one person on it.

        The body carries the person's email, the same identifier
        ``grant_emails`` takes at publish time: the platform resolves it to a
        user, so a typo is a refusal rather than a grant nobody holds.
        """
        return self._proxy_json(
            "POST",
            f"skills/packages/{package_id}/grants",
            json_body={"email": email},
            coded=True,
        )

    def revoke_skill_access(self, package_id: str, user_id: str) -> dict:
        """DELETE /api/v1/skills/packages/{id}/grants/{user_id} — take it back.

        Addressed by user id, not email; the CLI resolves the email against the
        grant listing so revoking uses the same identifier granting did.
        """
        return self._proxy_json(
            "DELETE", f"skills/packages/{package_id}/grants/{user_id}", coded=True
        )

    def update_skill_package(
        self,
        package_id: str,
        visibility: str | None = None,
        is_listed: bool | None = None,
    ) -> dict:
        """PATCH /api/v1/skills/packages/{id} — change the package itself.

        Visibility and listing are properties of the *package*, not of a
        revision, so they can be changed after the fact — unlike the bytes of a
        revision, which never move. Only the named fields are sent.

        ``is_listed`` is how a delisted package comes back: ``POST …/delist``
        is one-way, and the undo is this field.
        """
        body: dict = {}
        if visibility is not None:
            body["visibility"] = visibility
        if is_listed is not None:
            body["is_listed"] = is_listed
        return self._proxy_json(
            "PATCH", f"skills/packages/{package_id}", json_body=body, coded=True
        )

    def delist_skill_package(self, package_id: str) -> dict:
        """POST /api/v1/skills/packages/{id}/delist — take it out of the catalog.

        Delisting hides the package from discovery; agents that already
        installed it keep what they have, because a revision they hold is a
        copy, not a reference.
        """
        return self._proxy_json(
            "POST", f"skills/packages/{package_id}/delist", coded=True
        )

    # --- Improvement requests (received on the agents this account owns) ---
    #
    # Dedicated account routes rather than the api-proxy: the archive is a
    # binary body the JSON-only hatch cannot carry (the same reason
    # `/account/files/upload` is dedicated), and the JSON verbs live beside it
    # so `cinna improve` speaks to one route group.

    def list_improvement_requests(
        self,
        status: str | None = None,
        agent_id: str | None = None,
        skip: int = 0,
        limit: int = 50,
    ) -> dict:
        """GET /account/improvement-requests — ``{data: [...], count: N}``.

        Cross-agent listing of the requests the account user *receives*, spanning
        every agent they own (unhandled first, then newest). Requests they
        submitted on somebody else's agent are not listed here.
        """
        params: dict = {"skip": skip, "limit": limit}
        if status:
            params["status"] = status
        if agent_id:
            params["agent_id"] = agent_id
        response = self._client.get(
            "/api/v1/cli/account/improvement-requests", params=params
        )
        return self._handle_response(response).json()

    def get_improvement_request(self, request_id: str) -> dict:
        """GET /account/improvement-requests/{id} — detail incl. ``context``.

        404 for any id the account user is not party to (existence-leak-safe),
        which surfaces here as a ``PlatformError``.
        """
        response = self._client.get(
            f"/api/v1/cli/account/improvement-requests/{request_id}"
        )
        return self._handle_response(response).json()

    def download_improvement_archive(self, request_id: str) -> bytes:
        """GET /account/improvement-requests/{id}/archive — the ZIP bytes.

        The archive is built on demand from the frozen snapshot (README,
        metadata, context, transcript). A cross-user download is audited
        server-side.
        """
        response = self._client.get(
            f"/api/v1/cli/account/improvement-requests/{request_id}/archive",
            timeout=DOWNLOAD_TIMEOUT,
        )
        return self._handle_response(response).content

    def update_improvement_request(
        self,
        request_id: str,
        status: str | None = None,
        resolution_note: str | None = None,
    ) -> dict:
        """PATCH /account/improvement-requests/{id} — status / resolution note.

        Recipient-only: a requester who is party to the row gets 403. The note
        is shown to the person who submitted the request.
        """
        body: dict = {}
        if status is not None:
            body["status"] = status
        if resolution_note is not None:
            body["resolution_note"] = resolution_note
        response = self._client.patch(
            f"/api/v1/cli/account/improvement-requests/{request_id}", json=body
        )
        return self._handle_response(response).json()

    def get_context_package_version(self) -> str | None:
        """GET /account/context-package/version — the package's content version.

        The staleness signal: an extracted ``context/`` tree records the version
        it came from in ``context/VERSION``, and a workspace set up before a
        guide existed has no other way to know it is missing one. Returns None
        on a backend that predates the route.
        """
        response = self._client.get("/api/v1/cli/account/context-package/version")
        if response.status_code == 404:
            return None
        return self._handle_response(response).json().get("version")

    def revoke_child_token(self, token_id: str) -> dict:
        """DELETE /api/v1/cli/account/tokens/children/{token_id}.

        Revoke a child token this account token minted (`cinna agent unsync`).
        Idempotent server-side; 404 if the id is not a cli-type child minted
        by this account token (provenance-scoped, no existence leak).
        """
        response = self._client.delete(
            f"/api/v1/cli/account/tokens/children/{token_id}"
        )
        return self._handle_response(response).json()

    def close(self):
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
