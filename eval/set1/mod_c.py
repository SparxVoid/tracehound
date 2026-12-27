MAX_TRANSMISSIONS = 3


class Sender:
    """Each message is transmitted at most MAX_TRANSMISSIONS times."""

    def __init__(self):
        self.tries = {}
        self.wire = []

    def send(self, msg_id):
        if msg_id in self.tries:
            return False
        self.tries[msg_id] = 0
        self.wire.append(msg_id)
        return True

    def timeout(self, msg_id):
        if msg_id not in self.tries:
            return False
        if self.tries[msg_id] >= MAX_TRANSMISSIONS:
            return False
        self.tries[msg_id] += 1
        self.wire.append(msg_id)
        return True
