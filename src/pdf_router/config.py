"""TOML config loader and Config dataclasses.

Precedence (locked): CLI flag > TOML file > built-in default. There is no
env-var lookup for keys. OCR model: ``[ocr.<engine>]`` sections STORE engine
params; exactly ONE engine runs, picked by ``[routing].ocr_fallback_engine``.
Sections of unselected engines are validated but otherwise ignored. The
``[structure]`` section (IR 0.5, ADR-0005) configures the post-OCR structure
pass: table engine variant + heading-ratio thresholds. Unknown
sections/keys log a WARNING and are ignored (forward-compat).

The library never writes ``os.environ``. pdf-inspector's Rust core reads its
two library paths (``PDFIUM_LIB_PATH``/``ORT_DYLIB_PATH``) from the process
env; ``pdf_router.wire_pdf_inspector_env()`` is the sanctioned bridge from
the ``[ocr.pdf_inspector_ocr]`` section (the CLI calls it automatically).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger("pdf_router")

#: Required keys per OCR engine section. Engines not listed here (rapidocr)
#: have no required keys and work on built-in defaults.
OCR_ENGINE_REQUIRED_KEYS: dict[str, tuple[str, ...]] = {
    "pdf_inspector_ocr": ("pdfium_lib_path", "ort_dylib_path"),
    "tesseract": ("languages",),
    "glm_ocr": ("api_key", "base_url"),
    "deepseek_ocr": ("api_key", "base_url"),
}

#: All selectable engine names for ``routing.ocr_fallback_engine``.
_KNOWN_OCR_ENGINES = {"rapidocr", "none", *OCR_ENGINE_REQUIRED_KEYS}

_KNOWN_TOP_LEVEL = {"router", "ocr", "renderers", "routing", "structure"}
_KNOWN_ROUTER_KEYS = {"log_level"}
#: Accepted values for ``[router].log_level`` (case-insensitive).
_VALID_LOG_LEVELS = ("debug", "info", "warning", "error")
_KNOWN_RENDERERS_KEYS = {"output_dir", "page_markers", "chunks", "json", "zvec"}
_KNOWN_CHUNKS_KEYS = {"max_tokens", "overlap_tokens", "summary", "embed_context"}
_KNOWN_ZVEC_KEYS = {"max_tokens", "overlap_tokens", "summary", "embed_context", "project_uid", "doc_uid"}
_KNOWN_JSON_KEYS = {"include_page_bbox"}
_KNOWN_ROUTING_KEYS = {
    "language",
    "text_alpha_threshold",
    "workers",
    "extract_raster_photos",
    "extract_vector_diagrams",
    "extract_layout_figures",
    "layout_conf_thresh",
    "images_full_page_min_ink",
    "images_vector_min_share",
    "images_min_size",
    "images_min_thin",
    "images_max_aspect_ratio",
    "ocr_fallback_engine",
    "garbled_text_policy",
}
_KNOWN_STRUCTURE_KEYS = {"table_engine", "heading_big_ratio", "heading_small_ratio"}

#: Accepted values for ``[structure].table_engine`` (ADR-0005 §2/§7):
#: ``auto`` (table_cls routing) is documented but deliberately REJECTED at
#: load until the classifier wheel is vendored — a config that silently
#: selects a non-existent engine would only surface as a runtime error on
#: the first scanned page.
_VALID_TABLE_ENGINES = ("lineless", "wired", "none")


#: Accepted values for ``[renderers.chunks].summary`` (map v0.7, ADR-0006
#: to come): the table-summary seam. ``facts`` (default) — deterministic
#: stats rendered from the table grid; ``none`` — no summary; ``glm`` —
#: reserved (opt-in cloud), rejected at load until implemented.
_VALID_CHUNKS_SUMMARY = ("facts", "none")


class ConfigError(Exception):
    """Raised when the TOML config is malformed or misses required keys."""


@dataclass
class ChunksConfig:
    """``[renderers.chunks]`` — the RAG chunks renderer (map v0.7).

    ``max_tokens``/``overlap_tokens`` budget the embed/markdown text of
    one chunk (heuristic token = 4 chars). ``summary`` picks the table
    summary engine: ``"facts"`` (default, deterministic stats from the
    grid) or ``"none"``; ``"glm"`` is a reserved opt-in value — rejected
    at load until implemented. ``embed_context`` toggles the context
    preamble (document title + section headings) inside the ``embed``
    text.
    """

    max_tokens: int = 512
    overlap_tokens: int = 64
    summary: str = "facts"
    embed_context: bool = True


@dataclass
class ZvecConfig:
    """``[renderers.zvec]`` — the zvec target renderer (ADR-0010).

    ``max_tokens``/``overlap_tokens`` budget the embed/markdown text of
    one chunk (heuristic token = 4 chars). ``summary`` picks the table
    summary engine: ``"facts"`` (default, deterministic stats from the
    grid) or ``"none"``. ``embed_context`` toggles the context
    preamble (document title + section headings) inside the ``embed_text``.
    ``project_uid`` and ``doc_uid`` populate the scalar isolation keys.
    """

    max_tokens: int = 512
    overlap_tokens: int = 64
    summary: str = "facts"
    embed_context: bool = True
    project_uid: str = ""
    doc_uid: str = ""


@dataclass
class RendererConfig:
    """Everything the renderers need (DESIGN §7). Shared by all three.

    ``output_dir`` is the **CLI's** default output directory (``--out`` flag
    > this key > ``./out``). The library core never reads it:
    :func:`pdf_router.convert` and :func:`pdf_router.process_pdf` write
    nothing unless the caller passes ``output_dir=`` explicitly — an
    embedded run stays in memory (README contract: "no files written").
    """

    enabled: set[str] = field(default_factory=lambda: {"md", "chunks", "json"})
    output_dir: Path | None = None
    page_markers: bool = False
    chunks: ChunksConfig = field(default_factory=ChunksConfig)
    zvec: ZvecConfig = field(default_factory=ZvecConfig)
    json_include_page_bbox: bool = False


@dataclass
class RoutingConfig:
    language: str | None = None
    text_alpha_threshold: float = 0.30
    workers: int = 2
    extract_raster_photos: bool = True
    extract_vector_diagrams: bool = False
    #: Extract figures/illustrations from page rasters using PP-Structure Layout (rapid_layout).
    #: Especially enables figure extraction on scanned PDF pages and DJVU files.
    extract_layout_figures: bool = True
    layout_conf_thresh: float = 0.5
    # Size gate for raster sidecars: drop proven junk, keep doubtful content.
    # images_min_size — both sides below this (icons, thumbnails); 0 = off.
    # images_min_thin — thin side below this (separator rules); 0 = off.
    # Calibrated on the S3 corpus 2026-10-01 (150 px min_size, 8 px min_thin).
    #: Доля содержимого, при которой полностраничный растр (>= 80% страницы)
    #: сохраняется, а не отбрасывается как «фон страницы». 0 = прежнее
    #: поведение: отбрасывать всегда. Фотография на всю страницу от скана по
    #: площади неотличима, поэтому при включении страница измеряется по
    #: отклонению от собственного фона.
    images_full_page_min_ink: float = 0.15
    #: Минимальная доля площади страницы для векторного контура. Прежний
    #: абсолютный порог 500 pt² пропускал засечки осей гистограмм (0.05 = 5%).
    images_vector_min_share: float = 0.05
    images_min_size: int = 150
    images_min_thin: int = 8
    images_max_aspect_ratio: float = 4.0
    # Default rapidocr: PP-OCRv6 small det + PP-OCRv5 mobile rec is the
    # only combination that actually recognizes Cyrillic (validated in
    # TKT-OC-02; pdf_inspector_ocr's dictionary has zero Cyrillic tokens).
    ocr_fallback_engine: str = "rapidocr"
    # What to do with a page whose text layer exists but cannot be decoded
    # (subset font without /ToUnicode). "drop" (default) refuses to commit
    # the code soup AND spends no OCR on it — the page is reported in
    # metadata.unusable_text_pages and counted in report.pages_unusable.
    # "ocr" buys the text back with a real OCR pass, at real cost: one
    # page of rasterization + recognition per affected page.
    garbled_text_policy: str = "drop"


@dataclass
class StructureConfig:
    """Post-OCR structure pass knobs (IR 0.5, ADR-0005).

    ``table_engine``: which RapidAI TableStructureRec model recovers
    scanned tables — ``"lineless"`` (default; handles the corpus norm of
    mixed ruled-header/unruled-body tables) or ``"wired"`` (fully ruled
    tables only; 8 MB model vs 88 MB). ``heading_big_ratio`` /
    ``heading_small_ratio`` are line-height multiples of the page-median
    OCR box height: level 1 needs ``big``, level 2 needs ``small`` (scan
    headings stop at {1, 2} — the heuristic cannot honestly support 1–6).
    """

    table_engine: str = "lineless"
    heading_big_ratio: float = 1.8
    heading_small_ratio: float = 1.3


@dataclass
class RouterConfig:
    """Everything the pipeline needs.

    ``ocr_engines`` maps engine name -> params dict, 1:1 with the ``[ocr.*]``
    TOML sections. The engine actually used is the single
    ``routing.ocr_fallback_engine``; params of unselected engines are stored
    but ignored (keep keys for several engines, switch by changing one line).
    """

    ocr_engines: dict[str, dict[str, Any]] = field(default_factory=dict)
    log_level: str = "warning"
    renderers: RendererConfig = field(default_factory=RendererConfig)
    routing: RoutingConfig = field(default_factory=RoutingConfig)
    structure: StructureConfig = field(default_factory=StructureConfig)

    @classmethod
    def from_toml(cls, path: str | Path | None) -> "RouterConfig":
        """Load config from a TOML file; missing file → built-in defaults."""
        if path is None:
            return cls()
        p = Path(path)
        if not p.exists():
            return cls()
        import tomllib

        try:
            with p.open("rb") as fh:
                data = tomllib.load(fh)
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"malformed TOML in {p}: {exc}") from exc
        return cls.from_mapping(data)

    @classmethod
    def from_mapping(cls, data: dict[str, Any]) -> "RouterConfig":
        """Build a RouterConfig from a parsed TOML mapping (validated)."""
        _warn_unknown(data.keys(), _KNOWN_TOP_LEVEL, "top-level")

        router_section = _section(data, "router", _KNOWN_ROUTER_KEYS)
        log_level = str(router_section.get("log_level", "warning")).lower()
        if log_level not in _VALID_LOG_LEVELS:
            raise ConfigError(
                f'[router].log_level: unknown value "{log_level}" '
                f"(valid: {', '.join(_VALID_LOG_LEVELS)})"
            )

        engines: dict[str, dict[str, Any]] = {}
        ocr_section = data.get("ocr", {})
        if not isinstance(ocr_section, dict):
            raise ConfigError("[ocr] must be a table of engine sub-tables")
        for name, params in ocr_section.items():
            if not isinstance(params, dict):
                raise ConfigError(f"[ocr.{name}] must be a table")
            if name not in _KNOWN_OCR_ENGINES:
                logger.warning(
                    "unknown OCR engine section [ocr.%s] (known: %s); params "
                    "stored, but the engine cannot be selected",
                    name,
                    ", ".join(sorted(_KNOWN_OCR_ENGINES)),
                )
            else:
                missing = [
                    k for k in OCR_ENGINE_REQUIRED_KEYS.get(name, ()) if not params.get(k)
                ]
                if missing:
                    raise ConfigError(
                        f"[ocr.{name}] missing required key(s): {', '.join(missing)}"
                    )
            engines[name] = dict(params)

        renderers = _parse_renderers(data.get("renderers", {}))
        routing = _parse_routing(data.get("routing", {}))
        structure = _parse_structure(data.get("structure", {}))
        _validate_ocr_selection(engines, routing)
        return cls(
            ocr_engines=engines,
            log_level=log_level,
            renderers=renderers,
            routing=routing,
            structure=structure,
        )


def _validate_ocr_selection(
    engines: dict[str, dict[str, Any]], routing: RoutingConfig
) -> None:
    """Fail fast on the OCR selector: known name, configured section.

    Catches at load time what otherwise surfaces as ``OcrError`` on the
    first page that needs OCR. rapidocr is exempt from the section check —
    it has no required keys and works on built-in defaults.
    """
    engine = routing.ocr_fallback_engine
    if engine not in _KNOWN_OCR_ENGINES:
        raise ConfigError(
            f"[routing] unknown ocr_fallback_engine {engine!r}; "
            f"expected one of {sorted(_KNOWN_OCR_ENGINES)}"
        )
    if engine not in ("rapidocr", "none") and engine not in engines:
        required = ", ".join(OCR_ENGINE_REQUIRED_KEYS[engine])
        raise ConfigError(
            f"[routing] ocr_fallback_engine = {engine!r} but no [ocr.{engine}] "
            f"section; add one (required key(s): {required})"
        )
    if engine == "pdf_inspector_ocr":
        # pdf-inspector's Rust core dlopens these two files; a typo'd path
        # would otherwise surface as OcrError on the first OCR page. Unselected
        # sections are not path-checked (they are stored, not used).
        for key in ("pdfium_lib_path", "ort_dylib_path"):
            p = Path(str(engines[engine][key]))
            if not p.is_file():
                raise ConfigError(f"[ocr.pdf_inspector_ocr] {key} not found: {p}")


def _warn_unknown(present: Any, known: set[str], where: str) -> None:
    if isinstance(present, dict):
        present = present.keys()
    unknown = set(present or ()) - known
    for key in sorted(unknown):
        logger.warning("unknown %s key %r ignored (forward-compat)", where, key)


def _section(data: dict[str, Any], name: str, known_keys: set[str]) -> dict[str, Any]:
    sec = data.get(name, {})
    if not isinstance(sec, dict):
        raise ConfigError(f"[{name}] must be a table")
    _warn_unknown(sec, known_keys, f"[{name}]")
    return sec


def _parse_renderers(sec: Any) -> RendererConfig:
    if not isinstance(sec, dict):
        raise ConfigError("[renderers] must be a table")
    _warn_unknown(sec, _KNOWN_RENDERERS_KEYS, "[renderers]")

    cfg = RendererConfig()
    if "output_dir" in sec:
        cfg.output_dir = Path(str(sec["output_dir"]))
    if "page_markers" in sec:
        cfg.page_markers = bool(sec["page_markers"])

    chunks_sec = sec.get("chunks", {})
    if not isinstance(chunks_sec, dict):
        raise ConfigError("[renderers.chunks] must be a table")
    _warn_unknown(chunks_sec, _KNOWN_CHUNKS_KEYS, "[renderers.chunks]")
    if "max_tokens" in chunks_sec:
        cfg.chunks.max_tokens = int(chunks_sec["max_tokens"])
    if "overlap_tokens" in chunks_sec:
        cfg.chunks.overlap_tokens = int(chunks_sec["overlap_tokens"])
    if "summary" in chunks_sec:
        cfg.chunks.summary = str(chunks_sec["summary"])
    if cfg.chunks.summary not in _VALID_CHUNKS_SUMMARY:
        raise ConfigError(
            f'[renderers.chunks] unknown summary "{cfg.chunks.summary}" '
            f"(valid: {', '.join(_VALID_CHUNKS_SUMMARY)}; 'glm' is a "
            "reserved opt-in value, not implemented yet)"
        )
    if "embed_context" in chunks_sec:
        cfg.chunks.embed_context = bool(chunks_sec["embed_context"])

    json_sec = sec.get("json", {})
    if not isinstance(json_sec, dict):
        raise ConfigError("[renderers.json] must be a table")
    _warn_unknown(json_sec, _KNOWN_JSON_KEYS, "[renderers.json]")
    if "include_page_bbox" in json_sec:
        cfg.json_include_page_bbox = bool(json_sec["include_page_bbox"])

    zvec_sec = sec.get("zvec", {})
    if not isinstance(zvec_sec, dict):
        raise ConfigError("[renderers.zvec] must be a table")
    _warn_unknown(zvec_sec, _KNOWN_ZVEC_KEYS, "[renderers.zvec]")
    if "max_tokens" in zvec_sec:
        cfg.zvec.max_tokens = int(zvec_sec["max_tokens"])
    if "overlap_tokens" in zvec_sec:
        cfg.zvec.overlap_tokens = int(zvec_sec["overlap_tokens"])
    if "summary" in zvec_sec:
        cfg.zvec.summary = str(zvec_sec["summary"])
    if cfg.zvec.summary not in _VALID_CHUNKS_SUMMARY:
        raise ConfigError(
            f'[renderers.zvec] unknown summary "{cfg.zvec.summary}" '
            f"(valid: {', '.join(_VALID_CHUNKS_SUMMARY)})"
        )
    if "embed_context" in zvec_sec:
        cfg.zvec.embed_context = bool(zvec_sec["embed_context"])
    if "project_uid" in zvec_sec:
        cfg.zvec.project_uid = str(zvec_sec["project_uid"])
    if "doc_uid" in zvec_sec:
        cfg.zvec.doc_uid = str(zvec_sec["doc_uid"])

    return cfg


def _parse_routing(sec: Any) -> RoutingConfig:
    if not isinstance(sec, dict):
        raise ConfigError("[routing] must be a table")
    _warn_unknown(sec, _KNOWN_ROUTING_KEYS, "[routing]")

    cfg = RoutingConfig()
    if "language" in sec:
        cfg.language = str(sec["language"]) if sec["language"] is not None else None
    if "text_alpha_threshold" in sec:
        cfg.text_alpha_threshold = float(sec["text_alpha_threshold"])
    if "workers" in sec:
        cfg.workers = int(sec["workers"])
    if "extract_raster_photos" in sec:
        cfg.extract_raster_photos = bool(sec["extract_raster_photos"])
    if "extract_vector_diagrams" in sec:
        cfg.extract_vector_diagrams = bool(sec["extract_vector_diagrams"])
    if "extract_layout_figures" in sec:
        cfg.extract_layout_figures = bool(sec["extract_layout_figures"])
    if "layout_conf_thresh" in sec:
        cfg.layout_conf_thresh = float(sec["layout_conf_thresh"])
    if "images_full_page_min_ink" in sec:
        cfg.images_full_page_min_ink = float(sec["images_full_page_min_ink"])
    if "images_vector_min_share" in sec:
        cfg.images_vector_min_share = float(sec["images_vector_min_share"])
    if "images_min_size" in sec:
        cfg.images_min_size = int(sec["images_min_size"])
    if "images_min_thin" in sec:
        cfg.images_min_thin = int(sec["images_min_thin"])
    if "images_max_aspect_ratio" in sec:
        cfg.images_max_aspect_ratio = float(sec["images_max_aspect_ratio"])
    if "ocr_fallback_engine" in sec:
        _raw_engine = str(sec["ocr_fallback_engine"]).strip().lower()
        if _raw_engine in {"none", "off", "disabled", "no_ocr", "no-ocr", "false", "null"}:
            _raw_engine = "none"
        cfg.ocr_fallback_engine = _raw_engine
    # garbled_text_policy was added to RoutingConfig but never read here, so
    # the policy was unsettable from TOML (unknown keys only warn — silently
    # ignored). Register + parse it.
    if "garbled_text_policy" in sec:
        cfg.garbled_text_policy = str(sec["garbled_text_policy"])

    return cfg


def _parse_structure(sec: Any) -> StructureConfig:
    if not isinstance(sec, dict):
        raise ConfigError("[structure] must be a table")
    _warn_unknown(sec, _KNOWN_STRUCTURE_KEYS, "[structure]")

    cfg = StructureConfig()
    if "table_engine" in sec:
        cfg.table_engine = str(sec["table_engine"])
    if cfg.table_engine not in _VALID_TABLE_ENGINES:
        raise ConfigError(
            f'[structure] unknown table_engine "{cfg.table_engine}" '
            f"(valid: {', '.join(_VALID_TABLE_ENGINES)}; 'auto' awaits the "
            "table_cls wheel, ADR-0005 §7)"
        )
    if "heading_big_ratio" in sec:
        cfg.heading_big_ratio = float(sec["heading_big_ratio"])
    if "heading_small_ratio" in sec:
        cfg.heading_small_ratio = float(sec["heading_small_ratio"])
    if not 0 < cfg.heading_small_ratio <= cfg.heading_big_ratio:
        raise ConfigError(
            "[structure] heading thresholds must satisfy "
            "0 < heading_small_ratio <= heading_big_ratio"
        )
    return cfg
