# HEIC to PNG

Converts HEIC images under a selected directory to lossless PNG files and records the results in a timestamped CSV log.

## Setup

```powershell
python -m pip install Pillow pillow-heif
winget install Shssoichiro.Oxipng
```

OxiPNG 10 or newer must be available on `PATH`. If it is installed elsewhere, set
`OXIPNG_PATH` to the executable's path before running the converter.

## Run

```powershell
python HEIC2PNG_main.py
```

The terminal prompts for the source directory. After the first run, it offers to reuse the last valid directory, stored under `%LOCALAPPDATA%\HEIC2PNG` on Windows.

PNG files are written beside their source images. After a successful conversion, or when a current PNG already exists, the original HEIC is moved into `Converted HEIC` while preserving its relative directory structure.

After conversion, every PNG under the selected directory is optimized with OxiPNG's maximum lossless preset and Zopfli compression. The `Converted HEIC` archive is excluded. Display-related metadata such as color profiles is retained, while safely removable metadata such as EXIF location and text is discarded. An optimized file replaces the existing PNG only when it is valid, visually equivalent, and smaller. The CSV log reports per-file and total storage savings as well as conversion and optimization errors.

Optimization favors file size over speed and may take a long time for large photo collections. Fully transparent pixels may have their invisible RGB values normalized by OxiPNG; visible pixels and transparency are preserved.

## Test

```powershell
python -m unittest -v
```

The archived basic implementation is retained for historical reference only and is not an active entry point.
