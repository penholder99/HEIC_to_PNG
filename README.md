# HEIC to PNG

Provides separate workflows for fast HEIC-to-PNG conversion and maximum lossless PNG space savings. Each run records its results in a timestamped CSV log.

## Setup

```powershell
python -m pip install Pillow pillow-heif
```

Only the PNG optimization workflow needs OxiPNG. Install version 10 or newer on Windows with:

```powershell
winget install Shssoichiro.Oxipng
```

The optimizer automatically discovers the standard per-user Winget installation when `oxipng.exe` is not on `PATH`. You can still set `OXIPNG_PATH` or pass `--oxipng-path "C:\path\to\oxipng.exe"` to use a specific executable.

## Run

### Fast HEIC-to-PNG conversion

```powershell
python HEIC2PNG_main.py convert "C:\Photos"
```

This converts HEIC files only; it does not require OxiPNG and does not perform the slower PNG optimization pass. PNG files are written beside their source images. After a successful conversion, or when a current PNG already exists, the original HEIC is moved into `Converted HEIC` while preserving its relative directory structure.

### Maximum PNG space savings

```powershell
python HEIC2PNG_main.py optimize "C:\Photos"
```

This scans existing PNG files recursively and optimizes them with OxiPNG's maximum lossless preset and Zopfli compression. There is no per-file time limit, so it may take a long time for large collections. The `Converted HEIC` archive is excluded. Display-related metadata such as color profiles is retained, while safely removable metadata such as EXIF location and text is discarded. An optimized file replaces the existing PNG only when it is valid, visually equivalent, and smaller.

Both commands accept an optional directory. When it is omitted, the terminal prompts for the source directory and offers to reuse the last valid directory, stored under `%LOCALAPPDATA%\HEIC2PNG` on Windows. Running `python HEIC2PNG_main.py` with no subcommand first prompts you to choose either workflow.

Fully transparent pixels may have their invisible RGB values normalized by OxiPNG; visible pixels and transparency are preserved.

## Test

```powershell
python -m unittest -v
```

The archived basic implementation is retained for historical reference only and is not an active entry point.
