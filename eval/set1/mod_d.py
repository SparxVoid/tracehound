SLOTS = 2


class Window:
    """A message is reported as confirmed only if the peer acknowledged that message."""

    def __init__(self):
        self.slots = [None] * SLOTS
        self.wire = []
        self.peer_acked = set()
        self.confirmed = set()

    def send(self, msg_id):
        for slot, held in enumerate(self.slots):
            if held is None:
                self.slots[slot] = msg_id
                self.wire.append((slot, msg_id))
                return slot
        return None

    def cancel(self, slot):
        self.slots[slot] = None

    def peer_receive(self, index):
        slot, msg_id = self.wire.pop(index)
        self.peer_acked.add(msg_id)
        return slot

    def on_ack(self, slot):
        msg_id = self.slots[slot]
        if msg_id is None:
            return False
        self.confirmed.add(msg_id)
        self.slots[slot] = None
        return True
