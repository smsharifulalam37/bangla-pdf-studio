# BanglaPDF Studio

Modern Windows desktop studio for reading, editing, OCR-converting, and listening to Bengali & English PDFs — with built-in PDF conversion and merge tools.

## Features
- **Automatic Bengali + English OCR (Tesseract):** Automatically detects scanned PDFs, *Microsoft Print to PDF* files, and damaged/legacy Bengali fonts, converting them in the background so you can read aloud and edit seamlessly.
- **Smooth Natural Read Aloud:** Uses Microsoft neural voices (`Nabanita` / `Pradeep` for Bengali, `Ava Multilingual` / `Andrew Multilingual` for English) with paragraph-level chunking and 2-chunk lookahead prefetch for fluid, non-robotic narration.
- **Bilingual PDF Editing:** Click any paragraph (including OCR-detected blocks) to edit Bengali and English text with proper HarfBuzz conjunct shaping, font size, color, and full undo history.
- **Built-in PDF Tools Suite:**
  - Word (`.docx` / `.doc`) → PDF
  - Merge PDFs (with drag-and-drop reordering)
  - Split / Extract Pages
  - Images → PDF
  - Compress PDF
  - Rotate / Delete Pages from the thumbnail sidebar

## Run
```
run.bat
```
Or from PowerShell:
```
.venv\Scripts\python.exe main.py [optional_file.pdf]
```

## Setup on a New PC
1. Install Tesseract OCR: `winget install UB-Mannheim.TesseractOCR`
2. Create venv and install Python packages:
   ```
   python -m venv .venv
   .venv\Scripts\python.exe -m pip install -r requirements.txt
   ```
3. Ensure `tessdata/ben.traineddata` and `tessdata/eng.traineddata` are present in `tessdata/`.
