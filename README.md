# BanglaPDF Studio v1.0

Modern Windows desktop studio for reading, editing, OCR-converting, searching, and listening to Bengali & English PDFs — with a complete built-in PDF utility suite.

## Features
- **Automatic Bengali + English OCR (Tesseract 5.4):** Detects scanned PDFs, *Microsoft Print to PDF* files, legacy Bijoy/SutonnyMJ fonts, and corrupted Unicode text, converting them in the background without freezing the UI. Includes **Save as Searchable PDF (Bake OCR)** so exported files work in Chrome, Adobe, and mobile apps.
- **Gapless Natural Neural Read Aloud:** Curated natural voices (**Nabanita / Pradeep** for Bangladeshi Bengali; **Ava / Andrew Multilingual** for US English; **Neerja Expressive / Prabhat** for Indian English) packed into UTF-8-safe continuous streams with:
  - Live paragraph highlight tracking & audio progress scrubber (`0:14 / 1:02`)
  - Instant 0 ms `⏮ Prev` / `Next ⏭` line skipping & right-click **Read from Here**
  - Continuous multi-page **Read All** (auto-OCRs upcoming scanned pages)
  - **Smart Skip** for running headers, footers, page numbers, and raw URLs
  - Live 0 ms speed control (`0.75x`–`2.0x`), persistent LRU audio disk cache, offline English fallback, and **Export Audio (MP3 Audiobook)**
- **Bilingual Bengali & English PDF Editing:** Click any paragraph (including OCR-detected blocks) to edit with proper HarfBuzz conjunct shaping (`Nirmala UI`), background-matched redaction, persistent Unicode sidecar, bounded Undo (`Ctrl+Z`), and atomic crash-safe saving.
- **Premium Multi-Tab Reader:** Multi-tab PDF workspace with drag-and-drop, `Ctrl+F` full-document Bengali/English search, **Original / Warm Sepia / Night Mode** eye-comfort themes, HiDPI crisp rendering, `Ctrl+Wheel` zoom, middle-drag panning, Bookmarks/Outline sidebar, and Recent Documents + last-page memory.
- **Built-in PDF Utility Suite (all non-blocking):**
  - Export Audio (`.mp3` Audiobook) & Export Extracted/OCR Text (`.txt`)
  - Save as Searchable PDF (Bake OCR) & PDF Pages to Images (`.png` / `.jpg`)
  - Word (`.docx` / `.doc`) → PDF (Microsoft Word COM / LibreOffice)
  - Merge PDFs (drag-and-drop reorder), Split / Extract Pages, Images → PDF (A4 fit), Compress PDF (Lossless / Balanced / Maximum)

## Quick Start
Double-click `run.bat`, or run from PowerShell:
```powershell
.venv\Scripts\python.exe main.py [file1.pdf file2.pdf ...]
```

## Setup on a New PC
1. Install Tesseract OCR:
   ```powershell
   winget install UB-Mannheim.TesseractOCR
   ```
2. Create virtual environment and install dependencies:
   ```powershell
   python -m venv .venv
   .venv\Scripts\python.exe -m pip install -r requirements.txt
   ```
3. Ensure `tessdata/ben.traineddata` and `tessdata/eng.traineddata` exist in `tessdata/`.

## Running Tests
```powershell
.venv\Scripts\python.exe -m unittest discover -s tests -v
```

## Troubleshooting
Crash logs are automatically saved to `%USERPROFILE%\.banglapdf_studio.log`, and persistent settings/recent files live in `%USERPROFILE%\.banglapdf_studio.json`.
