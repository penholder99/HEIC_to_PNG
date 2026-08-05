import io
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image, ImageCms, PngImagePlugin

import HEIC2PNG_main as converter


class ConverterTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)

    def tearDown(self):
        self.temporary_directory.cleanup()

    def create_png(self, path: Path, *, inefficient: bool = True, metadata: bool = False) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        image = Image.new("RGBA", (64, 48), (30, 90, 150, 255))
        options = {"compress_level": 0 if inefficient else 9, "optimize": not inefficient}
        if metadata:
            png_info = PngImagePlugin.PngInfo()
            png_info.add_text("Comment", "private metadata" * 200)
            options["pnginfo"] = png_info
        image.save(path, "PNG", **options)

    def mock_optimizer(self, writer, returncode: int = 0):
        def run(command, **kwargs):
            output_path = Path(command[command.index("--out") + 1])
            if writer is not None:
                writer(output_path)
            return subprocess.CompletedProcess(command, returncode, "", "optimizer error" if returncode else "")

        return mock.patch.object(converter.subprocess, "run", side_effect=run)

    def test_interactive_progress_reuses_one_status_line(self):
        output = io.StringIO()
        reporter = converter.ProgressReporter(output, interactive=True)
        reporter.start_phase("Converting", 3, 5)

        reporter.update(1, "Speed: 1.0 MB/s")
        reporter.update(2, "Speed: 1.5 MB/s")
        reporter.update(3, "Speed: 2.0 MB/s")
        reporter.finish_phase()

        rendered = output.getvalue()
        self.assertEqual(rendered.count("\n"), 1)
        self.assertEqual(rendered.count("\r"), 3)
        self.assertIn("Converting: 100.0% (3/3) | Speed: 2.0 MB/s", rendered)

    def test_redirected_progress_is_limited_to_five_lines_across_phases(self):
        output = io.StringIO()
        reporter = converter.ProgressReporter(output, interactive=False)
        conversion_budget, optimization_budget = converter.allocate_progress_line_budgets(True, True)

        reporter.start_phase("Converting", 6, conversion_budget)
        for completed in range(1, 7):
            reporter.update(completed, "Speed: 2.0 MB/s")
        reporter.finish_phase()
        reporter.start_phase("Optimizing PNGs", 7, optimization_budget)
        for completed in range(1, 8):
            reporter.update(completed, "Space saved: 1.00 MB")
        reporter.finish_phase()

        lines = output.getvalue().splitlines()
        self.assertEqual(len(lines), 5)
        self.assertEqual(sum(line.startswith("Converting:") for line in lines), 2)
        self.assertEqual(sum(line.startswith("Optimizing PNGs:") for line in lines), 3)
        self.assertIn("Converting: 100.0% (6/6)", lines[1])
        self.assertIn("Optimizing PNGs: 100.0% (7/7)", lines[-1])

    def test_single_phase_progress_gets_five_line_budget_without_duplicates(self):
        conversion_budget, optimization_budget = converter.allocate_progress_line_budgets(True, False)
        self.assertEqual((conversion_budget, optimization_budget), (5, 0))

        output = io.StringIO()
        reporter = converter.ProgressReporter(output, interactive=False)
        reporter.start_phase("Converting", 3, conversion_budget)
        for completed in range(1, 4):
            reporter.update(completed)
            reporter.update(completed)
        reporter.finish_phase()

        lines = output.getvalue().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[-1], "Converting: 100.0% (3/3)")
        self.assertEqual(len(lines), len(set(lines)))

    def test_optimization_only_and_empty_progress_budgets(self):
        self.assertEqual(converter.allocate_progress_line_budgets(False, True), (0, 5))
        self.assertEqual(converter.allocate_progress_line_budgets(False, False), (0, 0))

        output = io.StringIO()
        reporter = converter.ProgressReporter(output, interactive=False)
        reporter.start_phase("Optimizing PNGs", 0, 5)
        reporter.update(0)
        reporter.finish_phase()
        self.assertEqual(output.getvalue(), "")

    def test_scan_png_files_is_recursive_and_excludes_archive(self):
        included = self.root / "nested" / "photo.PNG"
        excluded = self.root / converter.CONVERTED_FOLDER_NAME / "old.png"
        nested_excluded = self.root / "nested" / converter.CONVERTED_FOLDER_NAME / "old2.png"
        for path in (included, excluded, nested_excluded):
            self.create_png(path)

        self.assertEqual(converter.scan_png_files(self.root), [included])

    def test_smaller_valid_candidate_replaces_original_and_cleans_temp(self):
        png_path = self.root / "folder with spaces" / "photo.png"
        self.create_png(png_path, inefficient=True, metadata=True)
        original_size = png_path.stat().st_size

        def write_candidate(output_path):
            self.create_png(output_path, inefficient=False)

        with self.mock_optimizer(write_candidate) as run:
            result = converter.optimize_png(png_path, "C:\\Tools Folder\\oxipng.exe")

        self.assertEqual(result.status, "png_optimized")
        self.assertLess(png_path.stat().st_size, original_size)
        self.assertEqual(result.bytes_saved, original_size - png_path.stat().st_size)
        self.assertEqual(list(png_path.parent.glob(".*.oxipng.png")), [])
        command = run.call_args.args[0]
        self.assertIsInstance(command, list)
        self.assertEqual(command[-1], str(png_path))
        self.assertEqual(command[1:3], ["-o", "2"])
        self.assertNotIn("--zopfli", command)
        self.assertIn("--alpha", command)
        self.assertEqual(run.call_args.kwargs["timeout"], converter.DEFAULT_FILE_TIMEOUT)

    def test_profiles_build_expected_commands(self):
        png_path = self.root / "photo.png"
        self.create_png(png_path)

        for profile, expected in {
            "fast": ["-o", "1"],
            "balanced": ["-o", "2"],
            "thorough": ["-o", "4"],
            "maximum": ["-o", "max", "--zopfli", "--fast"],
        }.items():
            with self.subTest(profile=profile), self.mock_optimizer(None) as run:
                converter.optimize_png(png_path, "oxipng", profile, oxipng_threads=2, file_timeout=17)
                command = run.call_args.args[0]
                self.assertEqual(command[1 : 1 + len(expected)], expected)
                self.assertEqual(command[command.index("--threads") + 1], "2")
                self.assertEqual(run.call_args.kwargs["timeout"], 17)

    def test_optimizer_timeout_preserves_original_and_cleans_temp(self):
        png_path = self.root / "photo.png"
        self.create_png(png_path)
        original_bytes = png_path.read_bytes()
        with mock.patch.object(
            converter.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(["oxipng"], 1),
        ):
            result = converter.optimize_png(png_path, "oxipng", file_timeout=1)

        self.assertEqual(result.status, "error_png_timeoutexpired")
        self.assertEqual(png_path.read_bytes(), original_bytes)
        self.assertEqual(list(self.root.glob(".*.oxipng.png")), [])

    def test_equal_or_larger_candidate_preserves_original(self):
        png_path = self.root / "photo.png"
        self.create_png(png_path, inefficient=False)
        original_bytes = png_path.read_bytes()

        def write_candidate(output_path):
            output_path.write_bytes(original_bytes + b"trailing data")

        with self.mock_optimizer(write_candidate):
            result = converter.optimize_png(png_path, "oxipng")

        self.assertEqual(result.status, "png_unchanged")
        self.assertEqual(png_path.read_bytes(), original_bytes)
        self.assertEqual(list(self.root.glob(".*.oxipng.png")), [])

    def test_malformed_candidate_preserves_original_and_reports_error(self):
        png_path = self.root / "photo.png"
        self.create_png(png_path)
        original_bytes = png_path.read_bytes()

        with self.mock_optimizer(lambda output_path: output_path.write_bytes(b"not a png")):
            result = converter.optimize_png(png_path, "oxipng")

        self.assertTrue(result.status.startswith("error_png_"))
        self.assertEqual(png_path.read_bytes(), original_bytes)
        self.assertEqual(list(self.root.glob(".*.oxipng.png")), [])

    def test_optimizer_failure_preserves_original_and_reports_stderr(self):
        png_path = self.root / "photo.png"
        self.create_png(png_path)
        original_bytes = png_path.read_bytes()

        with self.mock_optimizer(None, returncode=2):
            result = converter.optimize_png(png_path, "oxipng")

        self.assertEqual(result.status, "error_png_runtimeerror")
        self.assertIn("optimizer error", result.error_message)
        self.assertEqual(png_path.read_bytes(), original_bytes)
        self.assertEqual(list(self.root.glob(".*.oxipng.png")), [])

    def test_visually_changed_candidate_is_rejected(self):
        png_path = self.root / "photo.png"
        self.create_png(png_path, inefficient=True, metadata=True)
        original_bytes = png_path.read_bytes()

        def write_candidate(output_path):
            Image.new("RGBA", (64, 48), (255, 0, 0, 255)).save(output_path, "PNG", optimize=True)

        with self.mock_optimizer(write_candidate):
            result = converter.optimize_png(png_path, "oxipng")

        self.assertEqual(result.status, "error_png_runtimeerror")
        self.assertEqual(png_path.read_bytes(), original_bytes)

    def test_visual_comparison_ignores_only_invisible_rgb(self):
        first_path = self.root / "first.png"
        second_path = self.root / "second.png"
        first = Image.new("RGBA", (2, 1))
        first.putdata([(255, 0, 0, 0), (20, 40, 60, 255)])
        second = Image.new("RGBA", (2, 1))
        second.putdata([(0, 255, 0, 0), (20, 40, 60, 255)])
        first.save(first_path)
        second.save(second_path)
        self.assertTrue(converter.images_visually_equal(first_path, second_path))

        second.putdata([(0, 255, 0, 0), (21, 40, 60, 255)])
        second.save(second_path)
        self.assertFalse(converter.images_visually_equal(first_path, second_path))

        second.putdata([(0, 255, 0, 1), (20, 40, 60, 255)])
        second.save(second_path)
        self.assertFalse(converter.images_visually_equal(first_path, second_path))

    def test_optimization_cache_round_trip_and_invalidation(self):
        png_path = self.root / "photo.png"
        cache_path = self.root / "cache" / "optimization.json"
        self.create_png(png_path)
        version = (10, 1, 1)
        entries = {
            converter.optimization_cache_key(png_path): converter.optimization_signature(
                png_path, "balanced", version
            )
        }

        converter.save_optimization_cache(cache_path, entries)
        loaded = converter.load_optimization_cache(cache_path)
        cached = converter.cached_optimization_result(png_path, "balanced", version, loaded)
        self.assertEqual(cached.status, "png_skipped_cached")
        self.assertIsNone(converter.cached_optimization_result(png_path, "thorough", version, loaded))
        self.assertIsNone(converter.cached_optimization_result(png_path, "balanced", (10, 1, 2), loaded))

        png_path.write_bytes(png_path.read_bytes() + b"changed")
        self.assertIsNone(converter.cached_optimization_result(png_path, "balanced", version, loaded))
        cache_path.write_text("not json", encoding="utf-8")
        self.assertEqual(converter.load_optimization_cache(cache_path), {})

    def test_optimization_runs_concurrently_then_skips_cached_files(self):
        png_paths = [self.root / f"photo-{index}.png" for index in range(4)]
        for png_path in png_paths:
            self.create_png(png_path)
        cache_path = self.root / "state" / "optimization.json"
        lock = threading.Lock()
        active = 0
        max_active = 0

        def optimize(png_path, _executable, profile, oxipng_threads, file_timeout):
            nonlocal active, max_active
            effective_workers = min(2, converter.CPU_COUNT)
            expected_threads = max(1, converter.CPU_COUNT // effective_workers)
            self.assertEqual((profile, oxipng_threads, file_timeout), ("balanced", expected_threads, 30))
            with lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.03)
            with lock:
                active -= 1
            size = png_path.stat().st_size
            return converter.ConversionResult(
                png_path.name,
                png_path.name,
                str(png_path),
                ".png",
                "png_unchanged",
                original_size_bytes=size,
                optimized_size_bytes=size,
            )

        patches = (
            mock.patch.object(converter, "resolve_oxipng", return_value="oxipng"),
            mock.patch.object(converter, "get_oxipng_version", return_value=(10, 1, 1)),
            mock.patch.object(converter, "get_optimization_cache_path", return_value=cache_path),
            mock.patch.object(converter, "optimize_png", side_effect=optimize),
        )
        with patches[0], patches[1], patches[2], patches[3] as run, mock.patch("sys.stdout", new=io.StringIO()):
            self.assertEqual(converter.run_optimization(self.root, workers=2, file_timeout=30), 0)
            self.assertEqual(run.call_count, 4)
        self.assertEqual(max_active, min(2, converter.CPU_COUNT))

        with patches[0], patches[1], patches[2], mock.patch.object(converter, "optimize_png") as run, mock.patch(
            "sys.stdout", new=io.StringIO()
        ):
            self.assertEqual(converter.run_optimization(self.root, workers=2, file_timeout=30), 0)
            run.assert_not_called()

        with patches[0], patches[1], patches[2], mock.patch.object(
            converter, "optimize_png", side_effect=optimize
        ) as run, mock.patch("sys.stdout", new=io.StringIO()):
            self.assertEqual(converter.run_optimization(self.root, workers=2, file_timeout=30, force=True), 0)
            self.assertEqual(run.call_count, 4)

    def test_resolve_oxipng_rejects_missing_and_old_versions(self):
        with mock.patch.object(converter.shutil, "which", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "winget install"):
                converter.resolve_oxipng("definitely-missing-oxipng")

        completed = subprocess.CompletedProcess([], 0, "oxipng 9.1.5", "")
        with mock.patch.object(converter.shutil, "which", return_value="oxipng"), mock.patch.object(
            converter.subprocess, "run", return_value=completed
        ):
            with self.assertRaisesRegex(RuntimeError, "10 or newer"):
                converter.resolve_oxipng()

    def test_resolve_oxipng_discovers_compatible_winget_installation(self):
        executable = (
            self.root
            / "Microsoft"
            / "WinGet"
            / "Packages"
            / "Shssoichiro.Oxipng_Microsoft.Winget.Source_test"
            / "oxipng-10.1.1-x86_64-pc-windows-msvc"
            / "oxipng.exe"
        )
        executable.parent.mkdir(parents=True)
        executable.touch()
        completed = subprocess.CompletedProcess([], 0, "oxipng 10.1.1", "")

        with mock.patch.dict(converter.os.environ, {"LOCALAPPDATA": str(self.root)}, clear=False), mock.patch.object(
            converter.shutil, "which", return_value=None
        ), mock.patch.object(converter.subprocess, "run", return_value=completed):
            self.assertEqual(converter.resolve_oxipng(), str(executable.resolve()))

    def test_resolve_oxipng_rejects_outdated_winget_installation(self):
        executable = (
            self.root
            / "Microsoft"
            / "WinGet"
            / "Packages"
            / "Shssoichiro.Oxipng_Microsoft.Winget.Source_test"
            / "oxipng-9.1.5-x86_64-pc-windows-msvc"
            / "oxipng.exe"
        )
        executable.parent.mkdir(parents=True)
        executable.touch()
        completed = subprocess.CompletedProcess([], 0, "oxipng 9.1.5", "")

        with mock.patch.dict(converter.os.environ, {"LOCALAPPDATA": str(self.root)}, clear=False), mock.patch.object(
            converter.shutil, "which", return_value=None
        ), mock.patch.object(converter.subprocess, "run", return_value=completed), self.assertRaisesRegex(
            RuntimeError, "found 9.1.5"
        ):
            converter.resolve_oxipng()

    def test_resolve_oxipng_honors_oxipng_path_before_winget_discovery(self):
        completed = subprocess.CompletedProcess([], 0, "oxipng 10.1.1", "")
        with mock.patch.dict(converter.os.environ, {"OXIPNG_PATH": "configured-oxipng"}, clear=False), mock.patch.object(
            converter.shutil, "which", return_value="C:\\Tools\\oxipng.exe"
        ), mock.patch.object(converter.subprocess, "run", return_value=completed) as run:
            self.assertEqual(converter.resolve_oxipng(), "C:\\Tools\\oxipng.exe")

        run.assert_called_once_with(
            ["C:\\Tools\\oxipng.exe", "--version"], capture_output=True, text=True, timeout=10, check=False
        )

    def test_conversion_runs_without_resolving_oxipng(self):
        heic_path = self.root / "source.heic"
        Image.new("RGB", (8, 8), "navy").save(heic_path, "PNG")
        with mock.patch.object(converter, "resolve_oxipng", side_effect=AssertionError("should not be called")):
            exit_code = converter.run_conversion(self.root)

        self.assertEqual(exit_code, 0)
        self.assertFalse(heic_path.exists())
        self.assertTrue((self.root / "source.png").exists())
        self.assertTrue((self.root / converter.CONVERTED_FOLDER_NAME / "source.heic").exists())

    def test_missing_optimizer_aborts_optimization_before_directory_changes(self):
        png_path = self.root / "source.png"
        self.create_png(png_path)
        original_bytes = png_path.read_bytes()
        with mock.patch.object(converter.shutil, "which", return_value=None):
            exit_code = converter.run_optimization(self.root, "definitely-missing-oxipng")

        self.assertEqual(exit_code, 1)
        self.assertEqual(png_path.read_bytes(), original_bytes)
        self.assertFalse((self.root / converter.CONVERTED_FOLDER_NAME).exists())

    def test_cli_modes_dispatch_with_directory_and_oxipng_path(self):
        with mock.patch.object(converter, "run_conversion", return_value=0) as run_conversion:
            self.assertEqual(converter.main(["convert", str(self.root)]), 0)
        run_conversion.assert_called_once_with(str(self.root))

        with mock.patch.object(converter, "run_optimization", return_value=0) as run_optimization:
            self.assertEqual(
                converter.main(["optimize", str(self.root), "--oxipng-path", "C:\\Tools\\oxipng.exe"]),
                0,
            )
        run_optimization.assert_called_once_with(
            str(self.root), "C:\\Tools\\oxipng.exe", "balanced", None, 300, False
        )

    def test_cli_passes_optimizer_controls(self):
        with mock.patch.object(converter, "run_optimization", return_value=0) as run_optimization:
            self.assertEqual(
                converter.main(
                    [
                        "optimize",
                        str(self.root),
                        "--optimization-profile",
                        "thorough",
                        "--workers",
                        "2",
                        "--file-timeout",
                        "45",
                        "--force",
                    ]
                ),
                0,
            )
        run_optimization.assert_called_once_with(str(self.root), None, "thorough", 2, 45, True)

    def test_cli_without_mode_prompts_for_workflow_and_directory(self):
        with mock.patch.object(converter, "prompt_for_workflow", return_value="convert"), mock.patch.object(
            converter, "run_conversion", return_value=0
        ) as run_conversion:
            self.assertEqual(converter.main([]), 0)
        run_conversion.assert_called_once_with(None)

    def test_conversion_keeps_icc_but_drops_exif(self):
        heic_path = self.root / "source.heic"
        image = Image.new("RGB", (8, 8), "navy")
        icc_profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        exif = Image.Exif()
        exif[0x010E] = "private description"
        image.save(heic_path, "PNG", icc_profile=icc_profile, exif=exif)
        archive = self.root / converter.CONVERTED_FOLDER_NAME
        archive.mkdir()

        result = converter.convert_heic((heic_path.name, heic_path, self.root), self.root, archive)

        self.assertEqual(result.status, "converted_new")
        with Image.open(self.root / "source.png") as converted:
            self.assertEqual(converted.info.get("icc_profile"), icc_profile)
            self.assertNotIn("exif", converted.info)
        self.assertTrue((archive / heic_path.name).exists())

    def test_summary_and_csv_include_png_savings(self):
        results = [
            converter.ConversionResult(
                "photo.png",
                "photo.png",
                str(self.root / "photo.png"),
                ".png",
                "png_optimized",
                original_size_bytes=1000,
                optimized_size_bytes=750,
                bytes_saved=250,
            )
        ]
        statistics = converter.summarize_results(results)
        log_path = converter.write_enhanced_log(results, converter.datetime.now(), self.root, statistics)

        self.assertEqual(statistics.counts["png_optimized"], 1)
        self.assertEqual(statistics.png_bytes_saved, 250)
        log_text = log_path.read_text(encoding="utf-8")
        self.assertIn("Original Size (Bytes)", log_text)
        self.assertIn("Savings (%)", log_text)

    def test_summary_counts_cached_pngs_without_claiming_new_savings(self):
        result = converter.ConversionResult(
            "photo.png",
            "photo.png",
            str(self.root / "photo.png"),
            ".png",
            "png_skipped_cached",
            original_size_bytes=1000,
            optimized_size_bytes=1000,
        )
        statistics = converter.summarize_results([result])
        self.assertEqual(statistics.counts["png_skipped_cached"], 1)
        self.assertEqual(statistics.png_original_bytes, 1000)
        self.assertEqual(statistics.png_final_bytes, 1000)
        self.assertEqual(statistics.png_bytes_saved, 0)


OXIPNG_TEST_PATH = os.environ.get("OXIPNG_PATH") or shutil.which("oxipng")


@unittest.skipUnless(OXIPNG_TEST_PATH, "OxiPNG integration executable is not available")
class OxipngIntegrationTests(unittest.TestCase):
    def test_real_optimizer_preserves_visible_pixels_and_icc_while_stripping_text(self):
        with tempfile.TemporaryDirectory() as directory:
            png_path = Path(directory) / "integration.png"
            image = Image.new("RGBA", (96, 64), (20, 80, 140, 255))
            icc_profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
            png_info = PngImagePlugin.PngInfo()
            png_info.add_text("Comment", "private metadata" * 1000)
            exif = Image.Exif()
            exif[0x010E] = "private description"
            image.save(
                png_path,
                "PNG",
                compress_level=0,
                pnginfo=png_info,
                icc_profile=icc_profile,
                exif=exif,
            )
            original_size = png_path.stat().st_size

            result = converter.optimize_png(png_path, OXIPNG_TEST_PATH)

            self.assertEqual(result.status, "png_optimized", result.error_message)
            self.assertLess(png_path.stat().st_size, original_size)
            with Image.open(png_path) as optimized:
                self.assertEqual(optimized.info.get("icc_profile"), icc_profile)
                self.assertNotIn("Comment", optimized.info)
                self.assertNotIn("exif", optimized.info)


if __name__ == "__main__":
    unittest.main()
