"""Once the user opts in to the LLM rung, it must run, and say so when it can't (ZOH-870)."""

from __future__ import annotations

import json
import sys
from unittest.mock import MagicMock, patch

import pikepdf
import pytest
from click.testing import CliRunner

from arch_line_weights import llm_topology
from arch_line_weights.cli import cli
from arch_line_weights.llm_topology import DEFAULT_MODEL, infer_closing_plan
from arch_line_weights.poche import PocheReport, polygonize_dump

ANCHORS = [(0.0, 0.0), (10.0, 0.0), (10.0, 10.0), (0.0, 10.0)]


@pytest.fixture(autouse=True)
def _gate_open(monkeypatch):
    for name in ("ARCH_LW_LLM_MODEL", "ANTHROPIC_API_KEY", "ARCH_LW_DEBUG"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ARCH_LW_LLM_FALLBACK", "1")
    monkeypatch.setattr(llm_topology, "_warned", set(), raising=False)


def _infer(client=None, *, consent=True):
    return infer_closing_plan(
        "Parent::23_WINDOW_FRAMES", ANCHORS, [], client=client, external_consent=consent
    )


def test_failed_model_call_warns_without_debug(capsys):
    """A retired model or a bad key must not look like "the LLM found nothing"."""
    client = MagicMock()
    client.messages.create.side_effect = RuntimeError("404 model not found")

    assert _infer(client) is None
    err = capsys.readouterr().err
    assert "warning" in err
    assert "23_WINDOW_FRAMES" in err
    assert DEFAULT_MODEL in err
    assert "404 model not found" in err


def test_missing_api_key_warns_without_debug(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "anthropic", MagicMock())
    assert _infer() is None
    assert "ANTHROPIC_API_KEY" in capsys.readouterr().err


def test_missing_sdk_warns_without_debug(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "anthropic", None)  # makes `import anthropic` raise ImportError
    assert _infer() is None
    assert "anthropic SDK not installed" in capsys.readouterr().err


@pytest.mark.parametrize("sdk", [MagicMock(), None], ids=["no-key", "no-sdk"])
def test_setup_problem_warns_once_not_per_layer(monkeypatch, capsys, sdk):
    monkeypatch.setitem(sys.modules, "anthropic", sdk)
    for layer in ("A", "B", "C"):
        infer_closing_plan(layer, ANCHORS, [], external_consent=True)
    assert capsys.readouterr().err.count("warning") == 1


def test_invalid_plan_warning_is_short(capsys):
    client = MagicMock()
    plan = {"closures": [[0, 1]], "confidence": 1.5, "rationale": "x" * 5000}
    client.messages.create.return_value = {"content": [{"type": "tool_use", "input": plan}]}
    assert _infer(client) is None
    assert len(capsys.readouterr().err) < 500


@pytest.mark.parametrize(
    "content",
    [
        [],
        [{"type": "tool_use", "input": {"closures": [[0, 1]], "confidence": 1.5, "rationale": "x"}}],
    ],
    ids=["no-tool-call", "invalid-plan"],
)
def test_unusable_response_warns_without_debug(capsys, content):
    client = MagicMock()
    client.messages.create.return_value = {"content": content}
    assert _infer(client) is None
    assert "warning" in capsys.readouterr().err


def test_silent_when_not_opted_in(monkeypatch, capsys):
    assert _infer(consent=False) is None
    monkeypatch.setenv("ARCH_LW_LLM_FALLBACK", "0")
    assert _infer() is None
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("flag", [True, False])
def test_cli_poche_passes_consent_only_with_llm_flag(tmp_path, flag):
    """`poche --llm-fallback` announced the rung but never passed consent on."""
    src = tmp_path / "in.ai"
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page()
        page.Contents = pdf.make_stream(b"0 0 m 10 10 l S")
        pdf.save(src)

    args = ["poche", str(src)]
    if flag:
        args.append("--llm-fallback")
    with patch("arch_line_weights.cli.apply_poche", return_value=PocheReport()) as fake:
        result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.output
    assert fake.call_args.kwargs["llm_external_consent"] is flag


def test_polygonize_dump_passes_consent_to_llm_rung(tmp_path, monkeypatch):
    # Two lines 200pt apart: too far for every geometric rung, so the ladder reaches the LLM.
    dump = tmp_path / "geometry.json"
    layer = "axon::Visible::ClippingPlaneIntersections::09_SHS_50x50x5_HORIZ"
    dump.write_text(json.dumps({layer: [[[0, 0], [10, 0]], [[0, 200], [10, 200]]]}))
    seen: list[bool] = []

    def fake_infer(*_args, external_consent=False, **_kwargs):
        seen.append(external_consent)

    monkeypatch.setattr(llm_topology, "infer_closing_plan", fake_infer)
    polygonize_dump(str(dump), llm_external_consent=True)
    polygonize_dump(str(dump))
    assert seen == [True, False]
