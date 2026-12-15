"""Thin argparse CLI over the Python API. DESIGN.md §8.

Exit codes (locked):
- 0 — full success
- 1 — usage / IO error (file not found, config invalid, unsupported input format)
- 2 — partial success (>=1 page failed, >=1 page succeeded)
- 3 — total failure (pdf-inspector raised on the document itself)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from pdf_router import __version__
from pdf_router.config import ConfigError, RouterConfig
from pdf_router.api import wire_pdf_inspector_env, write_outputs
from pdf_router.formats import Format, UnsupportedFormatError, detect_format
from pdf_router.ir import from_dict
from pdf_router.renderers import docling as docling_renderer

logger = logging.getLogger("pdf_router")

DEFAULT_CONFIG_NAME = "router.toml"
VALID_RENDERERS = ("md", "chunks", "json", "docling", "zvec")


#: The exit-code contract (locked; also asserted in tests): the only way an
#: agent (or script) tells "keep the output" from "the document is dead".
#: Mirrors the module docstring — one source of truth, two surfaces.
EXIT_CODES_EPILOG = """\
exit codes:
  0  success        — all outputs written, trust them
  1  usage error    — bad flag / file not found / invalid config; nothing ran
  2  partial success— outputs ARE written, but some pages failed (see stderr)
  3  document death — the document itself is unreadable/corrupt; do not retry

which flags when:
  quick look       pdf-router --info FILE            # metadata only, no render
  fast text        pdf-router --fast FILE            # pdf-inspector speed, no OCR
  full pipeline    pdf-router FILE                   # +OCR fallback +images
  no OCR engine    pdf-router --no-ocr FILE          # full path, OCR off
  no sidecar imgs  pdf-router --no-images FILE       # text+OCR, no image files

timing estimate: --info prints pages_needing_ocr; OCR costs ~10s per such
  page on a 2-CPU host (rapidocr, measured). A 90-page scan is ~15 min;
  --fast or --no-ocr run in seconds instead. Decide BEFORE the full run.
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pdf-router",
        description="Deterministic PDF -> LLM-ready Markdown router.",
        epilog=EXIT_CODES_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"pdf-router {__version__}")
    parser.add_argument(
        "--config",
        metavar="PATH",
        default=None,
        help="TOML config path (default: ./router.toml if present)",
    )
    parser.add_argument("--out", metavar="DIR", default=None, help="Output directory (default: out/)")
    parser.add_argument(
        "--render",
        metavar="md,chunks,json,docling,zvec",
        default=None,
        help="Comma-separated subset of renderers (default: md,chunks,json,zvec)",
    )
    parser.add_argument("--info", action="store_true", help="Print metadata JSON only, no render")
    parser.add_argument(
        "--log-level",
        metavar="LEVEL",
        default=None,
        choices=["debug", "info", "warning", "error"],
        help="Override [router].log_level",
    )
    parser.add_argument(
        "--ocr",
        metavar="ENGINE",
        default=None,
        help="OCR engine to use (rapidocr, tesseract, glm_ocr, deepseek_ocr, "
        "pdf_inspector_ocr, or 'none' to disable). Overrides config.",
    )
    parser.add_argument(
        "--no-images",
        action="store_true",
        help="Skip sidecar image extraction entirely (pure text run; fastest).",
    )
    parser.add_argument(
        "--no-ocr",
        action="store_true",
        help="Disable OCR fallback entirely (born-digital / text-layer only). "
        "Scanned pages are left as the inspector produced them; no OCR engine "
        "is invoked and no OCR extras are required.",
    )
    parser.add_argument(
        "--fast",
        action="store_true",
        help="Fast path: single-pass extraction at pdf-inspector speed "
        "(implies --no-ocr; skips doc-level re-extraction, heading "
        "recovery and sidecar images; text is identical to the full path).",
    )
    parser.add_argument(
        "--calibrate-ocr",
        action="store_true",
        help="Measure THIS host's real OCR speed and store it locally "
        "(~/.cache/pdf-router/ocr_calibration.json); --info then reports "
        "precise estimates. Takes ~1 min (3 pages after model warmup). "
        "PICK A REPRESENTATIVE FILE: pages 1-4 must OCR successfully, and "
        "per-page cost varies with content (dense tables ~10-15s, plain "
        "text ~6-9s) — calibrate on a document typical of your workload, "
        "or the estimate will be off in that direction.",
    )
    parser.add_argument(
        "input",
        nargs="?",
        help="Input document path (format detected by content; PDF, DOCX, XLSX, DOC, HTML and DJVU today)",
    )
    return parser


def _resolve_config_path(explicit: str | None) -> str | None:
    if explicit is not None:
        return explicit
    cwd_config = Path(DEFAULT_CONFIG_NAME)
    return str(cwd_config) if cwd_config.exists() else None


def _parse_renderers(raw: str | None) -> set[str] | None:
    if raw is None:
        return None
    requested = {part.strip() for part in raw.split(",") if part.strip()}
    unknown = requested - set(VALID_RENDERERS)
    if unknown:
        raise SystemExit(f"error: unknown renderer(s): {', '.join(sorted(unknown))}")
    if not requested:
        raise SystemExit("error: --render must name at least one renderer")
    return requested


#: Measured rapidocr per-page cost after model warmup on a 2-CPU host
#: (приказ_25_rotated.pdf, pages 10/20/40: 6.6-10.2s, median 8.9s; the
#: first page pays ~24s extra for model loading). Rounded up: the
#: estimate must err on the pessimistic side or it is useless.
#: workers=2 (the default) halves the wall time, hence /2.
#: This is the FALLBACK used only when no host calibration exists
#: (see --calibrate-ocr / _load_ocr_calibration); --info then carries
#: a note telling the estimate is host-uncalibrated.
_OCR_SECONDS_PER_PAGE = 10.0
_OCR_WORKERS_DEFAULT = 2

#: Amortized model-warmup cost (seconds), added once per run.
_OCR_WARMUP_SECONDS = 25.0

#: Host calibration file: written by --calibrate-ocr, read by --info.
#: ~/.cache/pdf-router/ocr_calibration.json (XDG_CACHE_HOME respected).
_CALIBRATION_FILENAME = "ocr_calibration.json"


def _calibration_path() -> Path:
    """Host-local calibration file path (XDG cache dir)."""
    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "pdf-router" / _CALIBRATION_FILENAME


def _load_ocr_calibration() -> dict | None:
    """Load the host calibration written by --calibrate-ocr, or None.

    Malformed/stale files degrade to None (the fallback estimate) — a bad
    calibration must never break --info; the note then tells the truth.
    """
    p = _calibration_path()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        per_page = float(data["seconds_per_page"])
        if per_page <= 0:
            return None
        return {
            "seconds_per_page": per_page,
            "warmup_seconds": float(data.get("warmup_seconds", _OCR_WARMUP_SECONDS)),
            "calibrated_at": str(data.get("calibrated_at", "")),
            "host": str(data.get("host", "")),
            "engine": str(data.get("engine", "")),
        }
    except Exception:
        return None


def _estimate_ocr_seconds(n_ocr_pages: int, workers: int, per_page: float) -> int:
    """Wall-clock estimate for the OCR portion of a full run, seconds.

    Deliberately a rough upper bound: an agent uses it to choose between
    the full pipeline and --fast, not to schedule a calendar. 0 when no
    pages need OCR (the common born-digital case).
    """
    if n_ocr_pages <= 0:
        return 0
    warmup = _OCR_WARMUP_SECONDS / n_ocr_pages  # amortized
    return int((per_page + warmup) * n_ocr_pages / max(1, workers)) + 1


def _run_ocr_calibration(input_path: Path, config: RouterConfig) -> int:
    """Measure this host's per-page OCR cost; store it for --info.

    Warms the engine on one page, then times 3 pages; the median is the
    calibrated seconds_per_page. Writes ~/.cache/pdf-router/ocr_calibration.json.
    Never raises: a failed calibration exits 1 with a message (the
    fallback estimate in --info keeps working).

    Choosing the calibration file (the only judgement call here):

    - Pages 1-4 must OCR successfully (non-empty text) — otherwise the
      run exits 1 or skips samples; a born-digital file technically works
      but is not representative.
    - Per-page cost varies with CONTENT, not just the host: dense tables
      ~10-15s, plain text ~6-9s, A3 drawings more. A calibration on a
      thin pamphlet under-estimates a tables-heavy workload and vice
      versa. Calibrate on a document typical of what this host will
      actually process.
    - Re-run when the host, engine config or workload mix changes; the
      record carries calibrated_at/host/engine so --info can tell how
      fresh the number is.
    """
    import platform

    from pdf_router.ocr import ocr_page, OcrError

    engine = config.routing.ocr_fallback_engine
    try:
        t0 = time.perf_counter()
        ocr_page(str(input_path), 0, config)  # warmup: model load + first inference
        warmup = time.perf_counter() - t0
    except OcrError as exc:
        print(
            f"error: calibration OCR failed on page 1: {exc}\n"
            "hint: --calibrate-ocr needs a PDF with pages needing OCR and a "
            "working engine (config: [routing].ocr_fallback_engine)",
            file=sys.stderr,
        )
        return 1

    samples: list[float] = []
    for pg in (1, 2, 3):
        try:
            t0 = time.perf_counter()
            ocr_page(str(input_path), pg, config)
            samples.append(time.perf_counter() - t0)
        except OcrError as exc:
            print(f"warning: page {pg + 1} failed, skipping sample: {exc}", file=sys.stderr)
    if not samples:
        print("error: no calibration samples collected", file=sys.stderr)
        return 1

    per_page = sorted(samples)[len(samples) // 2]  # median: robust to one outlier
    record = {
        "seconds_per_page": round(per_page, 2),
        "warmup_seconds": round(warmup, 1),
        "calibrated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "host": platform.node() or "unknown",
        "cpu_count": os.cpu_count() or 0,
        "engine": engine,
        "samples_s": [round(s, 2) for s in samples],
    }
    p = _calibration_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(record, indent=2), encoding="utf-8")
    print(
        f"calibrated: {per_page:.2f}s/page (median of {len(samples)}), "
        f"warmup {warmup:.1f}s, engine {engine} -> {p}"
    )
    return 0


def _info_payload(fmt: Format, path: Path) -> dict:
    """Build the ``--info`` JSON payload for a detected format (TKT-DX-06).

    One door: every format answers from its own inspector's metadata
    summary — the same parser the pipeline uses, no drift.
    """
    if fmt is Format.PDF:
        import pdf_inspector

        c = pdf_inspector.classify_pdf(str(path))
        n_ocr = len(c.pages_needing_ocr or [])
        calib = _load_ocr_calibration()
        payload: dict = {
            "source_format": "pdf",
            "pdf_type": c.pdf_type,
            "page_count": c.page_count,
            "confidence": c.confidence,
            "pages_needing_ocr": list(c.pages_needing_ocr or []),
            "estimated_ocr_seconds": _estimate_ocr_seconds(
                n_ocr,
                _OCR_WORKERS_DEFAULT,
                calib["seconds_per_page"] if calib else _OCR_SECONDS_PER_PAGE,
            ),
        }
        if n_ocr > 0:
            if calib:
                payload["estimate_source"] = (
                    f"host-calibrated {calib['calibrated_at']} on {calib['host']}"
                )
            else:
                payload["estimate_source"] = (
                    "uncalibrated: assumes ~10s/OCR page on a 2-CPU host; "
                    "run 'pdf-router --calibrate-ocr FILE' once for a precise "
                    "host estimate"
                )
        return payload
    if fmt is Format.DOCX:
        from pdf_router.adapters.docx import docx_info

        return docx_info(str(path))
    if fmt is Format.DJVU:
        from pdf_router.adapters.djvu import djvu_info

        return djvu_info(str(path))
    if fmt is Format.XLSX:
        from pdf_router.adapters.xlsx import xlsx_info

        return xlsx_info(str(path))
    if fmt is Format.DOC:
        from pdf_router.adapters.doc import doc_info

        return doc_info(str(path))
    if fmt is Format.HTML:
        from pdf_router.adapters.html import html_info

        return html_info(str(path))
    raise UnsupportedFormatError(f"--info does not support {fmt.name} yet")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.input is None:
        parser.error("INPUT.pdf is required")

    input_path = Path(args.input)
    if not input_path.is_file():
        print(f"error: file not found: {input_path}", file=sys.stderr)
        return 1

    # Config: CLI flag > ./router.toml (if present) > built-in defaults.
    config_path = _resolve_config_path(args.config)
    try:
        cfg = RouterConfig.from_toml(config_path)
    except ConfigError as exc:
        print(f"error: invalid config: {exc}", file=sys.stderr)
        return 1

    # CLI overrides.
    try:
        enabled = _parse_renderers(args.render)
    except SystemExit as exc:
        print(exc, file=sys.stderr)
        return 1
    if enabled is not None:
        cfg.renderers.enabled = enabled
    if "docling" in cfg.renderers.enabled:
        # Fail fast: the docling renderer needs the optional extra, and a
        # missing extra is a usage error — not something the user should
        # learn about after the document was processed (OCR included).
        try:
            docling_renderer.ensure_available()
        except docling_renderer.DoclingUnavailableError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    log_level = (args.log_level or cfg.log_level).upper()
    logging.basicConfig(
        level=getattr(logging, log_level, logging.WARNING),
        format="%(levelname)s %(name)s: %(message)s",
    )

    # --info: one door (TKT-DX-06): PDFs go to the Rust classifier, docx
    # / djvu / xlsx to their native inspectors' metadata summaries; other
    # recognized formats are a typed refusal. A corrupt document is a
    # document failure (exit 3), an unroutable format a usage error (1).
    if args.info:
        try:
            fmt = detect_format(input_path)
        except UnsupportedFormatError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        try:
            payload = _info_payload(fmt, input_path)
        except UnsupportedFormatError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        except Exception as exc:  # corrupt document → document failure
            print(f"error: {exc}", file=sys.stderr)
            return 3
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    # --no-ocr / --ocr: force the OCR fallback, regardless of config.
    if args.no_ocr:
        cfg.routing.ocr_fallback_engine = "none"
    elif args.ocr is not None:
        _eng = str(args.ocr).strip().lower()
        if _eng in {"none", "off", "disabled", "no_ocr", "no-ocr"}:
            _eng = "none"
        cfg.routing.ocr_fallback_engine = _eng

    # --fast: single-pass extraction at pdf-inspector speed. OCR is off in
    # this mode by contract (a fast run that silently burns 20s/page on
    # rapidocr would betray the flag); images are off for the same reason.
    if args.fast:
        cfg.routing.ocr_fallback_engine = "none"

    # pdf-inspector's Rust core is env-wired (PDFIUM_LIB_PATH/ORT_DYLIB_PATH);
    # the CLI bridges the TOML paths into the process env here. The library
    # itself never writes os.environ.
    wire_pdf_inspector_env(cfg)

    # --calibrate-ocr: measure THIS host's OCR speed once, store locally;
    # --info uses the calibration (or an explicit uncalibrated note).
    if args.calibrate_ocr:
        return _run_ocr_calibration(input_path, cfg)

    # Output policy belongs to the caller: the CLI resolves the single output
    # directory (--out > [renderers].output_dir > ./out) and passes it
    # explicitly to the pipeline (sidecar images) and write_outputs (rendered
    # files). The library core never reads the config key.
    if args.no_images or args.fast:
        sidecar_dir = None
    else:
        sidecar_dir = (
            Path(args.out)
            if args.out is not None
            else (cfg.renderers.output_dir or Path("out"))
        )
    render_dir = (
        Path(args.out)
        if args.out is not None
        else (cfg.renderers.output_dir or Path("out"))
    )

    # Fast-path for pre-computed IR files (.ir.json or .json):
    # Skip OCR and heavy pipeline, directly render outputs (e.g. zvec JSONL).
    if input_path.suffix.lower() == ".json":
        try:
            raw_ir = json.loads(input_path.read_text(encoding="utf-8"))
            ir = from_dict(raw_ir)
            stem = input_path.name
            for sfx in (".ir.json", ".json"):
                if stem.endswith(sfx):
                    stem = stem[:-len(sfx)]
                    break
            write_outputs(ir, render_dir, stem, config=cfg.renderers)
            return 0
        except docling_renderer.DoclingUnavailableError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        except Exception as exc:
            logger.error("rendering from IR JSON failed: %s", exc)
            print(f"error: {exc}", file=sys.stderr)
            return 1

    from pdf_router.core import process_pdf

    try:
        ir, report = process_pdf(
            str(input_path), cfg, output_dir=sidecar_dir, fast=bool(args.fast)
        )
    except UnsupportedFormatError as exc:
        # Usage error, not a document failure: nothing was processed.
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # document-level failure → exit 3
        logger.error("document processing failed: %s", exc)
        print(f"error: {exc}", file=sys.stderr)
        return 3

    try:
        write_outputs(ir, render_dir, input_path.stem, config=cfg.renderers)
    except docling_renderer.DoclingUnavailableError as exc:
        # The docling renderer needs the optional extra: a usage error
        # (install the extra), not a document failure.
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"error: cannot write output: {exc}", file=sys.stderr)
        return 1

    if report.pages_failed > 0:
        # Partial success: outputs are written, but some pages failed.
        # Exit 2 (distinct from 1 = nothing happened). List every failed
        # page on stderr so the failure is visible without reading ir.json.
        for page in ir.pages:
            if page.error:
                print(f"error: page {page.page + 1}: {page.error}", file=sys.stderr)
        print(
            f"error: {report.pages_failed} of {report.pages_total} page(s) failed"
            f" ({report.pages_image_failed} with image extraction failure);"
            " outputs written",
            file=sys.stderr,
        )
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
