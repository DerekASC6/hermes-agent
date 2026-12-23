"""Tests for the kanban goal-contract block: a briefed card's definition of done.

A briefed card carries a fenced goal-contract block in its body. The goal loop parses it out,
judges the worker's response against that contract (not the raw card body), and feeds the same
contract back to the worker in its continuation prompt — one definition of done, both sides.

Covers:
1. extract_goal_contract: the block is found, parsed into the five contract fields, and removed
   from the text the judge grades against. A card without the block is unchanged.
2. The judge receives the contract, and the continuation prompt carries it.
3. A card with no contract behaves exactly as it did before the feature.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.goals import kanban_loop as kanban_goal_loop
from hermes_cli.goals.manager import GoalContract


# ---------------------------------------------------------------------------
# extract_goal_contract
# ---------------------------------------------------------------------------


def test_card_without_contract_block_is_unchanged():
    """No block → the text passes through and the contract is empty."""
    text = "Do the thing.\n\nExtra context."
    cleaned, contract = kanban_goal_loop.extract_goal_contract(text)
    assert cleaned == text
    assert contract.is_empty()


def test_contract_block_is_parsed_into_the_five_fields():
    """The fenced block becomes a GoalContract with all five fields filled."""
    text = (
        "Do the thing.\n\n"
        "<!-- goal-contract\n"
        "- Outcome: The card is filed with a contract.\n"
        "- Verification: The card body shows the contract block.\n"
        "- Constraints: Do not merge anything.\n"
        "- Boundaries: The card body only.\n"
        "- Stop when blocked: Stop if Derek must approve.\n"
        "<!-- /goal-contract -->"
    )
    cleaned, contract = kanban_goal_loop.extract_goal_contract(text)
    assert contract.outcome == "The card is filed with a contract."
    assert contract.verification == "The card body shows the contract block."
    assert contract.constraints == "Do not merge anything."
    assert contract.boundaries == "The card body only."
    assert contract.stop_when == "Stop if Derek must approve."
    # The block itself is not part of the text the judge grades against.
    assert "goal-contract" not in cleaned
    assert cleaned.startswith("Do the thing.")


def test_unterminated_contract_block_still_parses():
    """A half-written block grades better than none: the rest of the body is the contract."""
    text = (
        "Do the thing.\n\n"
        "<!-- goal-contract\n"
        "- Outcome: The card is filed.\n"
        "- Verification: The card body shows it.\n"
    )
    cleaned, contract = kanban_goal_loop.extract_goal_contract(text)
    assert contract.outcome == "The card is filed."
    assert contract.verification == "The card body shows it."
    assert "goal-contract" not in cleaned


def test_body_line_mentioning_outcome_is_not_a_contract():
    """Only the fenced block is parsed — a body line that says 'outcome:' is prose."""
    text = "The outcome: we need a new PR.\n\nNothing else here."
    cleaned, contract = kanban_goal_loop.extract_goal_contract(text)
    assert contract.is_empty()
    assert cleaned == text


def test_render_goal_contract_block_roundtrips():
    """What a card writer emits, the loop reads back."""
    contract = GoalContract(
        outcome="Filed.",
        verification="PR body shows it.",
        constraints="Do not merge.",
        boundaries="PR body only.",
        stop_when="Stop if Derek must approve.",
    )
    block = kanban_goal_loop.render_goal_contract_block(contract)
    assert block.startswith(kanban_goal_loop.GOAL_CONTRACT_BLOCK_START)
    assert block.endswith(kanban_goal_loop.GOAL_CONTRACT_BLOCK_END)

    cleaned, parsed = kanban_goal_loop.extract_goal_contract(
        "Task body.\n\n" + block + "\n\nTrailing text."
    )
    assert parsed.to_dict() == contract.to_dict()
    assert "Task body." in cleaned
    assert "Trailing text." in cleaned
    assert "goal-contract" not in cleaned


def test_render_empty_contract_is_empty_string():
    assert kanban_goal_loop.render_goal_contract_block(GoalContract()) == ""


# ---------------------------------------------------------------------------
# The loop: judge and continuation prompt both see the contract
# ---------------------------------------------------------------------------


def _capture_judge(monkeypatch, verdicts):
    """Patch the judge and record every (goal, response, contract) it was called with."""
    calls = []
    seq = list(verdicts)

    def _fake_judge(goal, response, subgoals=None, background_processes=None, contract=None, **_kw):
        calls.append({"goal": goal, "response": response, "contract": contract})
        v = seq.pop(0) if seq else "done"
        return v, f"scripted:{v}", False, None, False

    monkeypatch.setattr(kanban_goal_loop, "judge_goal", _fake_judge)
    return calls


def test_judge_receives_the_contract_and_the_text_loses_the_block(monkeypatch):
    """The judge grades against the contract, and the raw block is not in the goal text."""
    calls = _capture_judge(monkeypatch, ["continue", "done"])
    prompts = []

    kanban_goal_loop.run_kanban_goal_loop(
        task_id="t1",
        goal_text=(
            "Do the thing.\n\n"
            "<!-- goal-contract\n"
            "- Outcome: Shipped.\n"
            "- Verification: The test passes.\n"
            "<!-- /goal-contract -->"
        ),
        run_turn=lambda p: prompts.append(p) or "partial work",
        task_status_fn=lambda: "running" if len(prompts) < 2 else "done",
        block_fn=lambda r: pytest.fail("should not block"),
        first_response="first attempt",
    )

    assert calls, "the judge was never consulted"
    first = calls[0]
    assert first["contract"] is not None
    assert first["contract"].outcome == "Shipped."
    assert first["contract"].verification == "The test passes."
    assert "goal-contract" not in first["goal"]
    assert "Do the thing." in first["goal"]


def test_continuation_prompt_carries_the_contract(monkeypatch):
    """The worker is told what done looks like, in the same words the judge grades against."""
    _capture_judge(monkeypatch, ["continue", "done"])
    prompts = []

    kanban_goal_loop.run_kanban_goal_loop(
        task_id="t1",
        goal_text=(
            "Do the thing.\n\n"
            "<!-- goal-contract\n"
            "- Outcome: Shipped.\n"
            "- Verification: The test passes.\n"
            "- Constraints: Do not merge anything.\n"
            "<!-- /goal-contract -->"
        ),
        run_turn=lambda p: prompts.append(p) or "partial work",
        task_status_fn=lambda: "running" if len(prompts) < 2 else "done",
        block_fn=lambda r: pytest.fail("should not block"),
        first_response="first attempt",
    )

    assert prompts, "no continuation turn was taken"
    assert "Completion contract" in prompts[0]
    assert "Shipped." in prompts[0]
    assert "The test passes." in prompts[0]
    assert "Do not merge anything." in prompts[0]


def test_card_without_contract_judges_against_raw_text(monkeypatch):
    """A card that does not opt in behaves exactly as it did before: no contract, plain prompt."""
    calls = _capture_judge(monkeypatch, ["continue", "done"])
    prompts = []

    kanban_goal_loop.run_kanban_goal_loop(
        task_id="t1",
        goal_text="Do the thing.",
        run_turn=lambda p: prompts.append(p) or "partial work",
        task_status_fn=lambda: "running" if len(prompts) < 2 else "done",
        block_fn=lambda r: pytest.fail("should not block"),
        first_response="first attempt",
    )

    assert calls[0]["contract"] is None
    assert calls[0]["goal"] == "Do the thing."
    assert "Completion contract" not in prompts[0]
    assert "judge says it is not done yet" in prompts[0]


# ---------------------------------------------------------------------------
# The CLI: --goal-contract renders the block into the card body
# ---------------------------------------------------------------------------


def test_cli_goal_contract_requires_goal_mode(tmp_path, monkeypatch):
    """--goal-contract without --goal is rejected: a contract with no judge is noise."""
    from hermes_cli import kanban as kanban_cli

    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()

    class _Args:
        title = "A card"
        body = "Body"
        body_file = None
        assignee = "default"
        created_by = None
        workspace = None
        branch = None
        project = None
        tenant = None
        priority = 0
        parent = None
        triage = False
        idempotency_key = None
        max_runtime = None
        max_retries = None
        model_override = None
        provider_override = None
        goal_mode = False
        goal_max_turns = None
        goal_contract = "outcome: Shipped."
        completion_contract = None
        initial_status = "running"
        json = False
        skills = None

    rc = kanban_cli._cmd_create(_Args())
    assert rc == 2


def test_cli_goal_contract_lands_in_the_card_body(tmp_path, monkeypatch):
    """The created card's body carries the fenced block the goal loop reads back."""
    from hermes_cli import kanban as kanban_cli

    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()

    class _Args:
        title = "A card"
        body = "Do the thing."
        body_file = None
        assignee = "default"
        created_by = "tester"
        workspace = None
        branch = None
        project = None
        tenant = None
        priority = 0
        parent = None
        triage = False
        idempotency_key = None
        max_runtime = None
        max_retries = None
        model_override = None
        provider_override = None
        goal_mode = True
        goal_max_turns = 20
        goal_contract = (
            "outcome: Shipped.\n"
            "verification: The test passes.\n"
            "constraints: Do not merge anything.\n"
            "stop when blocked: Stop if Derek must approve."
        )
        completion_contract = None
        initial_status = "running"
        json = False
        skills = None

    rc = kanban_cli._cmd_create(_Args())
    assert rc == 0

    with kbc.connect_closing() as conn:
        task = kb.get_task(conn, "t1") or kb.list_tasks(conn)[0]

    assert task is not None
    assert task.goal_mode is True
    assert task.goal_max_turns == 20
    assert "Do the thing." in task.body
    assert kanban_goal_loop.GOAL_CONTRACT_BLOCK_START in task.body

    cleaned, contract = kanban_goal_loop.extract_goal_contract(task.body)
    assert contract.outcome == "Shipped."
    assert contract.verification == "The test passes."
    assert contract.constraints == "Do not merge anything."
    assert contract.stop_when == "Stop if Derek must approve."
    assert "goal-contract" not in cleaned
