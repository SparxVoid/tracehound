class Inbox:
    """Messages are numbered from 0 and may arrive late, repeated or out of order. Each is delivered at most once."""

    def __init__(self):
        self.low = 0
        self.ahead = set()
        self.delivered = []

    def receive(self, seq):
        if seq < self.low or seq in self.ahead:
            return False
        self.delivered.append(seq)
        self.ahead.add(seq)
        while self.low in self.ahead:
            self.ahead.remove(self.low)
            self.low += 1
        return True
