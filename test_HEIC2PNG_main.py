import os
import shutil
import subprocess
import tempfile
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
        self.assertIn("--zopfli", command)
        self.assertIn("--alpha", command)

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

    def test_missing_optimizer_aborts_main_before_directory_changes(self):
        heic_path = self.root / "source.heic"
        heic_path.write_bytes(b"untouched")
        with mock.patch.object(converter.shutil, "which", return_value=None):
            exit_code = converter.main(self.root, "definitely-missing-oxipng")

        self.assertEqual(exit_code, 1)
        self.assertTrue(heic_path.exists())
        self.assertFalse((self.root / converter.CONVERTED_FOLDER_NAME).exists())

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
