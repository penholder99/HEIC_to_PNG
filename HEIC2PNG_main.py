import argparse
import csv
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from PIL import Image, ImageChops


try:
    import pillow_heif

    pillow_heif.register_heif_opener()
except ImportError:
    print("Error: 'pillow_heif' is required. Install it with: pip install pillow-heif")
    sys.exit(1)


CONVERTED_FOLDER_NAME = "Converted HEIC"
MAX_PROGRESS_LINES = 5
CPU_COUNT = max(os.cpu_count() or 1, 1)
MAX_WORKERS = CPU_COUNT
MIN_OXIPNG_VERSION = (10, 0, 0)
DEFAULT_OPTIMIZATION_PROFILE = "balanced"
DEFAULT_OPTIMIZATION_WORKERS = min(4, CPU_COUNT)
DEFAULT_FILE_TIMEOUT = 300
OPTIMIZATION_CACHE_VERSION = 1
OPTIMIZATION_PROFILES = {
    "fast": ("-o", "1"),
    "balanced": ("-o", "2"),
    "thorough": ("-o", "4"),
    "maximum": ("-o", "max", "--zopfli", "--fast"),
}


@dataclass
class ConversionResult:
    file_name: str
    png_file_name: str
    original_path: str
    file_ext: str
    status: str
    error_type: str = ""
    error_message: str = ""
    file_size_mb: float = 0.0
    processing_time_ms: float = 0.0
    heic_modified: str = ""
    png_created: str = ""
    original_size_bytes: int = 0
    optimized_size_bytes: int = 0
    bytes_saved: int = 0

    @property
    def savings_percent(self) -> float:
        if self.original_size_bytes <= 0:
            return 0.0
        return (self.bytes_saved / self.original_size_bytes) * 100


@dataclass
class RunStatistics:
    counts: Counter
    heic_size_mb: float = 0.0
    heic_processing_time_ms: float = 0.0
    png_original_bytes: int = 0
    png_final_bytes: int = 0
    png_bytes_saved: int = 0


class ProgressReporter:
    def __init__(self, stream=None, interactive: bool | None = None):
        self.stream = sys.stdout if stream is None else stream
        if interactive is None:
            try:
                interactive = self.stream.isatty()
            except (AttributeError, OSError):
                interactive = False
        self.interactive = interactive
        self.phase_label = ""
        self.total = 0
        self.line_budget = 0
        self.next_checkpoint = 1
        self.last_completed = -1
        self.active_line = False
        self.previous_length = 0

    def start_phase(self, label: str, total: int, line_budget: int) -> None:
        self.finish_phase()
        self.phase_label = label
        self.total = max(total, 0)
        self.line_budget = min(max(line_budget, 0), self.total)
        self.next_checkpoint = 1
        self.last_completed = -1

    def update(self, completed: int, detail: str = "") -> None:
        if self.total <= 0 or completed == self.last_completed:
            return

        completed = min(max(completed, 0), self.total)
        progress = (completed / self.total) * 100
        message = f"{self.phase_label}: {progress:.1f}% ({completed:,}/{self.total:,})"
        if detail:
            message += f" | {detail}"

        if self.interactive:
            padding = " " * max(self.previous_length - len(message), 0)
            self.stream.write(f"\r{message}{padding}")
            self.stream.flush()
            self.previous_length = len(message)
            self.active_line = True
            self.last_completed = completed
            return

        if self.line_budget <= 0 or self.next_checkpoint > self.line_budget:
            return
        threshold = (self.next_checkpoint * self.total + self.line_budget - 1) // self.line_budget
        if completed < threshold:
            return

        self.stream.write(f"{message}\n")
        self.stream.flush()
        self.last_completed = completed
        while self.next_checkpoint <= self.line_budget:
            threshold = (self.next_checkpoint * self.total + self.line_budget - 1) // self.line_budget
            if threshold > completed:
                break
            self.next_checkpoint += 1

    def finish_phase(self) -> None:
        if self.interactive and self.active_line:
            self.stream.write("\n")
            self.stream.flush()
        self.active_line = False
        self.previous_length = 0


def allocate_progress_line_budgets(has_conversion: bool, has_optimization: bool) -> tuple[int, int]:
    if has_conversion and has_optimization:
        return 2, 3
    if has_conversion:
        return MAX_PROGRESS_LINES, 0
    if has_optimization:
        return 0, MAX_PROGRESS_LINES
    return 0, 0


def get_oxipng_version(executable: str) -> tuple[int, int, int]:
    try:
        completed = subprocess.run(
            [executable, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError(f"Could not run OxiPNG: {error}") from error

    version_output = f"{completed.stdout}\n{completed.stderr}".strip()
    version_match = re.search(r"oxipng\s+(\d+)\.(\d+)(?:\.(\d+))?", version_output, re.IGNORECASE)
    if completed.returncode != 0 or not version_match:
        raise RuntimeError(f"Could not determine the OxiPNG version: {version_output or 'no output'}")
    return tuple(int(part or 0) for part in version_match.groups())


def find_winget_oxipng() -> list[str]:
    if os.name != "nt":
        return []

    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        return []

    packages_directory = Path(local_app_data) / "Microsoft" / "WinGet" / "Packages"
    return sorted(
        str(path.resolve())
        for path in packages_directory.glob("Shssoichiro.Oxipng_*/**/oxipng.exe")
        if path.is_file()
    )


def resolve_oxipng(requested_path: str | None = None) -> str:
    requested_path = requested_path or os.environ.get("OXIPNG_PATH")
    candidate = requested_path or "oxipng"
    executable = shutil.which(candidate)
    if executable is None and Path(candidate).is_file():
        executable = str(Path(candidate).resolve())
    if executable is not None:
        version = get_oxipng_version(executable)
        if version < MIN_OXIPNG_VERSION:
            found_version = ".".join(str(part) for part in version)
            raise RuntimeError(f"OxiPNG 10 or newer is required; found {found_version}.")
        return executable

    if requested_path is None:
        compatible_candidates: list[tuple[tuple[int, int, int], str]] = []
        outdated_versions: list[tuple[int, int, int]] = []
        discovery_error = None
        for winget_executable in find_winget_oxipng():
            try:
                version = get_oxipng_version(winget_executable)
            except RuntimeError as error:
                discovery_error = error
                continue
            if version >= MIN_OXIPNG_VERSION:
                compatible_candidates.append((version, winget_executable))
            else:
                outdated_versions.append(version)

        if compatible_candidates:
            return max(compatible_candidates)[1]
        if outdated_versions:
            found_version = ".".join(str(part) for part in max(outdated_versions))
            raise RuntimeError(f"OxiPNG 10 or newer is required; found {found_version}.")
        if discovery_error is not None:
            raise discovery_error

    raise RuntimeError(
        "OxiPNG 10 or newer is required. On Windows, install it with: "
        "winget install Shssoichiro.Oxipng"
    )


def get_settings_path() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "HEIC2PNG" / "last_path.txt"
    return Path.home() / ".heic2png" / "last_path.txt"


def get_optimization_cache_path() -> Path:
    return get_settings_path().with_name("optimization_cache_v1.json")


def load_optimization_cache(cache_path: Path) -> dict[str, dict]:
    try:
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
        if payload.get("version") != OPTIMIZATION_CACHE_VERSION or not isinstance(payload.get("entries"), dict):
            return {}
        return payload["entries"]
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def save_optimization_cache(cache_path: Path, entries: dict[str, dict]) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            prefix=f".{cache_path.stem}.",
            suffix=".tmp",
            dir=cache_path.parent,
            delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            json.dump({"version": OPTIMIZATION_CACHE_VERSION, "entries": entries}, temporary_file, indent=2)
            temporary_file.write("\n")
        os.replace(temporary_path, cache_path)
        temporary_path = None
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def optimization_cache_key(png_path: Path) -> str:
    return os.path.normcase(str(png_path.resolve()))


def optimization_signature(png_path: Path, profile: str, oxipng_version: tuple[int, int, int]) -> dict:
    file_stat = png_path.stat()
    return {
        "size": file_stat.st_size,
        "mtime_ns": file_stat.st_mtime_ns,
        "profile": profile,
        "oxipng_version": ".".join(str(part) for part in oxipng_version),
    }


def cached_optimization_result(
    png_path: Path, profile: str, oxipng_version: tuple[int, int, int], cache_entries: dict[str, dict]
) -> ConversionResult | None:
    try:
        signature = optimization_signature(png_path, profile, oxipng_version)
    except OSError:
        return None
    if cache_entries.get(optimization_cache_key(png_path)) != signature:
        return None
    size = signature["size"]
    return ConversionResult(
        png_path.name,
        png_path.name,
        str(png_path),
        ".png",
        "png_skipped_cached",
        file_size_mb=size / (1024 * 1024),
        original_size_bytes=size,
        optimized_size_bytes=size,
    )


def normalize_directory(raw_path: str) -> Path:
    cleaned_path = raw_path.strip().strip('"').strip("'")
    expanded_path = os.path.expandvars(cleaned_path)
    return Path(expanded_path).expanduser().resolve()


def load_last_directory(settings_path: Path) -> Path | None:
    try:
        stored_value = settings_path.read_text(encoding="utf-8")
        if not stored_value.strip():
            return None
        stored_path = normalize_directory(stored_value)
    except (OSError, ValueError):
        return None
    return stored_path if stored_path.is_dir() else None


def save_last_directory(directory_path: Path, settings_path: Path) -> None:
    try:
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(str(directory_path), encoding="utf-8")
    except OSError as error:
        print(f"Warning: could not save the last-used path: {error}")


def prompt_for_directory(settings_path: Path | None = None) -> Path:
    settings_path = settings_path or get_settings_path()
    last_directory = load_last_directory(settings_path)

    if last_directory:
        while True:
            response = input(f"Use the last folder '{last_directory}'? [Y/n]: ").strip().lower()
            if response in ("", "y", "yes"):
                return last_directory
            if response in ("n", "no"):
                break
            print("Please enter Y or N.")

    while True:
        raw_path = input("Enter the folder containing HEIC files: ")
        if not raw_path.strip():
            print("A folder path is required.")
            continue

        try:
            directory_path = normalize_directory(raw_path)
        except (OSError, ValueError) as error:
            print(f"Invalid folder path: {error}")
            continue

        if not directory_path.is_dir():
            print(f"Folder not found: {directory_path}")
            continue

        save_last_directory(directory_path, settings_path)
        return directory_path


def get_file_info(file_path: Path) -> tuple[float, str]:
    try:
        stat = file_path.stat()
        return stat.st_size / (1024 * 1024), datetime.fromtimestamp(stat.st_mtime).isoformat()
    except (OSError, FileNotFoundError):
        return 0.0, ""


def get_unique_filename(base_path: Path, extension: str) -> Path:
    new_path = base_path.with_suffix(extension)
    if not new_path.exists():
        return new_path

    timestamp = int(time.time() * 1000) % 100000
    for counter in range(1, 101):
        suffix = f"_{timestamp}_{counter}"
        new_path = base_path.with_name(f"{base_path.stem}{suffix}{extension}")
        if not new_path.exists():
            return new_path

    counter = 1
    while True:
        new_path = base_path.with_name(f"{base_path.stem}_{counter:03d}{extension}")
        if not new_path.exists():
            return new_path
        counter += 1


def should_convert_png(heic_path: Path, png_path: Path) -> tuple[bool, str]:
    if not png_path.exists():
        return True, "no_png_exists"

    try:
        heic_stat = heic_path.stat()
        png_stat = png_path.stat()
        if heic_stat.st_mtime > png_stat.st_mtime:
            return True, "heic_newer"
        if png_stat.st_size < 1024:
            return True, "png_too_small"
        return False, "png_current"
    except (OSError, FileNotFoundError):
        return True, "stat_error"


def convert_heic(
    file_entry: tuple[str, Path, Path],
    directory_path: Path,
    converted_folder_path: Path,
) -> ConversionResult:
    file_name, file_path, root = file_entry
    start_time = time.perf_counter()
    result = ConversionResult(file_name, "", str(file_path), ".heic", "")

    try:
        result.file_size_mb, result.heic_modified = get_file_info(file_path)
        png_path = file_path.with_suffix(".png")
        should_convert, reason = should_convert_png(file_path, png_path)

        if not should_convert and reason == "png_current":
            result.status = "skipped_png_current"
            result.png_file_name = png_path.name
        else:
            if png_path.exists() and reason == "heic_newer":
                png_path = get_unique_filename(file_path.with_suffix(""), ".png")
                result.status = "converted_new_version"
            elif reason == "png_too_small":
                result.status = "converted_replaced_small"
            else:
                result.status = "converted_new"

            with Image.open(file_path) as image:
                icc_profile = image.info.get("icc_profile")
                if image.mode not in ("RGB", "L", "RGBA"):
                    image = image.convert("RGB")
                save_options = {"optimize": True, "compress_level": 9}
                if icc_profile:
                    save_options["icc_profile"] = icc_profile
                image.save(png_path, "PNG", **save_options)
                result.png_file_name = png_path.name
                result.png_created = datetime.now().isoformat()

        relative_path = root.relative_to(directory_path)
        destination_folder = converted_folder_path / relative_path
        destination_folder.mkdir(parents=True, exist_ok=True)
        new_heic_path = destination_folder / file_path.name
        if new_heic_path.exists():
            new_heic_path = get_unique_filename(destination_folder / file_path.stem, ".heic")
        shutil.move(str(file_path), str(new_heic_path))

    except Exception as error:
        result.error_type = type(error).__name__
        result.error_message = str(error)
        result.status = f"error_{type(error).__name__.lower()}"

    result.processing_time_ms = (time.perf_counter() - start_time) * 1000
    return result


def scan_directory(directory_path: Path) -> tuple[int, list[tuple[str, Path, Path]], list[ConversionResult]]:
    png_count = 0
    heic_files = []
    ignored_results = []
    print("Scanning directory structure...")
    start_time = time.perf_counter()

    for root_string, directories, files in os.walk(directory_path):
        directories[:] = [name for name in directories if name != CONVERTED_FOLDER_NAME]
        root_path = Path(root_string)
        for file_name in files:
            file_path = root_path / file_name
            file_extension = file_path.suffix.lower()
            if file_extension == ".png":
                png_count += 1
            elif file_extension == ".heic":
                heic_files.append((file_name, file_path, root_path))
            else:
                ignored_results.append(
                    ConversionResult(file_name, "", str(file_path), file_extension, "ignored_not_heic")
                )

    print(f"Directory scan completed in {time.perf_counter() - start_time:.2f} seconds")
    return png_count, heic_files, ignored_results


def scan_png_files(directory_path: Path) -> list[Path]:
    png_files = []
    for root_string, directories, files in os.walk(directory_path):
        directories[:] = [name for name in directories if name != CONVERTED_FOLDER_NAME]
        root_path = Path(root_string)
        png_files.extend(root_path / file_name for file_name in files if Path(file_name).suffix.lower() == ".png")
    return png_files


def images_visually_equal(first_path: Path, second_path: Path) -> bool:
    with Image.open(first_path) as first_image, Image.open(second_path) as second_image:
        if first_image.size != second_image.size:
            return False
        first_rgba = first_image.convert("RGBA")
        second_rgba = second_image.convert("RGBA")
        first_alpha = first_rgba.getchannel("A")
        second_alpha = second_rgba.getchannel("A")
        if ImageChops.difference(first_alpha, second_alpha).getbbox() is not None:
            return False

        visible_mask = first_alpha.point(lambda alpha: 255 if alpha else 0)
        rgb_difference = ImageChops.difference(first_rgba.convert("RGB"), second_rgba.convert("RGB"))
        visible_difference = Image.composite(
            rgb_difference,
            Image.new("RGB", first_image.size, 0),
            visible_mask,
        )
        return visible_difference.getbbox() is None


def optimize_png(
    png_path: Path,
    oxipng_path: str,
    profile: str = DEFAULT_OPTIMIZATION_PROFILE,
    oxipng_threads: int = 1,
    file_timeout: int = DEFAULT_FILE_TIMEOUT,
) -> ConversionResult:
    start_time = time.perf_counter()
    result = ConversionResult(png_path.name, png_path.name, str(png_path), ".png", "")
    temporary_path: Path | None = None

    try:
        original_stat = png_path.stat()
        result.file_size_mb = original_stat.st_size / (1024 * 1024)
        result.original_size_bytes = original_stat.st_size

        temporary_file = tempfile.NamedTemporaryFile(
            prefix=f".{png_path.stem}.", suffix=".oxipng.png", dir=png_path.parent, delete=False
        )
        temporary_path = Path(temporary_file.name)
        temporary_file.close()
        temporary_path.unlink()

        completed = subprocess.run(
            [
                oxipng_path,
                *OPTIMIZATION_PROFILES[profile],
                "--threads",
                str(max(oxipng_threads, 1)),
                "--strip",
                "safe",
                "--alpha",
                "--quiet",
                "--out",
                str(temporary_path),
                str(png_path),
            ],
            capture_output=True,
            text=True,
            timeout=file_timeout or None,
            check=False,
        )
        if completed.returncode != 0:
            message = completed.stderr.strip() or completed.stdout.strip() or "OxiPNG failed without an error message"
            raise RuntimeError(message)
        if not temporary_path.is_file():
            result.status = "png_unchanged"
            result.optimized_size_bytes = result.original_size_bytes
            return result

        candidate_size = temporary_path.stat().st_size
        result.optimized_size_bytes = candidate_size
        with Image.open(temporary_path) as candidate_image:
            candidate_image.verify()
        if not images_visually_equal(png_path, temporary_path):
            raise RuntimeError("Optimized PNG did not preserve visible pixel data")

        if candidate_size < result.original_size_bytes:
            shutil.copystat(png_path, temporary_path)
            os.replace(temporary_path, png_path)
            temporary_path = None
            result.status = "png_optimized"
            result.bytes_saved = result.original_size_bytes - candidate_size
        else:
            result.status = "png_unchanged"
            result.optimized_size_bytes = result.original_size_bytes
    except Exception as error:
        result.error_type = type(error).__name__
        result.error_message = str(error)
        result.status = f"error_png_{type(error).__name__.lower()}"
        result.optimized_size_bytes = result.original_size_bytes
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass
        result.processing_time_ms = (time.perf_counter() - start_time) * 1000
    return result


def summarize_results(results: list[ConversionResult]) -> RunStatistics:
    statistics = Counter()
    summary = RunStatistics(statistics)

    for result in results:
        if result.status == "png_optimized":
            statistics["png_optimized"] += 1
        elif result.status == "png_unchanged":
            statistics["png_unchanged"] += 1
        elif result.status == "png_skipped_cached":
            statistics["png_skipped_cached"] += 1
        elif result.status.startswith("error_png_"):
            statistics["png_errors"] += 1
            statistics["errors"] += 1
        elif result.status.startswith("converted_"):
            statistics["converted"] += 1
        elif result.status == "skipped_png_current":
            statistics["skipped"] += 1
        elif result.status.startswith("error_"):
            statistics["errors"] += 1
        elif result.status == "ignored_not_heic":
            statistics["ignored"] += 1

        if result.file_ext == ".heic":
            summary.heic_size_mb += result.file_size_mb
            summary.heic_processing_time_ms += result.processing_time_ms
        elif result.file_ext == ".png":
            summary.png_original_bytes += result.original_size_bytes
            summary.png_final_bytes += result.optimized_size_bytes or result.original_size_bytes
            summary.png_bytes_saved += result.bytes_saved

    return summary


def write_enhanced_log(
    results: list[ConversionResult],
    start_time: datetime,
    directory_path: Path,
    statistics: RunStatistics,
    workflow: str = "conversion",
    workers: int = MAX_WORKERS,
    run_metadata: dict[str, str | int] | None = None,
) -> Path:
    timestamp = start_time.strftime("%Y%m%d_%H%M%S")
    log_path = directory_path / f"{timestamp}_HEIC2PNG_{workflow.title()}_Log.csv"
    end_time = datetime.now()
    duration = end_time - start_time
    duration_seconds = max(duration.total_seconds(), 0.001)
    results.sort(key=lambda item: (item.status, item.file_name))

    with log_path.open("w", newline="", encoding="utf-8") as csv_file:
        writer = csv.writer(csv_file)
        writer.writerow([f"HEIC2PNG {workflow.title()} Log - Generated: {end_time.isoformat()}"])
        writer.writerow([f"Total Processing Time: {duration}"])
        writer.writerow([f"System: {CPU_COUNT} CPUs"])
        writer.writerow([f"Workers: {workers}"])
        for label, value in (run_metadata or {}).items():
            writer.writerow([f"{label}: {value}"])
        writer.writerow([])

        writer.writerow(["STATISTICS"])
        for category, count in statistics.counts.items():
            writer.writerow([f"{category.replace('_', ' ').title()}: {count}"])
        writer.writerow([f"Total HEIC Data Processed: {statistics.heic_size_mb:.2f} MB"])
        writer.writerow([f"Average HEIC Processing Speed: {(statistics.heic_size_mb / duration_seconds):.2f} MB/s"])
        writer.writerow([f"PNG Original Size: {statistics.png_original_bytes / (1024 * 1024):.2f} MB"])
        writer.writerow([f"PNG Final Size: {statistics.png_final_bytes / (1024 * 1024):.2f} MB"])
        writer.writerow([f"PNG Space Saved: {statistics.png_bytes_saved / (1024 * 1024):.2f} MB"])
        writer.writerow([])

        writer.writerow(
            [
                "File Name",
                "PNG File Name",
                "Original Path",
                "File Extension",
                "Status",
                "Error Type",
                "Error Message",
                "File Size (MB)",
                "Processing Time (ms)",
                "HEIC Modified",
                "PNG Created",
                "Original Size (Bytes)",
                "Optimized Size (Bytes)",
                "Bytes Saved",
                "Savings (%)",
            ]
        )
        for result in results:
            writer.writerow(
                [
                    result.file_name,
                    result.png_file_name,
                    result.original_path,
                    result.file_ext,
                    result.status,
                    result.error_type,
                    result.error_message,
                    f"{result.file_size_mb:.2f}",
                    f"{result.processing_time_ms:.1f}",
                    result.heic_modified,
                    result.png_created,
                    result.original_size_bytes,
                    result.optimized_size_bytes,
                    result.bytes_saved,
                    f"{result.savings_percent:.2f}",
                ]
            )
    return log_path


def resolve_directory(directory_path: Path | str | None = None) -> Path:
    if directory_path is None:
        return prompt_for_directory()
    resolved_path = normalize_directory(str(directory_path))
    if not resolved_path.is_dir():
        raise ValueError(f"Folder not found: {resolved_path}")
    return resolved_path


def run_conversion(directory_path: Path | str | None = None) -> int:
    try:
        directory_path = resolve_directory(directory_path)
    except (EOFError, KeyboardInterrupt, ValueError) as error:
        if str(error):
            print(f"Error: {error}")
        print("\nConversion cancelled.")
        return 1

    start_time = datetime.now()
    converted_folder_path = directory_path / CONVERTED_FOLDER_NAME
    print("Starting HEIC to PNG Converter")
    print(f"Started: {start_time.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"Root directory: {directory_path}")
    print(f"Workers: {MAX_WORKERS}")
    print(f"Converted files destination: {converted_folder_path}")

    try:
        converted_folder_path.mkdir(exist_ok=True)
        png_count, heic_files, all_results = scan_directory(directory_path)
    except OSError as error:
        print(f"Error preparing the source directory: {error}")
        return 1

    total_heic_files = len(heic_files)
    print("\nScan Results:")
    print(f"HEIC files found: {total_heic_files:,}")
    print(f"Existing PNG files: {png_count:,}")
    conversion_line_budget, _ = allocate_progress_line_budgets(bool(total_heic_files), False)
    progress_reporter = ProgressReporter()

    if total_heic_files:
        print("\nStarting conversion...")
        processed_count = 0
        processed_size = 0.0
        progress_reporter.start_phase("Converting", total_heic_files, conversion_line_budget)
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
            futures = {
                executor.submit(convert_heic, file_entry, directory_path, converted_folder_path): file_entry
                for file_entry in heic_files
            }
            for future in as_completed(futures):
                try:
                    result = future.result()
                except Exception as error:
                    file_name, file_path, _ = futures[future]
                    result = ConversionResult(
                        file_name,
                        "",
                        str(file_path),
                        ".heic",
                        f"error_{type(error).__name__.lower()}",
                        type(error).__name__,
                        str(error),
                    )
                all_results.append(result)
                processed_count += 1
                processed_size += result.file_size_mb
                elapsed = max(time.time() - start_time.timestamp(), 1)
                progress_reporter.update(
                    processed_count,
                    f"Speed: {processed_size / elapsed:.1f} MB/s",
                )
        progress_reporter.finish_phase()
    else:
        print("No HEIC files found.")

    statistics = summarize_results(all_results)
    try:
        log_path = write_enhanced_log(all_results, start_time, directory_path, statistics, "conversion")
    except OSError as error:
        print(f"Error writing conversion log: {error}")
        return 1

    duration = datetime.now() - start_time
    duration_seconds = max(duration.total_seconds(), 0.001)
    error_count = statistics.counts.get("errors", 0)
    completion_message = "CONVERSION COMPLETED WITH ERRORS" if error_count else "CONVERSION COMPLETED SUCCESSFULLY"

    print(f"\n{'=' * 70}")
    print(completion_message)
    print(f"{'=' * 70}")
    print(f"Total duration: {duration}")
    print(f"Files processed: {total_heic_files:,}")
    print(f"HEIC data processed: {statistics.heic_size_mb:.2f} MB")
    print(f"Average HEIC speed: {statistics.heic_size_mb / duration_seconds:.2f} MB/s")
    print(f"Log saved: {log_path}")
    print(f"HEIC files moved to: {converted_folder_path}")
    print("\nDetailed Statistics:")
    for category, count in statistics.counts.items():
        print(f"  {category.replace('_', ' ').title()}: {count:,}")

    if total_heic_files:
        average_time = statistics.heic_processing_time_ms / total_heic_files
        print("\nPerformance Metrics:")
        print(f"  Average task time per file: {average_time:.1f}ms")
        print(f"  Files per second: {total_heic_files / duration_seconds:.1f}")

    print("Conversion completed. Check the log file for detailed results.")
    return 1 if error_count else 0


def run_optimization(
    directory_path: Path | str | None = None,
    oxipng_path: str | None = None,
    profile: str = DEFAULT_OPTIMIZATION_PROFILE,
    workers: int | None = None,
    file_timeout: int = DEFAULT_FILE_TIMEOUT,
    force: bool = False,
) -> int:
    if profile not in OPTIMIZATION_PROFILES:
        print(f"Error: Unknown optimization profile: {profile}")
        return 1
    if workers is not None and workers < 1:
        print("Error: Workers must be at least 1.")
        return 1
    if file_timeout < 0:
        print("Error: File timeout cannot be negative.")
        return 1

    try:
        directory_path = resolve_directory(directory_path)
    except (EOFError, KeyboardInterrupt, ValueError) as error:
        if str(error):
            print(f"Error: {error}")
        print("\nOptimization cancelled.")
        return 1

    try:
        oxipng_path = resolve_oxipng(oxipng_path)
        oxipng_version = get_oxipng_version(oxipng_path)
    except RuntimeError as error:
        print(f"Error: {error}")
        return 1

    start_time = datetime.now()
    print("Starting PNG Space-Saving Optimizer")
    print(f"Started: {start_time.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"Root directory: {directory_path}")
    print(f"PNG optimizer: {oxipng_path}")
    effective_workers = min(workers or DEFAULT_OPTIMIZATION_WORKERS, CPU_COUNT)
    oxipng_threads = max(1, CPU_COUNT // effective_workers)
    print(f"Optimization profile: {profile}")
    print(f"Workers: {effective_workers} ({oxipng_threads} OxiPNG thread(s) each)")
    print(f"Per-file timeout: {file_timeout or 'disabled'}{' seconds' if file_timeout else ''}")
    if profile == "maximum":
        print("Warning: Maximum mode uses Zopfli and may still take an extreme amount of time.")

    try:
        png_files = scan_png_files(directory_path)
    except OSError as error:
        print(f"Error scanning the source directory: {error}")
        return 1

    cache_path = get_optimization_cache_path()
    cache_entries = load_optimization_cache(cache_path)
    all_results = []
    pending_pngs = []
    if force:
        pending_pngs = png_files
    else:
        for png_path in png_files:
            cached_result = cached_optimization_result(png_path, profile, oxipng_version, cache_entries)
            if cached_result is None:
                pending_pngs.append(png_path)
            else:
                all_results.append(cached_result)

    cached_count = len(all_results)
    print(
        f"\nStarting {profile} lossless optimization of {len(pending_pngs):,} PNG file(s)"
        f" ({cached_count:,} unchanged file(s) skipped)..."
    )
    _, optimization_line_budget = allocate_progress_line_budgets(False, bool(png_files))
    progress_reporter = ProgressReporter()
    progress_reporter.start_phase("Optimizing PNGs", len(png_files), optimization_line_budget)
    png_bytes_saved = 0
    completed_count = cached_count
    optimization_started = time.perf_counter()
    if cached_count:
        progress_reporter.update(cached_count, f"Cached: {cached_count:,} | Space saved: 0.00 MB")

    cache_updates = 0
    executor = ThreadPoolExecutor(max_workers=effective_workers)
    futures = {
        executor.submit(optimize_png, png_path, oxipng_path, profile, oxipng_threads, file_timeout): png_path
        for png_path in pending_pngs
    }
    try:
        for future in as_completed(futures):
            png_path = futures[future]
            try:
                optimization_result = future.result()
            except Exception as error:
                optimization_result = ConversionResult(
                    png_path.name,
                    png_path.name,
                    str(png_path),
                    ".png",
                    f"error_png_{type(error).__name__.lower()}",
                    type(error).__name__,
                    str(error),
                )
            all_results.append(optimization_result)
            png_bytes_saved += optimization_result.bytes_saved
            completed_count += 1

            cache_key = optimization_cache_key(png_path)
            if optimization_result.status in ("png_optimized", "png_unchanged"):
                try:
                    cache_entries[cache_key] = optimization_signature(png_path, profile, oxipng_version)
                except OSError:
                    cache_entries.pop(cache_key, None)
            else:
                cache_entries.pop(cache_key, None)
            cache_updates += 1
            if cache_updates >= 10:
                try:
                    save_optimization_cache(cache_path, cache_entries)
                except OSError as error:
                    print(f"\nWarning: Could not update optimization cache: {error}")
                cache_updates = 0

            elapsed = max(time.perf_counter() - optimization_started, 0.001)
            rate = max(completed_count - cached_count, 0) / elapsed
            remaining = len(png_files) - completed_count
            eta_seconds = int(remaining / rate) if rate else 0
            eta = str(timedelta(seconds=eta_seconds)) if rate else "calculating"
            progress_reporter.update(
                completed_count,
                f"Rate: {rate * 60:.1f}/min | ETA: {eta} | Space saved: {png_bytes_saved / (1024 * 1024):.2f} MB",
            )
    except KeyboardInterrupt:
        for future in futures:
            future.cancel()
        print("\nOptimization cancelled; waiting for active files to stop safely...")
        return_code = 1
    else:
        return_code = None
    finally:
        executor.shutdown(wait=True, cancel_futures=True)
        try:
            save_optimization_cache(cache_path, cache_entries)
        except OSError as error:
            print(f"\nWarning: Could not update optimization cache: {error}")
    progress_reporter.finish_phase()

    if return_code is not None:
        return return_code

    statistics = summarize_results(all_results)
    try:
        log_path = write_enhanced_log(
            all_results,
            start_time,
            directory_path,
            statistics,
            "optimization",
            effective_workers,
            {
                "Optimization Profile": profile,
                "OxiPNG Threads Per Worker": oxipng_threads,
                "Per-File Timeout Seconds": file_timeout or "disabled",
                "Cache Bypassed": force,
            },
        )
    except OSError as error:
        print(f"Error writing optimization log: {error}")
        return 1

    duration = datetime.now() - start_time
    error_count = statistics.counts.get("errors", 0)
    completion_message = "OPTIMIZATION COMPLETED WITH ERRORS" if error_count else "OPTIMIZATION COMPLETED SUCCESSFULLY"
    print(f"\n{'=' * 70}\n{completion_message}\n{'=' * 70}")
    print(f"Total duration: {duration}")
    print(f"PNGs examined: {len(png_files):,}")
    print(f"PNGs skipped from cache: {cached_count:,}")
    print(f"PNG original size: {statistics.png_original_bytes / (1024 * 1024):.2f} MB")
    print(f"PNG final size: {statistics.png_final_bytes / (1024 * 1024):.2f} MB")
    print(f"PNG space saved: {statistics.png_bytes_saved / (1024 * 1024):.2f} MB")
    savings_percent = (statistics.png_bytes_saved / statistics.png_original_bytes) * 100 if statistics.png_original_bytes else 0
    print(f"PNG savings: {savings_percent:.2f}%")
    print(f"Log saved: {log_path}")
    return 1 if error_count else 0


def prompt_for_workflow() -> str:
    while True:
        response = input("Choose workflow: [C]onvert HEIC or [O]ptimize PNGs: ").strip().lower()
        if response in ("c", "convert"):
            return "convert"
        if response in ("o", "optimize"):
            return "optimize"
        print("Please enter C or O.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Convert HEIC files or optimize PNG files.")
    subparsers = parser.add_subparsers(dest="workflow")
    convert_parser = subparsers.add_parser("convert", help="Convert HEIC files to PNG without PNG optimization.")
    convert_parser.add_argument("directory", nargs="?", help="Directory to scan recursively.")
    optimize_parser = subparsers.add_parser("optimize", help="Losslessly optimize PNG files for minimum size.")
    optimize_parser.add_argument("directory", nargs="?", help="Directory to scan recursively.")
    optimize_parser.add_argument("--oxipng-path", help="Path to the OxiPNG executable.")
    optimize_parser.add_argument(
        "--optimization-profile",
        choices=tuple(OPTIMIZATION_PROFILES),
        default=DEFAULT_OPTIMIZATION_PROFILE,
        help="Compression effort (default: balanced).",
    )
    optimize_parser.add_argument("--workers", type=int, help="Concurrent PNG jobs (default: up to 4).")
    optimize_parser.add_argument(
        "--file-timeout",
        type=int,
        default=DEFAULT_FILE_TIMEOUT,
        help="Hard per-file timeout in seconds; use 0 to disable (default: 300).",
    )
    optimize_parser.add_argument("--force", action="store_true", help="Reprocess files already present in the cache.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    workflow = args.workflow
    if workflow is None:
        try:
            workflow = prompt_for_workflow()
        except (EOFError, KeyboardInterrupt):
            print("\nOperation cancelled.")
            return 1
        directory_path = None
    else:
        directory_path = args.directory

    if workflow == "convert":
        return run_conversion(directory_path)
    if args.workflow:
        return run_optimization(
            directory_path,
            args.oxipng_path,
            args.optimization_profile,
            args.workers,
            args.file_timeout,
            args.force,
        )
    return run_optimization(directory_path)


if __name__ == "__main__":
    sys.exit(main())
