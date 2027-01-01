"""Single semantic posting pipeline with eager and lazy barriers.

The planner selects sound simplifications; the emitter enforces the retained
constraints before the session publishes committed facts.
"""

from .planner import Facts, Policy


class Session:
    def __init__(self, facts=None, policy=Policy(), *, eager=False):
        self.facts = Facts() if facts is None else facts
        self.policy = policy
        self.eager = eager
        self.pending = []
        self.active = False
        self.poisoned = False

    def check(self):
        if self.poisoned:
            raise RuntimeError("semantic commit failed after emission; rebuild the model")

    def post(self, entry, payload):
        self.check()
        if self.active:
            raise RuntimeError("recursive semantic capture")
        self.pending.append((entry, payload))

    def flush(self, emitter, *, preprocess=True, **context):
        """emitter(plan,payloads) must finish enforcement, or raise. Never replay a
        partially emitted batch. Planning exceptions leave the original queue.
        Native caller may implement an actual transaction instead of poisoning.
        Further keywords are planning context for Facts.plan().
        """
        self.check()
        if self.active:
            raise RuntimeError("recursive semantic flush")
        if not self.pending:
            return None
        snapshot = tuple(self.pending)
        plan = (
            self.facts.plan([e for e, _ in snapshot], self.policy, eager=self.eager, **context)
            if preprocess
            else None
        )
        self.active = True
        try:
            emitter(plan, tuple(p for _, p in snapshot))
            if plan is not None:
                self.facts.commit(plan)
        except BaseException:
            self.poisoned = True
            raise
        finally:
            self.active = False
        self.pending.clear()
        return plan
