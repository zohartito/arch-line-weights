"""Regression tests for commands that lost or leaked a user's work (ZOH-682)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pikepdf
import pytest
from click.testing import CliRunner

from arch_line_weights.apply import apply_to_file
from arch_line_weights.cli import cli
from arch_line_weights.poche import _osascript_open
from arch_line_weights.proof import _LOCAL_PATH_RE as PROOF_PATH_RE
from arch_line_weights.visual_check import build_visual_check_summary


def _open_script() -> str:
    with patch("subprocess.run") as run:
        _osascript_open("/tmp/section.ai", "/tmp/section POCHE.ai")
    assert run.call_args.args[0][-3:] == ["--", "/tmp/section.ai", "/tmp/section POCHE.ai"]
    return run.call_args.args[0][2]


def test_poche_never_closes_someone_elses_or_unsaved_drawing() -> None:
    script = _open_script()
    assert "close every" not in script
    assert script.count("close document") == 1
    # Own files only, then the unsaved check, then the close, then the open.
    steps = (
        "own_files contains open_file",
        "if modified of document i then error",
        "close document i",
        "open target_file",
    )
    assert [script.index(step) for step in steps] == sorted(script.index(step) for step in steps)


def test_poche_open_script_does_not_use_contents_inside_illustrator() -> None:
    # Illustrator defines `contents` as a text frame's text, so AppleScript's own
    # `contents of` fails there and poche could never open a drawing.
    inside_illustrator = _open_script().split('tell application id "com.adobe.illustrator"')[1]
    assert "contents of" not in inside_illustrator


@pytest.mark.parametrize("option", ["--report", "--geometry-json"])
def test_poche_refuses_a_report_path_that_is_the_drawing(tmp_path, option: str) -> None:
    src = tmp_path / "section.ai"
    _drawing(src, b"0 0 0 RG 0 0 m 10 10 l S", native=True)
    before = src.read_bytes()

    with patch("arch_line_weights.cli.apply_poche", side_effect=RuntimeError("stopped")):
        result = CliRunner().invoke(cli, ["poche", str(src), option, str(src)])

    assert "must differ" in result.output
    assert src.read_bytes() == before


@pytest.mark.skipif(shutil.which("osacompile") is None, reason="AppleScript compiler is macOS only")
def test_poche_open_script_is_valid_applescript(tmp_path) -> None:
    # Swap the app for one every Mac has; `modified` and `document` are standard terms.
    script = _open_script().replace('id "com.adobe.illustrator"', '"TextEdit"').replace("file path of", "path of")
    subprocess.run(["osacompile", "-o", str(tmp_path / "open.scpt"), "-e", script], check=True)


def _drawing(path, content: bytes, *, native: bool) -> None:
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(72, 72))
    page = pdf.pages[0]
    page.Contents = pdf.make_stream(content)
    if native:
        private = pikepdf.Dictionary({"/NumBlock": 1, "/AIPrivateData1": pdf.make_stream(b"artwork")})
        page.obj["/PieceInfo"] = pikepdf.Dictionary(
            {"/Illustrator": pikepdf.Dictionary({"/Private": private})}
        )
    pdf.save(path)


def test_apply_refuses_to_strip_artwork_it_did_not_rewrite(tmp_path) -> None:
    src, dst = tmp_path / "in.ai", tmp_path / "out.ai"
    _drawing(src, b"", native=True)

    with pytest.raises(ValueError, match="apply-saas"):
        apply_to_file(str(src), str(dst), {(0, 0, 0): 1.0})

    assert not dst.exists()


def test_apply_still_rewrites_an_illustrator_file_with_page_strokes(tmp_path) -> None:
    src, dst = tmp_path / "in.ai", tmp_path / "out.ai"
    _drawing(src, b"0 0 0 RG 0 0 m 10 10 l S", native=True)

    result = apply_to_file(str(src), str(dst), {(0, 0, 0): 1.0})

    assert result.strokes_processed == 1
    assert dst.exists()


@pytest.mark.parametrize("option", ["--report-json", "--jsx-path"])
def test_layout_dry_run_refuses_to_replace_the_drawing(tmp_path, option: str) -> None:
    src = tmp_path / "section.ai"
    src.write_bytes(b"%PDF-1.6 drawing")

    result = CliRunner().invoke(cli, ["layout-jsx", str(src), "--dry-run", option, str(src)])

    assert result.exit_code != 0
    assert "must differ" in result.output
    assert src.read_bytes() == b"%PDF-1.6 drawing"


def test_home_folder_paths_are_private() -> None:
    summary = build_visual_check_summary("a.ai", notes=("Opened /home/someone/studio/section.ai today.",))
    assert "/home/" not in json.dumps(summary)
    with pytest.raises(ValueError, match="local/private path"):
        build_visual_check_summary("a.ai", notes=("Saved in /home/someone/studio",))
    assert PROOF_PATH_RE.search("/home/someone/studio/section.ai")


def test_poche_preserves_existing_work_files_on_interrupted_run(tmp_path) -> None:
    from arch_line_weights.poche import apply_poche

    src = tmp_path / "original.ai"
    _drawing(src, b"0 0 0 RG 0 0 m 10 10 l S", native=True)
    scratch = tmp_path / "arch_lw_dump.jsx"
    scratch.write_text("someone else's file")
    with (
        patch("arch_line_weights.poche._osascript_open", side_effect=RuntimeError("interrupted")),
        pytest.raises(RuntimeError, match="interrupted"),
    ):
        apply_poche(str(src), workdir=str(tmp_path))
    assert scratch.read_text() == "someone else's file"
    assert set(tmp_path.iterdir()) == {src, scratch}


@pytest.mark.parametrize("receipt", ["POCHE DONE\nsaved as: out.ai", "POCHE FAILED", None])
def test_poche_rejects_unconfirmed_save(tmp_path, receipt) -> None:
    from arch_line_weights.poche import apply_poche

    src, dst = tmp_path / "in.ai", tmp_path / "out.ai"
    _drawing(src, b"0 0 0 RG 0 0 m 10 10 l S", native=True)
    dst.write_bytes(b"previous output")

    def run_jsx(script):
        folder = Path(script).parent
        if Path(script).name == "arch_lw_dump.jsx":
            (folder / "arch_lw_cut_geometry.json").write_text("{}")
        elif receipt is not None:
            (folder / "arch_lw_poche_report.txt").write_text(receipt)
            if receipt == "POCHE FAILED":
                dst.write_bytes(b"partial output")

    with (
        patch("arch_line_weights.poche._osascript_open"),
        patch("arch_line_weights.poche.time.sleep"),
        patch("arch_line_weights.poche._osascript_run_jsx", side_effect=run_jsx),
        pytest.raises(RuntimeError, match=r"no report|did not confirm"),
    ):
        apply_poche(str(src), str(dst), workdir=str(tmp_path))
