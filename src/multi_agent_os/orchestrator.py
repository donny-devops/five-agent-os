from __future__ import annotations

import asyncio
import functools
import json
import logging
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, TypeVar

from .feedback import load_recent_corrections
from .models import AgentOutput, TaskPacket, generate_request_id
from .prompt_control import apply_guardrails
from .router import create_task_packet

# ---------------------------------------------------------------------------
# Optional OpenTelemetry instrumentation
# ---------------------------------------------------------------------------
_TRACER: Any = None
try:
    from opentelemetry import trace
    from opentelemetry.trace import Status, StatusCode

    _TRACER = trace.get_tracer("multi_agent_os.orchestrator")
    _OTEL_AVAILABLE = True
except ImportError:  # pragma: no cover
    _OTEL_AVAILABLE = False
    Status = None  # type: ignore[assignment,misc]
    StatusCode = None  # type: ignore[assignment,misc]


class _NoOpSpan:
    """Context-manager stand-in used when OpenTelemetry is not installed."""

    def __enter__(self) -> _NoOpSpan:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def set_attribute(self, key: str, value: Any) -> None:
        return None

    def set_status(self, status: Any) -> None:
        return None

    def record_exception(self, exception: BaseException) -> None:
        return None


@contextmanager
def _start_span(name: str, attributes: dict[str, Any] | None = None) -> Iterator[Any]:
    """Start an OTEL span if available; otherwise yield a no-op span."""
    if _OTEL_AVAILABLE and _TRACER is not None:
        with _TRACER.start_as_current_span(name, attributes=attributes or {}) as span:
            yield span
    else:
        yield _NoOpSpan()


# ---------------------------------------------------------------------------
# Structured JSON logger
# ---------------------------------------------------------------------------
class JsonFormatter(logging.Formatter):
    """Formats log records as valid JSON objects."""

    def format(self, record: logging.LogRecord) -> str:
        record_dict: dict[str, Any] = {
            "time": self.formatTime(record, self.datefmt),
            "level": record.levelname,
            "logger": record.name,
        }
        msg = record.getMessage()
        try:
            parsed = json.loads(msg)
            if isinstance(parsed, dict):
                record_dict.update(parsed)
            else:
                record_dict["message"] = parsed
        except (json.JSONDecodeError, TypeError):
            record_dict["message"] = msg

        if record.exc_info:
            record_dict["exception"] = self.formatException(record.exc_info)
        return json.dumps(record_dict)


log = logging.getLogger("multi_agent_os.orchestrator")
if not log.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(JsonFormatter(datefmt="%Y-%m-%dT%H:%M:%S"))
    log.addHandler(_handler)
    log.setLevel(logging.INFO)
    log.propagate = False

F = TypeVar("F", bound=Callable[..., Any])


# ---------------------------------------------------------------------------
# Retry decorator (exponential back-off, sync)
# ---------------------------------------------------------------------------
def retry(max_attempts: int = 3, base_delay: float = 0.5) -> Callable[[F], F]:
    """Decorator that retries *fn* up to *max_attempts* times on any Exception."""

    def decorator(fn: F) -> F:
        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            delay = base_delay
            for attempt in range(1, max_attempts + 1):
                try:
                    return fn(*args, **kwargs)
                except Exception as exc:  # noqa: BLE001
                    if attempt == max_attempts:
                        raise
                    log.warning(
                        json.dumps(
                            {
                                "event": "retry",
                                "fn": fn.__name__,
                                "attempt": attempt,
                                "error": str(exc),
                            }
                        )
                    )
                    time.sleep(delay)
                    delay *= 2

        return wrapper  # type: ignore[return-value]

    return decorator


# ---------------------------------------------------------------------------
# Agent runner helpers
# ---------------------------------------------------------------------------
def _timed_agent(
    fn: Callable[..., AgentOutput],
    *args: Any,
    agent_name: str,
    request_id: str,
) -> AgentOutput:
    """Call *fn*, record wall-clock duration, handle exceptions gracefully."""
    with _start_span(
        f"agent.{agent_name}",
        attributes={
            "request_id": request_id,
            "agent.name": agent_name,
        },
    ) as span:
        t0 = time.monotonic()
        try:
            result = fn(*args)
            result.duration_ms = round((time.monotonic() - t0) * 1000, 2)
            span.set_attribute("agent.status", result.status)
            span.set_attribute("agent.duration_ms", result.duration_ms)
            if _OTEL_AVAILABLE and Status is not None and StatusCode is not None:
                span.set_status(Status(StatusCode.OK))
            log.info(
                json.dumps(
                    {
                        "event": "agent_complete",
                        "request_id": request_id,
                        "agent": agent_name,
                        "status": result.status,
                        "duration_ms": result.duration_ms,
                    }
                )
            )
            return result
        except Exception as exc:  # noqa: BLE001
            duration_ms = round((time.monotonic() - t0) * 1000, 2)
            span.set_attribute("agent.duration_ms", duration_ms)
            span.record_exception(exc)
            if _OTEL_AVAILABLE and Status is not None and StatusCode is not None:
                span.set_status(Status(StatusCode.ERROR, str(exc)))
            log.error(
                json.dumps(
                    {
                        "event": "agent_error",
                        "request_id": request_id,
                        "agent": agent_name,
                        "error": str(exc),
                        "duration_ms": duration_ms,
                    }
                )
            )
            return AgentOutput(
                request_id=request_id,
                agent_name=agent_name,
                status="failed",
                output={},
                errors=[str(exc)],
                duration_ms=duration_ms,
            )


# ---------------------------------------------------------------------------
# Individual agent functions
# ---------------------------------------------------------------------------
@retry()
def run_data_synthesis(task: TaskPacket, examples: list[dict[str, Any]] | None = None) -> AgentOutput:
    output = {
        "summary": task.objective,
        "key_facts": [task.original_request],
        "entities": {
            "people": [],
            "companies": [],
            "tools": [],
            "dates": [],
            "systems": [],
        },
        "success_criteria": [
            "Output directly addresses the request.",
            "Unsupported claims are avoided.",
            "Missing information is flagged.",
        ],
        "constraints": task.missing_inputs,
        "contradictions": [],
        "assumptions": ["No external source material was provided."],
        "confidence": "medium",
        "recommended_next_agent": task.route[1] if len(task.route) > 1 else "compliance_quality_agent",
        "few_shot_examples": examples or [],
    }
    return AgentOutput(task.request_id, "data_synthesis_agent", "success", output, "medium")


@retry()
def run_decision_making(task: TaskPacket, context: dict[str, Any]) -> AgentOutput:
    output = {
        "decision": "Proceed with the lowest-risk useful deliverable based on available information.",
        "options": [
            {
                "name": "Ask for more information first",
                "impact": 3,
                "effort": 1,
                "risk": 1,
                "confidence": 4,
                "speed": 2,
                "score": 11,
            },
            {
                "name": "Create a best-effort first draft with placeholders",
                "impact": 5,
                "effort": 2,
                "risk": 2,
                "confidence": 3,
                "speed": 5,
                "score": 13,
            },
        ],
        "recommended_option": "Create a best-effort first draft with placeholders",
        "rationale": "Progress beats waiting when the missing details can be represented as placeholders.",
        "risks": ["Output may require personalization before final use."],
        "mitigations": ["Run the Compliance & Quality Agent before delivery."],
        "human_approval_required": task.human_review_required,
        "next_agent": "content_outreach_agent"
        if "content_outreach_agent" in task.route
        else "compliance_quality_agent",
    }
    return AgentOutput(task.request_id, "decision_making_agent", "success", output, "medium")


@retry()
def run_content_outreach(task: TaskPacket, context: dict[str, Any]) -> AgentOutput:
    output = {
        "content_type": "business_response",
        "audience": "business user or prospect",
        "subject_lines": ["Next steps", "Quick follow-up", "Recommended path forward"],
        "primary_draft": (
            "Hi {{recipient_name}},\n\n"
            "Thanks for reaching out. Based on the request, the best next step is to clarify the goal, "
            "confirm the required inputs, and move forward with a practical first version.\n\n"
            "Best,\n{{sender_name}}"
        ),
        "alternate_drafts": [],
        "claims_requiring_verification": [],
        "placeholders": ["recipient_name", "sender_name"],
        "next_agent": "compliance_quality_agent",
    }
    return AgentOutput(task.request_id, "content_outreach_agent", "success", output, "medium")


@retry()
def run_compliance_quality(task: TaskPacket, context: dict[str, Any]) -> AgentOutput:
    issues: list[dict[str, str]] = []
    approved = not task.human_review_required

    if task.human_review_required:
        issues.append(
            {
                "severity": "high",
                "category": "human_review_required",
                "description": "The request contains high-risk terms or regulated content indicators.",
                "fix": "Route to a human reviewer before delivery.",
            }
        )

    serialized_context = json.dumps(context)
    if "{{" in serialized_context and "}}" in serialized_context:
        issues.append(
            {
                "severity": "medium",
                "category": "unresolved_placeholder",
                "description": "The output contains unresolved placeholders.",
                "fix": "Replace placeholders before external delivery.",
            }
        )
        approved = False

    status = "approved" if approved else ("escalate" if task.human_review_required else "revise")
    output = {
        "status": status,
        "overall_score": 92 if approved else 78,
        "checks": {
            "objective_alignment": "pass",
            "accuracy": "pass",
            "unsupported_claims": "pass",
            "privacy": "pass",
            "security": "pass" if not task.human_review_required else "warning",
            "tone": "pass",
            "formatting": "pass",
            "missing_placeholders": "warning" if issues else "pass",
        },
        "issues": issues,
        "approved_for_delivery": approved,
        "human_review_required": task.human_review_required,
        "revision_instructions": [issue["fix"] for issue in issues],
    }
    return AgentOutput(task.request_id, "compliance_quality_agent", "success", output, "high")


# ---------------------------------------------------------------------------
# Human-in-the-loop gate (primary pattern: sequential pipeline + HITL)
# ---------------------------------------------------------------------------
def _hitl_gate(task: TaskPacket, context: dict[str, Any]) -> bool:
    """Return True if the pipeline should pause for human review."""
    if task.human_review_required:
        log.warning(
            json.dumps(
                {
                    "event": "hitl_gate",
                    "request_id": task.request_id,
                    "reason": "human_review_required",
                    "action": "pipeline paused before final delivery",
                }
            )
        )
        context["hitl_gate"] = {
            "paused": True,
            "reason": "human_review_required",
            "message": "High-risk or policy-triggered request. Awaiting human approval before delivery.",
        }
        return True
    return False


# ---------------------------------------------------------------------------
# Async workflow runner
# ---------------------------------------------------------------------------
async def run_workflow_async(user_request: str) -> dict[str, Any]:
    """Run the five-agent sequential pipeline with HITL gate and feedback retrieval."""
    request_id = generate_request_id()
    task = create_task_packet(request_id, user_request, metadata={"source": "local_demo"})

    # Evaluate request against safety and policy guardrails
    guardrail = apply_guardrails(user_request)
    if not guardrail.allowed or guardrail.human_review_required:
        task.human_review_required = True
    if guardrail.triggered:
        task.metadata["guardrails"] = {
            "allowed": guardrail.allowed,
            "triggered": guardrail.triggered,
        }

    # Retrieval step: pull recent human corrections before specialists run
    few_shot = load_recent_corrections(limit=3)
    context: dict[str, Any] = {
        "task_packet": task.to_dict(),
        "agent_outputs": [],
        "few_shot_examples": few_shot,
    }

    with _start_span(
        "workflow.run",
        attributes={
            "request_id": request_id,
            "workflow.route": ",".join(task.route),
            "workflow.few_shot_count": len(few_shot),
        },
    ) as span:
        log.info(
            json.dumps(
                {
                    "event": "workflow_start",
                    "request_id": request_id,
                    "route": task.route,
                    "pattern": "router → sequential pipeline + HITL + feedback retrieval",
                    "few_shot_count": len(few_shot),
                }
            )
        )

        _AGENT_DISPATCH: dict[str, Callable[..., AgentOutput]] = {
            "data_synthesis_agent": lambda: run_data_synthesis(task, few_shot),
            "decision_making_agent": lambda: run_decision_making(task, context),
            "content_outreach_agent": lambda: run_content_outreach(task, context),
            "compliance_quality_agent": lambda: run_compliance_quality(task, context),
        }

        loop = asyncio.get_running_loop()
        for agent_name in task.route:
            if agent_name == "compliance_quality_agent" and _hitl_gate(task, context):
                span.set_attribute("workflow.hitl_triggered", True)

            fn = _AGENT_DISPATCH.get(agent_name)
            if fn is None:
                result = AgentOutput(
                    request_id=request_id,
                    agent_name=agent_name,
                    status="failed",
                    output={},
                    errors=[f"Unknown agent: {agent_name}"],
                )
            else:
                result = await loop.run_in_executor(
                    None,
                    functools.partial(_timed_agent, fn, agent_name=agent_name, request_id=request_id),
                )
            context["agent_outputs"].append(result.to_dict())
            if result.status == "failed":
                span.set_attribute("workflow.failed_agent", agent_name)
                if _OTEL_AVAILABLE and Status is not None and StatusCode is not None:
                    span.set_status(Status(StatusCode.ERROR, f"Agent {agent_name} failed"))
                log.error(
                    json.dumps(
                        {
                            "event": "workflow_aborted",
                            "request_id": request_id,
                            "failed_agent": agent_name,
                            "reason": "Agent execution failed; halting downstream pipeline",
                        }
                    )
                )
                break

        if task.human_review_required:
            context["status"] = "paused_for_human_review"
        else:
            context["status"] = "completed"

        span.set_attribute("workflow.agents_run", len(context["agent_outputs"]))
        span.set_attribute("workflow.status", context["status"])
        # Only set OK if we did not already set ERROR above
        if (
            _OTEL_AVAILABLE
            and Status is not None
            and StatusCode is not None
            and context["status"] != "failed"
            and not any(ao.get("status") == "failed" for ao in context["agent_outputs"])
        ):
            span.set_status(Status(StatusCode.OK))

        log.info(
            json.dumps(
                {
                    "event": "workflow_complete",
                    "request_id": request_id,
                    "agents_run": len(context["agent_outputs"]),
                    "status": context["status"],
                }
            )
        )
        return context


def run_workflow(user_request: str) -> dict[str, Any]:
    """Synchronous entry-point — wraps run_workflow_async."""
    return asyncio.run(run_workflow_async(user_request))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Run the Five-Agent Operating System.")
    parser.add_argument(
        "--request",
        default="Create a sales dashboard starter proposal for a small business that needs CRM pipeline visibility.",
        help="Business request to process through the agent workflow.",
    )
    args = parser.parse_args()
    print(json.dumps(run_workflow(args.request), indent=2))
