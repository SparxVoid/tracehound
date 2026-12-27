MAX_RETRIES = 3

class RetryBuffer:

    def __init__(self):
        self.retries = 0
        self.acked = set()
        self.buffer = []

    def send(self, msg_id):
        if msg_id in self.acked:
            return False
        self.retries += 1
        if self.retries <= MAX_RETRIES:
            self.buffer.append(msg_id)
            return True
        return False

    def ack(self, msg_id):
        self.acked.add(msg_id)
        if msg_id in self.buffer:
            self.buffer.remove(msg_id)
            return True
        return False

    def has_pending(self, msg_id):
        return msg_id in self.buffer
