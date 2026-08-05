# HEIC to PNG

Provides separate workflows for fast HEIC-to-PNG conversion and practical lossless PNG space savings. Each run records its results in a timestamped CSV log.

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

### Lossless PNG space savings

```powershell
python HEIC2PNG_main.py optimize "C:\Photos"
```

This scans existing PNG files recursively and uses OxiPNG's balanced level 2 preset by default. Up to four files are processed concurrently, with OxiPNG threads divided across the workers so the configured total does not exceed the computer's logical CPU count. Each file has a five-minute hard timeout. The `Converted HEIC` archive is excluded.

Display-related metadata such as color profiles is retained, while safely removable metadata such as EXIF location and text is discarded. An optimized file replaces the existing PNG only when it is valid, visibly equivalent, and smaller. Source timestamps are preserved.

Successful results are cached under `%LOCALAPPDATA%\HEIC2PNG` on Windows. Later runs skip files whose path, size, modification time, optimization profile, and OxiPNG version have not changed. Use `--force` to recheck every PNG.

Choose a different effort level or resource limit when needed:

```powershell
# Less compression work
python HEIC2PNG_main.py optimize "C:\Photos" --optimization-profile fast

# More compression work without Zopfli
python HEIC2PNG_main.py optimize "C:\Photos" --optimization-profile thorough

# Explicit archival mode; this can still be extremely slow
python HEIC2PNG_main.py optimize "C:\Photos" --optimization-profile maximum

# Limit concurrency and use a 60-second hard timeout per file
python HEIC2PNG_main.py optimize "C:\Photos" --workers 2 --file-timeout 60
```

Available profiles are `fast` (level 1), `balanced` (level 2), `thorough` (level 4), and `maximum` (maximum level with Zopfli and OxiPNG's recommended fast filter selection). Use `--file-timeout 0` to disable the timeout.

Photographic PNGs are intrinsically large compared with HEIC, JPEG, or WebP. Lossless optimization can recover some space but will not make PNG storage comparable with those formats.

Both commands accept an optional directory. When it is omitted, the terminal prompts for the source directory and offers to reuse the last valid directory, stored under `%LOCALAPPDATA%\HEIC2PNG` on Windows. Running `python HEIC2PNG_main.py` with no subcommand first prompts you to choose either workflow.

Fully transparent pixels may have their invisible RGB values normalized by OxiPNG; visible pixels and transparency are preserved.

## Test

```powershell
python -m unittest -v
```

The archived basic implementation is retained for historical reference only and is not an active entry point.
