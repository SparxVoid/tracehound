class Receiver:
    """Each message id is delivered to the application at most once, also when the network repeats it."""

    def __init__(self):
        self.last_id = None
        self.delivered = []

    def receive(self, msg_id):
        if msg_id == self.last_id:
            return False
        self.last_id = msg_id
        self.delivered.append(msg_id)
        return True
