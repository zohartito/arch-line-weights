"""arch-lw CLI — inspect and apply line-weight hierarchy."""

from __future__ import annotations

import json
import os
import sys
import textwrap
from pathlib import Path
from typing import Any

import click

from . import __version__
from .apply import apply_to_file
from .apply_jsx import apply_via_jsx
from .apply_saas import apply_to_file as apply_to_file_saas
from .apply_saas import default_output_path as default_output_path_saas
from .bridge_rhino_ai import bridge_rhino_ai
from .classify import auto_by_luminance, auto_by_role, explain_mapping, from_user_mapping
from .cleanup import cleanup_file
from .cleanup import default_output_path as default_output_path_cleanup
from .doctor import GEOMETRY_EXPORT_DISCLOSURE, export_layer_geometry
from .doctor import build_report as build_doctor_report
from .doctor import render_text as render_doctor_text
from .drawing_type import classify_drawing_type
from .input_format import UnsupportedInputError, raise_if_unsupported
from .inspect import color_to_rgb255, inspect_file
from .layer_classify import (
    Source,
    classify_layer,
    detect_source,
    explain_source_match,
)
from .layout_jsx import layout_via_jsx, parse_artboard_size, parse_length
from .linetypes import aia_status_from_name, apply_status, linetype_for_layer
from .poche import apply_poche
from .poche_pdf import apply_poche_pdf
from .presets import PRESETS, select_preset
from .progress import DEFAULT_PROGRESS_FILE, ProgressReporter, make_reporter
from .role_signal import no_role_signal, no_role_signal_message
from .safety import (
    ProcessingDisabledError,
    atomic_write_text,
    ensure_distinct_paths,
    processing_disabled,
    terminal_safe,
)
from .tonal_recede import MODES as TONAL_RECEDE_MODES
from .tonal_recede import describe_ramp as tonal_recede_describe_ramp
from .tonal_recede import tonal_recede_resolver
from .visual_check import (
    VALID_VISUAL_CHECK_STATUSES,
    build_visual_check_summary,
    format_visual_check_markdown,
    open_in_illustrator,
)

# CLI-facing source choices. Keep AUTO first so it's the default.
_SOURCE_CHOICES = [Source.AUTO.value, Source.RHINO.value, Source.AUTOCAD.value]

# Bridge-strategy CLI vocabulary, mirrored from poche.BridgeStrategy.
# "best" (default since v0.6.7) routes through bridge.infer_bridges_best,
# which picks the highest-yield among 4 strategies (greedy, backtrack,
# DBSCAN, DBSCAN+backtrack). "greedy" preserves v0.4 behaviour (the legacy
# nearest-neighbour bridger) for backwards compatibility.
_BRIDGE_STRATEGY_CHOICES = ["greedy", "best"]
_BRIDGE_STRATEGY_DEFAULT = "best"


def _default_width(ctx, param, value):
    try:
        from_user_mapping({(0, 0, 0): value})
    except ValueError as exc:
        raise click.BadParameter(str(exc), ctx=ctx, param=param) from exc
    return value


def _disabled_processing_command(surface: str) -> None:
    """Refuse retired processors before Click validates or opens user input."""
    try:
        processing_disabled(surface)
    except ProcessingDisabledError as exc:
        raise click.ClickException(str(exc)) from exc


def _resolve_source(
    source_arg: str,
    pdf_metadata: dict | None,
    layer_names: list[str] | None,
) -> tuple[Source, float]:
    """Resolve a `--source auto|rhino|autocad` flag to a concrete Source.

    For `auto`, runs `detect_source` and falls back to `Source.RHINO` if
    detection is inconclusive (so existing behavior is preserved).
    """
    if source_arg == Source.AUTO.value:
        detected, conf = detect_source(pdf_metadata, layer_names)
        if detected == Source.AUTO:
            return Source.RHINO, 0.0  # fall back to Rhino baseline
        return detected, conf
    return Source(source_arg), 1.0  # user-forced — full confidence


def _require_nonempty_auto_mapping(
    mapping: dict[tuple[int, int, int], float],
    *,
    src: Path,
    preset: str,
) -> None:
    if mapping:
        return
    raise click.UsageError(
        f"auto:{preset} found 0 RGB stroke colors in {src.name!r}; "
        "no line-weight hierarchy can be inferred. Re-save/export the file "
        "from Illustrator, or provide --mapping with explicit colors."
    )


def _linetype_note(name: str, source: Source) -> str:
    """Short 'linetype (flags)' note for a layer name (item 4 surfacing)."""
    lt = apply_status(linetype_for_layer(name, source=source), aia_status_from_name(name))
    flags = [f for f, on in (("excluded", lt.excluded), ("screened", lt.screened)) if on]
    return f"{lt.linetype.value}" + (f" ({', '.join(flags)})" if flags else "")


def _layer_plan_line(name: str, source: Source) -> str:
    """One-line 'layer → weight · linetype' plan for the per-layer surfacing (item 4).

    A layer that matched no rule is called out explicitly. Its weight is the
    middle of the ladder, so the result looks deliberate rather than
    unclassified, and a mistyped layer name is indistinguishable from a
    considered choice unless the plan says so.
    """
    ta = classify_layer(name, source=source)
    excluded = ta.tier == "excluded"
    weight = "EXCLUDED" if excluded else f"{ta.weight_pt} pt"
    note = f"[{ta.tier}, conf={ta.confidence:.2f}]"
    if _matched_no_rule(name, source):
        note += "  ← no rule matched; took the default"
    return f"{terminal_safe(name)} → {weight} · {_linetype_note(name, source)} {note}"


def _matched_no_rule(name: str, source: Source) -> bool:
    """True when `name` fell through every rule to the source default."""
    from .doctor import matched_token

    return matched_token(name, source) is None


def _require_supported_input(src: Path, command: str):
    try:
        return raise_if_unsupported(src, command)
    except UnsupportedInputError as exc:
        raise click.ClickException(str(exc)) from exc


def _command_summary(command: str, src: Path) -> str:
    return f"arch-lw {command} {src}"


def _require_rewriteable_inspection(rep, *, src: Path, command: str) -> None:
    input_format = getattr(rep, "input_format", None) or {}
    if getattr(rep, "total_stroked", 0) > 0:
        return
    reason = input_format.get("no_drawing_reason") or ("No rewriteable stroked geometry was found.")
    raise click.UsageError(
        f"{command} found no rewriteable stroke geometry in {src.name!r}. "
        f"{reason} Nothing was written; run `arch-lw inspect` to confirm "
        "that this is a drawing export rather than a reference/report PDF."
    )


def _default_poche_output_path(src: Path) -> Path:
    return src.with_name(f"{src.stem.replace(' HIERARCHY', '')} POCHE{src.suffix}")


def _parameter_was_commandline(name: str) -> bool:
    ctx = click.get_current_context(silent=True)
    if ctx is None or not hasattr(ctx, "get_parameter_source"):
        return False
    source = ctx.get_parameter_source(name)
    return getattr(source, "name", "") == "COMMANDLINE"


def _echo_drawing_type_guess(
    guess: dict, *, preset: str | None = None, explicit_preset: bool = False
) -> None:
    kind = guess.get("kind", "section")
    confidence = float(guess.get("confidence", 0.0))
    explanation = guess.get("explanation", "")
    click.echo(f"# drawing-type: {kind} (confidence={confidence:.2f}) - {explanation}", err=True)
    if preset is None:
        return
    if explicit_preset:
        click.echo(f"# selected preset: {preset} (explicit --preset override)", err=True)
    else:
        click.echo(f"# selected preset: {preset} (default)", err=True)


def _echo_depth_evidence(summary: dict) -> None:
    source = summary.get("source", "fallback")
    confidence = float(summary.get("confidence", 0.0))
    explanation = summary.get("explanation", "")
    click.echo(f"# depth: {source} (confidence={confidence:.2f}) - {explanation}", err=True)


def _echo_numblock_status(input_format: dict) -> None:
    """Report whether the file carries Illustrator's native /NumBlock payload.

    Surfaces the same signal the JSON exposes as ``has_native_numblock`` in a
    human-readable line so users know up front whether the headless
    ``apply-saas`` path is available for this file. Converted Make2D Save As
    files often omit ``/NumBlock`` while still carrying ``/AIPrivateData``
    streams; those are apply-saas-capable.
    """
    has_numblock = input_format.get("has_native_numblock")
    saas = (input_format.get("command_support") or {}).get("apply-saas")
    if has_numblock is True:
        click.echo("# numblock: present (native Illustrator payload; apply-saas supported)", err=True)
    elif saas is True:
        click.echo(
            "# numblock: absent (AIPrivateData streams present; apply-saas supported)",
            err=True,
        )
    elif has_numblock is False:
        click.echo(
            "# numblock: absent (no native Illustrator /NumBlock; apply-saas unavailable "
            "- use apply, or apply-jsx then poche)",
            err=True,
        )


@click.group()
@click.version_option(__version__, prog_name="arch-lw")
def cli():
    """Apply architectural line-weight hierarchy to color-coded vector drawings.

    Set ARCH_LW_FREEZE_LEGACY_APPLY=1 to fail-close legacy processors before
    they read input (default: off).

    Typical workflow:

    \b
        arch-lw inspect drawing.ai > inspect.json
        arch-lw apply drawing.ai --auto --preset section
        # or with a hand-edited mapping:
        arch-lw apply drawing.ai --mapping mapping.json
    """


@cli.command(help="Report color / stroke-width distribution of a .ai or .pdf file.")
@click.argument("src", type=click.Path(dir_okay=False, path_type=Path))
@click.option("--pretty/--no-pretty", default=True, help="Pretty-print JSON output.")
@click.option(
    "--source",
    type=click.Choice(_SOURCE_CHOICES),
    default=Source.AUTO.value,
    show_default=True,
    help="Force a layer-name convention. 'auto' detects from PDF metadata + layer-name shape.",
)
def inspect(src: Path, pretty: bool, source: str):
    """Report the color / stroke-width distribution of a .ai or .pdf file."""
    _disabled_processing_command("PDF inspection")
    indent = 2 if pretty else None
    try:
        rep = inspect_file(str(src))
    except UnsupportedInputError as exc:
        click.echo(json.dumps({"input_format": exc.diagnostic.to_dict()}, indent=indent))
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(rep.to_dict(), indent=indent))

    # Layer-source detection (Phase E5). Print to stderr so JSON on stdout
    # stays parseable by automation.
    pdf_metadata = getattr(rep, "pdf_metadata", None) or {}
    layer_names = getattr(rep, "layer_names", None) or []
    resolved, conf = _resolve_source(source, pdf_metadata, layer_names)
    if source == Source.AUTO.value:
        click.echo(
            f"# detected layer-name source: {resolved.value} (confidence={conf:.2f})",
            err=True,
        )
    else:
        click.echo(f"# layer-name source: {resolved.value} (forced via --source)", err=True)

    _echo_numblock_status(getattr(rep, "input_format", None) or {})
    _echo_drawing_type_guess(getattr(rep, "drawing_type", None) or {})
    _echo_depth_evidence(getattr(rep, "depth_evidence", None) or {})

    # Per-layer role plan (item 4): show what each named layer would get, when
    # there are layers and a usable source (forced, or auto-detected > 0).
    if layer_names and (source != Source.AUTO.value or conf > 0.0):
        click.echo("# per-layer plan (layer → weight · linetype):", err=True)
        for layer in layer_names:
            click.echo(f"#   {_layer_plan_line(layer, resolved)}", err=True)
        unmatched = [n for n in layer_names if _matched_no_rule(n, resolved)]
        if unmatched:
            default = classify_layer("", source=resolved)
            click.echo(
                f"# WARNING: {len(unmatched)} of {len(layer_names)} layers matched no rule "
                f"and took the {default.weight_pt} pt default. A mistyped layer name looks "
                f"the same as a deliberate weight here. Run `arch-lw doctor` for the full "
                f"pre-flight, or --architectural, which leaves unclassified layers alone.",
                err=True,
            )


def _plural_layers(n: int) -> str:
    return f"{n} layer" if n == 1 else f"{n} layers"


def _doctor_geometry_counts(src: Path) -> tuple[dict[str, list] | None, bytes | None]:
    """Per-layer sub-path geometry and the raw payload for `doctor`'s pass 2.

    Reads the Illustrator native payload the same way `poche_saas` does, with
    no layer filter so unmatched layers are counted too. Returns `(None, None)`
    when the file has no readable native payload -- pass 2 simply does not run
    then, rather than the command failing. The payload comes back alongside the
    geometry so F20 can count stroke-width ops without decoding it twice.
    """
    try:
        import pikepdf

        from .apply_saas import _read_payload
        from .poche_saas import enumerate_layer_paths_from_payload

        with pikepdf.open(str(src)) as pdf:
            payload = _read_payload(pdf)
        if not payload:
            return None, None
        return enumerate_layer_paths_from_payload(payload), payload
    except ProcessingDisabledError:
        raise
    except Exception:
        return None, None


@cli.command(help="Pre-flight: predict which failure modes this drawing will hit.")
@click.argument("src", type=click.Path(dir_okay=False, path_type=Path))
@click.option(
    "--source",
    type=click.Choice(_SOURCE_CHOICES),
    default=Source.AUTO.value,
    show_default=True,
    help="Force a layer-name convention. 'auto' detects from PDF metadata + layer-name shape.",
)
@click.option(
    "--scale",
    default=None,
    help="Scale you intend to run at. Omitted means doctor reports it as unreadable.",
)
@click.option(
    "--share/--full",
    "share",
    default=True,
    show_default=True,
    help="--share redacts layer names to ordinal ids so the report can be pasted. "
    "--full prints real names, for local reading only.",
)
@click.option(
    "--shape-mask/--no-shape-mask",
    default=True,
    show_default=True,
    help="In --share mode, print a letter-case/digit mask for layers that matched "
    "no rule. Diagnoses a naming-convention mismatch without leaking letters.",
)
@click.option("--json", "as_json", is_flag=True, help="Emit the report as JSON.")
@click.option(
    "--geometry/--no-geometry",
    default=True,
    show_default=True,
    help="Pass 2: per-layer path and endpoint counts read from the native payload. "
    "No polygonising, so it stays fast.",
)
@click.option(
    "--export-geometry",
    default=None,
    metavar="IDS",
    help="Write redacted anchor geometry for these layer ids (e.g. L04,L11), or "
    "'flagged' for every layer a will-hit finding named. Each layer is translated "
    "to its own origin and nothing is scaled, so gaps survive exactly. Lets a "
    "stubborn layer be checkpointed into a fixture without sending the drawing.",
)
@click.option(
    "--export-out",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Where --export-geometry writes. Default ./doctor-geometry.json.",
)
def doctor(
    src: Path,
    source: str,
    scale: str | None,
    share: bool,
    shape_mask: bool,
    as_json: bool,
    geometry: bool,
    export_geometry: str | None,
    export_out: Path | None,
):
    """Predict which failure modes a drawing will hit, before spending a run.

    Writes nothing and modifies nothing. Exit code is 0 clear, 1 may-hit only,
    2 will-hit, so it can gate a script.
    """
    _disabled_processing_command("PDF inspection")
    try:
        rep = inspect_file(str(src))
    except UnsupportedInputError as exc:
        raise click.ClickException(str(exc)) from exc

    layer_names = list(getattr(rep, "layer_names", None) or [])
    pdf_metadata = getattr(rep, "pdf_metadata", None) or {}

    source_override = None if source == Source.AUTO.value else Source(source)

    paths_by_layer = None
    payload = None
    if geometry:
        paths_by_layer, payload = _doctor_geometry_counts(src)

    report = build_doctor_report(
        layer_names=layer_names,
        pdf_metadata=pdf_metadata,
        drawing_type=getattr(rep, "drawing_type", None) or {},
        stroke_colors=getattr(rep, "stroke_colors", None) or {},
        input_format=getattr(rep, "input_format", None) or {},
        payload=payload,
        pages=rep.pages,
        width_pt=rep.width_pt,
        height_pt=rep.height_pt,
        total_stroked=rep.total_stroked,
        scale=scale,
        source_override=source_override,
        paths_by_layer=paths_by_layer,
    )

    if as_json:
        click.echo(
            json.dumps(
                report.to_dict(share=share, shape_mask_enabled=shape_mask),
                indent=2,
            )
        )
    else:
        click.echo(render_doctor_text(report, share=share, shape_mask_enabled=shape_mask))

    if export_geometry:
        if paths_by_layer is None:
            raise click.ClickException(
                "--export-geometry needs the Illustrator native payload, which this file has none of."
            )
        if export_geometry.strip().lower() == "flagged":
            ids = report.flagged_layer_ids()
            if not ids:
                click.echo("# nothing flagged, so nothing to export", err=True)
                raise SystemExit(report.exit_code)
        else:
            # dict.fromkeys, not set(): order is the user's and the summary
            # line below prints it. export_layer_geometry dedupes internally,
            # so without this `--export-geometry L04,L04` writes one layer and
            # reports two.
            ids = list(dict.fromkeys(part.strip() for part in export_geometry.split(",") if part.strip()))
        try:
            data = export_layer_geometry(paths_by_layer, report.layers, layer_ids=ids)
        except ValueError as exc:
            raise click.UsageError(str(exc)) from exc

        out_path = export_out or Path("doctor-geometry.json")
        out_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        click.echo("", err=True)
        click.echo(f"# wrote {out_path} -- {_plural_layers(len(ids))}: {', '.join(ids)}", err=True)
        for line in textwrap.wrap(GEOMETRY_EXPORT_DISCLOSURE, width=74):
            click.echo(f"# {line}", err=True)

    raise SystemExit(report.exit_code)


@cli.command(help="Rewrite the file with per-color stroke widths.")
@click.argument("src", type=click.Path(dir_okay=False, path_type=Path))
@click.option(
    "-o",
    "--output",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Output path. Defaults to '<src> HIERARCHY.<ext>'.",
)
@click.option(
    "--mapping",
    "mapping_file",
    type=click.Path(dir_okay=False, path_type=Path),
    help='JSON file: {"RGB(r,g,b)": weight_pt, ...}',
)
@click.option(
    "--preset",
    type=click.Choice(sorted(PRESETS)),
    default="section",
    show_default=True,
    help="Tier ladder used by --auto. (`usc` is a deprecated alias for `studio`.)",
)
@click.option(
    "--scale",
    default="1/4",
    show_default=True,
    help="Plot scale for ISO 128 weight selection (1/16, 1/8, 1/4, 1/2). Used with --for-print.",
)
@click.option(
    "--for-print",
    is_flag=True,
    help="Use ISO 128 standards-aligned weights at the chosen --scale (heavier than the default screen weights).",
)
@click.option(
    "--auto",
    is_flag=True,
    help="Assign weights by drawing role (cut → spatial edge → planar corner → "
    "surface → layout) mapped to the preset's ISO ladder. The v1 default.",
)
@click.option(
    "--architectural",
    is_flag=True,
    help="Use marked-content OCG layer roles to override live PDF stream stroke weights/colors when binding is reliable.",
)
@click.option(
    "--tonal-recede",
    "tonal_recede",
    type=click.Choice(sorted(TONAL_RECEDE_MODES)),
    is_flag=False,
    flag_value="value",
    default=None,
    help="Value-demote beyond-cut geometry (spec §1.3/§4.2): keep the cut at "
    "full darkness and lighten each lighter weight tier toward white. Off by "
    "default. Bare --tonal-recede = hue-preserving 'value' mode; "
    "--tonal-recede grey neutralizes to a grey ramp first.",
)
@click.option(
    "--legacy-weights",
    is_flag=True,
    help="Use the pre-v1 luminance + frequency bucketing for --auto instead of the role ladder.",
)
@click.option(
    "--strict/--no-strict",
    default=True,
    show_default=True,
    help="Fail (exit 2) when no role signal is found. --no-strict warns and exits 0.",
)
@click.option(
    "--default-width",
    type=float,
    callback=_default_width,
    default=0.25,
    show_default=True,
    help="Width applied to colors not in the mapping.",
)
@click.option(
    "--keep-pieceinfo",
    is_flag=True,
    help="Don't strip the .ai PieceInfo cache (Illustrator will then ignore the changes — usually a bad idea).",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Compute and explain the mapping; don't write any file.",
)
@click.option(
    "--source",
    type=click.Choice(_SOURCE_CHOICES),
    default=Source.AUTO.value,
    show_default=True,
    help="Layer-name convention to use for semantic classification. "
    "'auto' detects from PDF metadata + layer-name shape; "
    "'rhino' = Rhino Make2D + ClippingPlane; 'autocad' = AIA NCS / ISO 13567-2.",
)
def apply(
    src: Path,
    output: Path | None,
    mapping_file: Path | None,
    preset: str,
    scale: str,
    for_print: bool,
    auto: bool,
    architectural: bool,
    tonal_recede: str | None,
    legacy_weights: bool,
    strict: bool,
    default_width: float,
    keep_pieceinfo: bool,
    dry_run: bool,
    source: str,
):
    """Rewrite the file with per-color stroke widths."""
    _disabled_processing_command("PDF content-stream rewrite")
    _require_supported_input(src, "apply")
    if not (auto or mapping_file or architectural):
        raise click.UsageError("provide --mapping FILE, --auto (with optional --preset), or --architectural")
    if auto and mapping_file:
        raise click.UsageError("--auto and --mapping are mutually exclusive")

    rep = inspect_file(str(src))
    _require_rewriteable_inspection(rep, src=src, command="apply")

    # Layer-source resolution. Print so users see what convention drove the
    # classifier; lets them re-run with `--source autocad` if detection is wrong.
    pdf_metadata = getattr(rep, "pdf_metadata", None) or {}
    layer_names = getattr(rep, "layer_names", None) or []
    explicit_preset = _parameter_was_commandline("preset")
    drawing_guess = classify_drawing_type(
        pdf_metadata=pdf_metadata,
        layer_names=layer_names,
        width_pt=getattr(rep, "width_pt", None),
        height_pt=getattr(rep, "height_pt", None),
    ).to_dict()
    _echo_drawing_type_guess(drawing_guess, preset=preset, explicit_preset=explicit_preset)
    _echo_depth_evidence(getattr(rep, "depth_evidence", None) or {})
    resolved_source, source_conf = _resolve_source(source, pdf_metadata, layer_names)
    if source == Source.AUTO.value:
        click.echo(
            f"# layer-source: {resolved_source.value} (auto-detected, confidence={source_conf:.2f})",
            err=True,
        )
    else:
        click.echo(f"# layer-source: {resolved_source.value} (forced)", err=True)

    rgb_to_linetype = None
    if mapping_file:
        raw = json.loads(mapping_file.read_text())
        mapping: dict[tuple[int, int, int], float] = {}
        for ckey, w in raw.items():
            rgb = color_to_rgb255(ckey)
            if rgb is None:
                click.echo(f"warning: skipping unparseable color {ckey!r}", err=True)
                continue
            mapping[rgb] = w
        try:
            mapping = from_user_mapping(mapping)
        except ValueError as exc:
            raise click.UsageError(str(exc)) from exc
    elif architectural:
        mapping = {}
    elif no_role_signal(rep, source_conf):
        # Item 5: no role signal → warn loudly and stop. Never a silent no-op.
        click.echo(no_role_signal_message(rep, resolved_source, source_conf, name=src.name), err=True)
        sys.exit(2 if strict else 0)
    elif legacy_weights:
        tiers = select_preset(preset, scale=scale, for_print=for_print)
        mapping = auto_by_luminance(rep, tiers)
        _require_nonempty_auto_mapping(mapping, src=src, preset=preset)
    else:
        mapping, rgb_to_linetype = auto_by_role(rep, preset, scale, for_print)
        if not mapping:
            # e.g. strokes exist but none are RGB (CMYK/Gray only): no usable
            # role signal for this RGB pipeline — warn, don't write defaults.
            click.echo(no_role_signal_message(rep, resolved_source, source_conf, name=src.name), err=True)
            sys.exit(2 if strict else 0)

    click.echo(
        f"# {len(mapping)} colors mapped using {'user file' if mapping_file else f'auto:{preset}'}",
        err=True,
    )
    for line in explain_mapping(mapping, rep):
        click.echo(line, err=True)
    layer_weight_resolver = None
    layer_color_resolver = None
    layer_solid_line_resolver = None
    if architectural:
        from .architectural import (
            architectural_layer_color_resolver,
            architectural_layer_solid_line_resolver,
            architectural_layer_weight_resolver,
        )

        layer_weight_resolver = architectural_layer_weight_resolver(
            preset=preset,
            scale=scale,
            for_print=for_print,
            source=resolved_source,
        )
        layer_color_resolver = architectural_layer_color_resolver(
            preset=preset,
            scale=scale,
            for_print=for_print,
            source=resolved_source,
        )
        layer_solid_line_resolver = architectural_layer_solid_line_resolver(
            preset=preset,
            scale=scale,
            for_print=for_print,
            source=resolved_source,
        )
        click.echo("# architectural: marked-content layer overrides enabled", err=True)

    layer_tone_resolver = None
    if tonal_recede:
        layer_tone_resolver = tonal_recede_resolver(tonal_recede)
        for line in tonal_recede_describe_ramp(tonal_recede):
            click.echo(line, err=True)

    if dry_run:
        click.echo("--dry-run: no file written.", err=True)
        return

    if output is None:
        output = src.with_name(f"{src.stem} HIERARCHY{src.suffix}")

    try:
        result = apply_to_file(
            str(src),
            str(output),
            mapping,
            default_width=default_width,
            strip_pieceinfo=not keep_pieceinfo,
            rgb_to_linetype=rgb_to_linetype,
            layer_weight_resolver=layer_weight_resolver,
            layer_color_resolver=layer_color_resolver,
            layer_solid_line_resolver=layer_solid_line_resolver,
            layer_tone_resolver=layer_tone_resolver,
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc

    click.echo("", err=True)
    click.echo(
        f"applied {result.strokes_processed:,} strokes across {result.rg_seen:,} color changes", err=True
    )
    for w in sorted(result.weights_applied):
        click.echo(f"  {w:>5} pt  →  {result.weights_applied[w]:>7,} strokes", err=True)
    if result.unmatched_colors:
        click.echo("", err=True)
        click.echo(f"unmatched (defaulted to {default_width} pt):", err=True)
        for rgb, n in sorted(result.unmatched_colors.items(), key=lambda kv: -kv[1])[:10]:
            click.echo(f"  RGB{rgb}: {n}", err=True)
    if result.linetypes_applied:
        click.echo("", err=True)
        click.echo("linetypes applied:", err=True)
        for lt_name, n in sorted(result.linetypes_applied.items()):
            click.echo(f"  {lt_name}: {n:,}", err=True)
    if result.excluded_strokes:
        click.echo(f"non-plotting strokes flagged (kept, not deleted): {result.excluded_strokes:,}", err=True)
    if result.layer_weight_overrides:
        click.echo(
            f"architectural layer overrides: {result.layer_weight_overrides:,} strokes",
            err=True,
        )
    if result.layer_color_overrides:
        click.echo(
            f"architectural color overrides: {result.layer_color_overrides:,} strokes",
            err=True,
        )
    if result.layer_dash_overrides:
        click.echo(
            f"architectural dash overrides: {result.layer_dash_overrides:,} strokes",
            err=True,
        )
    if result.tonal_recede_applied:
        click.echo(
            f"tonal recede: {result.tonal_recede_applied:,} beyond-cut strokes value-demoted",
            err=True,
        )
    for warning in result.warnings:
        click.echo(f"warning: {warning}", err=True)
    click.echo("", err=True)
    click.echo(f"wrote {output}  ({result.output_size:,} bytes)", err=True)


@cli.command(help="Layer-preserving apply via Illustrator JSX.")
@click.argument("src", type=click.Path(dir_okay=False, path_type=Path))
@click.option(
    "-o",
    "--output",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Output path. Defaults to '<src> HIERARCHY-jsx.<ext>' "
    "(distinct from apply-saas to avoid output collisions; Issue #12).",
)
@click.option(
    "--preset",
    type=click.Choice(sorted(PRESETS)),
    default="section",
    show_default=True,
    help=(
        "Tier ladder used by the embedded JSX classifier. Matches `apply-saas --preset`. "
        "Issue #13. (`usc` is a deprecated alias for `studio`.)"
    ),
)
@click.option(
    "--scale",
    default="1/4",
    show_default=True,
    help="Plot scale for ISO 128 weight selection (1/16, 1/8, 1/4, 1/2). Used with --for-print.",
)
@click.option(
    "--for-print",
    is_flag=True,
    help="Use ISO 128 standards-aligned weights at the chosen --scale "
    "(heavier than the default screen weights).",
)
@click.option(
    "--timeout",
    "timeout_min",
    type=click.IntRange(1, 240),
    default=None,
    help="JSX timeout in minutes (default 30, max 240). Honors the "
    "ARCH_LW_JSX_TIMEOUT_MIN env var when omitted. Issue #11.",
)
@click.option(
    "--source",
    type=click.Choice(_SOURCE_CHOICES),
    default=Source.AUTO.value,
    show_default=True,
    help="Layer-name convention used by the embedded JSX classifier.",
)
@click.option(
    "--bridge-strategy",
    type=click.Choice(_BRIDGE_STRATEGY_CHOICES),
    default=_BRIDGE_STRATEGY_DEFAULT,
    show_default=True,
    help="Bridge selector for the auto_bridge rung. 'best' = run all 4 "
    "strategies (greedy, backtrack, DBSCAN, DBSCAN+backtrack) and pick the "
    "highest-yield (default since v0.6.7). 'greedy' = v0.4 nearest-neighbour "
    "bridger (backwards-compat). Only the apply-jsx command's poché step "
    "(if invoked downstream) consumes this; otherwise it's surfaced for "
    "symmetry with `apply-saas`. Also reads the ARCH_LW_BRIDGE_STRATEGY env var.",
)
def apply_jsx_cmd(
    src: Path,
    output: Path | None,
    preset: str,
    scale: str,
    for_print: bool,
    timeout_min: int | None,
    source: str,
    bridge_strategy: str,
):
    """Layer-preserving apply via Illustrator JSX (slower, but keeps every layer).

    \b
    Use this for .ai files where you want all original layers preserved as
    Illustrator layers (so you can later click any layer's target circle and
    refine the weight). Requires Adobe Illustrator 2024+ installed.

    \b
    The 'apply' command (pikepdf) is faster but flattens the file's layer
    structure into 1 Illustrator layer. 'apply-jsx' is the right default for
    Rhino-exported drawings with meaningful OCG layer names.
    """
    _disabled_processing_command("Illustrator native-document rewrite")
    _require_supported_input(src, "apply-jsx")
    out = str(output) if output else None
    if source != Source.AUTO.value:
        click.echo(f"# layer-source: {source} (forced)", err=True)
    if bridge_strategy != _BRIDGE_STRATEGY_DEFAULT:
        click.echo(f"# bridge-strategy: {bridge_strategy} (forced via --bridge-strategy)", err=True)
        # Surface to downstream consumers via env var; the JSX path itself
        # doesn't currently call the polygonize_layer ladder, but if a future
        # poché-via-JSX step does, it'll inherit the selection.
        os.environ["ARCH_LW_BRIDGE_STRATEGY"] = bridge_strategy
    # Section preset is the v0.5.1 default. Preserve byte-identical JSX
    # output by passing `preset=None` (no override), so existing users see
    # zero behaviour change. Issue #13 only takes effect when the user
    # explicitly picks plan / elevation / detail (or asks for --for-print).
    effective_preset: str | None
    if preset == "section" and not for_print:
        effective_preset = None
    else:
        effective_preset = preset
        click.echo(f"# preset: {preset} (forced via --preset)", err=True)
    if for_print:
        click.echo(f"# for-print: scale={scale}", err=True)
    click.echo(f"opening {src} in Illustrator and running layer-aware JSX...", err=True)
    result = apply_via_jsx(
        str(src),
        out,
        timeout_min=timeout_min,
        preset=effective_preset,
        scale=scale,
        for_print=for_print,
        printer=lambda s: click.echo(s, err=True),
    )
    click.echo(terminal_safe(result["report"]))


@cli.command(help="Open a Rhino/Illustrator export, set artboard size, fit/center, and save.")
@click.argument("src", type=click.Path(dir_okay=False, path_type=Path))
@click.option(
    "-o",
    "--output",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Output path. Defaults to '<src> LAYOUT-jsx.<ext>'.",
)
@click.option(
    "--artboard",
    default="24x36in",
    show_default=True,
    help="Artboard size as WIDTHxHEIGHT. Bare values are inches; 'pt' is also supported.",
)
@click.option(
    "--fit",
    "fit_mode",
    type=click.Choice(["center", "fit"]),
    default="center",
    show_default=True,
    help="'center' keeps scale and recenters; 'fit' scales down to fit within the margin.",
)
@click.option(
    "--margin",
    default="0.5in",
    show_default=True,
    help="Margin used by --fit. Bare values are inches; 'pt' is also supported.",
)
@click.option(
    "--allow-enlarge",
    is_flag=True,
    help="Allow --fit to scale artwork up when it is smaller than the target artboard.",
)
@click.option(
    "--report-json",
    "report_json",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Write/read a structured JSON layout report.",
)
@click.option(
    "--jsx-path",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Path for the generated Illustrator JSX bridge script.",
)
@click.option(
    "--timeout",
    "timeout_min",
    type=click.IntRange(1, 240),
    default=None,
    help="JSX timeout in minutes (default 30, max 240). Honors ARCH_LW_JSX_TIMEOUT_MIN when omitted.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Render the JSX/report contract without opening Illustrator or writing output artwork.",
)
def layout_jsx_cmd(
    src: Path,
    output: Path | None,
    artboard: str,
    fit_mode: str,
    margin: str,
    allow_enlarge: bool,
    report_json: Path | None,
    jsx_path: Path | None,
    timeout_min: int | None,
    dry_run: bool,
):
    """Open a Rhino/Illustrator export, set artboard size, fit/center, and save.

    \b
    This is the narrow bridge for Make2D output after Rhino export and before
    line hierarchy/poché work. It does not classify strokes or change drawing
    content; it makes the Illustrator document inspectable and centered on a
    known sheet size.
    """
    _disabled_processing_command("Illustrator native-document layout")
    try:
        parse_artboard_size(artboard)
    except ValueError as exc:
        raise click.UsageError(f"invalid artboard: {exc}") from exc
    try:
        parse_length(margin)
    except ValueError as exc:
        raise click.UsageError(f"invalid margin: {exc}") from exc

    try:
        result = layout_via_jsx(
            str(src),
            dst=str(output) if output else None,
            artboard=artboard,
            fit_mode=fit_mode,
            margin=margin,
            allow_enlarge=allow_enlarge,
            report_json=str(report_json) if report_json else None,
            jsx_path=str(jsx_path) if jsx_path else None,
            timeout_min=timeout_min,
            dry_run=dry_run,
        )
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc
    except RuntimeError as exc:
        raise click.ClickException(str(exc)) from exc

    if dry_run:
        if jsx_path is not None:
            click.echo(f"layout: dry run wrote JSX {terminal_safe(result['jsx_path'])}", err=True)
        if jsx_path is None or report_json is None:
            click.echo(
                "layout: temporary artifacts removed; use --jsx-path and --report-json for durable inspection",
                err=True,
            )
    else:
        click.echo(f"layout: wrote {result['output']}", err=True)
    if report_json is not None:
        click.echo(f"layout: report {terminal_safe(result['report_json'])}", err=True)
    if result.get("report"):
        # JSON escapes control characters inside data while preserving structural newlines.
        click.echo(json.dumps(json.loads(result["report"]), indent=2, ensure_ascii=True))


@cli.command(help="Run the Rhino Make2D -> Illustrator layout bridge.")
@click.option(
    "--input",
    "input_path",
    required=False,
    type=str,
    help="Rhino Export Selected `.ai` or `.pdf` file.",
)
@click.option(
    "-o",
    "--output",
    "layout_output",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Layout output path. Defaults to '<input> LAYOUT-jsx.<ext>'.",
)
@click.option(
    "--artboard",
    default="24x36in",
    show_default=True,
    help="Target artboard size as WIDTHxHEIGHT.",
)
@click.option(
    "--fit",
    "fit_mode",
    type=click.Choice(["center", "fit"]),
    default="center",
    show_default=True,
    help="Keep scale and center, or scale down to fit within the margin.",
)
@click.option("--margin", default="0.5in", show_default=True, help="Margin used by --fit.")
@click.option("--allow-enlarge", is_flag=True, help="Allow --fit to scale artwork up.")
@click.option(
    "--preset",
    type=click.Choice(sorted(PRESETS)),
    default="section",
    show_default=True,
    help="Preset passed to optional --apply-jsx. (`usc` is a deprecated alias for `studio`.)",
)
@click.option(
    "--source",
    type=click.Choice(_SOURCE_CHOICES),
    default=Source.RHINO.value,
    show_default=True,
    help="Layer-name convention recorded for reports and optional poché.",
)
@click.option("--scale", default="1/4", show_default=True, help="Plot scale for optional --apply-jsx.")
@click.option("--for-print", is_flag=True, help="Use print weights in optional --apply-jsx.")
@click.option("--apply-jsx", "run_apply_jsx", is_flag=True, help="Run hierarchy after layout.")
@click.option("--poche", "run_poche", is_flag=True, help="Run poché after --apply-jsx.")
@click.option(
    "--poche-style",
    type=click.Choice(["solid", "material"]),
    default="solid",
    show_default=True,
    help="Style passed to optional poché.",
)
@click.option(
    "--bridge-strategy",
    type=click.Choice(_BRIDGE_STRATEGY_CHOICES),
    default=_BRIDGE_STRATEGY_DEFAULT,
    show_default=True,
    help="Bridge selector passed to optional poché.",
)
@click.option(
    "--report-dir",
    type=click.Path(file_okay=False, path_type=Path),
    help="Directory for bridge/layout/poché reports and generated JSX.",
)
@click.option(
    "--timeout",
    "timeout_min",
    type=click.IntRange(1, 240),
    default=None,
    help="Illustrator JSX timeout in minutes.",
)
@click.option("--dry-run", is_flag=True, help="Plan stages and render layout JSX/report without GUI work.")
def bridge_rhino_ai_cmd(
    input_path: Path,
    layout_output: Path | None,
    artboard: str,
    fit_mode: str,
    margin: str,
    allow_enlarge: bool,
    preset: str,
    source: str,
    scale: str,
    for_print: bool,
    run_apply_jsx: bool,
    run_poche: bool,
    poche_style: str,
    bridge_strategy: str,
    report_dir: Path | None,
    timeout_min: int | None,
    dry_run: bool,
):
    """Run the Rhino Make2D -> Illustrator layout bridge.

    \b
    The first stage always runs `layout-jsx`. Optional stages continue into
    `apply-jsx` and `poche`, but launch-proof decisions still depend on the
    verification reports and visual QA gates.
    """
    _disabled_processing_command("Rhino-to-Illustrator native-document bridge")
    if run_poche and not run_apply_jsx:
        raise click.UsageError("--poche requires --apply-jsx")
    try:
        parse_artboard_size(artboard)
        parse_length(margin)
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc

    try:
        result = bridge_rhino_ai(
            str(input_path),
            layout_output=str(layout_output) if layout_output else None,
            artboard=artboard,
            fit_mode=fit_mode,
            margin=margin,
            allow_enlarge=allow_enlarge,
            preset=preset,
            source=source,
            scale=scale,
            for_print=for_print,
            run_apply_jsx=run_apply_jsx,
            run_poche=run_poche,
            report_dir=str(report_dir) if report_dir else None,
            timeout_min=timeout_min,
            bridge_strategy=bridge_strategy,
            poche_style=poche_style,
            dry_run=dry_run,
        )
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc
    except RuntimeError as exc:
        raise click.ClickException(str(exc)) from exc

    click.echo(f"bridge: {result['summary']['status']}", err=True)
    click.echo(f"bridge: report {result['report_json']}", err=True)
    for stage in result["stages"]:
        click.echo(f"  {stage['name']}: {stage['status']} -> {stage.get('output', '')}", err=True)
    click.echo(json.dumps(result, indent=2, sort_keys=True))


@cli.command(help="Headless apply: modify the AI native payload directly (preserves layers).")
@click.argument("src", type=click.Path(dir_okay=False, path_type=Path))
@click.option(
    "-o",
    "--output",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Output path. Defaults to '<src> HIERARCHY-saas.<ext>' "
    "(distinct from apply-jsx to avoid output collisions; Issue #12).",
)
@click.option(
    "--mapping",
    "mapping_file",
    type=click.Path(dir_okay=False, path_type=Path),
    help='JSON file: {"RGB(r,g,b)": weight_pt, ...}',
)
@click.option(
    "--preset",
    type=click.Choice(sorted(PRESETS)),
    default="section",
    show_default=True,
    help="Tier ladder used by --auto. (`usc` is a deprecated alias for `studio`.)",
)
@click.option(
    "--scale",
    default="1/4",
    show_default=True,
    help="Plot scale for ISO 128 weight selection (1/16, 1/8, 1/4, 1/2). Used with --for-print.",
)
@click.option(
    "--for-print",
    is_flag=True,
    help="Use ISO 128 standards-aligned weights at the chosen --scale.",
)
@click.option(
    "--auto",
    is_flag=True,
    help="Auto-bucket colors into the preset's tiers by luminance + frequency.",
)
@click.option(
    "--architectural",
    is_flag=True,
    help="Use semantic architectural layer rules before color luminance. "
    "Keeps structural cut mass heavy while connectors, glass, cladding, "
    "membranes, and entourage stay subordinate.",
)
@click.option(
    "--tonal-recede",
    "tonal_recede",
    type=click.Choice(sorted(TONAL_RECEDE_MODES)),
    is_flag=False,
    flag_value="value",
    default=None,
    help="Value-demote beyond-cut geometry (spec §1.3/§4.2): keep the cut at "
    "full darkness and lighten each lighter weight tier toward white. Off by "
    "default. Bare --tonal-recede = hue-preserving 'value' mode; "
    "--tonal-recede grey neutralizes to a grey ramp first. Recolors only the "
    "native stroke payload; source layers stay intact.",
)
@click.option(
    "--default-width",
    type=float,
    callback=_default_width,
    default=0.25,
    show_default=True,
    help="Width applied to colors not in the mapping.",
)
@click.option(
    "--poche",
    is_flag=True,
    help="Also inject solid-black poché fills into ClippingPlaneIntersections layers "
    "(headless, no Illustrator install needed).",
)
@click.option(
    "--poche-overrides",
    "poche_overrides_path",
    type=click.Path(dir_okay=False, path_type=Path),
    help="JSON of per-layer poché strategy overrides; same schema as `arch-lw poche --overrides`.",
)
@click.option(
    "--poche-overlay/--inline-poche",
    "poche_overlay",
    default=None,
    help="Write generated poché to a top ARCH_LW_POCHE layer instead of injecting "
    "fills into source cut layers. Defaults ON for --architectural --poche, "
    "otherwise follows ARCH_LW_POCHE_OVERLAY.",
)
@click.option(
    "--alpha-shape/--no-alpha-shape",
    default=True,
    show_default=True,
    help="Enable the α-shape rescue rung between auto_bridge and concave_hull. "
    "v0.5.2 default ON: improves fidelity for layers with multi-component "
    "topology (e.g. 26_CLT_GAP_ROOF_CAP). Pass --no-alpha-shape to revert "
    "to the v0.5.1 ladder.",
)
@click.option(
    "--bridge-strategy",
    type=click.Choice(_BRIDGE_STRATEGY_CHOICES),
    default=_BRIDGE_STRATEGY_DEFAULT,
    show_default=True,
    help="Bridge selector for the auto_bridge rung when --poche is set. "
    "'best' = run all 4 strategies (greedy, backtrack, DBSCAN, "
    "DBSCAN+backtrack) and pick the highest-yield (default since v0.6.7). "
    "'greedy' = v0.4 nearest-neighbour bridger (backwards-compat). "
    "Also reads the ARCH_LW_BRIDGE_STRATEGY env var.",
)
@click.option(
    "--llm-fallback",
    is_flag=True,
    default=False,
    help="Enable the LLM topology-inference rescue rung (rung 5, between "
    "alpha_shape and concave_hull). Opt-in only — sends layer names + "
    "endpoint coordinates (no filenames, no metadata) to Anthropic Claude "
    "Haiku for a closure plan when all geometric rungs fail. Requires the "
    "anthropic package (install the `llm` extra from a source checkout, e.g. "
    "`.venv/bin/python -m pip install -e '.[llm]'`) "
    "and ANTHROPIC_API_KEY in the environment. ~$0.003/stubborn layer. "
    "See docs/research/ai-augmented-mode.md.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Compute and explain the mapping; don't write any file.",
)
@click.option(
    "--source",
    type=click.Choice(_SOURCE_CHOICES),
    default=Source.AUTO.value,
    show_default=True,
    help="Layer-name convention. 'auto' detects from PDF metadata + layer-name shape; "
    "'rhino' = Rhino Make2D; 'autocad' = AIA NCS.",
)
@click.option(
    "--progress/--no-progress",
    "progress",
    default=None,
    help="Per-stage / per-layer progress feedback (Issue #15). Default: ON when "
    "stderr is a TTY, OFF when piped. --no-progress is fully no-op (no stderr "
    "output, no file write). Events also written to --progress-file for "
    "external tailers.",
)
@click.option(
    "--progress-file",
    "progress_file",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Override the progress-event log path (default: a private per-run temporary file). "
    "One tab-separated event per line, including when stderr is piped. "
    "Ignored only when --no-progress is explicitly set.",
)
@click.option(
    "--report",
    "report_path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Write a durable JSON run report with filled/inferred/skipped/review layers.",
)
def apply_saas_cmd(
    src: Path,
    output: Path | None,
    mapping_file: Path | None,
    preset: str,
    scale: str,
    for_print: bool,
    auto: bool,
    architectural: bool,
    tonal_recede: str | None,
    default_width: float,
    poche: bool,
    poche_overrides_path: Path | None,
    poche_overlay: bool | None,
    alpha_shape: bool,
    bridge_strategy: str,
    llm_fallback: bool,
    dry_run: bool,
    source: str,
    progress: bool | None,
    progress_file: Path | None,
    report_path: Path | None,
):
    """Headless apply: modify the AI native payload directly (preserves layers).

    \b
    Like `apply` but operates on Illustrator's authoritative
    `/PieceInfo /Illustrator /Private` payload rather than the PDF content
    stream. The OCG layer hierarchy (and PieceInfo cache) is preserved, so
    the result opens in Illustrator with every original layer intact and
    no Illustrator install is required server-side.

    \b
    Best for SaaS / batch workflows on Rhino-exported `.ai` files. For
    plain `.pdf` files (no PieceInfo), use `apply` instead.
    """
    _disabled_processing_command("Illustrator native-payload rewrite")
    input_diag = _require_supported_input(src, "apply-saas")
    if not (auto or mapping_file or architectural):
        raise click.UsageError("provide --mapping FILE, --auto (with optional --preset), or --architectural")
    if auto and mapping_file:
        raise click.UsageError("--auto and --mapping are mutually exclusive")

    rep = inspect_file(str(src))
    _require_rewriteable_inspection(rep, src=src, command="apply-saas")

    pdf_metadata = getattr(rep, "pdf_metadata", None) or {}
    layer_names = getattr(rep, "layer_names", None) or []
    resolved_source, source_conf = _resolve_source(source, pdf_metadata, layer_names)
    if source == Source.AUTO.value:
        click.echo(
            f"# layer-source: {resolved_source.value} (auto-detected, confidence={source_conf:.2f})",
            err=True,
        )
    else:
        click.echo(f"# layer-source: {resolved_source.value} (forced)", err=True)

    if mapping_file:
        raw = json.loads(mapping_file.read_text())
        mapping: dict[tuple[int, int, int], float] = {}
        for ckey, w in raw.items():
            rgb = color_to_rgb255(ckey)
            if rgb is None:
                click.echo(f"warning: skipping unparseable color {ckey!r}", err=True)
                continue
            mapping[rgb] = w
        try:
            mapping = from_user_mapping(mapping)
        except ValueError as exc:
            raise click.UsageError(str(exc)) from exc
    elif auto:
        tiers = select_preset(preset, scale=scale, for_print=for_print)
        mapping = auto_by_luminance(rep, tiers)
        if not architectural:
            _require_nonempty_auto_mapping(mapping, src=src, preset=preset)
    else:
        mapping = {}

    mapping_label = "user file" if mapping_file else (f"auto:{preset}" if auto else "architectural")
    click.echo(f"# {len(mapping)} colors mapped using {mapping_label}", err=True)
    for line in explain_mapping(mapping, rep):
        click.echo(line, err=True)
    if architectural:
        click.echo("# architectural: semantic layer rules enabled", err=True)

    layer_weight_resolver = None
    layer_color_resolver = None
    layer_solid_line_resolver = None
    if architectural:
        from .architectural import (
            architectural_layer_color_resolver,
            architectural_layer_solid_line_resolver,
            architectural_layer_weight_resolver,
        )

        layer_weight_resolver = architectural_layer_weight_resolver(
            preset=preset,
            scale=scale,
            for_print=for_print,
            source=resolved_source,
        )
        layer_color_resolver = architectural_layer_color_resolver(
            preset=preset,
            scale=scale,
            for_print=for_print,
            source=resolved_source,
        )
        layer_solid_line_resolver = architectural_layer_solid_line_resolver(
            preset=preset,
            scale=scale,
            for_print=for_print,
            source=resolved_source,
        )

    layer_tone_resolver = None
    if tonal_recede:
        layer_tone_resolver = tonal_recede_resolver(tonal_recede)
        for line in tonal_recede_describe_ramp(tonal_recede):
            click.echo(line, err=True)

    if dry_run:
        click.echo("--dry-run: no file written.", err=True)
        return

    # Issue #12: distinct default output path from apply-jsx so concurrent
    # runs of both pipelines on the same source don't race / overwrite.
    if output is None:
        output = Path(default_output_path_saas(src))

    try:
        ensure_distinct_paths(src, output, report_path, progress_file if progress is not False else None)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc

    # Resolve the --progress flag. Default ON when stderr is a TTY, OFF when
    # piped (so wrapped invocations don't pollute stdout/stderr captures).
    if progress is None:
        progress_enabled = sys.stderr.isatty() if hasattr(sys.stderr, "isatty") else False
    else:
        progress_enabled = bool(progress)
    progress_file_path = str(progress_file) if progress_file else DEFAULT_PROGRESS_FILE
    if progress_file is not None and progress is None and not progress_enabled:
        reporter = ProgressReporter(file_path=str(progress_file), tty=None, enabled=True)
    else:
        reporter = make_reporter(
            enabled=progress_enabled,
            file_path=progress_file_path if progress_enabled else None,
            stderr=sys.stderr if progress_enabled else None,
        )

    if poche:
        from .poche_saas import apply_saas_with_poche

        overrides = {}
        if poche_overrides_path:
            overrides = json.loads(poche_overrides_path.read_text())
        resolved_poche_overlay = True if architectural and poche_overlay is None else poche_overlay

        # Surface --llm-fallback to the polygonize ladder via the env var
        # gate. The flag's lifetime is the duration of the CLI run; we
        # don't unset on exit because the process is exiting anyway.
        if llm_fallback:
            os.environ["ARCH_LW_LLM_FALLBACK"] = "1"
            click.echo("# llm-fallback: enabled (rung 5)", err=True)

        try:
            result, poche_result, poche_report = apply_saas_with_poche(
                str(src),
                str(output),
                mapping,
                default_width=default_width,
                overrides=overrides,
                use_alpha_shape=alpha_shape,
                bridge_strategy=bridge_strategy,
                reporter=reporter,
                layer_weight_resolver=layer_weight_resolver,
                layer_color_resolver=layer_color_resolver,
                layer_solid_line_resolver=layer_solid_line_resolver,
                layer_tone_resolver=layer_tone_resolver,
                poche_overlay=resolved_poche_overlay,
                architectural=architectural,
                preset=preset,
                scale=scale,
                for_print=for_print,
                source=resolved_source,
                # The command-line flag is the operator's explicit consent
                # for this one invocation; web jobs pass request-local state.
                llm_external_consent=llm_fallback,
            )
        finally:
            reporter.close()
    else:
        if poche_overrides_path:
            click.echo(
                "warning: --poche-overrides has no effect without --poche",
                err=True,
            )
        if poche_overlay is not None:
            click.echo(
                "warning: --poche-overlay/--inline-poche has no effect without --poche",
                err=True,
            )
        if not alpha_shape:
            click.echo(
                "warning: --no-alpha-shape has no effect without --poche",
                err=True,
            )
        if bridge_strategy != _BRIDGE_STRATEGY_DEFAULT:
            click.echo(
                "warning: --bridge-strategy has no effect without --poche",
                err=True,
            )
        if llm_fallback:
            click.echo(
                "warning: --llm-fallback has no effect without --poche",
                err=True,
            )
        try:
            result = apply_to_file_saas(
                str(src),
                str(output),
                mapping,
                default_width=default_width,
                reporter=reporter,
                layer_weight_resolver=layer_weight_resolver,
                layer_color_resolver=layer_color_resolver,
                layer_solid_line_resolver=layer_solid_line_resolver,
                layer_tone_resolver=layer_tone_resolver,
            )
        finally:
            reporter.close()
        poche_result = None
        poche_report = None

    click.echo("", err=True)
    click.echo(
        f"rewrote {result.widths_rewritten:,} stroke-width ops across {result.xa_seen:,} stroke-color sets",
        err=True,
    )
    click.echo(
        f"payload: {result.payload_size_in:,} → {result.payload_size_out:,} bytes "
        f"({result.chunks_in} → {result.chunks_out} chunks)",
        err=True,
    )
    for w in sorted(result.weights_applied):
        click.echo(f"  {w:>5} pt  →  {result.weights_applied[w]:>7,} ops", err=True)
    if result.layer_weight_overrides:
        click.echo(
            f"  architectural layer overrides → {result.layer_weight_overrides:>7,} ops",
            err=True,
        )
    if result.layer_color_overrides:
        click.echo(
            f"  architectural color overrides → {result.layer_color_overrides:>7,} ops",
            err=True,
        )
    if result.layer_dash_overrides:
        click.echo(
            f"  architectural dash overrides → {result.layer_dash_overrides:>7,} ops",
            err=True,
        )
    if result.tonal_recede_applied:
        click.echo(
            f"  tonal recede (value-demoted) → {result.tonal_recede_applied:>7,} ops",
            err=True,
        )
    if result.unmatched_colors:
        click.echo("", err=True)
        click.echo(f"unmatched (defaulted to {default_width} pt):", err=True)
        for rgb, n in sorted(result.unmatched_colors.items(), key=lambda kv: -kv[1])[:10]:
            click.echo(f"  RGB{rgb}: {n}", err=True)

    if poche_result is not None and poche_report is not None:
        click.echo("", err=True)
        click.echo(
            f"poché: injected {poche_result.polygons_injected} polygons across "
            f"{poche_result.layers_injected}/{poche_result.layers_targeted} cut layers "
            f"(+{poche_result.bytes_injected:,} bytes)",
            err=True,
        )
        if poche_result.layers_missing:
            click.echo(
                f"  warning: {len(poche_result.layers_missing)} layer(s) had polygons "
                "but couldn't be located in the payload:",
                err=True,
            )
            for n in poche_result.layers_missing[:10]:
                click.echo(f"    {terminal_safe(n)}", err=True)
        for fr in sorted(poche_report.fills, key=lambda f: -f.confidence):
            short = terminal_safe(fr.layer.split("::")[-1])
            marker = "✓" if fr.confidence >= 0.85 else ("~" if fr.confidence > 0 else "✗")
            click.echo(
                f"  {marker} {short:50}  {fr.strategy:18}  polys={fr.polygon_count:>3}  "
                f"conf={fr.confidence:.2f}",
                err=True,
            )
    if report_path is not None:
        from .run_report import build_apply_saas_report

        run_report = build_apply_saas_report(
            input_path=src,
            output_path=output,
            source={
                "mode": "apply-saas",
                "architectural": architectural,
                "preset": preset,
                "scale": scale,
                "layer_source": resolved_source.value,
                "poche_overlay": bool(resolved_poche_overlay) if poche else False,
                "bridge_strategy": bridge_strategy,
                "min_inject_confidence": 0.85,
            },
            poche_report=poche_report,
            poche_result=poche_result,
            input_format=input_diag.to_dict(),
            command=_command_summary("apply-saas", src),
        )
        report_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(report_path, json.dumps(run_report, indent=2, sort_keys=True) + "\n")
        click.echo(f"report: wrote {report_path}", err=True)

    click.echo("", err=True)
    click.echo(f"wrote {output}  ({result.output_size:,} bytes)", err=True)


@cli.command(help="Clean up Illustrator native payload cruft.")
@click.argument("src", type=click.Path(dir_okay=False, path_type=Path))
@click.option(
    "-o",
    "--output",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Output path. Defaults to '<src> CLEANUP.<ext>'.",
)
@click.option(
    "--report",
    "report_path",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Write a JSON cleanup report with deleted/lightened/medium/heavy counts.",
)
def cleanup_cmd(src: Path, output: Path | None, report_path: Path | None):
    """Clean up Illustrator native payload cruft."""
    _disabled_processing_command("Illustrator native-payload cleanup")
    if output is None:
        output = Path(default_output_path_cleanup(src))

    try:
        ensure_distinct_paths(src, output, report_path)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc

    try:
        result = cleanup_file(str(src), str(output))
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    report = result.report.to_dict()
    report["source"] = {
        "mode": "cleanup",
        "input": src.name,
        "output": output.name,
    }
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(report_path, json.dumps(report, indent=2, sort_keys=True) + "\n")
        click.echo(f"report: wrote {report_path}", err=True)

    summary = report["summary"]
    click.echo(
        "cleanup: "
        f"deleted={summary['deleted']} "
        f"lightened={summary['lightened']} "
        f"medium={summary['medium']} "
        f"heavy={summary['heavy']}",
        err=True,
    )
    for warning in report["warnings"]:
        click.echo(f"warning: {warning}", err=True)
    click.echo(f"wrote {output}  ({result.output_size:,} bytes)", err=True)


@cli.command(help="Inject solid poché fills for closed cut loops.")
@click.argument("src", type=click.Path(dir_okay=False, path_type=Path))
@click.option(
    "-o",
    "--output",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Output path. Defaults to '<src> POCHE.<ext>' (or '<src-without-HIERARCHY> POCHE.<ext>').",
)
@click.option(
    "--overrides",
    "overrides_path",
    type=click.Path(dir_okay=False, path_type=Path),
    help='JSON of per-layer strategy overrides: {"TEC_FOUNDATION": {"strategy": "bbox"}, ...}',
)
@click.option(
    "--style",
    type=click.Choice(["solid", "material"]),
    default="solid",
    show_default=True,
    help="solid = black fill only; material = fill + per-material hatch (concrete diagonal, CLT cross-grain, etc.)",
)
@click.option(
    "--scale",
    "hatch_scale",
    type=float,
    default=0.02,
    show_default=True,
    help="Plot scale (1/N as decimal). 0.02 = 1:50, 0.01 = 1:100. Used only when --style material.",
)
@click.option(
    "--alpha-shape/--no-alpha-shape",
    default=True,
    show_default=True,
    help="Enable the α-shape rescue rung between auto_bridge and concave_hull. "
    "v0.5.2 default ON: improves fidelity for layers with multi-component "
    "topology (e.g. 26_CLT_GAP_ROOF_CAP). Pass --no-alpha-shape to revert "
    "to the v0.5.1 ladder.",
)
@click.option(
    "--bridge-strategy",
    type=click.Choice(_BRIDGE_STRATEGY_CHOICES),
    default=_BRIDGE_STRATEGY_DEFAULT,
    show_default=True,
    help="Bridge selector for the auto_bridge rung. 'best' = run all 4 "
    "strategies (greedy, backtrack, DBSCAN, DBSCAN+backtrack) and pick "
    "the highest-yield (default since v0.6.7; benefits the 3 stubborn cut "
    "layers from the v0.5 review). 'greedy' = v0.4 nearest-neighbour "
    "bridger (backwards-compat with v0.5.x). Also reads "
    "ARCH_LW_BRIDGE_STRATEGY env var.",
)
@click.option(
    "--llm-fallback",
    is_flag=True,
    default=False,
    help="Enable the LLM topology-inference rescue rung (rung 5, between "
    "alpha_shape and concave_hull). Opt-in only — sends layer names + "
    "endpoint coordinates (no filenames, no metadata) to Anthropic Claude "
    "Haiku for a closure plan when all geometric rungs fail. Requires the "
    "anthropic package (install the `llm` extra from a source checkout, e.g. "
    "`.venv/bin/python -m pip install -e '.[llm]'`) "
    "and ANTHROPIC_API_KEY in the environment. ~$0.003/stubborn layer. "
    "See docs/research/ai-augmented-mode.md.",
)
@click.option(
    "--source",
    type=click.Choice(_SOURCE_CHOICES),
    default=Source.AUTO.value,
    show_default=True,
    help="Layer-name convention used to identify cut layers (only Rhino "
    "ClippingPlaneIntersections is currently a poché target; AIA NCS support is preliminary).",
)
@click.option(
    "--report",
    "--report-json",
    "report_path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Write a durable JSON poché report for verification gates.",
)
@click.option(
    "--geometry-json",
    "geometry_json",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Write a redacted cut-geometry summary JSON for verification gates.",
)
def poche_cmd(
    src: Path,
    output: Path | None,
    overrides_path: Path | None,
    style: str,
    hatch_scale: float,
    alpha_shape: bool,
    bridge_strategy: str,
    llm_fallback: bool,
    source: str,
    report_path: Path | None,
    geometry_json: Path | None,
):
    """Inject solid poché fills for closed cut loops.

    \b
    The two-stage pipeline opens the file in Adobe Illustrator, dumps every
    `Visible::ClippingPlaneIntersections::*` layer's path geometry to JSON,
    runs shapely.ops.linemerge + polygonize per layer (with snap-tolerance
    sweep + concave_hull/bbox fallback), then a second JSX writes new closed
    pathItems with black fill into each cut layer and saves the result.

    \b
    Layers preserved. Original strokes preserved. New filled polygons sit
    on top of the existing strokes for the classic "cut reads black" look.

    \b
    Per-layer override JSON example:
      {
        "axon::Visible::ClippingPlaneIntersections::TEC_FOUNDATION": {
          "strategy": "bbox"
        },
        "axon::Visible::ClippingPlaneIntersections::TEC_CONCRETE_BASE": {
          "strategy": "concave_hull", "ratio": 0.4
        }
      }
    """
    _disabled_processing_command("poche geometry processing")
    input_diag = _require_supported_input(src, "poche")
    resolved_output = output if output else _default_poche_output_path(src)
    out = str(resolved_output)
    try:
        ensure_distinct_paths(src, resolved_output, report_path, geometry_json, overrides_path)
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc
    over = str(overrides_path) if overrides_path else None
    if source != Source.AUTO.value:
        click.echo(f"# layer-source: {source} (forced)", err=True)
    if bridge_strategy != _BRIDGE_STRATEGY_DEFAULT:
        click.echo(f"# bridge-strategy: {bridge_strategy} (forced via --bridge-strategy)", err=True)
    if llm_fallback:
        os.environ["ARCH_LW_LLM_FALLBACK"] = "1"
        click.echo("# llm-fallback: enabled (rung 5)", err=True)
    click.echo(f"applying poche to {src} (style={style}, scale=1:{int(1 / hatch_scale)})...", err=True)
    try:
        report = apply_poche(
            str(src),
            out,
            overrides_path=over,
            style=style,
            scale=hatch_scale,
            use_alpha_shape=alpha_shape,
            bridge_strategy=bridge_strategy,
            geometry_report_path=str(geometry_json) if geometry_json else None,
            llm_external_consent=llm_fallback,
        )
    except Exception as exc:
        if report_path is not None:
            from .run_report import build_poche_report

            run_report = build_poche_report(
                input_path=src,
                output_path=resolved_output,
                source={
                    "mode": "poche",
                    "style": style,
                    "scale": hatch_scale,
                    "layer_source": source,
                    "bridge_strategy": bridge_strategy,
                    "min_inject_confidence": 0.85,
                },
                poche_report=None,
                error=str(exc),
                input_format=input_diag.to_dict(),
                command=_command_summary("poche", src),
            )
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text(json.dumps(run_report, indent=2, sort_keys=True) + "\n")
            click.echo(f"report: wrote {report_path}", err=True)
        raise
    click.echo("", err=True)
    click.echo(f"polygons created: {report.total_polygons}", err=True)
    click.echo(f"  clean (linemerge):     {report.working_layers} layers", err=True)
    click.echo(f"  imperfect (concave):   {report.imperfect_layers} layers", err=True)
    click.echo(f"  failed:                {report.failed_layers} layers", err=True)
    click.echo("", err=True)
    click.echo("per-layer:", err=True)
    for fr in sorted(report.fills, key=lambda f: -f.confidence):
        short = terminal_safe(fr.layer.split("::")[-1])
        marker = "✓" if fr.confidence >= 0.85 else ("~" if fr.confidence > 0 else "✗")
        # Surface bridge_strategy_name when set (only the auto_bridge rung
        # populates it, and only when bridge_strategy="best" was selected).
        bridge_suffix = f"  bridge={fr.bridge_strategy_name}" if fr.bridge_strategy_name else ""
        click.echo(
            f"  {marker} {short:50}  {fr.strategy:18}  polys={fr.polygon_count:>3}  "
            f"conf={fr.confidence:.2f}{bridge_suffix}",
            err=True,
        )
    if report_path is not None:
        from .run_report import build_poche_report

        run_report = build_poche_report(
            input_path=src,
            output_path=resolved_output,
            source={
                "mode": "poche",
                "style": style,
                "scale": hatch_scale,
                "layer_source": source,
                "bridge_strategy": bridge_strategy,
                "min_inject_confidence": 0.85,
            },
            poche_report=report,
            input_format=input_diag.to_dict(),
            command=_command_summary("poche", src),
        )
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(run_report, indent=2, sort_keys=True) + "\n")
        click.echo(f"report: wrote {report_path}", err=True)


@cli.command("poche-pdf")
@click.argument("src", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option(
    "-o",
    "--output",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Output path. Defaults to '<src stem> POCHE-PDF.pdf'.",
)
@click.option(
    "--style",
    type=click.Choice(["solid", "material"]),
    default="solid",
    show_default=True,
    help="solid = black fills only; material = fills + hatch pattern strokes.",
)
@click.option(
    "--scale",
    "hatch_scale",
    type=float,
    default=0.02,
    show_default=True,
    help="Plot scale (1/N as decimal). Used only when --style material.",
)
@click.option(
    "--alpha-shape/--no-alpha-shape",
    default=True,
    show_default=True,
    help="Enable the α-shape rescue rung (same ladder as arch-lw poche).",
)
@click.option(
    "--bridge-strategy",
    type=click.Choice(_BRIDGE_STRATEGY_CHOICES),
    default=_BRIDGE_STRATEGY_DEFAULT,
    show_default=True,
    help="Bridge selector for the auto_bridge rung.",
)
@click.option(
    "--overrides",
    "overrides_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="JSON of per-layer strategy overrides (same schema as arch-lw poche --overrides).",
)
@click.option(
    "--report",
    "--report-json",
    "report_path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Write a durable JSON poché report (same schema as arch-lw poche --report-json).",
)
def poche_pdf_cmd(
    src: Path,
    output: Path | None,
    style: str,
    hatch_scale: float,
    alpha_shape: bool,
    bridge_strategy: str,
    overrides_path: Path | None,
    report_path: Path | None,
):
    """Inject solid poché fills from PDF OCG cut layers (no Illustrator).

    \b
    Reads Visible::ClippingPlaneIntersections::* marked-content paths from the
    PDF content stream, polygonizes with the shared shapely ladder, and appends
    solid-black fill operators. Low-confidence layers are reported, not filled.
    """
    _require_supported_input(src, "poche-pdf")
    overrides = None
    if overrides_path is not None:
        overrides = json.loads(overrides_path.read_text())
    try:
        result = apply_poche_pdf(
            str(src),
            str(output) if output else None,
            style=style,
            scale=hatch_scale,
            overrides=overrides,
            use_alpha_shape=alpha_shape,
            bridge_strategy=bridge_strategy,
            report_json_path=str(report_path) if report_path else None,
        )
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    out_path = output or Path(result.report_json["source"]["output"])
    click.echo(
        f"poche-pdf: cut_layers={result.cut_layers_seen} "
        f"fills={result.fills_injected} hatch_segments={result.hatch_segments_injected}",
        err=True,
    )
    for fr in sorted(result.report.fills, key=lambda f: -f.confidence):
        short = fr.layer.split("::")[-1]
        injected = fr.layer in result.report.polygons
        marker = "✓" if injected else ("~" if fr.confidence > 0 else "✗")
        click.echo(
            f"  {marker} {short:50}  {fr.strategy:18}  polys={fr.polygon_count:>3}  conf={fr.confidence:.2f}",
            err=True,
        )
    if report_path is not None:
        click.echo(f"report: wrote {report_path}", err=True)
    click.echo(f"wrote {out_path}  ({result.output_size:,} bytes)", err=True)


def _path_payload(path: Path) -> str:
    return path.as_posix()


def _fixture_artifact_payload(artifacts) -> dict[str, Any]:
    return {
        "before": _path_payload(artifacts.before),
        "after": _path_payload(artifacts.after),
        "diff": _path_payload(artifacts.diff),
        "rendered_views": [
            {
                "id": view.id,
                "kind": view.kind,
                "before": _path_payload(view.before),
                "after": _path_payload(view.after),
                "diff": _path_payload(view.diff),
            }
            for view in artifacts.rendered_views
        ],
    }


def _review_region_payload(region) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": region.id,
        "kind": region.kind,
        "rect": list(region.rect),
    }
    if region.min_dark_ratio is not None:
        payload["min_dark_ratio"] = region.min_dark_ratio
    if region.min_dark_delta is not None:
        payload["min_dark_delta"] = region.min_dark_delta
    return payload


def _proof_check_status(validation_statuses: list[str], *, plan_only: bool) -> str:
    if plan_only:
        return "planned"
    if "no_go" in validation_statuses:
        return "no_go"
    if "failed" in validation_statuses:
        return "failed"
    if "needs_review" in validation_statuses:
        return "needs_review"
    return "passed"


def _apply_expected_fixture_status(
    *,
    fixture_status: str,
    expected_status: str,
    validation_status: str,
    reasons: list[str],
) -> tuple[str, str, list[str]]:
    if fixture_status != expected_status:
        return (
            "failed",
            "unexpected_fail",
            [
                *reasons,
                f"manifest status {fixture_status} does not match expected_report.status {expected_status}",
            ],
        )

    if validation_status == "no_go":
        return "no_go", "unexpected_fail", reasons

    if expected_status == "pass":
        if validation_status == "passed":
            return "passed", "satisfied", reasons
        return (
            "failed",
            "unexpected_fail",
            [
                *reasons,
                f"pass fixture validated as {validation_status}; expected passed",
            ],
        )
    if expected_status == "expected_fail":
        if validation_status == "failed":
            return "expected_fail", "satisfied", reasons
        if validation_status == "passed":
            return (
                "failed",
                "unexpected_pass",
                [
                    *reasons,
                    "expected_fail fixture validated as passed; expected a caught failure",
                ],
            )
        return (
            "failed",
            "unexpected_fail",
            [
                *reasons,
                f"expected_fail fixture validated as {validation_status}; expected a caught failure",
            ],
        )
    if expected_status == "unsupported":
        if validation_status == "failed" and any(
            "missing payload" in reason.lower() or "unsupported" in reason.lower() for reason in reasons
        ):
            return "unsupported", "satisfied", reasons
        if validation_status == "passed":
            return (
                "failed",
                "unexpected_pass",
                [
                    *reasons,
                    "unsupported fixture validated as passed; expected an unsupported/missing-payload condition",
                ],
            )
        return (
            "failed",
            "unexpected_fail",
            [
                *reasons,
                f"unsupported fixture validated as {validation_status}; expected an unsupported/missing-payload condition",
            ],
        )
    return validation_status, "not_applicable", reasons


def _expected_count_errors(report_path: Path, expected_counts: dict[str, int]) -> list[str]:
    if not expected_counts or not report_path.is_file():
        return []
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []
    summary = report.get("summary") if isinstance(report, dict) else None
    if not isinstance(summary, dict):
        return ["expected_report.counts could not be checked because report.summary is missing"]

    errors: list[str] = []
    for key, expected in sorted(expected_counts.items()):
        actual = summary.get(key)
        if actual != expected:
            errors.append(f"expected_report.counts.{key} expected {expected}, found {actual!r}")
    return errors


@cli.command(help="Validate or materialize a proof packet.")
@click.argument("manifest", type=click.Path(dir_okay=False, path_type=Path))
@click.option(
    "--output-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=Path("proof"),
    show_default=True,
    help="Directory containing or planned to contain per-fixture proof packet artifacts.",
)
@click.option(
    "--fixture",
    "fixture_ids",
    multiple=True,
    help="Fixture id to include. May be passed multiple times; defaults to all fixtures.",
)
@click.option(
    "--plan-only",
    is_flag=True,
    help="Only emit manifest/proof-packet plan JSON; do not validate local artifacts.",
)
@click.option(
    "--write",
    "write_path",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Write the proof-check JSON report to a file in addition to stdout.",
)
@click.option(
    "--materialize-synthetic",
    is_flag=True,
    help=(
        "Write deterministic public synthetic proof artifacts for eligible pass, expected-fail, "
        "and unsupported fixtures before validation."
    ),
)
@click.option("--pretty/--no-pretty", default=True, help="Pretty-print JSON output.")
def proof_check_cmd(
    manifest: Path,
    output_dir: Path,
    fixture_ids: tuple[str, ...],
    plan_only: bool,
    write_path: Path | None,
    materialize_synthetic: bool,
    pretty: bool,
):
    """Validate or materialize a proof packet."""
    _disabled_processing_command("proof packet validation")
    from .proof import (
        PROOF_PACKET_GUARDRAILS,
        build_proof_packet_plan,
        load_manifest,
        materialize_synthetic_proof_packet,
        validate_proof_packet,
    )

    proof_manifest = load_manifest(manifest)
    selected_ids = set(fixture_ids)
    fixtures = [
        fixture for fixture in proof_manifest.fixtures if not selected_ids or fixture.id in selected_ids
    ]
    if selected_ids:
        known_ids = {fixture.id for fixture in proof_manifest.fixtures}
        unknown_ids = sorted(selected_ids - known_ids)
        if unknown_ids:
            raise click.UsageError(f"unknown fixture id(s): {', '.join(unknown_ids)}")

    fixture_payloads: list[dict[str, Any]] = []
    validation_statuses: list[str] = []
    expectation_statuses: list[str] = []
    for fixture in fixtures:
        plan = build_proof_packet_plan(
            fixture_id=fixture.id,
            output_dir=output_dir,
            commands=fixture.commands,
        )
        validation_payload: dict[str, Any] = {"status": "not_run", "reasons": []}
        if not plan_only:
            if (
                materialize_synthetic
                and fixture.status in {"pass", "expected_fail", "unsupported"}
                and "synthetic" in fixture.id.lower()
            ):
                materialize_synthetic_proof_packet(plan, fixture)
            validation = validate_proof_packet(
                plan,
                review_regions=fixture.review_regions,
                fail_on_unchanged=True,
            )
            reasons = list(validation.reasons)
            expected_count_errors = _expected_count_errors(plan.report_path, fixture.expected_report.counts)
            reasons.extend(expected_count_errors)
            status = validation.status
            if expected_count_errors and status != "no_go":
                status = "failed"
            observed_status = status
            status, expectation_status, reasons = _apply_expected_fixture_status(
                fixture_status=fixture.status,
                expected_status=fixture.expected_report.status,
                validation_status=status,
                reasons=reasons,
            )
            validation_payload = {
                "status": status,
                "observed_status": observed_status,
                "expected_status": fixture.expected_report.status,
                "expectation_status": expectation_status,
                "reasons": reasons,
                "missing_artifacts": list(validation.missing_artifacts),
                "unsafe_references": list(validation.unsafe_references),
                "public_summary": validation.public_summary,
            }
            validation_statuses.append(status)
            expectation_statuses.append(expectation_status)

        fixture_payloads.append(
            {
                "id": fixture.id,
                "manifest_status": fixture.status,
                "source_path": _path_payload(fixture.source_path),
                "commands": fixture.commands,
                "expected_report": {
                    "status": fixture.expected_report.status,
                    "counts": fixture.expected_report.counts,
                },
                "visual_artifacts": _fixture_artifact_payload(fixture.visual_artifacts),
                "geometry_artifacts": {
                    "cut_dump": _path_payload(fixture.geometry_artifacts.cut_dump),
                    "layer_audit": _path_payload(fixture.geometry_artifacts.layer_audit),
                },
                "review_regions": [_review_region_payload(region) for region in fixture.review_regions],
                "caveats": fixture.caveats,
                "proof_packet": {
                    "directory": _path_payload(plan.output_dir),
                    "report": _path_payload(plan.report_path),
                    "before": _path_payload(plan.before_path),
                    "after": _path_payload(plan.after_path),
                    "diff": _path_payload(plan.diff_path),
                    "cut_geometry": _path_payload(plan.cut_geometry_path),
                    "layer_audit": _path_payload(plan.layer_audit_path),
                },
                "validation": validation_payload,
            }
        )

    validation_status = _proof_check_status(validation_statuses, plan_only=plan_only)
    summary = {
        "fixtures": len(fixture_payloads),
        "passed": validation_statuses.count("passed"),
        "expected_fail": validation_statuses.count("expected_fail"),
        "unsupported": validation_statuses.count("unsupported"),
        "expectations_satisfied": expectation_statuses.count("satisfied"),
        "unexpected_pass": expectation_statuses.count("unexpected_pass"),
        "unexpected_fail": expectation_statuses.count("unexpected_fail"),
        "needs_review": validation_statuses.count("needs_review"),
        "failed": validation_statuses.count("failed"),
        "no_go": validation_statuses.count("no_go"),
        "needs_manual_review": sum(1 for fixture in fixtures if fixture.status == "needs_manual_review"),
    }
    payload = {
        "schema_version": 1,
        "status": validation_status,
        "manifest": _path_payload(manifest),
        "output_dir": _path_payload(output_dir),
        "guardrails": list(PROOF_PACKET_GUARDRAILS),
        "summary": summary,
        "fixtures": fixture_payloads,
    }
    indent = 2 if pretty else None
    encoded = json.dumps(payload, indent=indent, sort_keys=True) + "\n"
    click.echo(encoded, nl=False)
    if write_path is not None:
        write_path.parent.mkdir(parents=True, exist_ok=True)
        write_path.write_text(encoded, encoding="utf-8")
        click.echo(f"proof-check: wrote {write_path}", err=True)
    if validation_status in {"failed", "no_go"}:
        raise click.ClickException(f"proof-check status is {validation_status}")


@cli.command(help="Render before/after preview imagery.")
@click.argument("before", type=click.Path(dir_okay=False, path_type=Path))
@click.argument("after", type=click.Path(dir_okay=False, path_type=Path))
@click.option(
    "-o",
    "--output",
    type=click.Path(dir_okay=False, path_type=Path),
    required=False,
    help="Output PNG path.",
)
@click.option(
    "--mode",
    type=click.Choice(["side-by-side", "tier-overlay", "diff"]),
    default="side-by-side",
    show_default=True,
)
@click.option(
    "--dpi",
    type=int,
    default=96,
    show_default=True,
    help="Render DPI (effective resolution; supersample 4× then downsample).",
)
@click.option(
    "--ghostscript",
    is_flag=True,
    help="Use Ghostscript fallback (-dNOMINLINEWIDTH) for sub-0.25pt hairline accuracy.",
)
def preview_cmd(before: Path, after: Path, output: Path, mode: str, dpi: int, ghostscript: bool):
    """Render before/after preview imagery.

    \b
    Modes:
      side-by-side  — both files rendered at multiple plot scales, stacked
      tier-overlay  — `after` rendered with each tier in a unique color
      diff          — pixel diff (red = added strokes, blue = removed)
    """
    _disabled_processing_command("preview supersampled rendering")
    from .preview import GhostscriptRenderer, diff_image, side_by_side, tier_overlay

    renderer = GhostscriptRenderer() if ghostscript else None
    if mode == "side-by-side":
        click.echo("rendering before+after at multiple scales...", err=True)
        side_by_side(str(before), str(after), str(output), renderer=renderer)
    elif mode == "tier-overlay":
        click.echo(f"rendering tier overlay of {after}...", err=True)
        tier_colors = {1.0: "red", 0.5: "orange", 0.3: "yellow", 0.18: "green", 0.13: "cyan", 0.08: "blue"}
        tier_overlay(str(after), str(output), tier_colors, dpi=dpi, renderer=renderer)
    elif mode == "diff":
        click.echo("rendering pixel diff...", err=True)
        diff_image(str(before), str(after), str(output), dpi=dpi, renderer=renderer)
    click.echo(f"wrote {output}", err=True)


@cli.command("diagnose")
@click.argument("report", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--json", "as_json", is_flag=True, help="Emit the diagnosis as JSON.")
def diagnose_cmd(report: Path, as_json: bool):
    """Summarize an arch-lw JSON run report for review."""
    from .diagnose_report import format_diagnosis, summarize_report

    data = json.loads(report.read_text())
    summary = summarize_report(data)
    if as_json:
        click.echo(json.dumps(summary, indent=2, sort_keys=True))
    else:
        click.echo(format_diagnosis(summary))


@cli.command("visual-check")
@click.argument("subject", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--before", type=click.Path(dir_okay=False, path_type=Path), help="Local before-view artifact.")
@click.option("--after", type=click.Path(dir_okay=False, path_type=Path), help="Local after-view artifact.")
@click.option("--diff", type=click.Path(dir_okay=False, path_type=Path), help="Local diff artifact.")
@click.option(
    "--report", "report_path", type=click.Path(dir_okay=False, path_type=Path), help="Local run report."
)
@click.option(
    "--status",
    type=click.Choice(list(VALID_VISUAL_CHECK_STATUSES)),
    default="needs_review",
    show_default=True,
    help="Visual review status to record.",
)
@click.option("--reviewer", help="Reviewer name or handoff code, e.g. W5 or W7.")
@click.option("--issue", "issues", multiple=True, help="GitHub issue covered by this visual review.")
@click.option("--note", "notes", multiple=True, help="Public-safe review note. Local paths will be redacted.")
@click.option(
    "--json-output", type=click.Path(dir_okay=False, path_type=Path), help="Write redacted JSON summary."
)
@click.option(
    "--markdown-output",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Write redacted Markdown summary.",
)
@click.option(
    "--open-illustrator", is_flag=True, help="Open the subject in Adobe Illustrator before reporting."
)
@click.option(
    "--illustrator-app", default="Adobe Illustrator", show_default=True, help="macOS app name to open."
)
def visual_check_cmd(
    subject: Path,
    before: Path | None,
    after: Path | None,
    diff: Path | None,
    report_path: Path | None,
    status: str,
    reviewer: str | None,
    issues: tuple[str, ...],
    notes: tuple[str, ...],
    json_output: Path | None,
    markdown_output: Path | None,
    open_illustrator: bool,
    illustrator_app: str,
):
    """Write a path-redacted local Illustrator visual QA summary."""
    if open_illustrator:
        open_in_illustrator(subject, app_name=illustrator_app)

    try:
        summary = build_visual_check_summary(
            subject,
            before=before,
            after=after,
            diff=diff,
            report=report_path,
            status=status,
            reviewer=reviewer,
            issues=issues,
            notes=notes,
            opened_in_illustrator=open_illustrator,
        )
        markdown = format_visual_check_markdown(summary)
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc

    if json_output is not None:
        json_output.parent.mkdir(parents=True, exist_ok=True)
        json_output.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        click.echo(f"visual-check: wrote {json_output.name}", err=True)
    if markdown_output is not None:
        markdown_output.parent.mkdir(parents=True, exist_ok=True)
        markdown_output.write_text(markdown, encoding="utf-8")
        click.echo(f"visual-check: wrote {markdown_output.name}", err=True)
    click.echo(markdown, nl=False)


@cli.command("explain-layer")
@click.argument("layer_name")
@click.option(
    "--source",
    type=click.Choice(_SOURCE_CHOICES),
    default=Source.AUTO.value,
    show_default=True,
    help="Pattern library to consult. 'auto' infers from the layer name's shape "
    "(e.g. `::`-joined → rhino, `A-WALL-FULL` → autocad).",
)
def explain_layer(layer_name: str, source: str):
    """Show what tier+weight the semantic classifier would assign to a layer name.

    \b
    Examples:
        arch-lw explain-layer 'axon::Visible::ClippingPlaneIntersections::TEC_TIMBER_BEAMS'
        arch-lw explain-layer 'axon::Visible::Curves::FLOOR_DATUMS'
        arch-lw explain-layer 'A-WALL-FULL' --source autocad
    """
    if source == Source.AUTO.value:
        # Single-name detection: use layer-shape inference only (no metadata).
        detected, conf = detect_source(None, [layer_name])
        if detected == Source.AUTO:
            detected = Source.RHINO
            conf = 0.0
        click.echo(
            f"# detected source: {detected.value} (confidence={conf:.2f})",
            err=True,
        )
        click.echo(terminal_safe(explain_source_match(layer_name, detected)))
        click.echo(f"# linetype: {terminal_safe(_linetype_note(layer_name, detected))}")
    else:
        forced = Source(source)
        click.echo(f"# source: {forced.value} (forced via --source)", err=True)
        click.echo(terminal_safe(explain_source_match(layer_name, forced)))
        click.echo(f"# linetype: {terminal_safe(_linetype_note(layer_name, forced))}")


# Re-export so the unused `classify_layer` import stays referenced and
# downstream callers can still `from arch_line_weights.cli import classify_layer`.
__all__ = ["classify_layer", "cli"]


if __name__ == "__main__":
    cli()
