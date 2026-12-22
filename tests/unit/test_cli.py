"""The `telcoscope` console script runs the real pipeline stages (BKL-025)."""

from __future__ import annotations

import importlib

import pytest
from typer.testing import CliRunner

from telcoscope import __version__
from telcoscope.cli import app

runner = CliRunner()

STAGES = ["detect", "incidents", "rca", "narrate"]


def _stub_main(monkeypatch, stage: str, result=None, exc: BaseException | None = None) -> list:
    """Replace a stage's main() with a stub; return the list its calls append to."""
    module = importlib.import_module(f"telcoscope.{stage}.run")
    calls: list = []

    def fake_main():
        calls.append(stage)
        if exc is not None:
            raise exc
        return result

    monkeypatch.setattr(module, "main", fake_main)
    return calls


def test_help_lists_every_command():
    out = runner.invoke(app, ["--help"]).output
    for command in ["version", "seed", *STAGES]:
        assert command in out


def test_version_prints_the_installed_version():
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0
    assert __version__ in result.output


def test_seed_passes_its_options_to_the_generator(monkeypatch):
    from telcoscope.synth import generator

    seen = {}
    monkeypatch.setattr(generator, "generate_and_load", lambda **kw: seen.update(kw))
    result = runner.invoke(app, ["seed", "--days", "3", "--cells", "5", "--seed", "7"])
    assert result.exit_code == 0
    assert seen == {"num_cells": 5, "num_days": 3, "seed": 7}


@pytest.mark.parametrize("stage", STAGES)
def test_each_stage_runs_its_module_main(monkeypatch, stage):
    calls = _stub_main(monkeypatch, stage, result=0)
    result = runner.invoke(app, [stage])
    assert result.exit_code == 0
    assert calls == [stage]


@pytest.mark.parametrize("stage", STAGES)
def test_a_stage_returning_none_exits_zero(monkeypatch, stage):
    _stub_main(monkeypatch, stage, result=None)
    assert runner.invoke(app, [stage]).exit_code == 0


@pytest.mark.parametrize("stage", STAGES)
def test_a_stage_exit_code_is_passed_through(monkeypatch, stage):
    _stub_main(monkeypatch, stage, result=2)
    assert runner.invoke(app, [stage]).exit_code == 2


def test_detect_main_runs_every_detector_and_returns_zero(monkeypatch):
    from telcoscope.detect import run

    monkeypatch.setattr(run, "run_all_detectors", lambda: {"statistical": 3, "isolation_forest": 1})
    assert run.main() == 0
