"""Offline tests: once opted in, the vision judge must say why it could not run (ZOH-877)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import visual_judge_llm as vjl  # noqa: E402

GOOD = '{"verdict": "pass", "failures": [], "confidence": 0.9}'


@pytest.fixture
def png(tmp_path: Path) -> Path:
    path = tmp_path / "render.png"
    Image.new("RGB", (8, 8), "white").save(path)
    return path


@pytest.fixture
def opted_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARCH_LW_LLM_FALLBACK", "1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.delenv("ARCH_LW_LLM_MODEL", raising=False)


def _fake_sdk(monkeypatch: pytest.MonkeyPatch, *, text: str = "", stop: str = "end_turn", error=None) -> dict:
    """Install a stand-in ``anthropic`` module; return the captured request."""
    sent: dict = {}

    def create(**kwargs):
        sent.update(kwargs)
        if error:
            raise error
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason=stop)

    client = SimpleNamespace(messages=SimpleNamespace(create=create))
    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=lambda: client))
    return sent


def test_failed_call_reports_the_cause(png, opted_in, monkeypatch, capsys) -> None:
    _fake_sdk(monkeypatch, error=RuntimeError("model not found"))
    assert vjl.main(["--image", str(png)]) == 2
    out, err = capsys.readouterr()
    assert vjl.DEFAULT_VISION_MODEL in err
    assert "model not found" in err
    # The JSON note must not blame the setup when the setup is fine.
    assert "ANTHROPIC_API_KEY" not in json.loads(out)["note"]


def test_missing_key_warns(png, opted_in, monkeypatch, capsys) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    assert vjl.judge_render_llm(png) is None
    assert "ANTHROPIC_API_KEY" in capsys.readouterr().err


def test_missing_sdk_warns(png, opted_in, monkeypatch, capsys) -> None:
    monkeypatch.setitem(sys.modules, "anthropic", None)
    assert vjl.judge_render_llm(png) is None
    assert "anthropic" in capsys.readouterr().err


def test_missing_pillow_is_not_reported_as_a_bad_image(png, opted_in, monkeypatch, capsys) -> None:
    _fake_sdk(monkeypatch, text=GOOD)
    monkeypatch.setitem(sys.modules, "PIL", None)
    assert vjl.judge_render_llm(png) is None
    err = capsys.readouterr().err
    assert "Pillow" in err
    assert "could not read image" not in err


def test_missing_image_warns(tmp_path, opted_in, monkeypatch, capsys) -> None:
    _fake_sdk(monkeypatch, text=GOOD)
    assert vjl.judge_render_llm(tmp_path / "nope.png") is None
    assert "nope.png" in capsys.readouterr().err


@pytest.mark.parametrize("text", ['{"verdict": "pa', '{"verdict": "maybe"}'])
def test_unusable_answer_warns_with_stop_reason(text, png, opted_in, monkeypatch, capsys) -> None:
    _fake_sdk(monkeypatch, text=text, stop="max_tokens")
    assert vjl.judge_render_llm(png) is None
    assert "max_tokens" in capsys.readouterr().err


def test_good_answer_is_returned_quietly_with_room_to_think(png, opted_in, monkeypatch, capsys) -> None:
    sent = _fake_sdk(monkeypatch, text=GOOD)
    result = vjl.judge_render_llm(png)
    assert result is not None and result["verdict"] == "pass"
    assert capsys.readouterr().err == ""
    # The default model thinks by default, and thinking counts toward max_tokens.
    assert sent["max_tokens"] >= 4096


def test_not_opted_in_stays_silent(png, monkeypatch, capsys) -> None:
    monkeypatch.delenv("ARCH_LW_LLM_FALLBACK", raising=False)
    assert vjl.judge_render_llm(png) is None
    assert capsys.readouterr().err == ""
