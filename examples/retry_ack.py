"""Demo module for tracehound: retry/ACK logic with one known bug.

Protocol
--------
``RetryBuffer`` buffers message ids for delivery. ``send(msg_id)`` accepts
a message for delivery, up to ``MAX_RETRIES`` delivery attempts in total.
``ack(msg_id)`` acknowledges a message and removes it from the buffer.

Invariant that should hold
--------------------------
An acknowledged message must never remain in the buffer.

Known bug (by design — this module is the demo target)
------------------------------------------------------
``send`` does not de-duplicate: sending the same id twice buffers it twice
(while the retry bound allows). ``ack`` removes only one occurrence, so an
acked message can stay pending. The sequence ``send(a), send(a), ack(a)``
violates the invariant above. tracehound should model, find and reproduce
exactly this.
"""

MAX_RETRIES = 3


class RetryBuffer:
    def __init__(self):
        self.retries = 0
        self.acked = set()
        self.buffer = []

    def send(self, msg_id):
        """Accept msg_id for delivery. True if it was buffered."""
        if msg_id in self.acked:
            return False
        self.retries += 1
        if self.retries <= MAX_RETRIES:
            self.buffer.append(msg_id)  # BUG: no de-duplication
            return True
        return False

    def ack(self, msg_id):
        """Acknowledge msg_id and remove one buffer occurrence.

        True if an occurrence was removed.
        """
        self.acked.add(msg_id)
        if msg_id in self.buffer:
            self.buffer.remove(msg_id)
            return True
        return False

    def has_pending(self, msg_id):
        """True if msg_id is still in the buffer."""
        return msg_id in self.buffer
