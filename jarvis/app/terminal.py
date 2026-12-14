"""Typer terminal client for Jarvis Phase 0."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Annotated

import httpx
import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from jarvis.app.call_preview import describe_call
from jarvis.app.daemon import run_daemon
from jarvis.config.env_file import EnvFileError, load_env_file
from jarvis.config.manager import load_config
from jarvis.config.secrets import SecretManager

try:
    load_env_file()
except EnvFileError as _env_error:
    sys.stderr.write(f"Error: {_env_error}\n")
    raise SystemExit(1) from None

app = typer.Typer(help="Jarvis local assistant.")
config_app = typer.Typer(help="Configuration commands.")
workspace_app = typer.Typer(help="Workspace management.")
project_app = typer.Typer(help="Project management.")
memory_app = typer.Typer(help="Memory management.")
task_app = typer.Typer(help="Task execution and planning.")


def _use_utf8_output() -> None:
    # Redirected output on Windows defaults to the ANSI code page, which cannot encode the
    # box-drawing characters Rich prints.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


_use_utf8_output()
console = Console()


def _get_api_client(config_path: Path | None = None) -> httpx.Client:
    jarvis_config = load_config(config_path)
    secret_manager = SecretManager()
    host = jarvis_config.server.host
    # A wildcard bind address is not a destination (Windows refuses to connect to it).
    host = {"0.0.0.0": "127.0.0.1", "::": "::1", "[::]": "[::1]"}.get(host, host)
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"  # IPv6 literal, e.g. ::1
    base_url = f"http://{host}:{jarvis_config.server.port}"
    token = secret_manager.get_api_token()
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    # trust_env=False: the daemon is on this computer, so a system/environment HTTP proxy
    # (common on corporate Windows machines) must never be used to reach it.
    return httpx.Client(base_url=base_url, headers=headers, timeout=10.0, trust_env=False)


def _handle_api_error(e: Exception) -> None:
    if isinstance(e, httpx.HTTPStatusError):
        if e.response.status_code == 401:
            console.print(Panel("Unauthorized: Valid local API token required.", title="Error", style="red"))
        elif e.response.status_code == 400:
            console.print(Panel(f"Bad Request: {e.response.json().get('detail', 'Unknown error')}", title="Error", style="red"))
        elif e.response.status_code == 409:
            detail = e.response.json().get("detail", "Unknown error")
            console.print(Panel(f"Conflict: {detail}", title="Error", style="red"))
        else:
            console.print(Panel(f"API Error: {e.response.status_code} - {e.response.text}", title="Error", style="red"))
    else:
        console.print(Panel("Jarvis daemon is not reachable. Start it with `jarvis daemon`.", title="Error", style="red"))


@app.command()
def daemon(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to a Jarvis config TOML file."),
    ] = None,
) -> None:
    """Start the local Jarvis daemon."""
    run_daemon(config)


@app.command()
def status(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to a Jarvis config TOML file."),
    ] = None,
) -> None:
    """Show daemon status."""
    with _get_api_client(config) as client:
        try:
            resp_status = client.get("/v1/status")
            resp_status.raise_for_status()
            status_data = resp_status.json()

            resp_projects = client.get("/v1/projects")
            resp_projects.raise_for_status()
            projects = resp_projects.json()

            resp_current = client.get("/v1/projects/current")
            resp_current.raise_for_status()
            current_project_id = resp_current.json()["id"]

            resp_workspaces = client.get("/v1/workspaces")
            resp_workspaces.raise_for_status()
            workspaces = resp_workspaces.json()

            current_project_name = "None"
            if current_project_id:
                for p in projects:
                    if p["id"] == current_project_id:
                        current_project_name = p["name"]
                        break

            table = Table(title="Jarvis Status", show_header=False)
            table.add_row("Status", "[green]Online[/green]")
            table.add_row("Version", status_data["version"])
            table.add_row("Current Project", f"[cyan]{current_project_name}[/cyan]")
            table.add_row("Projects", str(len(projects)))
            table.add_row("Workspaces", str(len(workspaces)))
            
            # Providers
            for p in status_data.get("providers", []):
                p_status = "[green]Ready[/green]" if p["available"] else f"[red]Error: {p['error']}[/red]"
                table.add_row(f"Provider: {p['name']}", p_status)
                
            console.print(table)

        except Exception as e:
            _handle_api_error(e)


@workspace_app.command("add")
def workspace_add(
    path: str,
    name: str = typer.Option(None, "--name", "-n", help="Optional name for the workspace."),
    config: Path | None = typer.Option(None, "--config", "-c"),
) -> None:
    """Register a new workspace."""
    # Resolved here: the daemon's working directory is unrelated to the user's.
    path = os.path.abspath(os.path.expanduser(path))
    if not name:
        name = Path(path).name

    with _get_api_client(config) as client:
        try:
            resp = client.post("/v1/workspaces", json={"name": name, "path": path})
            resp.raise_for_status()
            console.print(f"[green]Registered workspace:[/green] {name} ({resp.json()['path']})")
        except Exception as e:
            _handle_api_error(e)


@workspace_app.command("list")
def workspace_list(config: Path | None = typer.Option(None, "--config", "-c")) -> None:
    """List all registered workspaces."""
    with _get_api_client(config) as client:
        try:
            resp = client.get("/v1/workspaces")
            resp.raise_for_status()
            workspaces = resp.json()

            if not workspaces:
                console.print("No workspaces registered.")
                return

            table = Table(title="Workspaces")
            table.add_column("ID", style="dim")
            table.add_column("Name", style="cyan")
            table.add_column("Path")
            table.add_column("Status")

            for w in workspaces:
                status_str = "[green]Enabled[/green]" if w["enabled"] else "[red]Disabled[/red]"
                table.add_row(w["id"][:8], w["name"], w["path"], status_str)
            console.print(table)
        except Exception as e:
            _handle_api_error(e)


@workspace_app.command("attach")
def workspace_attach(
    workspace_id: str,
    project: str = typer.Option(..., "--project", "-p", help="Project ID or name to attach to."),
    config: Path | None = typer.Option(None, "--config", "-c"),
) -> None:
    """Attach a workspace to a project."""
    # This is an alias functionality-wise to `project link-workspace`, so we just call it.
    project_link_workspace(project_id=project, workspace_id=workspace_id, config=config)


@workspace_app.command("remove")
def workspace_remove(
    workspace_id: str, config: Path | None = typer.Option(None, "--config", "-c")
) -> None:
    """Remove a workspace."""
    with _get_api_client(config) as client:
        try:
            resp = client.delete(f"/v1/workspaces/{workspace_id}")
            resp.raise_for_status()
            console.print(f"[green]Removed workspace:[/green] {workspace_id}")
        except Exception as e:
            # Try to resolve by name if ID fails? (Future enhancement)
            _handle_api_error(e)


@project_app.command("create")
def project_create(
    name: str,
    description: str = typer.Option(None, "--description", "-d"),
    config: Path | None = typer.Option(None, "--config", "-c"),
) -> None:
    """Create a new project."""
    with _get_api_client(config) as client:
        try:
            resp = client.post("/v1/projects", json={"name": name, "description": description})
            resp.raise_for_status()
            console.print(f"[green]Created project:[/green] {name}")
        except Exception as e:
            _handle_api_error(e)


@project_app.command("list")
def project_list(config: Path | None = typer.Option(None, "--config", "-c")) -> None:
    """List all projects."""
    with _get_api_client(config) as client:
        try:
            resp_projects = client.get("/v1/projects")
            resp_projects.raise_for_status()
            projects = resp_projects.json()

            resp_current = client.get("/v1/projects/current")
            resp_current.raise_for_status()
            current_id = resp_current.json()["id"]

            if not projects:
                console.print("No projects found.")
                return

            table = Table(title="Projects")
            table.add_column("Current", justify="center")
            table.add_column("ID", style="dim")
            table.add_column("Name", style="cyan")
            table.add_column("Status")

            for p in projects:
                is_current = "*" if p["id"] == current_id else ""
                table.add_row(is_current, p["id"][:8], p["name"], p["status"])
            console.print(table)
        except Exception as e:
            _handle_api_error(e)


@project_app.command("switch")
@project_app.command("use")
@project_app.command("select")
def project_switch(
    name: str, config: Path | None = typer.Option(None, "--config", "-c")
) -> None:
    """Switch to a different project."""
    with _get_api_client(config) as client:
        try:
            # Resolve name to ID
            resp_projects = client.get("/v1/projects")
            resp_projects.raise_for_status()
            projects = resp_projects.json()

            project_id = None
            for p in projects:
                if p["name"].lower() == name.lower() or p["id"].startswith(name):
                    project_id = p["id"]
                    name = p["name"]
                    break
            
            if not project_id:
                console.print(f"[red]Project not found:[/red] {name}")
                return

            resp = client.post("/v1/projects/current", json={"id": project_id})
            resp.raise_for_status()
            console.print(f"[green]Switched to project:[/green] {name}")
        except Exception as e:
            _handle_api_error(e)


@project_app.command("link-workspace")
def project_link_workspace(
    project_id: str,
    workspace_id: str,
    config: Path | None = typer.Option(None, "--config", "-c"),
) -> None:
    """Link a workspace to a project."""
    with _get_api_client(config) as client:
        try:
            # We assume project_id and workspace_id are correct exact IDs or short IDs.
            # To be robust, we could resolve them, but let's just use them if they exist.
            # It's better to try to resolve them to full IDs first.
            
            # Resolve project ID
            resp_projects = client.get("/v1/projects")
            resp_projects.raise_for_status()
            full_project_id = project_id
            for p in resp_projects.json():
                if p["id"].startswith(project_id) or p["name"].lower() == project_id.lower():
                    full_project_id = p["id"]
                    break
                    
            # Resolve workspace ID
            resp_workspaces = client.get("/v1/workspaces")
            resp_workspaces.raise_for_status()
            full_workspace_id = workspace_id
            for w in resp_workspaces.json():
                if w["id"].startswith(workspace_id) or w["name"].lower() == workspace_id.lower():
                    full_workspace_id = w["id"]
                    break

            resp = client.post(f"/v1/projects/{full_project_id}/workspaces/{full_workspace_id}")
            resp.raise_for_status()
            console.print(f"[green]Successfully linked workspace[/green] {full_workspace_id[:8]} [green]to project[/green] {full_project_id[:8]}")
        except Exception as e:
            _handle_api_error(e)


@config_app.command("show")
def config_show(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to a Jarvis config TOML file."),
    ] = None,
) -> None:
    """Show public, non-secret configuration."""
    jarvis_config = load_config(config)
    console.print_json(data=jarvis_config.public_dict())


@memory_app.command("search")
def memory_search(
    query: str,
    project: str = typer.Option(None, "--project", "-p", help="Filter by project name or ID."),
    limit: int = typer.Option(20, "--limit", "-l"),
    config: Path | None = typer.Option(None, "--config", "-c"),
) -> None:
    """Search long-term memory."""
    with _get_api_client(config) as client:
        try:
            params = {"q": query, "limit": limit}
            if project:
                # Resolve project name to ID if needed
                resp_projects = client.get("/v1/projects")
                resp_projects.raise_for_status()
                for p in resp_projects.json():
                    if p["name"].lower() == project.lower() or p["id"].startswith(project):
                        params["project_id"] = p["id"]
                        break

            resp = client.get("/v1/memory/search", params=params)
            resp.raise_for_status()
            results = resp.json()

            if not results:
                console.print(f"No memories found matching: [bold]{query}[/bold]")
                return

            table = Table(title=f"Memory Search: {query}")
            table.add_column("Score", justify="right", style="dim")
            table.add_column("Type", style="cyan")
            table.add_column("Title/Content")
            
            for r in results:
                title = r["title"] or ""
                content = r["content"]
                display = f"[bold]{title}[/bold]\n{content}" if title else content
                table.add_row(f"{r['relevance_score']:.2f}", r["memory_type"], display)
            console.print(table)
        except Exception as e:
            _handle_api_error(e)


@memory_app.command("proposals")
def memory_proposals(config: Path | None = typer.Option(None, "--config", "-c")) -> None:
    """List pending memory proposals."""
    with _get_api_client(config) as client:
        try:
            resp = client.get("/v1/memory/proposals")
            resp.raise_for_status()
            proposals = resp.json()

            if not proposals:
                console.print("No pending memory proposals.")
                return

            table = Table(title="Pending Memory Proposals")
            table.add_column("ID", style="dim")
            table.add_column("Type", style="cyan")
            table.add_column("Proposed Content")
            table.add_column("Reason", style="italic")

            for p in proposals:
                table.add_row(p["id"][:8], p["memory_type"], p["proposed_content"], p["reason"])
            console.print(table)
        except Exception as e:
            _handle_api_error(e)


@memory_app.command("approve")
def memory_approve(
    proposal_id: str,
    title: str = typer.Option(None, "--title", "-t", help="Optional title for the memory."),
    config: Path | None = typer.Option(None, "--config", "-c"),
) -> None:
    """Approve a memory proposal."""
    with _get_api_client(config) as client:
        try:
            # Try to resolve short ID
            if len(proposal_id) < 36:
                resp_p = client.get("/v1/memory/proposals")
                resp_p.raise_for_status()
                for p in resp_p.json():
                    if p["id"].startswith(proposal_id):
                        proposal_id = p["id"]
                        break

            resp = client.post(f"/v1/memory/proposals/{proposal_id}/approve", json={"title": title})
            resp.raise_for_status()
            console.print(f"[green]Approved memory proposal:[/green] {proposal_id[:8]}")
        except Exception as e:
            _handle_api_error(e)


@memory_app.command("deny")
def memory_deny(
    proposal_id: str,
    reason: str = typer.Option(None, "--reason", "-r"),
    config: Path | None = typer.Option(None, "--config", "-c"),
) -> None:
    """Deny a memory proposal."""
    with _get_api_client(config) as client:
        try:
            # Try to resolve short ID
            if len(proposal_id) < 36:
                resp_p = client.get("/v1/memory/proposals")
                resp_p.raise_for_status()
                for p in resp_p.json():
                    if p["id"].startswith(proposal_id):
                        proposal_id = p["id"]
                        break

            resp = client.post(f"/v1/memory/proposals/{proposal_id}/deny", json={"reason": reason})
            resp.raise_for_status()
            console.print(f"[green]Denied memory proposal:[/green] {proposal_id[:8]}")
        except Exception as e:
            _handle_api_error(e)


@memory_app.command("list")
def memory_list(
    project: str = typer.Option(None, "--project", "-p"),
    limit: int = typer.Option(50, "--limit", "-l"),
    config: Path | None = typer.Option(None, "--config", "-c"),
) -> None:
    """List long-term memories."""
    with _get_api_client(config) as client:
        try:
            params = {"limit": limit}
            if project:
                resp_projects = client.get("/v1/projects")
                resp_projects.raise_for_status()
                for p in resp_projects.json():
                    if p["name"].lower() == project.lower() or p["id"].startswith(project):
                        params["project_id"] = p["id"]
                        break

            resp = client.get("/v1/memory/long-term", params=params)
            resp.raise_for_status()
            memories = resp.json()

            if not memories:
                console.print("No long-term memories found.")
                return

            table = Table(title="Long-Term Memories")
            table.add_column("ID", style="dim")
            table.add_column("Type", style="cyan")
            table.add_column("Title")
            table.add_column("Content", max_width=60)

            for m in memories:
                table.add_row(m["id"][:8], m["memory_type"], m["title"] or "", m["content"])
            console.print(table)
        except Exception as e:
            _handle_api_error(e)


@memory_app.command("remove")
def memory_remove(
    memory_id: str, config: Path | None = typer.Option(None, "--config", "-c")
) -> None:
    """Remove a long-term memory."""
    with _get_api_client(config) as client:
        try:
            # Try to resolve short ID
            if len(memory_id) < 36:
                resp_m = client.get("/v1/memory/long-term")
                resp_m.raise_for_status()
                for m in resp_m.json():
                    if m["id"].startswith(memory_id):
                        memory_id = m["id"]
                        break

            resp = client.delete(f"/v1/memory/long-term/{memory_id}")
            resp.raise_for_status()
            console.print(f"[green]Removed memory:[/green] {memory_id[:8]}")
        except Exception as e:
            _handle_api_error(e)


_CALL_LINE_STYLES = {"add": "green", "del": "red", "meta": "dim", "plain": ""}


def _print_call(step: dict) -> None:
    """Print what a tool call will do: its arguments, or the diff for a file edit, and its risk.
    Printed as plain text (never console markup), in full."""
    risk = step.get("risk_level")
    header = f"{step.get('tool_name') or 'call'}" + (f"  (risk: {risk})" if risk else "")
    console.print(Text(header, style="bold yellow"))
    for kind, text in describe_call(
        step.get("tool_name"), step.get("input_json"), step.get("preview")
    ):
        console.print(Text("  " + text, style=_CALL_LINE_STYLES.get(kind, "")))


def _print_final_answer(task: dict) -> None:
    answer = task.get("final_answer")
    if answer:
        console.print(Text("\nAnswer:", style="bold green"))
        console.print(Text(str(answer)))


def _find_step(steps: object, step_id: str) -> dict | None:
    """The step whose id is `step_id` (or starts with it), if the task's steps list has it."""
    if not isinstance(steps, list):
        return None
    for s in steps:
        if isinstance(s, dict) and str(s.get("id", "")).startswith(step_id):
            return s
    return None


def _waiting_call(steps: object, step_id: str) -> dict | None:
    """The step to show before deciding it: only one that is really waiting for a decision.
    Anything else is left to the server's refusal rather than presented as being decided."""
    step = _find_step(steps, step_id)
    return step if step is not None and step.get("status") == "waiting_for_approval" else None


def _approve_all(client: httpx.Client, task_id: str, task_steps: list[dict]) -> None:
    """Show every call the task is waiting on, ask once, then approve exactly those calls.

    Only calls asked in the Batch tier can be approved together. If any waiting call is not,
    nothing is approved: an Always-ask call is decided on its own (decision 8)."""
    waiting = [s for s in task_steps if s.get("status") == "waiting_for_approval"]
    if not waiting:
        console.print("[red]Error:[/red] This task is not waiting for approval of a tool call.")
        raise typer.Exit(1)
    console.print(Text(f"{len(waiting)} call(s) waiting:", style="bold"))
    for number, s in enumerate(waiting, start=1):
        console.print(Text(f"[{number}/{len(waiting)}] step {str(s['id'])[:8]}", style="bold"))
        _print_call(s)
    alone = [s for s in waiting if s.get("tier") != "batch"]
    if alone:
        console.print(
            "[red]Error:[/red] "
            + ", ".join(str(s["id"])[:8] for s in alone)
            + " must be decided on its own (Always ask). Nothing was approved; use "
            + f"`jarvis task approve {task_id[:8]} --step <id>`."
        )
        raise typer.Exit(1)
    if not typer.confirm(f"Approve all {len(waiting)} call(s) shown above?", default=False):
        console.print("Nothing was approved.")
        return
    resp = client.post(
        f"/v1/tasks/{task_id}/steps/batch",
        json={"approve": [str(s["id"]) for s in waiting], "deny": []},
    )
    resp.raise_for_status()
    console.print(f"[green]Approved {len(waiting)} call(s).[/green]")


@task_app.command("submit")
def task_submit(
    request: str,
    project: str = typer.Option(None, "--project", "-p", help="Filter by project name or ID."),
    config: Path | None = typer.Option(None, "--config", "-c"),
) -> None:
    """Submit a new task."""
    with _get_api_client(config) as client:
        try:
            params = {"user_request": request}
            if project:
                resp_projects = client.get("/v1/projects")
                resp_projects.raise_for_status()
                for p in resp_projects.json():
                    if p["name"].lower() == project.lower() or p["id"].startswith(project):
                        params["project_id"] = p["id"]
                        break

            resp = client.post("/v1/tasks", json=params)
            resp.raise_for_status()
            task_id = resp.json()["id"]
            console.print(f"[green]Task submitted:[/green] {task_id[:8]}")
        except Exception as e:
            _handle_api_error(e)


@task_app.command("list")
def task_list(
    status: str = typer.Option(None, "--status", "-s"),
    limit: int = typer.Option(50, "--limit", "-l"),
    config: Path | None = typer.Option(None, "--config", "-c"),
) -> None:
    """List tasks."""
    with _get_api_client(config) as client:
        try:
            params = {"limit": limit}
            if status:
                params["status"] = status
            resp = client.get("/v1/tasks", params=params)
            resp.raise_for_status()
            tasks = resp.json()

            if not tasks:
                console.print("No tasks found.")
                return

            table = Table(title="Tasks")
            table.add_column("ID", style="dim")
            table.add_column("Status", style="cyan")
            table.add_column("Title")

            for t in tasks:
                table.add_row(t["id"][:8], t["status"], t["title"])
            console.print(table)
        except Exception as e:
            _handle_api_error(e)


@task_app.command("status")
def task_status(
    task_id: str,
    config: Path | None = typer.Option(None, "--config", "-c"),
) -> None:
    """Get task status and steps."""
    with _get_api_client(config) as client:
        try:
            if len(task_id) < 36:
                resp_t = client.get("/v1/tasks")
                resp_t.raise_for_status()
                for t in resp_t.json():
                    if t["id"].startswith(task_id):
                        task_id = t["id"]
                        break

            resp = client.get(f"/v1/tasks/{task_id}")
            resp.raise_for_status()
            task = resp.json()

            console.print(f"[bold]Task:[/bold] {task['title']} ({task['id'][:8]})")
            console.print(f"[bold]Status:[/bold] {task['status']}")
            
            steps = task.get("steps", [])
            if not steps:
                console.print("No steps yet.")
                return

            table = Table(title="Steps")
            table.add_column("#", justify="right", style="dim")
            table.add_column("Status", style="cyan")
            table.add_column("Title")
            
            for s in steps:
                table.add_row(str(s["step_index"]), s["status"], s["title"])
            console.print(table)
        except Exception as e:
            _handle_api_error(e)


@task_app.command("show")
def task_show(
    task_id: str,
    config: Path | None = typer.Option(None, "--config", "-c"),
) -> None:
    """Show detailed task information, project metadata, and step breakdown."""
    with _get_api_client(config) as client:
        try:
            if len(task_id) < 36:
                resp_t = client.get("/v1/tasks")
                resp_t.raise_for_status()
                for t in resp_t.json():
                    if t["id"].startswith(task_id):
                        task_id = t["id"]
                        break

            resp = client.get(f"/v1/tasks/{task_id}")
            resp.raise_for_status()
            task = resp.json()

            console.print(f"[bold]Task ID:[/bold] {task['id']}")
            console.print(f"[bold]Title:[/bold] {task['title']}")
            console.print(f"[bold]User Request:[/bold] {task.get('user_request', '-')}")
            console.print(f"[bold]Status:[/bold] {task['status']}")
            if task.get("project_id"):
                console.print(f"[bold]Project ID:[/bold] {task['project_id']}")

            steps = task.get("steps", [])
            if not steps:
                console.print("No steps yet.")
                _print_final_answer(task)
                return

            table = Table(title="Task Steps")
            table.add_column("#", justify="right", style="dim")
            table.add_column("Step ID", style="dim")
            table.add_column("Status", style="cyan")
            table.add_column("Title")
            table.add_column("Tool")
            table.add_column("Details / Error", max_width=60)

            waiting_steps = []
            for s in steps:
                step_id_display = s["id"]
                if s["status"] == "waiting_for_approval":
                    step_id_display = f"[bold yellow]{s['id']}[/bold yellow]"
                    waiting_steps.append(s)

                tool_display = s.get("tool_name") or "-"
                
                details = []
                if s.get("error"):
                    details.append(f"[red]Error: {s['error']}[/red]")
                elif s.get("output_json"):
                    out = s["output_json"]
                    if len(out) > 80:
                        out = out[:77] + "..."
                    details.append(f"Output: {out}")
                
                table.add_row(
                    str(s["step_index"]),
                    step_id_display,
                    s["status"],
                    s["title"],
                    tool_display,
                    "\n".join(details) if details else "-"
                )

            console.print(table)

            if waiting_steps:
                console.print("\n[yellow]Steps Waiting for Approval:[/yellow]")
                for ws in waiting_steps:
                    _print_call(ws)
                    console.print(f"  To approve: [bold]uv run jarvis task approve {task['id'][:8]} --step {ws['id']}[/bold]")

            _print_final_answer(task)

        except Exception as e:
            _handle_api_error(e)



@task_app.command("approve")
def task_approve(
    task_id: str,
    step: str | None = typer.Option(None, "--step", "-s", help="Approve a specific step (tool approval)."),
    approve_all: bool = typer.Option(
        False, "--all", "-a", help="Show every waiting call, then approve them all with one yes."
    ),
    config: Path | None = typer.Option(None, "--config", "-c"),
) -> None:
    """Approve the tool call a paused task is waiting on (or, with --all, every waiting one)."""
    if approve_all and step:
        console.print("[red]Error:[/red] --all approves every waiting call; leave out --step.")
        raise typer.Exit(1)
    with _get_api_client(config) as client:
        try:
            if len(task_id) < 36:
                resp_t = client.get("/v1/tasks")
                resp_t.raise_for_status()
                for t in resp_t.json():
                    if t["id"].startswith(task_id):
                        task_id = t["id"]
                        break

            resp_s = client.get(f"/v1/tasks/{task_id}")
            resp_s.raise_for_status()
            task_steps = resp_s.json().get("steps", [])

            if approve_all:
                _approve_all(client, task_id, task_steps)
                return

            if not step:
                # Tasks have no plan to approve: the only thing to approve is a tool call
                # the task is waiting on. Use it if there is exactly one.
                waiting = [
                    s for s in task_steps
                    if s["status"] == "waiting_for_approval"
                ]
                if len(waiting) != 1:
                    console.print(
                        "[red]Error:[/red] "
                        + (
                            "This task is not waiting for approval of a tool call."
                            if not waiting
                            else "Several steps are waiting; choose one with --step."
                        )
                    )
                    raise typer.Exit(1)
                step = waiting[0]["id"]
            elif len(step) < 36:
                for s in task_steps:
                    if s["id"].startswith(step):
                        step = s["id"]
                        break

            # Show exactly what is being approved before approving it.
            shown = _waiting_call(task_steps, step)
            if shown is not None:
                console.print(Text("Approving:", style="bold"))
                _print_call(shown)
            resp = client.post(f"/v1/tasks/{task_id}/steps/{step}/approve", json={"reason": None})
            resp.raise_for_status()
            console.print(f"[green]Task step approved:[/green] {step[:8]}")
        except typer.Exit:
            raise
        except Exception as e:
            _handle_api_error(e)

@task_app.command("deny")
def task_deny(
    task_id: str,
    step: str = typer.Option(..., "--step", "-s", help="Deny a specific step (tool approval)."),
    reason: str | None = typer.Option(None, "--reason", "-r", help="Reason for denying the step."),
    config: Path | None = typer.Option(None, "--config", "-c"),
) -> None:
    """Deny a tool execution step."""
    with _get_api_client(config) as client:
        try:
            if len(task_id) < 36:
                resp_t = client.get("/v1/tasks")
                resp_t.raise_for_status()
                for t in resp_t.json():
                    if t["id"].startswith(task_id):
                        task_id = t["id"]
                        break
            
            resp_s = client.get(f"/v1/tasks/{task_id}")
            resp_s.raise_for_status()
            task_steps = resp_s.json().get("steps", [])
            if len(step) < 36:
                for s in task_steps:
                    if s["id"].startswith(step):
                        step = s["id"]
                        break

            shown = _waiting_call(task_steps, step)
            if shown is not None:
                console.print(Text("Denying:", style="bold"))
                _print_call(shown)
            resp = client.post(f"/v1/tasks/{task_id}/steps/{step}/deny", json={"reason": reason})
            resp.raise_for_status()
            console.print(f"[yellow]Task step denied:[/yellow] {step[:8]}")
        except Exception as e:
            _handle_api_error(e)


@task_app.command("resume")
def task_resume(
    task_id: str,
    config: Path | None = typer.Option(None, "--config", "-c"),
) -> None:
    """Resume a paused task."""
    with _get_api_client(config) as client:
        try:
            if len(task_id) < 36:
                resp_t = client.get("/v1/tasks")
                resp_t.raise_for_status()
                for t in resp_t.json():
                    if t["id"].startswith(task_id):
                        task_id = t["id"]
                        break

            resp = client.post(f"/v1/tasks/{task_id}/resume")
            resp.raise_for_status()
            console.print(f"[green]Task resumed:[/green] {task_id[:8]}")
        except Exception as e:
            _handle_api_error(e)


@task_app.command("cancel")
def task_cancel(
    task_id: str,
    config: Path | None = typer.Option(None, "--config", "-c"),
) -> None:
    """Cancel a task."""
    with _get_api_client(config) as client:
        try:
            if len(task_id) < 36:
                resp_t = client.get("/v1/tasks")
                resp_t.raise_for_status()
                for t in resp_t.json():
                    if t["id"].startswith(task_id):
                        task_id = t["id"]
                        break

            resp = client.post(f"/v1/tasks/{task_id}/cancel")
            resp.raise_for_status()
            console.print(f"[green]Task cancelled:[/green] {task_id[:8]}")
        except Exception as e:
            _handle_api_error(e)


app.add_typer(config_app, name="config")
app.add_typer(workspace_app, name="workspace")
app.add_typer(project_app, name="project")
app.add_typer(memory_app, name="memory")
app.add_typer(task_app, name="task")

