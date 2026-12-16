from __future__ import annotations

import pytest

from hermax.model import Model


@pytest.fixture(autouse=True)
def _disable_merge_pb_optimization_for_model_tests(monkeypatch):
    original_init = Model.__init__

    def wrapped_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        self.set_merge_pb_optimization(False)

    monkeypatch.setattr(Model, "__init__", wrapped_init)


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "eager_allocation: checks physical ID layout or primary encodings at declaration time",
    )


@pytest.fixture(autouse=True)
def _select_compilation_schedule(request, monkeypatch, _disable_merge_pb_optimization_for_model_tests):
    if request.node.get_closest_marker("eager_allocation") is None:
        return
    original_init = Model.__init__

    def wrapped_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        self.set_eager_compilation(True)

    monkeypatch.setattr(Model, "__init__", wrapped_init)
