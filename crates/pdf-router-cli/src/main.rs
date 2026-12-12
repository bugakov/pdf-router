//! CLI binary for pdf-router.

use anyhow::{Context, Result};
use clap::{Parser, ValueEnum};
use pdf_router_core::{
    process_document_with_options, render_chunks, render_json, render_markdown, render_zvec,
    ChunksConfig, MockOcrEngine, OcrEngine, ProcessOptions, TesseractEngine, ZvecConfig,
};
use std::path::PathBuf;
use std::sync::Arc;

#[derive(Debug, Clone, Copy, ValueEnum)]
enum RenderTarget {
    Md,
    Json,
    Chunks,
    Zvec,
}

#[derive(Parser, Debug)]
#[command(
    name = "pdf-router",
    about = "Ultra-minimal, deterministic, deploy-anywhere document router",
    version
)]
struct Cli {
    /// Path to document (PDF, DOCX, XLSX, DOC, DJVU, HTML)
    #[arg(value_name = "FILE")]
    path: PathBuf,

    /// Output rendering target
    #[arg(short, long, value_enum, default_value_t = RenderTarget::Md)]
    render: RenderTarget,

    /// Show metadata summary only without rendering
    #[arg(long)]
    info: bool,

    /// Abort with error if any page fails processing
    #[arg(long)]
    strict: bool,

    /// OCR engine to invoke (e.g. tesseract, mock)
    #[arg(long)]
    ocr: Option<String>,

    /// DPI for page rasterization
    #[arg(long, default_value_t = 200)]
    ocr_dpi: u32,

    /// Languages for OCR engine (comma-separated, e.g. "eng" or "eng,rus")
    #[arg(long, default_value = "eng")]
    ocr_lang: String,

    /// Disable OCR entirely (born-digital / text-layer only). Scanned pages
    /// are left as the inspector produced them; no OCR engine is invoked.
    #[arg(long)]
    no_ocr: bool,

    /// Export extracted images to output directory
    #[arg(short = 'o', long = "out", value_name = "DIR")]
    out: Option<PathBuf>,

    /// Minimum dimension (both sides below this drops) for raster sidecars
    #[arg(long, default_value_t = 150)]
    images_min_size: usize,

    /// Minimum thin side dimension for raster sidecars
    #[arg(long, default_value_t = 8)]
    images_min_thin: usize,

    /// Maximum aspect ratio (max/min dimension) for raster sidecars (0 = off)
    #[arg(long, default_value_t = 4.0)]
    images_max_aspect_ratio: f64,
}

fn main() -> Result<()> {
    let args = Cli::parse();

    let ocr_engine: Option<Arc<dyn OcrEngine>> = if args.no_ocr {
        None
    } else {
        match args.ocr.as_deref() {
            None | Some("none") | Some("off") | Some("disabled") => None,
            Some("tesseract") => {
                let langs: Vec<String> = args
                    .ocr_lang
                    .split(',')
                    .map(|s| s.trim().to_string())
                    .filter(|s| !s.is_empty())
                    .collect();
                Some(Arc::new(TesseractEngine::new().with_languages(langs)))
            }
            Some("mock") => Some(Arc::new(MockOcrEngine::default())),
            Some(other) => anyhow::bail!("Unsupported OCR engine: {}", other),
        }
    };

    let options = ProcessOptions {
        strict: args.strict,
        ocr_engine,
        ocr_dpi: Some(args.ocr_dpi),
        output_dir: args.out,
        images_min_size: args.images_min_size,
        images_min_thin: args.images_min_thin,
        images_max_aspect_ratio: args.images_max_aspect_ratio,
        ..ProcessOptions::default()
    };

    let (ir, report) = process_document_with_options(&args.path, &options)
        .with_context(|| format!("Failed to process document: {}", args.path.display()))?;

    if args.info {
        println!("format:         {}", ir.metadata.source_format);
        println!("pdf_type:       {}", ir.metadata.pdf_type);
        println!("page_count:     {}", ir.metadata.page_count);
        println!("pages_native:   {}", report.pages_native);
        println!("pages_ocr:      {}", report.pages_ocr);
        println!("pages_failed:   {}", report.pages_failed);
        println!("images_dropped: {}", report.images_dropped);
        return Ok(());
    }

    match args.render {
        RenderTarget::Md => {
            let md = render_markdown(&ir);
            print!("{}", md);
            if !md.ends_with('\n') {
                println!();
            }
        }
        RenderTarget::Json => {
            let json = render_json(&ir)?;
            println!("{}", json);
        }
        RenderTarget::Chunks => {
            let chunks = render_chunks(&ir, &ChunksConfig::default());
            print!("{}", chunks);
        }
        RenderTarget::Zvec => {
            let zvec = render_zvec(&ir, &ZvecConfig::default());
            print!("{}", zvec);
        }
    }

    Ok(())
}
