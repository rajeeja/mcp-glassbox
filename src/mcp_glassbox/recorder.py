"""Thread-safe and contextvars-aware Python SDK for recording MCP traces."""

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Iterator

from mcp_glassbox.html_report import externalize_step_artifacts, write_session_report
from mcp_glassbox.schema import (
    CheckRecord,
    TimingBreakdown,
    TraceSession,
    TraceStep,
    default_home_dir,
    new_id,
    summarize_payload,
    utc_now_iso,
)

_CURRENT_RECORDER: ContextVar["TraceRecorder | None"] = ContextVar(
    "mcp_glassbox_current_recorder", default=None
)
_CURRENT_STEP_ID: ContextVar[str | None] = ContextVar("mcp_glassbox_current_step_id", default=None)


def default_trace_dir() -> Path:
    return default_home_dir()


class StepHandle:
    """Mutable handle passed into ``with recorder.step(...) as s:`` blocks."""

    def __init__(self, recorder: "TraceRecorder", step: TraceStep) -> None:
        self._recorder = recorder
        self.step = step
        self._t0 = time.perf_counter()

    def note(self, message: str) -> None:
        self.step.reasoning.append(message)

    def check(
        self,
        check_id: str,
        category: str,
        label: str,
        status: str,
        detail: str = "",
        *,
        evidence: dict[str, Any] | None = None,
        repair: str | None = None,
        promote_to_preflight: bool = False,
    ) -> CheckRecord:
        chk = CheckRecord(
            id=check_id,
            category=category,
            label=label,
            status=status,
            detail=detail,
            evidence=summarize_payload(evidence or {}),
            repair=repair,
        )
        self.step.checks.append(chk)
        if promote_to_preflight:
            self._recorder.add_preflight_check(chk)
        return chk

    def set_timing(
        self,
        *,
        dispatch_ms: float | None = None,
        queue_wait_ms: float | None = None,
        cold_start_ms: float | None = None,
        compute_ms: float | None = None,
        serialization_ms: float | None = None,
    ) -> None:
        self.step.timing = TimingBreakdown(
            total_ms=self.step.duration_ms,
            dispatch_ms=dispatch_ms,
            queue_wait_ms=queue_wait_ms,
            cold_start_ms=cold_start_ms,
            compute_ms=compute_ms,
            serialization_ms=serialization_ms,
        )

    def set_result(
        self,
        *,
        summary: str | None = None,
        status: str | None = None,
        outcome: str | None = None,
        result_summary: dict[str, Any] | None = None,
        raw_result: Any = None,
        warning_codes: list[str] | None = None,
        provenance: dict[str, Any] | None = None,
    ) -> None:
        if summary is not None:
            self.step.summary = summary
        if status is not None:
            self.step.status = status
        if outcome is not None:
            self.step.outcome = outcome
        if result_summary is not None:
            self.step.result_summary = summarize_payload(result_summary)
        if raw_result is not None:
            self.step.raw_result_excerpt = summarize_payload(raw_result)
        if warning_codes is not None:
            self.step.warning_codes = list(warning_codes)
        if provenance is not None:
            self.step.provenance = summarize_payload(provenance)

    def finish(self, error: BaseException | None = None) -> None:
        elapsed = (time.perf_counter() - self._t0) * 1000.0
        self.step.duration_ms = round(elapsed, 2)
        self.step.timing.total_ms = self.step.duration_ms
        self.step.ended_at = utc_now_iso()
        if error is not None:
            self.step.status = "error"
            self.step.error = f"{type(error).__name__}: {error}"
        self._recorder.commit_step(self.step)


class TraceRecorder:
    """Append-only flight recorder for one MCP session.

    Writes crash-safe JSONL events and regenerates the standalone HTML trace
    debugger automatically. Safe to share across threads (e.g., ``asyncio.to_thread``).
    """

    def __init__(
        self,
        *,
        server_name: str = "MCP Server",
        server_version: str = "",
        transport: str = "stdio",
        command: list[str] | None = None,
        trace_dir: Path | str | None = None,
        session_id: str | None = None,
        auto_render: bool = True,
        render_interval: float = 1.0,
    ) -> None:
        self.trace_dir = Path(trace_dir) if trace_dir is not None else default_trace_dir()
        self.auto_render = auto_render
        self.render_interval = render_interval
        self._lock = threading.RLock()
        self._seq = 0
        self._written_checks: dict[str, str] = {}
        self._written_meta = ""
        self._fh: Any = None
        self._render_due = threading.Event()
        self._render_lock = threading.Lock()
        self._render_thread: threading.Thread | None = None
        self._closed = False
        self.session = TraceSession(
            session_id=session_id or new_id("sess"),
            transport=transport,
            command=list(command or []),
            server_name=server_name,
            server_version=server_version,
        )
        self.sessions_dir = self.trace_dir / "sessions"
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.jsonl_path = self.sessions_dir / f"{self.session.session_id}.jsonl"
        self.html_path = self.sessions_dir / f"{self.session.session_id}.html"
        self._token: Any = None
        self._append_meta()

    @classmethod
    def current(cls) -> "TraceRecorder | None":
        return _CURRENT_RECORDER.get()

    def _append_event(self, event: str, data: dict[str, Any]) -> None:
        with self._lock:
            if self._fh is None or self._fh.closed:
                self._fh = open(self.jsonl_path, "a", encoding="utf-8")
            # Flushed per event, so the log survives a crash and live readers see it.
            self._fh.write(json.dumps({"event": event, "data": data}, sort_keys=True) + "\n")
            self._fh.flush()

    def _append_meta(self) -> None:
        meta = self.session.meta_dict()
        # Never clobber a prompt/answer attached out-of-band (e.g. `mcp-glassbox annotate`).
        for key in ("user_prompt", "final_answer"):
            if not meta.get(key):
                meta.pop(key, None)
        fingerprint = json.dumps(meta, sort_keys=True, default=str)
        if fingerprint == self._written_meta:
            return
        self._written_meta = fingerprint
        self._append_event("session_meta", meta)

    def _sync_preflight_checks_locked(self) -> None:
        for check in self.session.preflight_checks:
            payload = check.to_dict()
            fingerprint = json.dumps(payload, sort_keys=True)
            if self._written_checks.get(check.id) != fingerprint:
                self._append_event("preflight_check", payload)
                self._written_checks[check.id] = fingerprint

    def _merge_external_annotations(self) -> None:
        """Pick up prompt/answer written to the JSONL by another process (``annotate``)."""
        try:
            lines = self.jsonl_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        for line in lines:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            data = rec.get("data") or {}
            if rec.get("event") != "session_meta":
                continue
            if data.get("user_prompt") and not self.session.user_prompt:
                self.session.user_prompt = str(data["user_prompt"])
            if data.get("final_answer"):
                self.session.final_answer = str(data["final_answer"])

    def set_prompt(self, prompt: str) -> None:
        """Record the verbatim user prompt (when supplied by a client hook or SDK)."""
        with self._lock:
            self.session.user_prompt = prompt.strip()
            self._append_meta()
            self._schedule_render()

    def set_answer(self, answer: str) -> None:
        """Record the assistant's final answer to the user (closes the prompt → answer story)."""
        with self._lock:
            self.session.final_answer = answer.strip()
            self._append_meta()
            self._schedule_render()

    def add_preflight_check(self, check: CheckRecord) -> CheckRecord:
        with self._lock:
            for idx, existing in enumerate(self.session.preflight_checks):
                if existing.id == check.id:
                    self.session.preflight_checks[idx] = check
                    break
            else:
                self.session.preflight_checks.append(check)
            self._sync_preflight_checks_locked()
            self._schedule_render()
        return check

    def check(
        self,
        check_id: str,
        category: str,
        label: str,
        status: str,
        detail: str = "",
        *,
        evidence: dict[str, Any] | None = None,
        repair: str | None = None,
    ) -> CheckRecord:
        return self.add_preflight_check(
            CheckRecord(
                id=check_id,
                category=category,
                label=label,
                status=status,
                detail=detail,
                evidence=summarize_payload(evidence or {}),
                repair=repair,
            )
        )

    def next_seq(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    def add_step(self, step: TraceStep) -> TraceStep:
        with self._lock:
            self.session.steps.append(step)
            externalize_step_artifacts(step, self.session.session_id, self.trace_dir)
            self._sync_preflight_checks_locked()
            self._append_event("step", step.to_dict())
            self._append_meta()
            self._schedule_render()
        return step

    def commit_step(self, step: TraceStep) -> TraceStep:
        with self._lock:
            for idx, existing in enumerate(self.session.steps):
                if existing.step_id == step.step_id:
                    self.session.steps[idx] = step
                    break
            else:
                self.session.steps.append(step)
            externalize_step_artifacts(step, self.session.session_id, self.trace_dir)
            self._sync_preflight_checks_locked()
            self._append_event("step", step.to_dict())
            self._append_meta()
            self._schedule_render()
        return step

    @contextmanager
    def step(
        self,
        title: str,
        *,
        phase: str = "execution",
        kind: str = "tool_call",
        lane: str = "server",
        tool_name: str | None = None,
        method: str | None = None,
        venue: str = "local",
        arguments: dict[str, Any] | None = None,
        parent_id: str | None = None,
        remote_meta: dict[str, Any] | None = None,
    ) -> Iterator[StepHandle]:
        step_obj = TraceStep(
            step_id=new_id("step"),
            seq=self.next_seq(),
            phase=phase,
            kind=kind,
            lane=lane,
            title=title,
            tool_name=tool_name,
            method=method,
            venue=venue,
            arguments=summarize_payload(arguments or {}),
            parent_id=parent_id or _CURRENT_STEP_ID.get(),
            remote_meta=summarize_payload(remote_meta or {}),
        )
        handle = StepHandle(self, step_obj)
        token = _CURRENT_STEP_ID.set(step_obj.step_id)
        try:
            yield handle
        except BaseException as exc:
            handle.finish(error=exc)
            raise
        else:
            handle.finish()
        finally:
            _CURRENT_STEP_ID.reset(token)

    @contextmanager
    def remote_hop(
        self,
        *,
        venue: str,
        backend: str = "globus_compute",
        endpoint_id: str | None = None,
        operation: str | None = None,
        title: str | None = None,
    ) -> Iterator[StepHandle]:
        """Trace a remote HPC execution hop (Globus Compute, SSH, Slurm)."""
        meta = {
            "backend": backend,
            "endpoint_id": endpoint_id,
            "operation": operation,
        }
        with self.step(
            title or f"Remote hop → {venue}",
            phase="remote_hop",
            kind="remote_hop",
            lane="remote",
            venue=venue,
            remote_meta={k: v for k, v in meta.items() if v is not None},
        ) as handle:
            handle.note(f"Dispatched via {backend} to {venue}.")
            yield handle

    def _schedule_render(self) -> None:
        """Re-render the report soon, off the caller's thread.

        Rendering rewrites the whole HTML page and history index, which grows
        with the session; doing it per step would stall the proxied traffic.
        """
        if not self.auto_render or self._closed:
            return
        self._render_due.set()
        if self._render_thread is None:
            self._render_thread = threading.Thread(
                target=self._render_loop, name="mcp-glassbox-render", daemon=True
            )
            self._render_thread.start()

    def _render_loop(self) -> None:
        while not self._closed:
            if not self._render_due.wait(timeout=0.5):
                continue
            time.sleep(self.render_interval)
            self._render_due.clear()
            try:
                with self._lock:
                    if self._closed:
                        return
                    snapshot = TraceSession.from_dict(self.session.to_dict())
                # Rendering is the slow part; the proxy keeps recording meanwhile.
                with self._render_lock:
                    if not self._closed:
                        write_session_report(snapshot, self.trace_dir)
            except Exception:  # a report bug must never break the session
                pass

    def finalize(self) -> Path:
        with self._lock:
            self._closed = True
            self._merge_external_annotations()
            self.session.ended_at = utc_now_iso()
            self._sync_preflight_checks_locked()
            self._append_meta()
            if self._fh is not None:
                self._fh.close()
            with self._render_lock:
                html_path, _ = write_session_report(self.session, self.trace_dir)
            return html_path

    def __enter__(self) -> "TraceRecorder":
        self._token = _CURRENT_RECORDER.set(self)
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._token is not None:
            _CURRENT_RECORDER.reset(self._token)
        self.finalize()
