"""Everything that touches the Microsoft Copilot SDK 2.0 (pip install microsoft-copilot-sdk).

The action asks the SDK for a locked-down agent instead of building guardrails itself:

- CopilotClient(mode="empty"): no ambient tools, files or instructions. The runtime runs
  in this process (RuntimeConnection.for_default) and has no identity of its own; each
  session gets the token through github={"token": ...}.
- agents.directories / agents.selected: the Issue Planner and the Issue Implementer are
  Markdown agent files in agents/ (prompt, tools, preloaded skill from skills.directories).
  No agent is defined in code, and the repository's own .github/agents/ is not loaded
  because configuration discovery stays off.
- tools.available_tools: the cap for every agent file; bash only inside the sandbox.
- permissions.on_request: typed permission requests. Reads stay in the repository, writes
  stay out of .git/ and .github/workflows/, everything else is rejected.
- permissions.sandbox (experimental): the implementer's shell runs in the runtime's
  sandbox without network access and with a read-only .git/. No sandbox, no shell.
- instructions: the repository's .github/copilot-instructions.md and AGENTS.md apply.
- create_session(session_id=...) / resume_session(...): one conversation per issue.
- execution.limits.max_ai_credits (experimental): soft AI credit budget per session.
- session.rpc.usage.get_metrics() (experimental): AI credits used by the session.
- events.on_event: tool calls and messages stream into the job log.
- client.get_status(): the version of the runtime that runs in-process.
"""

import asyncio
import contextlib
import logging
import os
from dataclasses import dataclass

from copilot import CopilotClient, RuntimeConnection, ToolSet
from copilot.rpc import (
    AgentSelectRequest,
    PermissionDecisionApproveOnce,
    PermissionDecisionReject,
    SandboxConfig,
    SandboxConfigUserPolicy,
    SandboxConfigUserPolicyFilesystem,
    SandboxConfigUserPolicyNetwork,
    UIHandlePendingSessionLimitsExhaustedRequest,
    UISessionLimitsExhaustedResponse,
    UISessionLimitsExhaustedResponseAction,
)
from copilot.session_events import PermissionRequestRead, PermissionRequestShell, PermissionRequestWrite
from github_ops import SECRET_MARKERS

logger = logging.getLogger("copilot-agent")

PLANNER = "issue-planner"
IMPLEMENTER = "issue-implementer"
# Every tool an agent file may use. Each agent file picks its own tools from this cap; a
# tool that is not on it is never offered, whatever an agent file asks for.
BUILTIN_TOOLS = ["view", "glob", "grep", "create", "edit", "apply_patch"]
CUSTOM_TOOLS = ["submit_plan", "submit_pull_request"]


@dataclass
class AgentRun:
    """What one agent turn reports back to the orchestrator."""

    resumed: bool = False
    sandboxed: bool = False
    model: str = ""
    runtime: str = ""
    error: str = ""
    last_message: str = ""
    tool_calls: int = 0
    failed_calls: int = 0
    budget_exhausted: bool = False
    run_credits: float | None = None
    session_credits: float | None = None


def available_tools(shell: bool) -> ToolSet:
    """tools.available_tools: the cap for every agent file; bash only inside the sandbox."""
    tools = ToolSet().add_builtin(BUILTIN_TOOLS + (["bash"] if shell else []))
    for name in CUSTOM_TOOLS:
        tools.add_custom(name)
    return tools


async def log_agent(session, allowed: ToolSet) -> None:
    """Log which agent file the runtime loaded and the tools it gets under the cap."""
    with contextlib.suppress(Exception):
        info = (await session.rpc.agent.get_current()).agent
        cap = {name.split(":", 1)[1] for name in allowed.to_list()}
        logger.info("📄 %s from %s, tools: %s", info.name, info.path,
                    ", ".join(tool for tool in info.tools if tool in cap))


def _inside(path: str | None, roots, base: str) -> bool:
    if not path:
        return False
    real = os.path.realpath(os.path.join(base, path))
    return any(real == root or real.startswith(root + os.sep) for root in roots)


def denial_reason(request, workspace: str, readable: tuple[str, ...], shell: bool) -> str | None:
    """None approves the request; anything else is the rejection feedback for the model."""
    protected = (os.path.join(workspace, ".git"), os.path.join(workspace, ".github", "workflows"))
    if getattr(request, "managed_approval_required", False):
        return "This needs a person's approval, and nobody can approve in this workflow."
    if getattr(request, "request_sandbox_bypass", False) or getattr(
            request, "request_sandbox_permissive", False):
        return "Commands cannot leave the sandbox."
    if isinstance(request, PermissionRequestShell):
        return None if shell else "No shell is available without the sandbox."
    if isinstance(request, PermissionRequestRead):
        if _inside(request.resolved_path or request.path, (workspace, *readable), workspace):
            return None
        return "Only files in the repository can be read."
    if isinstance(request, PermissionRequestWrite):
        paths = [request.resolved_path or request.file_name]
        for edit in request.file_edits or []:
            paths += [part.path for part in (edit.before, edit.after) if part is not None]
        if all(_inside(p, (workspace,), workspace) and not _inside(p, protected, workspace)
               for p in paths):
            return None
        return "Only files in the repository can change, not .git/ or .github/workflows/."
    return f"'{getattr(request, 'kind', 'unknown')}' requests are not allowed for this agent."


def permission_handler(workspace: str, readable: tuple[str, ...], shell: bool):
    """permissions.on_request: approve or reject every typed permission request."""

    def on_request(request, invocation):
        reason = denial_reason(request, workspace, readable, shell)
        if reason is None:
            return PermissionDecisionApproveOnce()
        logger.warning("🛑 Rejected %s request: %s", getattr(request, "kind", "?"), reason)
        return PermissionDecisionReject(feedback=reason)

    return on_request


def sandbox_config(workspace: str) -> SandboxConfig:
    """permissions.sandbox: the repository is writable, .git/ and workflows are read-only,
    there is no network access, and the agent cannot ask to leave the sandbox."""
    readonly = [path for path in (os.path.join(workspace, ".git"),
                                  os.path.join(workspace, ".github", "workflows"))
                if os.path.exists(path)]
    return SandboxConfig(
        enabled=True,
        allow_bypass=False,
        add_current_working_directory=True,
        user_policy=SandboxConfigUserPolicy(
            filesystem=SandboxConfigUserPolicyFilesystem(
                readwrite_paths=[workspace], readonly_paths=readonly),
            network=SandboxConfigUserPolicyNetwork(allow_outbound=False, allow_local_network=False),
        ),
    )


def _brief(value, limit: int = 160) -> str:
    if isinstance(value, dict):
        value = next((value[k] for k in ("command", "path", "pattern", "title") if value.get(k)),
                     ", ".join(value))
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def event_logger(run: AgentRun, session_ref: dict, loop: asyncio.AbstractEventLoop):
    """events.on_event: log tool calls and messages; answer an exhausted budget with cancel."""
    names: dict[str, str] = {}

    def on_event(event):
        kind, data = getattr(event.type, "value", event.type), event.data
        if kind == "tool.execution_start":
            names[data.tool_call_id] = data.tool_name
            logger.info("🔧 %s %s", data.tool_name, _brief(data.arguments))
        elif kind == "tool.execution_complete":
            run.tool_calls += 1
            if not data.success:
                run.failed_calls += 1
                error = getattr(data.error, "message", data.error)
                logger.warning("   ✗ %s failed: %s", names.get(data.tool_call_id, "tool"),
                               _brief(error, 300))
            elif data.sandboxed and names.get(data.tool_call_id) == "bash":
                logger.info("   ✓ bash ran in the sandbox")
        elif kind == "session.auto_mode_resolved":
            run.model = data.chosen_model
            logger.info("🧭 auto selected %s: %s", data.chosen_model,
                        _brief(getattr(data, "selection_reason", ""), 200))
        elif kind == "assistant.message" and (getattr(data, "content", "") or "").strip():
            run.last_message = data.content.strip()
            logger.info("💬 %s", _brief(data.content, 400))
        elif kind == "session.error":
            logger.error("Session error: %s", _brief(getattr(data, "message", data), 400))
        elif kind == "session_limits_exhausted.requested":
            run.budget_exhausted = True
            logger.warning("AI credit budget reached (%.2f of %.2f); stopping the agent",
                           data.used_ai_credits, data.max_ai_credits)
            answer = UIHandlePendingSessionLimitsExhaustedRequest(
                request_id=data.request_id,
                response=UISessionLimitsExhaustedResponse(
                    action=UISessionLimitsExhaustedResponseAction.CANCEL))
            asyncio.run_coroutine_threadsafe(
                session_ref["session"].rpc.ui.handle_pending_session_limits_exhausted(answer), loop)

    return on_event


def scrub_environment() -> None:
    """The in-process runtime and the agent's shell inherit this process's environment:
    remove credentials before the runtime starts. Git in the sandbox ignores the global
    and system configuration, which the sandbox may not let it read."""
    for name in list(os.environ):
        if any(marker in name.upper() for marker in SECRET_MARKERS):
            del os.environ[name]
    os.environ.update({"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})


async def ai_credits(session) -> float | None:
    try:
        metrics = await session.rpc.usage.get_metrics()
    except Exception as exc:
        logger.info("Usage metrics unavailable: %s", exc)
        return None
    nano = getattr(metrics, "total_nano_aiu", None)
    return None if nano is None else nano / 1e9


async def open_session(client: CopilotClient, session_id: str, resume: bool, options: dict):
    """Resume the issue's conversation if it was saved; otherwise start a new one."""
    exists = await client.get_session_metadata(session_id) is not None
    if resume and exists:
        try:
            return await client.resume_session(session_id, **options), True
        except Exception as exc:
            logger.warning("Could not resume session %s (%s); starting a new one", session_id, exc)
    elif resume:
        logger.info("No saved session %s; starting a new one", session_id)
    if exists:
        await client.delete_session(session_id)
    session = await client.create_session(
        session_id=session_id, filesystem={"trust_working_directory": "session"}, **options)
    return session, False


async def run_agent(settings, phase: str, prompt: str, tools: list, context: str = "") -> AgentRun:
    """Run one agent turn for the phase. context is prepended when the session is new."""
    implement = phase == "implement"
    shell = implement and settings.sandbox_available
    run = AgentRun(sandboxed=shell)
    agent = IMPLEMENTER if implement else PLANNER
    allowed = available_tools(shell)
    permissions = {"on_request": permission_handler(settings.workspace, (settings.skills_dir,), shell)}
    if shell:
        permissions["sandbox"] = sandbox_config(settings.workspace)
    session_ref: dict = {}
    options = {
        "working_directory": settings.workspace,
        # Agents come only from the action's agent files. Configuration discovery stays off,
        # so the repository's own .github/agents/ cannot replace them.
        "agents": {"directories": [settings.agents_dir], "selected": agent,
                   "included_builtin_agents": []},
        "skills": {"enabled": True, "directories": [settings.skills_dir]},
        "instructions": {"skip_custom_instructions": False},
        "tools": {"definitions": tools, "available_tools": allowed},
        "permissions": permissions,
        "events": {"on_event": event_logger(run, session_ref, asyncio.get_running_loop())},
        # Session-scoped identity: a client-level token would reach the runtime as an
        # environment variable, which the agent's shell inherits.
        "github": {"token": settings.copilot_token},
    }
    if settings.model:
        options["model"] = settings.model
    if settings.reasoning_effort and settings.model != "auto":
        options["inference"] = {"reasoning_effort": settings.reasoning_effort}
    if settings.max_ai_credits:
        options["execution"] = {"limits": {"max_ai_credits": settings.max_ai_credits}}
    logger.info("Agent %s, sandbox: %s", agent, "on" if shell else "not used")

    scrub_environment()
    client = CopilotClient(
        mode="empty",
        runtime=RuntimeConnection.for_default(base_directory=settings.copilot_home),
        github={"use_logged_in_user": False},
    )
    async with client:
        with contextlib.suppress(Exception):
            run.runtime = (await client.get_status()).version
            logger.info("🧩 Copilot runtime %s, in-process", run.runtime)
        session, run.resumed = await open_session(client, settings.session_id, phase != "plan",
                                                  options)
        session_ref["session"] = session
        async with session:
            baseline = 0.0
            if run.resumed:
                # A resumed session keeps the agent it last used; switch to this phase's agent.
                await session.rpc.agent.select(AgentSelectRequest(name=agent))
                baseline = await ai_credits(session) or 0.0
            await log_agent(session, allowed)
            # Empty mode adds no environment context, so the model learns the checkout here.
            message = (f"The repository {settings.repo} is checked out at {settings.workspace}; "
                       f"use paths relative to it.\n\n"
                       + (prompt if run.resumed or not context else f"{context}\n\n{prompt}"))
            print(f"::group::🤖 {agent} on issue #{settings.issue}", flush=True)
            try:
                await session.send_and_wait(message, timeout=settings.timeout_minutes * 60)
            except TimeoutError:
                run.error = f"timed out after {settings.timeout_minutes} minutes"
                with contextlib.suppress(Exception):
                    await session.abort()
            except Exception as exc:
                run.error = f"{type(exc).__name__}: {exc}"
                logger.exception("Agent turn failed")
            finally:
                print("::endgroup::", flush=True)
            run.session_credits = await ai_credits(session)
            if run.session_credits is not None:
                run.run_credits = max(run.session_credits - baseline, 0.0)
    logger.info("Agent done: %d tool calls (%d failed), %s AI credits", run.tool_calls,
                run.failed_calls, "n/a" if run.run_credits is None else f"{run.run_credits:.2f}")
    return run
