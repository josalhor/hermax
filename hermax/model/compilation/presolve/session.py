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

    def post(self, entry, payload, emitter=None):
        self.check()
        if self.active:
            raise RuntimeError("recursive semantic capture")
        self.pending.append((entry, payload))
        if self.eager and emitter is not None:
            return self.flush(emitter)

    def flush(
        self,
        emitter,
        *,
        baseline_mask=None,
        exact_one_groups=(),
        guarded_rows=(),
        pending_relations=(),
        global_candidates=(),
        families=None,
        family_owners=None,
        preprocess=True,
    ):
        """emitter(plan,payloads) must finish enforcement, or raise. Never replay a
        partially emitted batch. Planning exceptions leave the original queue.
        Native caller may implement an actual transaction instead of poisoning.
        """
        self.check()
        if self.active:
            raise RuntimeError("recursive semantic flush")
        if not self.pending:
            return None
        snapshot = tuple(self.pending)
        plan = (
            self.facts.plan(
                [e for e, _ in snapshot],
                self.policy,
                eager=self.eager,
                baseline_mask=baseline_mask,
                exact_one_groups=exact_one_groups,
                guarded_rows=guarded_rows,
                pending_relations=pending_relations,
                global_candidates=global_candidates,
                families=families,
                family_owners=family_owners,
            )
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

    def mode(self, eager, emitter):
        self.check()
        if eager and not self.eager:
            self.flush(emitter)
        self.eager = bool(eager)
