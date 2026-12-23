"""Kanban worker goal loop: drive a goal-mode kanban worker turn by turn until it finishes its card.

The card's title + body is the goal; the /goal judge (``hermes_cli.goals.manager.judge_goal``) grades each
turn, and the worker ends the loop itself through kanban_complete / kanban_block / review hand-off.
"""
from __future__ import annotations

from typing import Any

from hermes_cli.goals.manager import (
    BLOCKED_VERDICTS,
    DEFAULT_MAX_TURNS,
    _CONTRACT_LABELS,
    GoalContract,
    _truncate,
    judge_goal,
    parse_contract,
)

# Canonical contract label → field name. Built from the manager's own label table so a block
# this module renders is always readable by this module, even where the label and the inline
# alias differ ("Stop when blocked" vs the alias "stop when").
_CONTRACT_FIELD_BY_LABEL = {label.lower(): field for field, label in _CONTRACT_LABELS.items()}

# Fed to a kanban goal-mode worker that hasn't completed/blocked its task yet: short, and points it
# back at the lifecycle contract (it already has the full task body).
KANBAN_GOAL_CONTINUATION_TEMPLATE = (
    "[Continuing toward this kanban task — judge says it is not done yet]\n"
    "Reason: {reason}\n\n"
    "Take the next concrete step toward completing the task. When the work "
    "is genuinely finished, call kanban_complete with a summary. If it is a "
    "code change that needs same-card review before counting as done, call "
    "kanban_request_review with a summary instead. If you are blocked and "
    "need human input, call kanban_block with a reason. Do not stop without "
    "calling one of them."
)

# With a contract: the worker sees the same "what done looks like" the judge grades against, so
# the two sides of the loop share one definition of done.
KANBAN_GOAL_CONTINUATION_WITH_CONTRACT_TEMPLATE = (
    "[Continuing toward this kanban task — judge says it is not done yet]\n"
    "Reason: {reason}\n\n"
    "Completion contract (the authoritative definition of done):\n"
    "{contract_block}\n\n"
    "Take the next concrete step toward completing the task. Stay within the "
    "stated boundaries and do not violate the constraints. Before claiming "
    "the task is done, satisfy the Verification criterion and show the "
    "concrete evidence (command output, file contents, test result). When the "
    "work is genuinely finished, call kanban_complete with a summary. If it "
    "is a code change that needs same-card review before counting as done, "
    "call kanban_request_review with a summary instead. If you are blocked "
    "and need human input, call kanban_block with a reason. Do not stop "
    "without calling one of them."
)

# A briefed card carries its completion contract as an HTML-comment block in the body. The card
# body is what the worker reads, so the contract rides with it: one artifact, one place, and the
# judge grades the same text the worker was handed.
#
# The block is fenced so a body line that merely mentions "outcome:" cannot be mistaken for a
# contract field; only the fenced block is parsed.
GOAL_CONTRACT_BLOCK_START = "<!-- goal-contract"
GOAL_CONTRACT_BLOCK_END = "<!-- /goal-contract -->"


def extract_goal_contract(goal_text: str) -> tuple[str, GoalContract]:
    """Split a card's goal text into (text without the contract block, contract).

    A card with no fenced contract block returns its text unchanged and an empty contract, so the
    pre-contract behaviour (judge against the raw card body) is unchanged for every card that does
    not opt in.
    """
    text = goal_text or ""
    start = text.find(GOAL_CONTRACT_BLOCK_START)
    if start < 0:
        return text, GoalContract()
    end = text.find(GOAL_CONTRACT_BLOCK_END, start)
    if end < 0:
        # Unterminated block: treat the rest of the body as the contract source. A half-written
        # contract still grades better than none, and the judge fails open either way.
        block = text[start + len(GOAL_CONTRACT_BLOCK_START):]
        remainder = ""
    else:
        block = text[start + len(GOAL_CONTRACT_BLOCK_START):end]
        remainder = text[end + len(GOAL_CONTRACT_BLOCK_END):]
    # Strip the comment delimiters the writer may have put on the block's own lines, then let the
    # shared spec parser handle bullets and label normalisation.
    lines = []
    for raw in block.splitlines():
        line = raw.strip()
        if line.startswith("<!--"):
            line = line[3:].strip()
        if line.endswith("-->"):
            line = line[:-3].strip()
        if line:
            lines.append(line)
    contract = parse_contract_spec("\n".join(lines))
    cleaned = (text[:start] + remainder).strip()
    return cleaned, contract


def parse_contract_spec(spec: str) -> GoalContract:
    """Parse a contract written as inline 'field: value' lines.

    Accepts the canonical labels ("Outcome:", "Verification:", "Constraints:", "Boundaries:",
    "Stop when blocked:") as well as the manager's inline aliases ("goal:", "verify:", "proof:",
    "done when:", "stop when:", …), so a brief can be written either way. Bullet markers are
    stripped, since a card body would naturally use them.
    """
    if not spec:
        return GoalContract()
    lines = []
    for raw in spec.splitlines():
        line = raw.strip()
        for marker in ("- ", "* "):
            if line.startswith(marker):
                line = line[len(marker):].strip()
                break
        if not line:
            continue
        prefix, sep, value = line.partition(":")
        if sep:
            field = _CONTRACT_FIELD_BY_LABEL.get(prefix.strip().lower())
            if field:
                lines.append(f"{field}: {value.strip()}")
                continue
        lines.append(line)
    _headline, contract = parse_contract("\n".join(lines))
    return contract


def render_goal_contract_block(contract: GoalContract) -> str:
    """The fenced block a briefed card carries, or "" for an empty contract."""
    if contract is None or contract.is_empty():
        return ""
    return (
        f"{GOAL_CONTRACT_BLOCK_START}\n"
        f"{contract.render_block()}\n"
        f"{GOAL_CONTRACT_BLOCK_END}"
    )

# Judge says done but the worker never made a terminal board call
# (kanban_complete/kanban_request_review/kanban_block): one explicit nudge.
KANBAN_GOAL_FINALIZE_TEMPLATE = (
    "[The work looks complete, but the task is still open]\n"
    "Reason: {reason}\n\n"
    "If the task is genuinely done, call kanban_complete now with a short "
    "summary of what you did. If it is a code change awaiting same-card review, "
    "call kanban_request_review with that summary instead. If something still "
    "blocks completion, call kanban_block with the reason instead."
)


# Worker-driven terminal task statuses → loop outcome. The card's own acceptance criteria are the
# goal; the worker already has the full task body, so these outcomes stop the loop cleanly.
_KANBAN_TERMINAL_STATUSES = {
    "done": ("completed_by_worker", "worker completed the task", "task {task_id} completed by worker after {turns} turn(s)"),
    "blocked": ("blocked_by_worker", "worker blocked the task", "task {task_id} blocked by worker after {turns} turn(s)"),
    # kanban_request_review is a legitimate terminator: implementation done, awaiting a reviewer.
    "review": ("review_requested_by_worker", "worker requested review", "task {task_id} handed off for review by worker after {turns} turn(s)"),
    "changes_requested": ("changes_requested_by_reviewer", "reviewer requested changes", "reviewer returned task {task_id} for changes after {turns} turn(s)"),
}


def run_kanban_goal_loop(
    *,
    task_id: str,
    goal_text: str,
    run_turn,
    task_status_fn,
    block_fn,
    max_turns: int = DEFAULT_MAX_TURNS,
    first_response: str = "",
    log=None,
) -> dict[str, Any]:
    """Drive a kanban worker through a Ralph-style goal loop.

    Each iteration: stop if the worker already terminated the task (``kanban_complete`` /
    ``kanban_block`` / review hand-off); otherwise judge the latest response against ``goal_text``
    (the card's title + body) and feed a continuation or finalize nudge. A WAIT verdict is treated
    as CONTINUE (workers finish via kanban tools, not by parking).

    A card that carries a fenced goal-contract block is judged against that contract, and the
    worker is fed the same contract in its continuation prompt — one definition of done, shared by
    both sides of the loop. A card without the block behaves exactly as before.
    """

    def _log(msg: str) -> None:
        if log is not None:
            try:
                log(msg)
            except Exception:
                pass

    def _block(message: str) -> None:
        try:
            block_fn(message)
        except Exception as exc:
            _log(f"kanban goal loop: block_fn failed ({exc})")

    def _result(outcome: str, reason: str) -> dict[str, Any]:
        return {"outcome": outcome, "turns_used": turns_used, "reason": reason}

    goal_text, contract = extract_goal_contract(goal_text)
    has_contract = contract is not None and not contract.is_empty()

    max_turns = int(max_turns or DEFAULT_MAX_TURNS)
    if max_turns < 1:
        max_turns = DEFAULT_MAX_TURNS

    last_response = first_response or ""
    turns_used = 1   # the first turn already consumed one unit of budget
    nudged_to_finalize = False

    while True:
        try:
            status = task_status_fn()
        except Exception as exc:
            _log(f"kanban goal loop: status check failed ({exc}); stopping")
            return _result("stopped", "status check failed")

        terminal = _KANBAN_TERMINAL_STATUSES.get(status)
        if terminal is not None:
            outcome, reason, log_fmt = terminal
            _log("kanban goal loop: " + log_fmt.format(task_id=task_id, turns=turns_used))
            return _result(outcome, reason)
        if status not in ("running", "ready"):
            # Reclaimed / archived / unexpected — let the dispatcher own it.
            _log(f"kanban goal loop: task {task_id} status={status!r}; stopping")
            return _result("stopped", f"status={status}")

        from agent.portal_tags import get_affinity_scope, reset_affinity_scope, set_affinity_scope
        affinity_token = None if get_affinity_scope() else set_affinity_scope(f"kanban:{task_id}")
        try:
            if has_contract:
                verdict, reason, _parse_failed, _wait, _transport_failed = judge_goal(
                    goal_text, last_response, contract=contract,
                )
            else:
                # No contract: call the judge exactly as before, so a card that does not opt in
                # behaves identically to one filed before this feature existed.
                verdict, reason, _parse_failed, _wait, _transport_failed = judge_goal(
                    goal_text, last_response,
                )
        finally:
            if affinity_token is not None:
                reset_affinity_scope(affinity_token)
        if _transport_failed:
            _log(f"kanban goal loop: judge transport failed on turn {turns_used}; stopping")
            return _result("stopped", "judge transport failure")
        if verdict == "wait":
            verdict = "continue"
        _log(f"kanban goal loop: turn {turns_used}/{max_turns} verdict={verdict} reason={_truncate(reason, 120)}")

        if verdict in BLOCKED_VERDICTS:
            # Unachievable, or waiting on a user a headless worker lacks, is NOT done: block the card with
            # the judge's reason now instead of re-poking it, and never let it land in done (#100954).
            _log(f"kanban goal loop: task {task_id} judged unachievable; blocking")
            _block(f"Goal-mode judge ruled the goal unachievable: {reason}")
            return _result("blocked_unachievable", f"judge verdict blocked: {reason}")

        if verdict == "done":
            if nudged_to_finalize:
                # Already asked once to call kanban_complete — block for review rather than spin.
                _log(f"kanban goal loop: task {task_id} judged done but worker won't finalize; blocking")
                _block(
                    f"Goal-mode worker's output looked complete but it never "
                    f"called kanban_complete after a finalize nudge ({reason})."
                )
                return _result("blocked_budget", "judged done, never finalized")
            prompt = KANBAN_GOAL_FINALIZE_TEMPLATE.format(reason=_truncate(reason, 400))
            nudged_to_finalize = True
        elif has_contract:
            prompt = KANBAN_GOAL_CONTINUATION_WITH_CONTRACT_TEMPLATE.format(
                reason=_truncate(reason, 400),
                contract_block=contract.render_block(),
            )
        else:
            prompt = KANBAN_GOAL_CONTINUATION_TEMPLATE.format(reason=_truncate(reason, 400))

        # Budget check BEFORE spending another turn.
        if turns_used >= max_turns:
            _log(f"kanban goal loop: task {task_id} exhausted {turns_used}/{max_turns} turns; blocking")
            _block(
                f"Goal-mode worker exhausted its turn budget "
                f"({turns_used}/{max_turns}) without completing the task. "
                f"Last judge verdict: {_truncate(reason, 300)}"
            )
            return _result("blocked_budget", "turn budget exhausted")

        try:
            result = run_turn(prompt)
            if isinstance(result, dict):
                last_response = result.get("response", "") or ""
                failed = bool(result.get("failed", False))
                failure_reason = result.get("failure_reason") or "unknown"
            else:
                # backward compatibility: assume it's a string
                last_response = result or ""
                failed = False
                failure_reason = None
        except Exception as exc:
            _log(f"kanban goal loop: run_turn failed ({exc}); stopping")
            return _result("stopped", f"run_turn error: {type(exc).__name__}")
        if failed:
            _log(f"kanban goal loop: worker failed on turn {turns_used} (reason={failure_reason}); stopping")
            return _result("stopped", f"worker failed: {failure_reason}")
        turns_used += 1


__all__ = [
    "GOAL_CONTRACT_BLOCK_END",
    "GOAL_CONTRACT_BLOCK_START",
    "KANBAN_GOAL_CONTINUATION_TEMPLATE",
    "KANBAN_GOAL_CONTINUATION_WITH_CONTRACT_TEMPLATE",
    "KANBAN_GOAL_FINALIZE_TEMPLATE",
    "extract_goal_contract",
    "parse_contract_spec",
    "render_goal_contract_block",
    "run_kanban_goal_loop",
]
