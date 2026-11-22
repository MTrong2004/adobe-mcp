"""Unit and synthetic FFmpeg tests for core.media_verify."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import (
    load_preview_image,
    probe_media,
    verify_media_file,
)
from core.media_verify import analyze_audio_levels, analyze_video_luma

_HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _make_synthetic_mp4(path: Path, *, black_and_silent: bool = False) -> None:
    if black_and_silent:
        v_src = "color=c=black:size=128x72:rate=25:duration=1"
        a_src = "anullsrc=channel_layout=stereo:sample_rate=44100"
    else:
        v_src = "testsrc=size=128x72:rate=25:duration=1"
        a_src = "sine=frequency=440:duration=1"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            v_src,
            "-f",
            "lavfi",
            "-i",
            a_src,
            "-t",
            "1",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(path),
        ],
        check=True,
    )


class MediaVerifyTests(unittest.TestCase):
    @unittest.skipUnless(_HAS_FFMPEG, "ffmpeg and ffprobe required")
    def test_valid_synthetic_mp4_passes_probe_and_signal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mp4 = Path(tmp) / "valid.mp4"
            _make_synthetic_mp4(mp4, black_and_silent=False)

            res = verify_media_file(str(mp4))
            # Must serialize cleanly without NaN or +/-Inf
            json.dumps(res, allow_nan=False)

            self.assertIs(res["ok"], True)
            self.assertEqual(res["status"], "verified")
            self.assertTrue(res["has_video"])
            self.assertTrue(res["has_audio"])
            self.assertEqual(res["video_streams"][0]["width"], 128)
            self.assertEqual(res["video_streams"][0]["height"], 72)
            self.assertEqual(res["video_signal"]["status"], "ok")
            self.assertIs(res["video_signal"]["likely_black_frames"], False)
            self.assertGreater(res["video_signal"]["max_yavg"], 10.0)
            self.assertEqual(res["audio_signal"]["status"], "ok")
            self.assertIs(res["audio_signal"]["likely_silent"], False)
            self.assertEqual(res["warnings"], [])

    @unittest.skipUnless(_HAS_FFMPEG, "ffmpeg and ffprobe required")
    def test_black_and_silent_synthetic_mp4_emits_warnings_without_nan_or_inf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mp4 = Path(tmp) / "black_silent.mp4"
            _make_synthetic_mp4(mp4, black_and_silent=True)

            res = verify_media_file(str(mp4))
            json.dumps(res, allow_nan=False)

            self.assertIs(res["ok"], True)
            self.assertEqual(res["status"], "verified")
            self.assertIs(res["video_signal"]["likely_black_frames"], True)
            self.assertIs(res["audio_signal"]["likely_silent"], True)
            self.assertIn("all_sampled_frames_near_black", res["warnings"])
            self.assertIn("audio_near_silent", res["warnings"])

    @unittest.skipUnless(_HAS_FFMPEG, "ffmpeg and ffprobe required")
    def test_corrupt_bytes_fail_probe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "corrupt.mp4"
            bad.write_bytes(b"not a valid mp4 container")

            res = verify_media_file(str(bad))
            json.dumps(res, allow_nan=False)
            self.assertIs(res["ok"], False)
            self.assertEqual(res["status"], "invalid_media")

    def test_missing_empty_invalid_paths_and_symlink_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing = root / "missing.mp4"
            res_missing = probe_media(str(missing))
            self.assertIs(res_missing["ok"], False)
            self.assertEqual(res_missing["status"], "missing_file")

            empty = root / "empty.mp4"
            empty.write_bytes(b"")
            res_empty = probe_media(str(empty))
            self.assertIs(res_empty["ok"], False)
            self.assertEqual(res_empty["status"], "empty_file")
            self.assertEqual(res_empty["file_size_bytes"], 0)

            bad_paths = [
                "relative/video.mp4",
                r"\\server\share\video.mp4",
                "//server/share/video.mp4",
                r"\\?\C:\video.mp4",
            ]
            if os.name == "nt":
                bad_paths.extend([r"C:\tmp\video.mp4:ads", r"C:\tmp\CON.mp4"])
            for bp in bad_paths:
                res_bad = probe_media(bp)
                self.assertIs(res_bad["ok"], False, bp)
                self.assertEqual(res_bad["status"], "invalid_path", bp)

            real_file = root / "real.mp4"
            real_file.write_bytes(b"1234")
            with patch.object(Path, "is_symlink", return_value=True):
                res_sym = probe_media(str(real_file))
                self.assertIs(res_sym["ok"], False)
                self.assertEqual(res_sym["status"], "invalid_path")

    def test_missing_ffprobe_and_ffmpeg_binaries_skip_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            media = Path(tmp) / "dummy.mp4"
            media.write_bytes(b"dummy")

            res_probe = probe_media(str(media), ffprobe_bin="")
            self.assertIsNone(res_probe["ok"])
            self.assertEqual(res_probe["status"], "skipped_binary_missing")
            self.assertEqual(res_probe["missing_binary"], "ffprobe")

            with patch("core.media_verify.shutil.which", return_value=None):
                res_verify = verify_media_file(str(media))
                self.assertIsNone(res_verify["ok"])
                self.assertEqual(res_verify["status"], "skipped_binary_missing")
                self.assertEqual(res_verify["warnings"], [])

                res_luma = analyze_video_luma(str(media))
                self.assertEqual(res_luma["status"], "skipped_binary_missing")

                res_audio = analyze_audio_levels(str(media))
                self.assertEqual(res_audio["status"], "skipped_binary_missing")

    def test_load_preview_image_validations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            png = root / "ok.png"
            png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"payload")
            raw_png, fmt_png = load_preview_image(str(png))
            self.assertEqual(fmt_png, "png")
            self.assertTrue(raw_png.startswith(b"\x89PNG\r\n\x1a\n"))

            jpg = root / "ok.jpeg"
            jpg.write_bytes(b"\xff\xd8\xff\xe0" + b"payload")
            raw_jpg, fmt_jpg = load_preview_image(str(jpg))
            self.assertEqual(fmt_jpg, "jpeg")
            self.assertTrue(raw_jpg.startswith(b"\xff\xd8\xff"))

            bad_magic = root / "fake.png"
            bad_magic.write_bytes(b"not a png")
            with self.assertRaises(ValueError):
                load_preview_image(str(bad_magic))

            bad_ext = root / "frame.webp"
            bad_ext.write_bytes(b"RIFF1234WEBP")
            with self.assertRaises(ValueError):
                load_preview_image(str(bad_ext))

            with self.assertRaises(ValueError):
                load_preview_image(str(png), max_bytes=8)

            empty = root / "empty.png"
            empty.write_bytes(b"")
            with self.assertRaises(ValueError):
                load_preview_image(str(empty))

            with self.assertRaises(ValueError):
                load_preview_image(str(root / "missing.png"))

            with patch.object(Path, "is_symlink", return_value=True):
                with self.assertRaises(ValueError):
                    load_preview_image(str(png))


if __name__ == "__main__":
    unittest.main()
