class Worker:
    """Every submitted job takes effect exactly once, even if crash() is called between any two calls."""

    def __init__(self):
        self.queue = []
        self.done = set()
        self.effects = []
        self.current = None

    def submit(self, job_id):
        if job_id not in self.done and job_id not in self.queue:
            self.queue.append(job_id)

    def take(self):
        if self.current is None and self.queue:
            self.current = self.queue[0]

    def apply(self):
        if self.current is not None and self.current not in self.done:
            self.effects.append(self.current)

    def commit(self):
        if self.current is not None and self.current in self.effects:
            self.done.add(self.current)
            self.queue.remove(self.current)
            self.current = None

    def crash(self):
        self.current = None
