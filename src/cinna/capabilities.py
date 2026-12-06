"""Capability discovery from a workspace — ``cinna capabilities search``.

Claude Code building in a workspace asks the platform what the account can
already enable (plugins, skills, connectors, knowledge articles, other agents)
before it builds something by hand. Search only: a terminal has no proposal
card, so instead of proposing, each row carries the way to enable it — the
CLI command when one exists, otherwise the web page that does it.

Two transports, picked by the workspace the command runs in:

* agent workspace (``.cinna/config.json``): core's
  ``POST /cli/agents/{id}/capabilities/search`` with the agent token, so rows
  carry this agent's ``installed_state``;
* account workspace (``.cinna/account.json``): ``GET /capabilities/search``
  through the account api-proxy, where ``installed_state`` is ``null``.

The ``mcp-proxy`` ``capabilities_search`` tool reuses ``format_rows``.
"""

from __future__ import annotations

from dataclasses import dataclass

from rich.markup import escape

from cinna import console
from cinna.errors import EXIT_USAGE, CinnaExit

KINDS: tuple[str, ...] = ("plugin", "skill", "mcp", "knowledge", "agent")

# Core's own bounds on the search body (`CliCapabilitySearchRequest`).
MAX_QUERY = 200
MAX_LIMIT = 50


@dataclass
class SearchContext:
    """Where a search ran: enough to word each row's enable hint."""

    mode: str  # "agent" | "account"
    frontend_url: str
    agent_id: str | None = None
    agent_name: str | None = None


# ─── input ───────────────────────────────────────────────────────────────────


def parse_kinds(raw) -> list[str] | None:
    """``--kinds plugin,skill`` (or a list, from the MCP tool) → a checked list.

    ``None`` / empty means core's default set. An unknown kind is a usage
    error here rather than a 422 from the server, so the message can name the
    valid ones.
    """
    if raw is None:
        return None
    items = raw if isinstance(raw, (list, tuple)) else str(raw).split(",")
    kinds: list[str] = []
    for item in items:
        kind = str(item).strip().lower()
        if not kind:
            continue
        if kind not in KINDS:
            raise CinnaExit(
                EXIT_USAGE,
                "usage",
                f"Unknown kind '{kind}'. Valid kinds: {', '.join(KINDS)}.",
            )
        if kind not in kinds:
            kinds.append(kind)
    return kinds or None


def check_limit(limit) -> int | None:
    """``None`` or an int in core's 1..50 (the MCP tool's input is untrusted)."""
    if limit is None:
        return None
    try:
        value = int(limit)
    except (TypeError, ValueError):
        value = 0
    if not 1 <= value <= MAX_LIMIT:
        raise CinnaExit(EXIT_USAGE, "usage", f"limit must be an integer from 1 to {MAX_LIMIT}.")
    return value


def check_query(q: str) -> str:
    q = (q or "").strip()
    if not q or len(q) > MAX_QUERY:
        raise CinnaExit(
            EXIT_USAGE,
            "usage",
            f"The search text must be 1 to {MAX_QUERY} characters.",
        )
    return q


# ─── transport ───────────────────────────────────────────────────────────────


def search_agent(config, q: str, kinds: list[str] | None, limit: int | None) -> tuple[dict, SearchContext]:
    """Search for one agent with its CLI token (agent workspace, agent mcp-proxy)."""
    from cinna.client import PlatformClient

    with PlatformClient(config) as client:
        payload = client.search_capabilities(config.agent_id, q, kinds, limit)
    ctx = SearchContext(
        mode="agent",
        frontend_url=(config.frontend_url or config.platform_url or "").rstrip("/"),
        agent_id=config.agent_id,
        agent_name=config.agent_name,
    )
    return payload, ctx


def search_account(account_cfg, q: str, kinds: list[str] | None, limit: int | None) -> tuple[dict, SearchContext]:
    """Search as the account user through the api-proxy (account workspace)."""
    from cinna.client import AccountClient

    with AccountClient(account_cfg) as client:
        payload = client.search_capabilities(q, kinds, limit)
    ctx = SearchContext(
        mode="account",
        frontend_url=(account_cfg.frontend_url or account_cfg.platform_url or "").rstrip("/"),
    )
    return payload, ctx


def search_here(q: str, kinds: list[str] | None, limit: int | None) -> tuple[dict, SearchContext]:
    """Search with whichever workspace the cwd is in.

    An agent workspace wins over the account workspace that usually holds it
    (``<account>/agents/<name>``): its rows carry this agent's install state.
    """
    from cinna.config import find_workspace_root, load_config
    from cinna.errors import AccountConfigNotFoundError, ConfigNotFoundError

    try:
        root = find_workspace_root()
    except ConfigNotFoundError:
        from cinna.account import find_account_root, load_account_config

        try:
            account_root = find_account_root()
        except AccountConfigNotFoundError:
            raise ConfigNotFoundError() from None
        return search_account(load_account_config(account_root), q, kinds, limit)
    return search_agent(load_config(root), q, kinds, limit)


# ─── enable hints ────────────────────────────────────────────────────────────


def _ref_id(ref: str) -> str:
    """The id after the ref's ``<prefix>:`` (``core-catalog:<uuid>`` → ``<uuid>``)."""
    return ref.split(":", 1)[1] if ":" in ref else ref


def _shell_word(value: str) -> str:
    """Quote a name for a copy-pasteable command when the shell would split or expand it."""
    import shlex

    return shlex.quote(value)


def enable_hint(row: dict, ctx: SearchContext) -> str:
    """How to enable this row from here: a CLI command, or the web page.

    Knowledge and agent rows carry core's own ``web_url``. A catalog skill has
    a CLI verb (`cinna skills install`); a marketplace plugin or directory
    connector is added on the agent's Addons tab in the web app. Own agents
    can be handed work from an account workspace with `cinna delegation`.
    """
    kind = row.get("kind")
    state = row.get("installed_state")
    actions = row.get("actions") or []
    source_type = (row.get("source") or {}).get("type")
    ref = str(row.get("ref") or "")
    web_url = row.get("web_url")
    agent_word = _shell_word(ctx.agent_name) if ctx.agent_name else "<agent>"
    addons_page = (
        f"{ctx.frontend_url}/agent/{ctx.agent_id}#addons"
        if ctx.agent_id
        else f"{ctx.frontend_url}/agent/<agent-id>#addons"
    )

    if state == "installed":
        return "already installed on this agent"
    if state == "installed_needs_setup":
        return f"installed; finish its setup on {addons_page}"

    if kind == "skill" and source_type == "catalog":
        return f"cinna skills install {agent_word} {_ref_id(ref)}"
    if kind in ("plugin", "skill", "mcp"):
        return f"add it on the agent's Addons tab: {addons_page}"

    if kind == "agent":
        info = row.get("agent") or {}
        if (
            ctx.mode == "account"
            and "delegate" in actions
            and info.get("agent_id")
        ):
            return (
                f"cinna delegation create --target {info['agent_id']} "
                '--id <key> --title "…" --brief "…"'
            )
        if web_url:
            return f"open {web_url}"

    if kind == "knowledge" and web_url:
        return f"read it at {web_url}"

    return f"open {web_url}" if web_url else "enable it in the web app"


# ─── rendering ───────────────────────────────────────────────────────────────


def _clip(text, limit: int = 120) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _source_label(row: dict) -> str:
    source = row.get("source") or {}
    name = source.get("name") or source.get("type") or ""
    trust = source.get("trust")
    return f"{name} ({trust})" if trust else name


def _kind_label(row: dict) -> str:
    kind = row.get("kind") or "?"
    sub = (row.get("agent") or {}).get("sub_kind")
    return f"{kind} · {sub.replace('_', ' ')}" if sub else kind


def format_rows(payload: dict, ctx: SearchContext) -> str:
    """Plain-text listing for an LLM caller (the mcp-proxy tool).

    One block per row: title, kind, ref, source, summary, state, and the
    enable hint. Warnings (``knowledge_unavailable``) are reported first so a
    missing kind is not read as "nothing exists".
    """
    rows = payload.get("data") or []
    lines: list[str] = []
    for warning in payload.get("warnings") or []:
        lines.append(f"warning: {warning}")
    if not rows:
        lines.append("No capabilities found.")
        return "\n".join(lines)
    for i, row in enumerate(rows, 1):
        lines.append(f"{i}. {row.get('title') or row.get('name')} [{_kind_label(row)}]")
        lines.append(f"   ref: {row.get('ref')}")
        lines.append(f"   source: {_source_label(row)}")
        if row.get("summary"):
            lines.append(f"   summary: {row['summary']}")
        creds = ((row.get("requires") or {}).get("credentials")) or []
        names = [
            str(c.get("type") or c.get("slot")) if isinstance(c, dict) else str(c)
            for c in creds
        ]
        if names:
            lines.append("   needs credentials: " + ", ".join(names))
        if row.get("installed_state"):
            lines.append(f"   state: {row['installed_state']}")
        lines.append(f"   enable: {enable_hint(row, ctx)}")
    return "\n".join(lines)


def run_capabilities_search(
    q: str, kinds_raw: str | None, limit: int | None
) -> None:
    """`cinna capabilities search` — print the table, or core's JSON verbatim."""
    from rich.table import Table

    q = check_query(q)
    kinds = parse_kinds(kinds_raw)

    with console.spinner("Searching capabilities..."):
        payload, ctx = search_here(q, kinds, limit)

    if console.json_mode:
        # Core's `{data, count, policy, warnings}` as it came: a driver reads
        # the same shape the web and the agent tools do.
        console.emit_json(payload)
        return

    rows = payload.get("data") or []
    for warning in payload.get("warnings") or []:
        if warning == "knowledge_unavailable":
            console.console.print(
                "[yellow]Knowledge search is unavailable on this server; "
                "no knowledge rows are shown.[/yellow]"
            )
        else:
            console.console.print(f"[yellow]Warning: {escape(str(warning))}[/yellow]")

    if not rows:
        console.console.print(f"[dim]No capabilities match '{escape(q)}'.[/dim]")
        return

    where = f"agent {ctx.agent_name}" if ctx.mode == "agent" else "this account"
    table = Table(
        title=f"Capabilities for {escape(where)} matching '{escape(q)}' ({len(rows)})",
        title_style="bold",
    )
    table.add_column("#", style="dim", justify="right")
    table.add_column("Capability", overflow="fold")
    table.add_column("Kind")
    table.add_column("Source")
    if ctx.mode == "agent":
        table.add_column("State")

    for i, row in enumerate(rows, 1):
        cell = escape(str(row.get("title") or row.get("name") or ""))
        summary = _clip(row.get("summary"))
        if summary:
            cell += f"\n[dim]{escape(summary)}[/dim]"
        cols = [str(i), cell, escape(_kind_label(row)), escape(_source_label(row))]
        if ctx.mode == "agent":
            cols.append(escape(str(row.get("installed_state") or "—")))
        table.add_row(*cols)

    console.console.print(table)
    # Below the table, unwrapped: a command or URL folded inside a cell
    # cannot be copied as one line.
    console.console.print("[bold]Enable[/bold]")
    for i, row in enumerate(rows, 1):
        console.console.print(
            f"  {i}. {escape(enable_hint(row, ctx))}", soft_wrap=True
        )


__all__ = [
    "KINDS",
    "SearchContext",
    "enable_hint",
    "format_rows",
    "parse_kinds",
    "run_capabilities_search",
    "search_account",
    "search_agent",
    "search_here",
]
