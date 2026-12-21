"""Unit tests for the ticket status state machine (pure, no DB)."""
import itertools

import pytest

from app.services.ticket_state import (
    STATUSES, TERMINAL, TRANSITIONS, is_allowed, transition_error,
)


def test_every_status_has_a_transition_entry():
    assert set(TRANSITIONS) == set(STATUSES)
    for targets in TRANSITIONS.values():
        assert targets <= STATUSES


def test_terminal_states_have_no_exits():
    for s in TERMINAL:
        assert TRANSITIONS[s] == frozenset()


@pytest.mark.parametrize(
    "current,target",
    [(a, b) for a, b in itertools.product(sorted(STATUSES), repeat=2) if a != b],
)
def test_matrix_matches_table(current, target):
    assert is_allowed(current, target) == (target in TRANSITIONS[current])


@pytest.mark.parametrize("illegal", [
    ("todo", "done"),         # can't skip work
    ("todo", "review"),
    ("todo", "blocked"),
    ("blocked", "done"),      # must unblock first
    ("blocked", "review"),
    ("done", "in_progress"),  # terminal
    ("done", "todo"),
    ("cancelled", "todo"),
])
def test_known_illegal_transitions(illegal):
    assert transition_error(*illegal) is not None


def test_self_transition_is_noop_allowed():
    for s in STATUSES:
        assert transition_error(s, s) is None


def test_unknown_status_rejected():
    assert "must be one of" in transition_error("todo", "shipped")
