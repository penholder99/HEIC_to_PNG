import os
import sys
import csv
import shutil
import time
from datetime import datetime
from pathlib import Path
from PIL import Image
from concurrent.futures import ThreadPoolExecutor, as_completed
import threading
from queue import Queue
from dataclasses import dataclass
from collections import Counter
import psutil

# Try to register HEIF opener
try:
    import pillow_heif
    pillow_heif.register_heif_opener()
except ImportError:
    print("Error: 'pillow_heif' is required to open HEIC images. Please install it via pip.")
    sys.exit(1)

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

class FileStats:
    def __init__(self):
        self._lock = threading.Lock()
        self._stats = Counter()
        self._total_size = 0.0
        self._total_time = 0.0

    def increment(self, category: str, size: float = 0.0, time_ms: float = 0.0):
        with self._lock:
            self._stats[category] += 1
            self._total_size += size
            self._total_time += time_ms

    def get_stats(self):
        with self._lock:
            return dict(self._stats), self._total_size, self._total_time

CPU_COUNT = os.cpu_count()
MEMORY_GB = psutil.virtual_memory().total / (1024 ** 3)

if MEMORY_GB >= 16:
    MAX_IO_WORKERS = min(CPU_COUNT * 2, 16)
    MAX_CPU_WORKERS = CPU_COUNT - 1
elif MEMORY_GB >= 8:
    MAX_IO_WORKERS = min(CPU_COUNT, 8)
    MAX_CPU_WORKERS = max(CPU_COUNT // 2, 2)
else:
    MAX_IO_WORKERS = min(CPU_COUNT, 4)
    MAX_CPU_WORKERS = max(CPU_COUNT // 2, 1)

BATCH_SIZE = 50
PROGRESS_INTERVAL = 5

directory = r"C:\Users\vmcnulty\OneDrive - mca-svc.com\Pictures"
converted_folder_name = "Converted HEIC"
converted_folder_path = Path(directory) / converted_folder_name

results_queue = Queue()
stats_collector = FileStats()

def get_file_info(file_path: Path):
    try:
        stat = file_path.stat()
        return stat.st_size / (1024 * 1024), datetime.fromtimestamp(stat.st_mtime).isoformat()
    except (OSError, FileNotFoundError):
        return 0.0, ""

def get_unique_filename_fast(base_path: Path, extension: str) -> Path:
    new_path = base_path.with_suffix(extension)
    if not new_path.exists():
        return new_path

    timestamp = int(time.time() * 1000) % 100000
    counter = 1
    while True:
        suffix = f"_{timestamp}_{counter}"
        new_path = base_path.with_name(f"{base_path.stem}{suffix}{extension}")
        if not new_path.exists():
            return new_path
        counter += 1
        if counter > 100:
            break

    counter = 1
    while True:
        new_path = base_path.with_name(f"{base_path.stem}_{counter:03d}{extension}")
        if not new_path.exists():
            return new_path
        counter += 1

def should_convert_png_fast(heic_path: Path, png_path: Path):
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

def convert_heic_batch(file_batch):
    results = []
    for file_name, file_path, base_name, root in file_batch:
        start_time = time.perf_counter()
        result = ConversionResult(file_name, "", str(file_path), ".heic", "")

        try:
            file_size_mb, heic_modified = get_file_info(file_path)
            result.file_size_mb = file_size_mb
            result.heic_modified = heic_modified

            png_path = file_path.with_suffix('.png')
            should_convert, reason = should_convert_png_fast(file_path, png_path)

            if not should_convert and reason == "png_current":
                result.status = "skipped_png_current"
                result.png_file_name = png_path.name
                stats_collector.increment("skipped", file_size_mb)
            else:
                if png_path.exists() and reason == "heic_newer":
                    png_path = get_unique_filename_fast(file_path.with_suffix(''), '.png')
                    result.status = "converted_new_version"
                elif reason == "png_too_small":
                    result.status = "converted_replaced_small"
                else:
                    result.status = "converted_new"

                with Image.open(file_path) as img:
                    if img.mode not in ('RGB', 'L', 'RGBA'):
                        img = img.convert('RGB')
                    img.save(png_path, "PNG", optimize=True, compress_level=6)
                    result.png_file_name = png_path.name
                    result.png_created = datetime.now().isoformat()

                stats_collector.increment("converted", file_size_mb)

            relative_path = root.relative_to(Path(directory))
            dest_folder = converted_folder_path / relative_path
            dest_folder.mkdir(parents=True, exist_ok=True)
            new_heic_path = dest_folder / file_path.name
            if new_heic_path.exists():
                new_heic_path = get_unique_filename_fast(dest_folder / file_path.stem, '.heic')
            shutil.move(str(file_path), str(new_heic_path))

        except Exception as e:
            result.error_type = type(e).__name__
            result.error_message = str(e)
            result.status = f"error_{type(e).__name__.lower()}"
            stats_collector.increment("errors", file_size_mb)

        result.processing_time_ms = (time.perf_counter() - start_time) * 1000
        results.append(result)
    return results

def scan_directory_optimized(directory_path: Path):
    existing_png_basenames = set()
    heic_files = []
    other_files = []
    print("Scanning directory structure...")
    start_time = time.perf_counter()

    for root_str, dirs, files in os.walk(directory_path):
        root_path = Path(root_str)
        if converted_folder_name in root_path.parts:
            continue
        for file_name in files:
            file_path = root_path / file_name
            file_ext = file_path.suffix.lower()
            if file_ext == ".png":
                existing_png_basenames.add(file_path.stem.lower())
            elif file_ext == ".heic":
                heic_files.append((file_name, file_path, file_path.stem.lower(), root_path))
            else:
                other_files.append((file_name, file_path, file_ext))

    print(f"Directory scan completed in {time.perf_counter() - start_time:.2f} seconds")
    for file_name, file_path, file_ext in other_files:
        results_queue.put(ConversionResult(file_name, "", str(file_path), file_ext, "ignored_not_heic"))

    return existing_png_basenames, heic_files

def write_enhanced_log(results, start_time, total_heic_files, stats):
    timestamp = start_time.strftime("%Y%m%d_%H%M%S")
    log_filename = f"{timestamp}_HEIC2PNG_Enhanced_Log.csv"
    log_filepath = Path(directory) / log_filename
    end_time = datetime.now()
    duration = end_time - start_time
    results.sort(key=lambda x: (x.status, x.file_name))

    with open(log_filepath, 'w', newline='', encoding='utf-8') as csvfile:
        writer = csv.writer(csvfile)
        writer.writerow([f"HEIC to PNG Conversion Log - Generated: {end_time.isoformat()}"])
        writer.writerow([f"Total Processing Time: {duration}"])
        writer.writerow([f"System: {CPU_COUNT} CPUs, {MEMORY_GB:.1f}GB RAM"])
        writer.writerow([f"Workers: {MAX_IO_WORKERS} I/O, {MAX_CPU_WORKERS} CPU"])
        writer.writerow([])

        writer.writerow(["STATISTICS"])
        for category, count in stats[0].items():
            writer.writerow([f"{category.replace('_', ' ').title()}: {count}"])
        writer.writerow([f"Total Data Processed: {stats[1]:.2f} MB"])
        writer.writerow([f"Average Processing Speed: {(stats[1]/duration.total_seconds()):.2f} MB/s"])
        writer.writerow([])

        writer.writerow([
            "File Name", "PNG File Name", "Original Path", "File Extension",
            "Status", "Error Type", "Error Message", "File Size (MB)",
            "Processing Time (ms)", "HEIC Modified", "PNG Created"
        ])
        for result in results:
            writer.writerow([
                result.file_name, result.png_file_name, result.original_path,
                result.file_ext, result.status, result.error_type,
                result.error_message, f"{result.file_size_mb:.2f}",
                f"{result.processing_time_ms:.1f}", result.heic_modified,
                result.png_created
            ])
    return log_filepath

def main():
    start_time = datetime.now()
    print("Starting Enhanced HEIC to PNG Converter")
    print(f"Started: {start_time.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"Root directory: {directory}")
    print(f"System: {CPU_COUNT} CPUs, {MEMORY_GB:.1f}GB RAM")
    print(f"Workers: {MAX_IO_WORKERS} I/O threads")
    print(f"Converted files destination: {converted_folder_path}")

    converted_folder_path.mkdir(exist_ok=True)
    existing_png_basenames, heic_files = scan_directory_optimized(Path(directory))

    total_heic_files = len(heic_files)
    print(f"\nScan Results:")
    print(f"HEIC files found: {total_heic_files:,}")
    print(f"Existing PNG files: {len(existing_png_basenames):,}")

    if total_heic_files == 0:
        print("No HEIC files found. Exiting.")
        return

    print(f"\nStarting conversion in batches of {BATCH_SIZE}...")
    all_results = []
    processed_count = 0
    batches = [heic_files[i:i + BATCH_SIZE] for i in range(0, len(heic_files), BATCH_SIZE)]

    with ThreadPoolExecutor(max_workers=MAX_IO_WORKERS) as executor:
        future_to_batch = {executor.submit(convert_heic_batch, batch): batch for batch in batches}
        for future in as_completed(future_to_batch):
            try:
                batch_results = future.result()
                all_results.extend(batch_results)
                processed_count += len(batch_results)

                if processed_count % PROGRESS_INTERVAL == 0 or processed_count >= total_heic_files:
                    progress = (processed_count / total_heic_files) * 100
                    stats_dict, total_size, total_time = stats_collector.get_stats()
                    speed = total_size / max((time.time() - start_time.timestamp()), 1)
                    print(f"Progress: {processed_count:,}/{total_heic_files:,} ({progress:.1f}%) | Speed: {speed:.1f} MB/s")

            except Exception as e:
                print(f"Batch processing error: {e}")

    while not results_queue.empty():
        all_results.append(results_queue.get())

    end_time = datetime.now()
    duration = end_time - start_time
    stats_dict, total_size, total_time = stats_collector.get_stats()
    log_filepath = write_enhanced_log(all_results, start_time, total_heic_files, (stats_dict, total_size, total_time))

    print(f"\n{'='*70}")
    print("CONVERSION COMPLETED SUCCESSFULLY")
    print(f"{'='*70}")
    print(f"Total duration: {duration}")
    print(f"Files processed: {total_heic_files:,}")
    print(f"Data processed: {total_size:.2f} MB")
    print(f"Average speed: {(total_size/duration.total_seconds()):.2f} MB/s")
    print(f"Log saved: {log_filepath}")
    print(f"HEIC files moved to: {converted_folder_path}")
    print("\nDetailed Statistics:")
    for category, count in stats_dict.items():
        print(f"  {category.replace('_', ' ').title()}: {count:,}")

    avg_time_per_file = (duration.total_seconds() * 1000) / max(total_heic_files, 1)
    print("\nPerformance Metrics:")
    print(f"  Average time per file: {avg_time_per_file:.1f}ms")
    print(f"  Files per second: {total_heic_files/duration.total_seconds():.1f}")
    if stats_dict.get('permission_errors', 0) > 0:
        print(f"\nNote: {stats_dict['permission_errors']} files had permission issues")
    print("Conversion completed. Check the log file for detailed results.")

if __name__ == "__main__":
    if hasattr(sys, 'setswitchinterval'):
        sys.setswitchinterval(0.005)
    main()