# HEIC to PNG

Converts HEIC images under a selected directory to lossless PNG files and records the results in a timestamped CSV log.

## Setup

```powershell
python -m pip install Pillow pillow-heif
```

## Run

```powershell
python HEIC2PNG_main.py
```

The terminal prompts for the source directory. After the first run, it offers to reuse the last valid directory, stored under `%LOCALAPPDATA%\HEIC2PNG` on Windows.

PNG files are written beside their source images. After a successful conversion, or when a current PNG already exists, the original HEIC is moved into `Converted HEIC` while preserving its relative directory structure. A detailed CSV log is written in the selected source directory.

The archived basic implementation is retained for historical reference only and is not an active entry point.
