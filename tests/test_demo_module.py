"""Unit tests for the demo module examples/retry_ack.py.

These tests document the module's intended behavior AND its known bug.
The bug test asserts the *current buggy behavior* so the suite stays green;
tracehound's job (tested in test_demo_e2e.py) is to catch the bug through
the model -> TLA+ -> TLC -> reproduction pipeline.
"""

from __future__ import annotations

import sys
from pathlib import Path

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
if str(EXAMPLES) not in sys.path:
    sys.path.insert(0, str(EXAMPLES))

from retry_ack import MAX_RETRIES, RetryBuffer  # noqa: E402


def test_happy_path_send_then_ack():
    rb = RetryBuffer()
    assert rb.send("a") is True
    assert rb.has_pending("a")
    assert rb.ack("a") is True
    assert not rb.has_pending("a")


def test_send_after_ack_is_rejected():
    rb = RetryBuffer()
    rb.send("a")
    rb.ack("a")
    assert rb.send("a") is False


def test_retry_bound_is_global():
    rb = RetryBuffer()
    results = [rb.send(str(i)) for i in range(MAX_RETRIES + 2)]
    # the counter is global: exactly MAX_RETRIES sends are accepted
    assert results.count(True) == MAX_RETRIES
    assert results[MAX_RETRIES] is False


def test_ack_of_unbuffered_message_still_records_ack():
    rb = RetryBuffer()
    # nothing to remove -> False, but the ack is still recorded
    assert rb.ack("ghost") is False
    assert rb.send("ghost") is False


def test_known_bug_duplicate_send_survives_ack():
    """The demo's known bug: send(a), send(a), ack(a) leaves 'a' pending.

    This asserts the CURRENT (buggy) behavior on purpose. The invariant
    "an acked message must never remain in the buffer" is violated here —
    tracehound must find and reproduce exactly this via the pipeline.
    """
    rb = RetryBuffer()
    assert rb.send("a") is True
    assert rb.send("a") is True  # BUG: duplicate buffered (no de-duplication)
    assert rb.ack("a") is True  # removes only one occurrence
    assert rb.has_pending("a")  # BUG: acked message still pending
