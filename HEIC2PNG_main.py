import csv
import os
import shutil
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from PIL import Image


try:
    import pillow_heif

    pillow_heif.register_heif_opener()
except ImportError:
    print("Error: 'pillow_heif' is required. Install it with: pip install pillow-heif")
    sys.exit(1)


CONVERTED_FOLDER_NAME = "Converted HEIC"
PROGRESS_INTERVAL = 5
CPU_COUNT = max(os.cpu_count() or 1, 1)
MAX_WORKERS = CPU_COUNT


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


def get_settings_path() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "HEIC2PNG" / "last_path.txt"
    return Path.home() / ".heic2png" / "last_path.txt"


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
                if image.mode not in ("RGB", "L", "RGBA"):
                    image = image.convert("RGB")
                image.save(png_path, "PNG", optimize=False, compress_level=1)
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


def summarize_results(results: list[ConversionResult]) -> tuple[Counter, float, float]:
    statistics = Counter()
    total_size = 0.0
    total_time = 0.0

    for result in results:
        if result.status.startswith("converted_"):
            statistics["converted"] += 1
        elif result.status == "skipped_png_current":
            statistics["skipped"] += 1
        elif result.status.startswith("error_"):
            statistics["errors"] += 1
        elif result.status == "ignored_not_heic":
            statistics["ignored"] += 1

        if result.file_ext == ".heic":
            total_size += result.file_size_mb
            total_time += result.processing_time_ms

    return statistics, total_size, total_time


def write_enhanced_log(
    results: list[ConversionResult],
    start_time: datetime,
    directory_path: Path,
    statistics: tuple[Counter, float, float],
) -> Path:
    timestamp = start_time.strftime("%Y%m%d_%H%M%S")
    log_path = directory_path / f"{timestamp}_HEIC2PNG_Enhanced_Log.csv"
    end_time = datetime.now()
    duration = end_time - start_time
    duration_seconds = max(duration.total_seconds(), 0.001)
    results.sort(key=lambda item: (item.status, item.file_name))

    with log_path.open("w", newline="", encoding="utf-8") as csv_file:
        writer = csv.writer(csv_file)
        writer.writerow([f"HEIC to PNG Conversion Log - Generated: {end_time.isoformat()}"])
        writer.writerow([f"Total Processing Time: {duration}"])
        writer.writerow([f"System: {CPU_COUNT} CPUs"])
        writer.writerow([f"Workers: {MAX_WORKERS}"])
        writer.writerow([])

        writer.writerow(["STATISTICS"])
        for category, count in statistics[0].items():
            writer.writerow([f"{category.replace('_', ' ').title()}: {count}"])
        writer.writerow([f"Total Data Processed: {statistics[1]:.2f} MB"])
        writer.writerow([f"Average Processing Speed: {(statistics[1] / duration_seconds):.2f} MB/s"])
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
                ]
            )
    return log_path


def main(directory_path: Path | None = None) -> int:
    try:
        directory_path = directory_path or prompt_for_directory()
    except (EOFError, KeyboardInterrupt):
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

    if total_heic_files:
        print("\nStarting conversion...")
        processed_count = 0
        processed_size = 0.0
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

                if processed_count % PROGRESS_INTERVAL == 0 or processed_count == total_heic_files:
                    elapsed = max(time.time() - start_time.timestamp(), 1)
                    progress = (processed_count / total_heic_files) * 100
                    print(
                        f"Progress: {processed_count:,}/{total_heic_files:,} ({progress:.1f}%) "
                        f"| Speed: {processed_size / elapsed:.1f} MB/s"
                    )
    else:
        print("No HEIC files found.")

    statistics = summarize_results(all_results)
    try:
        log_path = write_enhanced_log(all_results, start_time, directory_path, statistics)
    except OSError as error:
        print(f"Error writing conversion log: {error}")
        return 1

    duration = datetime.now() - start_time
    duration_seconds = max(duration.total_seconds(), 0.001)
    error_count = statistics[0].get("errors", 0)
    completion_message = "CONVERSION COMPLETED WITH ERRORS" if error_count else "CONVERSION COMPLETED SUCCESSFULLY"

    print(f"\n{'=' * 70}")
    print(completion_message)
    print(f"{'=' * 70}")
    print(f"Total duration: {duration}")
    print(f"Files processed: {total_heic_files:,}")
    print(f"Data processed: {statistics[1]:.2f} MB")
    print(f"Average speed: {statistics[1] / duration_seconds:.2f} MB/s")
    print(f"Log saved: {log_path}")
    print(f"HEIC files moved to: {converted_folder_path}")
    print("\nDetailed Statistics:")
    for category, count in statistics[0].items():
        print(f"  {category.replace('_', ' ').title()}: {count:,}")

    if total_heic_files:
        average_time = statistics[2] / total_heic_files
        print("\nPerformance Metrics:")
        print(f"  Average task time per file: {average_time:.1f}ms")
        print(f"  Files per second: {total_heic_files / duration_seconds:.1f}")

    print("Conversion completed. Check the log file for detailed results.")
    return 1 if error_count else 0


if __name__ == "__main__":
    sys.exit(main())
