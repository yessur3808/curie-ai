# cli/agent_cmd.py
"""
CLI interface to the Curie agent: interactive chat and single-message mode.
Works standalone (without a running daemon) or by calling the HTTP API if the
daemon is running on localhost:8000.

Features
--------
  - Rich-formatted responses in a panel with sender label
  - Per-message timestamps
  - Animated "Curie is thinking…" spinner while waiting for a reply
  - Graceful fallback when Rich is not installed
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

try:
    from rich.console import Console
    from rich.markdown import Markdown
    from rich.panel import Panel
    from rich import box

    RICH_AVAILABLE = True
    console = Console()
except ImportError:
    RICH_AVAILABLE = False
    console = None


def _timestamp() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _print_response(text: str, label: str = "Curie") -> None:
    ts = _timestamp()
    if RICH_AVAILABLE and console:
        console.print(
            Panel(
                Markdown(text),
                title=f"[cyan]{label}[/cyan]",
                subtitle=f"[dim]{ts}[/dim]",
                box=box.ROUNDED,
            )
        )
    else:
        print(f"\n[{ts}] {label}:\n{text}\n")


def _print_user_line(message: str) -> None:
    ts = _timestamp()
    if RICH_AVAILABLE and console:
        console.print(f"[bold green]You[/bold green]  [dim]{ts}[/dim]  {message}")
    else:
        print(f"[{ts}] You: {message}")


def _api_headers() -> dict[str, str]:
    token = os.getenv("CURIE_API_AUTH_TOKEN", "").strip()
    return {"Authorization": f"Bearer {token}"} if token else {}


def _probe_api_health(base_url: str = "http://127.0.0.1:8000") -> bool:
    """Return True if the Curie HTTP API /health endpoint responds 2xx."""
    try:
        import requests

        resp = requests.get(
            f"{base_url.rstrip('/')}/health",
            headers=_api_headers(),
            timeout=2,
        )
        return 200 <= resp.status_code < 300
    except Exception:
        return False


def _via_api(message: str, base_url: str = "http://127.0.0.1:8000") -> str | None:
    """Try to send a message through the running HTTP API. Returns None on error."""
    try:
        import requests

        resp = requests.post(
            f"{base_url.rstrip('/')}/chat",
            json={"message": message, "user_id": "cli_user"},
            headers=_api_headers(),
            timeout=60,
        )
        if resp.status_code == 200:
            data = resp.json()
            return (
                data.get("text")
                or data.get("response")
                or data.get("message")
                or str(data)
            )
    except Exception:
        pass
    return None


def _build_cli_input(message: str) -> dict:
    internal_id = os.getenv("MASTER_USER_ID", "").strip() or "cli_user"
    return {
        "platform": "api",
        "external_user_id": "cli_user",
        "external_chat_id": "cli_session",
        "message_id": str(uuid.uuid4()),
        "text": message,
        "timestamp": datetime.now(timezone.utc),
        "internal_id": internal_id,
    }


def _extract_workflow_text(result: object) -> str:
    if isinstance(result, dict):
        return str(result.get("text") or result.get("response") or "")
    return result if isinstance(result, str) else str(result)


def _via_workflow(message: str) -> str:
    """
    Invoke the ChatWorkflow directly in-process (no daemon needed).
    Falls back to a plain string on error.
    """
    try:
        repo_root = Path(__file__).resolve().parent.parent
        if str(repo_root) not in sys.path:
            sys.path.insert(0, str(repo_root))

        env_file = repo_root / ".env"
        if env_file.exists():
            try:
                from dotenv import load_dotenv

                load_dotenv(env_file)
            except ImportError:
                pass

        from utils.persona import load_persona
        from agent.chat_workflow import ChatWorkflow

        persona = load_persona()
        workflow = ChatWorkflow(persona=persona, max_history=5, enable_small_talk=False)
        result = asyncio.run(workflow.process_message(_build_cli_input(message)))
        return _extract_workflow_text(result)
    except Exception as e:
        return f"[error invoking workflow: {e}]"


def _fetch_with_spinner(
    message: str,
    *,
    use_api: bool,
    api_url: str,
    api_available: bool,
    workflow: object | None,
) -> str:
    """Fetch a response, showing a Rich spinner while waiting."""
    from cli.ui import spinner as _spinner  # noqa: PLC0415

    response: str = ""

    with _spinner("Curie is thinking…"):
        if use_api and api_available:
            resp = _via_api(message, api_url)
            if resp is not None:
                response = resp
            else:
                response = "[no response from daemon]"
        else:
            if workflow is not None:
                try:
                    result = asyncio.run(
                        workflow.process_message(_build_cli_input(message))  # type: ignore[union-attr]
                    )
                    response = _extract_workflow_text(result)
                except Exception as e:
                    response = f"[error: {e}]"
            else:
                response = _via_workflow(message)

    return response


def run_single_message(
    message: str, use_api: bool = True, api_url: str = "http://127.0.0.1:8000"
) -> None:
    """Send a single message to Curie and print the response."""
    _print_user_line(message)
    api_available = use_api and _probe_api_health(api_url)
    response = _fetch_with_spinner(
        message,
        use_api=use_api,
        api_url=api_url,
        api_available=api_available,
        workflow=None,
    )
    _print_response(response)


def run_interactive_chat(
    use_api: bool = True, api_url: str = "http://127.0.0.1:8000"
) -> None:
    """Start an interactive REPL-style chat session with Curie."""
    if RICH_AVAILABLE and console:
        console.print(
            Panel(
                "[bold cyan]Curie AI – Interactive Chat[/bold cyan]\n\n"
                "Type [bold]exit[/bold] or [bold]quit[/bold] to leave.  "
                "[bold]Ctrl-C[/bold] also works.\n"
                "[dim]Responses are rendered as Markdown.[/dim]",
                box=box.ROUNDED,
                padding=(1, 4),
            )
        )
    else:
        print("Curie AI – Interactive Chat (type 'exit' to quit)\n")

    # Check if the API daemon is reachable via GET /health (without generating a chat turn)
    _api_available = use_api and _probe_api_health(api_url)

    workflow = None
    if not _api_available:
        if RICH_AVAILABLE and console:
            console.print(
                "[yellow]⚠️  Daemon not reachable – running in-process.[/yellow]\n"
            )
        try:
            repo_root = Path(__file__).resolve().parent.parent
            sys.path.insert(0, str(repo_root))
            env_file = repo_root / ".env"
            if env_file.exists():
                try:
                    from dotenv import load_dotenv

                    load_dotenv(env_file)
                except ImportError:
                    pass
            from utils.persona import load_persona
            from agent.chat_workflow import ChatWorkflow

            persona = load_persona()
            workflow = ChatWorkflow(
                persona=persona, max_history=5, enable_small_talk=False
            )
        except Exception as e:
            print(f"Failed to initialize workflow: {e}")
            return

    while True:
        try:
            if RICH_AVAILABLE and console:
                console.print("[bold green]You ›[/bold green] ", end="")
            user_input = input()
        except (EOFError, KeyboardInterrupt):
            print()
            break

        if user_input.strip().lower() in ("exit", "quit", "bye", ":q"):
            if RICH_AVAILABLE and console:
                console.print("[dim]Goodbye 👋[/dim]")
            break
        if not user_input.strip():
            continue

        response = _fetch_with_spinner(
            user_input,
            use_api=use_api,
            api_url=api_url,
            api_available=_api_available,
            workflow=workflow,
        )
        _print_response(response)
