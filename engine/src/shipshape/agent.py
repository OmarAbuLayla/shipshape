"""Shipshape's own agent: an LLM that works through a project's findings with a few tools.

The model reads code, proposes edits and finishes; Shipshape decides. Every proposed fix goes
through the same gates as the verified fixes (still parses, problem gone, nothing new), and
only fixes that pass are applied, to an in-memory copy. The project folder is never changed.

Guard rails: a step limit, a cost limit, and a stop after repeated rejections of the same
finding (so the model cannot loop on a fix it cannot get right). Every step is logged.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, ValidationError, model_validator

from shipshape.agent_prompts import SYSTEM_PROMPT, TOOLS
from shipshape.analyzer import analyze_project
from shipshape.assist import AssistError, ProposedEdit, check_edits, located, report_text
from shipshape.checks.base import plural
from shipshape.checks.security import secret_values
from shipshape.fixes import unified_patch
from shipshape.llm.client import ToolCall, ToolChatClient
from shipshape.llm.context import Redactions
from shipshape.llm.settings import estimate_cost
from shipshape.llm.validate import FixRejectedError
from shipshape.models import SEVERITY_ORDER, Dimension, Finding, Report
from shipshape.project import Project
from shipshape.scoring import grade_text

MAX_READ_LINES = 200
MAX_TEXT_BYTES = 100_000
READABLE_TEXT = (".txt", ".toml", ".cfg", ".ini", ".yml", ".yaml", ".md", ".json")
TURNS_WARNING = 2  # tell the model to finish when this many turns are left
FINDINGS_SHOWN = 30
RESULT_PREVIEW = 300  # characters of each tool result kept in the log


@dataclass(frozen=True)
class AgentLimits:
    """When the agent must stop, whatever the model wants."""

    max_steps: int = 30  # model turns
    max_cost_usd: float = 0.10  # only enforced when the model's price is known
    max_rejections: int = 3  # per finding, before the doom-loop guard stops it


class StepStatus(StrEnum):
    """How a step ended.

    ``skipped`` means nothing was tried: the fix was for a finding that is already resolved or
    gone, or the doom-loop guard blocked it. It is wasted effort, but not a rejected fix.
    """

    OK = "ok"
    FAILED = "failed"
    SKIPPED = "skipped"


class AgentStep(BaseModel):
    """One tool call and what came of it."""

    number: int
    tool: str
    detail: str = ""
    result: str = ""
    ok: bool = True  # status == ok; kept for runs saved before ``status`` existed
    status: StepStatus = StepStatus.OK

    @model_validator(mode="before")
    @classmethod
    def _status_from_ok(cls, data: Any) -> Any:
        """Runs saved before ``status`` existed only have ``ok``."""
        if isinstance(data, dict) and "status" not in data:
            ok = data.get("ok", True)
            return {**data, "status": StepStatus.OK if ok else StepStatus.FAILED}
        return data


class AgentRun(BaseModel):
    """What the agent did, why it stopped, and the effect on the project."""

    model: str
    steps: list[AgentStep] = Field(default_factory=list)
    stopped_because: str = ""
    summary: str = ""
    fixes_applied: list[str] = Field(default_factory=list)
    gave_up_on: list[str] = Field(default_factory=list)
    skipped_steps: int = 0  # proposals for findings already resolved or gone, and blocked ones
    before_grade: str = ""
    after_grade: str = ""
    before_scores: dict[Dimension, int] = Field(default_factory=dict)
    after_scores: dict[Dimension, int] = Field(default_factory=dict)
    changed_files: list[str] = Field(default_factory=list)
    patch: str = ""
    turns: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float | None = None


@dataclass
class AgentResult:
    """The run log plus the changed files' new contents (for writing a patch or zip)."""

    run: AgentRun
    texts: dict[str, str]
    after: Report


@dataclass
class _Workspace:
    """The project as the agent has changed it so far, in memory only."""

    project: Project
    texts: dict[str, str] = field(default_factory=dict)
    redactions: Redactions = field(default_factory=Redactions)
    _report: Report | None = None
    _raw: list[Finding] = field(default_factory=list)

    def __post_init__(self) -> None:
        for source in self.project.parsed:
            assert source.tree is not None
            for secret in secret_values(source.tree):
                self.redactions.placeholder(secret)

    @property
    def current(self) -> Project:
        return self.project.with_texts(self.texts) if self.texts else self.project

    def report(self) -> Report:
        if self._report is None:
            self._raw = []
            self._report = analyze_project(self.current, raw_out=self._raw)
        return self._report

    def raw_findings(self) -> list[Finding]:
        """Every finding of the current state before suppression (for the fix gates)."""
        self.report()
        return self._raw

    def apply(self, new_texts: dict[str, str]) -> None:
        self.texts.update(new_texts)
        self._report = None


StepResult = tuple[str, str, StepStatus]  # (result for the model, log detail, status)
OPEN_SHOWN = 3  # most severe open findings named after a passed fix


class _Session:
    """Runs one agent session: dispatches tool calls and enforces the guard rails."""

    def __init__(self, workspace: _Workspace, limits: AgentLimits, run: AgentRun) -> None:
        self.workspace = workspace
        self.limits = limits
        self.run = run
        self.rejections: Counter[str] = Counter()
        self.resolved: dict[str, int] = {}  # check id -> step that resolved it completely
        self.finished = False

    @property
    def step_number(self) -> int:
        """The number the step being run now will get in the log."""
        return len(self.run.steps) + 1

    def call(self, tool: ToolCall) -> StepResult:
        """Run one tool call."""
        try:
            arguments = json.loads(tool.arguments or "{}")
            if not isinstance(arguments, dict):
                raise ValueError("arguments must be a JSON object")
        except ValueError as exc:
            return (
                f"ERROR: the arguments are not valid JSON ({exc}).",
                tool.arguments[:80],
                StepStatus.FAILED,
            )
        handler: Callable[[dict[str, Any]], StepResult] | None = {
            "list_findings": self._list_findings,
            "read_file": self._read_file,
            "propose_fix": self._propose_fix,
            "finish": self._finish,
        }.get(tool.name)
        if handler is None:
            return f"ERROR: there is no tool called {tool.name!r}.", "", StepStatus.FAILED
        return handler(arguments)

    def _list_findings(self, _: dict[str, Any]) -> StepResult:
        report = self.workspace.report()
        text = report_text(report, FINDINGS_SHOWN)
        if self.resolved:
            done = ", ".join(f"{check} (step {step})" for check, step in self.resolved.items())
            text = (
                f"Fixed in this run, fully resolved (do not propose these again): {done}.\n\n"
                + text
            )
        return (
            self.workspace.redactions.redact(text),
            f"grade {grade_text(report.grade)}, {len(report.findings)} findings",
            StepStatus.OK,
        )

    def _text_of(self, path: str) -> str | None:
        """The current text of a readable project file, or ``None``."""
        source = next((s for s in self.workspace.current.python_files if s.path == path), None)
        if source is not None:
            return source.text
        name = path.rsplit("/", 1)[-1].lower()
        if path not in self.workspace.project.files or name.startswith(".env"):
            return None
        if not name.endswith(READABLE_TEXT):
            return None
        file = self.workspace.project.root / path
        try:
            if file.stat().st_size > MAX_TEXT_BYTES:
                return None
            return file.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            return None

    def _read_file(self, arguments: dict[str, Any]) -> StepResult:
        path = str(arguments.get("path", "")).replace("\\", "/")
        text = self._text_of(path)
        if text is None:
            return (
                f"ERROR: {path!r} cannot be read: only the project's .py files and small "
                "text files (never .env) are available.",
                path,
                StepStatus.FAILED,
            )
        lines = text.splitlines()
        start = max(int(arguments.get("start_line") or 1), 1)
        end = min(int(arguments.get("end_line") or len(lines)), len(lines))
        end = min(end, start + MAX_READ_LINES - 1)
        body = "\n".join(f"{n:>5}| {lines[n - 1]}" for n in range(start, end + 1))
        more = f"\n... {len(lines) - end} more lines" if end < len(lines) else ""
        text = self.workspace.redactions.redact(f"### {path} (lines {start}-{end})\n{body}{more}")
        return text, f"{path}:{start}-{end}", StepStatus.OK

    def _skip(self, message: str, detail: str) -> StepResult:
        self.run.skipped_steps += 1
        return message, detail, StepStatus.SKIPPED

    def _propose_fix(self, arguments: dict[str, Any]) -> StepResult:
        check_id = str(arguments.get("check_id", ""))
        why = str(arguments.get("why", ""))[:160]
        if self.rejections[check_id] >= self.limits.max_rejections:
            return self._skip(
                f"STOP: fixes for {check_id} were rejected {self.rejections[check_id]} times. "
                "Leave this finding and explain it in your summary.",
                f"{check_id}: blocked by the doom-loop guard",
            )
        report = self.workspace.report()
        if not any(f.check_id == check_id for f in report.findings):
            if check_id in self.resolved:
                return self._skip(
                    f"SKIPPED: {check_id} was already resolved in step "
                    f"{self.resolved[check_id]}. Do not propose it again; pick an open finding "
                    f"from the latest list.{self._open_findings(report)}",
                    f"{check_id}: already resolved in step {self.resolved[check_id]}",
                )
            return self._skip(
                f"SKIPPED: the current scan has no {check_id} finding. Pick an open finding "
                f"from the latest list.{self._open_findings(report)}",
                f"{check_id}: no such finding",
            )
        try:
            edits = [ProposedEdit.model_validate(e) for e in arguments.get("edits") or []]
            raw_ids = arguments.get("location_ids") or []
            ids = [str(i) for i in raw_ids] if isinstance(raw_ids, list) else []
            validated, _ = check_edits(
                self.workspace.current,
                report,
                check_id,
                edits,
                self.workspace.redactions,
                self.workspace.raw_findings(),
                ids,
            )
        except (AssistError, ValidationError) as exc:
            return f"ERROR: {exc}", f"{check_id}: unusable request", StepStatus.FAILED
        except FixRejectedError as exc:
            self.rejections[check_id] += 1
            if self.rejections[check_id] >= self.limits.max_rejections:
                self.run.gave_up_on.append(check_id)
            left = self.limits.max_rejections - self.rejections[check_id]
            return (
                f"REJECTED: {exc}. {left} attempt(s) left for this finding.",
                f"{check_id}: rejected ({exc})",
                StepStatus.FAILED,
            )
        self.workspace.apply(validated.new_texts)
        self.run.fixes_applied.append(f"{check_id}: {why}")
        return (
            "PASSED and applied to the working copy. " + self._after_pass(check_id),
            f"{check_id}: applied ({', '.join(sorted(validated.new_texts))}) - {why}",
            StepStatus.OK,
        )

    def _after_pass(self, check_id: str) -> str:
        """Whether ``check_id`` is now gone, the new grade, and what is most worth doing next."""
        report = self.workspace.report()
        still = [loc for f in report.findings if f.check_id == check_id for loc in f.locations]
        if still:
            places = ", ".join(located(loc) for loc in still[:8])
            more = f" and {len(still) - 8} more" if len(still) > 8 else ""
            status = f"{check_id} is still open at {places}{more}."
        else:
            self.resolved[check_id] = self.step_number
            status = f"{check_id} is now fully resolved; do not propose it again."
        grade = (
            f" The project now grades {grade_text(report.grade)} with "
            f"{len(report.findings)} findings."
        )
        return self.workspace.redactions.redact(status + grade + self._open_findings(report))

    def _open_findings(self, report: Report) -> str:
        """The most severe open findings the guard still allows, for the model's next choice."""
        allowed = [
            f for f in report.findings if self.rejections[f.check_id] < self.limits.max_rejections
        ]
        open_ = sorted(allowed, key=lambda f: SEVERITY_ORDER[f.severity])[:OPEN_SHOWN]
        if not open_:
            return " Nothing fixable is left open."
        names = "; ".join(
            f"{f.check_id} ({f.severity.value}) at {located(f.locations[0])}" for f in open_
        )
        return f" Most severe open findings: {names}."

    def _finish(self, arguments: dict[str, Any]) -> StepResult:
        self.run.summary = str(arguments.get("summary", "")).strip()
        self.finished = True
        return "Session finished.", "", StepStatus.OK


def _assistant_message(text: str, calls: Sequence[ToolCall]) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": text or None}
    if calls:
        message["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {"name": call.name, "arguments": call.arguments},
            }
            for call in calls
        ]
    return message


def _activity(call: ToolCall) -> str:
    """A plain description of a tool call that is about to run."""
    try:
        arguments = json.loads(call.arguments or "{}")
    except ValueError:
        arguments = {}
    if not isinstance(arguments, dict):
        arguments = {}
    if call.name == "propose_fix":
        return f"Shipshape is verifying a fix for {arguments.get('check_id', 'a finding')}"
    if call.name == "read_file":
        return f"Reading {arguments.get('path', 'a file')}"
    if call.name == "list_findings":
        return "Scanning the working copy again"
    return "Finishing"


def run_agent(
    project: Project,
    client: ToolChatClient,
    limits: AgentLimits | None = None,
    on_step: Callable[[AgentStep], None] | None = None,
    on_activity: Callable[[str], None] | None = None,
) -> AgentResult:
    """Let the model work on ``project`` until it finishes or a guard rail stops it.

    ``on_step`` gets every finished step; ``on_activity`` gets a short "what is happening now"
    line before each model call and tool call, for a live display.
    """
    limits = limits or AgentLimits()
    workspace = _Workspace(project)
    before = workspace.report()
    run = AgentRun(model=client.model, before_grade=before.grade, before_scores=before.scores)
    session = _Session(workspace, limits, run)
    opening, _, _ = session.call(ToolCall("start", "list_findings", "{}"))
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": f"Project: {project.name}\n\n{opening}"},
    ]
    cached = 0
    while True:
        if run.turns >= limits.max_steps:
            run.stopped_because = f"step limit ({limits.max_steps} model turns) reached"
            break
        cost = estimate_cost(client.model, run.input_tokens, cached, run.output_tokens)
        if cost is not None and cost >= limits.max_cost_usd:
            run.stopped_because = f"cost limit (${limits.max_cost_usd:.2f}) reached"
            break
        if run.turns == limits.max_steps - TURNS_WARNING:
            messages.append(
                {
                    "role": "user",
                    "content": f"Only {TURNS_WARNING} turns are left. Call finish now with your "
                    "summary, including every behaviour change.",
                }
            )
        if on_activity is not None:
            on_activity("The model is deciding what to do next")
        turn = client.complete_tools(messages, TOOLS)
        run.turns += 1
        run.input_tokens += turn.input_tokens
        run.output_tokens += turn.output_tokens
        cached += turn.cached_input_tokens
        messages.append(_assistant_message(turn.text, turn.tool_calls))
        if not turn.tool_calls:
            run.summary = run.summary or turn.text.strip()
            run.stopped_because = "the model ended without calling finish"
            break
        for call in turn.tool_calls:
            if on_activity is not None:
                on_activity(_activity(call))
            result, detail, status = session.call(call)
            step = AgentStep(
                number=len(run.steps) + 1,
                tool=call.name,
                detail=detail,
                result=result[:RESULT_PREVIEW],
                ok=status is StepStatus.OK,
                status=status,
            )
            run.steps.append(step)
            if on_step is not None:
                on_step(step)
            messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
        if session.finished:
            run.stopped_because = "finished"
            break
    run.estimated_cost_usd = estimate_cost(
        client.model, run.input_tokens, cached, run.output_tokens
    )
    if not run.summary and run.fixes_applied:
        run.summary = (
            "The agent stopped before writing a summary. Verified fixes it applied: "
            + "; ".join(run.fixes_applied)
            + "."
        )
    after = workspace.report()
    run.after_grade, run.after_scores = after.grade, after.scores
    run.changed_files = sorted(workspace.texts)
    run.patch = unified_patch(project, workspace.texts) if workspace.texts else ""
    return AgentResult(run, dict(workspace.texts), after)


def render_log(run: AgentRun) -> str:
    """The run as Markdown: what happened at each step, the result and the cost."""
    lines = [
        "# Shipshape agent log",
        "",
        f"Model {run.model}, {run.turns} turns, stopped: {run.stopped_because}.",
        f"Grade {run.before_grade} -> {run.after_grade}. "
        f"{len(run.fixes_applied)} verified fixes applied to a copy; "
        f"{len(run.changed_files)} files changed. The project folder was not touched.",
        f"Tokens: {run.input_tokens} in, {run.output_tokens} out"
        + (
            f", about ${run.estimated_cost_usd:.4f}."
            if run.estimated_cost_usd is not None
            else " (no price known for this model)."
        ),
        "",
    ]
    if run.summary:
        lines += ["## Summary", "", run.summary, ""]
    if run.gave_up_on:
        lines += [f"Gave up after repeated rejections: {', '.join(run.gave_up_on)}.", ""]
    if run.skipped_steps:
        lines += [
            f"Skipped {plural(run.skipped_steps, 'proposal')} for findings that were already "
            "resolved, gone or blocked.",
            "",
        ]
    lines += ["## Steps", ""]
    marks = {StepStatus.OK: "ok", StepStatus.FAILED: "!!", StepStatus.SKIPPED: "--"}
    for step in run.steps:
        mark = marks[step.status]
        lines.append(f"{step.number}. [{mark}] `{step.tool}` {step.detail}")
    return "\n".join(lines) + "\n"
