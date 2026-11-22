"""Unit tests for core.timecode integer-ms arithmetic, SMPTE NDF/DF, and tolerance."""
from __future__ import annotations

from fractions import Fraction
import json
import unittest

from core.timecode import (
    DROP_FRAME_SPECS,
    FPS_23_976,
    FPS_24,
    FPS_25,
    FPS_29_97,
    FPS_30,
    FPS_50,
    FPS_59_94,
    FPS_60,
    FPS_PRESETS,
    Timecode,
    TimecodeError,
    fps_rational,
    frame_tolerance_ms,
    frames_to_ms,
    frames_to_seconds,
    frames_to_timecode,
    frames_within_tolerance,
    is_drop_frame_supported,
    ms_to_frames,
    ms_to_seconds,
    ms_to_timecode,
    ms_within_tolerance,
    parse_fps,
    seconds_to_frames,
    seconds_to_ms,
    seconds_within_tolerance,
    timecode_to_frames,
    timecode_to_ms,
    timecodes_within_tolerance,
)


class TestFrameRateValidation(unittest.TestCase):
    def test_presets_and_aliases(self) -> None:
        cases: list[tuple[object, tuple[int, int]]] = [
            ("23.976", (24000, 1001)),
            (23.976, (24000, 1001)),
            (24000 / 1001, (24000, 1001)),
            ("24000/1001", (24000, 1001)),
            ((24000, 1001), (24000, 1001)),
            (Fraction(24000, 1001), (24000, 1001)),
            ("29.97", (30000, 1001)),
            (29.97, (30000, 1001)),
            (30000 / 1001, (30000, 1001)),
            ("30000/1001", (30000, 1001)),
            ("59.94", (60000, 1001)),
            (59.94, (60000, 1001)),
            (60000 / 1001, (60000, 1001)),
            ("60000/1001", (60000, 1001)),
            (24, (24, 1)),
            ("24", (24, 1)),
            ("24/1", (24, 1)),
            (24.0, (24, 1)),
            (25, (25, 1)),
            (30, (30, 1)),
            (50, (50, 1)),
            (60, (60, 1)),
            ((48000, 2002), (24000, 1001)),
            ((60, 2), (30, 1)),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(fps_rational(raw), expected)
                self.assertEqual(parse_fps(raw), Fraction(*expected))
        self.assertEqual(len(FPS_PRESETS), 8)
        self.assertEqual(set(DROP_FRAME_SPECS), {FPS_29_97, FPS_59_94})

    def test_drop_frame_eligibility(self) -> None:
        self.assertTrue(is_drop_frame_supported("29.97"))
        self.assertTrue(is_drop_frame_supported(FPS_59_94))
        for non_df in (FPS_23_976, FPS_24, FPS_25, FPS_30, FPS_50, FPS_60):
            with self.subTest(fps=non_df):
                self.assertFalse(is_drop_frame_supported(non_df))
                with self.assertRaises(TimecodeError):
                    frames_to_timecode(0, non_df, drop_frame=True)
                with self.assertRaises(ValueError):
                    Timecode(0, non_df, drop_frame=True)

    def test_invalid_fps_rejected(self) -> None:
        bad_values: list[object] = [
            True,
            False,
            0,
            -1,
            -24,
            0.0,
            -0.0,
            -29.97,
            float("nan"),
            float("inf"),
            float("-inf"),
            Fraction(0, 1),
            Fraction(-24, 1),
            (24, 0),
            (24, -1),
            (-24, 1),
            (-24, -1),
            (24,),
            (24, 1, 1),
            [24, 1],
            (24.0, 1),
            (24, 1.0),
            ("24", 1),
            (True, 1),
            (24, True),
            "",
            " ",
            " 24",
            "24 ",
            "0/0",
            "24/0",
            "24/-1",
            "-24/1",
            "0/1",
            "24/1/2",
            "24.0.1",
            "nan",
            "inf",
            "-inf",
            "true",
            "29.97fps",
            "24\x00",
            "２４",
            None,
        ]
        for bad in bad_values:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_fps(bad)  # type: ignore[arg-type]


class TestIntegerMsArithmetic(unittest.TestCase):
    def test_exact_r6_formula_and_known_checkpoints(self) -> None:
        self.assertEqual(frames_to_ms(0, FPS_24), 0)
        self.assertEqual(frames_to_ms(1, FPS_25), 40)
        self.assertEqual(frames_to_ms(1, FPS_50), 20)
        self.assertEqual(frames_to_ms(12, FPS_24), 500)
        self.assertEqual(frames_to_ms(1, FPS_24), 42)
        self.assertEqual(frames_to_ms(3, FPS_30), 100)
        self.assertEqual(frames_to_ms(1, FPS_30), 33)
        self.assertEqual(frames_to_ms(3, FPS_60), 50)
        self.assertEqual(frames_to_ms(1, FPS_60), 17)
        self.assertEqual(frames_to_ms(24000, FPS_23_976), 1001000)
        self.assertEqual(frames_to_ms(30000, FPS_29_97), 1001000)
        self.assertEqual(frames_to_ms(1, FPS_29_97), 33)
        self.assertEqual(frames_to_ms(2, FPS_29_97), 67)
        self.assertEqual(frames_to_ms(60000, FPS_59_94), 1001000)
        self.assertEqual(frames_to_ms(1, FPS_59_94), 17)
        self.assertEqual(frames_to_ms(2, FPS_59_94), 33)

    def test_bankers_rounding_and_rounding_modes(self) -> None:
        self.assertEqual(frames_to_ms(3, FPS_24), 125)
        self.assertEqual(ms_to_frames(25, FPS_60), 2)
        self.assertEqual(ms_to_frames(75, FPS_60), 4)
        self.assertEqual(ms_to_frames(30, FPS_60), 2)
        self.assertEqual(ms_to_frames(25, FPS_60, rounding="floor"), 1)
        self.assertEqual(ms_to_frames(25, FPS_60, rounding="ceil"), 2)
        self.assertEqual(ms_to_frames(75, FPS_60, rounding="floor"), 4)
        self.assertEqual(ms_to_frames(75, FPS_60, rounding="ceil"), 5)
        with self.assertRaises(ValueError):
            ms_to_frames(100, FPS_30, rounding="up")  # type: ignore[arg-type]

    def test_large_frame_counts_zero_float_drift(self) -> None:
        for fps in FPS_PRESETS.values():
            for big_frame in (1_078_920, 10_000_000, 100_000_000):
                with self.subTest(fps=fps, frames=big_frame):
                    expected = round(Fraction(big_frame * fps.denominator * 1000, fps.numerator))
                    actual = frames_to_ms(big_frame, fps)
                    self.assertEqual(actual, expected)
                    self.assertEqual(ms_to_frames(actual, fps), big_frame)

    def test_lossless_roundtrip_all_presets(self) -> None:
        for name, fps in FPS_PRESETS.items():
            with self.subTest(preset=name):
                for frame in range(0, 1000):
                    ms = frames_to_ms(frame, fps)
                    self.assertEqual(ms_to_frames(ms, fps), frame)
                for big in (1799, 1800, 17981, 17982, 107892):
                    self.assertEqual(ms_to_frames(frames_to_ms(big, fps), fps), big)


class TestSecondsConversions(unittest.TestCase):
    def test_seconds_roundtrips_and_negative_zero(self) -> None:
        self.assertEqual(seconds_to_frames(1001.0, FPS_23_976), 24000)
        self.assertEqual(seconds_to_ms(1001.0), 1001000)
        self.assertEqual(seconds_to_frames(1.001, FPS_29_97), 30)
        self.assertEqual(seconds_to_ms(1.001), 1001)
        self.assertEqual(seconds_to_frames(-0.0, FPS_24), 0)
        self.assertEqual(seconds_to_ms(-0.0), 0)
        self.assertEqual(ms_to_seconds(0), 0.0)
        self.assertEqual(frames_to_seconds(0, FPS_24), 0.0)
        self.assertEqual(frames_to_seconds(12, FPS_24), 0.5)
        self.assertEqual(ms_to_seconds(1250), 1.25)
        self.assertEqual(seconds_to_ms(Fraction(1, 8), rounding="nearest"), 125)
        self.assertEqual(seconds_to_ms(Fraction(1, 8000), rounding="ceil"), 1)
        self.assertEqual(seconds_to_ms(Fraction(1, 8000), rounding="floor"), 0)

    def test_seconds_rejects_invalid_types(self) -> None:
        for bad in (True, False, float("nan"), float("inf"), float("-inf"), -0.001, "1.0", None):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    seconds_to_ms(bad)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    seconds_to_frames(bad, FPS_24)  # type: ignore[arg-type]


class TestSmpteNdfAndDfFormattingAndParsing(unittest.TestCase):
    def test_ndf_boundaries(self) -> None:
        self.assertEqual(frames_to_timecode(0, FPS_24), "00:00:00:00")
        self.assertEqual(frames_to_timecode(23, FPS_24), "00:00:00:23")
        self.assertEqual(frames_to_timecode(24, FPS_24), "00:00:01:00")
        self.assertEqual(frames_to_timecode(25 * 3600 - 1, FPS_25), "00:59:59:24")
        self.assertEqual(frames_to_timecode(25 * 3600, FPS_25), "01:00:00:00")
        self.assertEqual(frames_to_timecode(24000, FPS_23_976), "00:16:40:00")
        self.assertEqual(frames_to_timecode(108000, FPS_29_97, drop_frame=False), "01:00:00:00")
        self.assertEqual(frames_to_timecode(1800, FPS_29_97, drop_frame=False), "00:01:00:00")

    def test_29_97_df_checkpoints(self) -> None:
        checkpoints = [
            (0, "00:00:00;00"),
            (1799, "00:00:59;29"),
            (1800, "00:01:00;02"),
            (17981, "00:09:59;29"),
            (17982, "00:10:00;00"),
            (17983, "00:10:00;01"),
            (17984, "00:10:00;02"),
            (107892, "01:00:00;00"),
            (2589408, "24:00:00;00"),
        ]
        for frame, expected_tc in checkpoints:
            with self.subTest(frame=frame, expected_tc=expected_tc):
                self.assertEqual(frames_to_timecode(frame, FPS_29_97, drop_frame=True), expected_tc)
                self.assertEqual(timecode_to_frames(expected_tc, FPS_29_97, drop_frame=True), frame)
                self.assertEqual(timecode_to_frames(expected_tc, FPS_29_97), frame)

    def test_59_94_df_checkpoints(self) -> None:
        checkpoints = [
            (0, "00:00:00;00"),
            (3599, "00:00:59;59"),
            (3600, "00:01:00;04"),
            (35963, "00:09:59;59"),
            (35964, "00:10:00;00"),
            (215784, "01:00:00;00"),
        ]
        for frame, expected_tc in checkpoints:
            with self.subTest(frame=frame, expected_tc=expected_tc):
                self.assertEqual(frames_to_timecode(frame, FPS_59_94, drop_frame=True), expected_tc)
                self.assertEqual(timecode_to_frames(expected_tc, FPS_59_94, drop_frame=True), frame)

    def test_ms_timecode_and_sweep_roundtrip(self) -> None:
        self.assertEqual(ms_to_timecode(1001000, FPS_29_97, drop_frame=False), "00:16:40:00")
        self.assertEqual(timecode_to_ms("01:00:00;00", FPS_29_97), frames_to_ms(107892, FPS_29_97))
        for fps, df in ((FPS_29_97, True), (FPS_59_94, True), (FPS_29_97, False), (FPS_23_976, False)):
            with self.subTest(fps=fps, df=df):
                for frame in range(0, 40001, 13):
                    tc = frames_to_timecode(frame, fps, drop_frame=df)
                    self.assertEqual(timecode_to_frames(tc, fps, drop_frame=df), frame)
                for edge in (1798, 1799, 1800, 1801, 3599, 3600, 17981, 17982, 35963, 35964):
                    tc = frames_to_timecode(edge, fps, drop_frame=df)
                    self.assertEqual(timecode_to_frames(tc, fps, drop_frame=df), edge)


class TestMalformedTimecodeRejection(unittest.TestCase):
    def test_component_range_and_format_attacks(self) -> None:
        bad_24: list[object] = [
            "00:60:00:00",
            "00:00:60:00",
            "00:99:00:00",
            "00:00:99:00",
            "00:00:00:24",
            "00;00;00;00",
            "00:00;00:00",
            "00:00:00.00",
            "00-00-00-00",
            "00:00:00",
            "00:00:00:00:00",
            "0:00:00:00",
            "00:0:00:00",
            "00:00:0:00",
            "00:00:00:0",
            "00:00:00:001",
            " 00:00:00:00",
            "00:00:00:00 ",
            "00:00:00:00\n",
            "+00:00:00:00",
            "00:-01:00:00",
            "00:00:00:-01",
            "00:00:00:ab",
            "００:00:00:00",
            "٠٠:00:00:00",
            "00:00:00:00\x00",
            "",
            1234,
            None,
            True,
        ]
        for bad in bad_24:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    timecode_to_frames(bad, FPS_24)  # type: ignore[arg-type]

        with self.assertRaises(ValueError):
            timecode_to_frames("00:00:00:25", FPS_25)
        with self.assertRaises(ValueError):
            timecode_to_frames("00:00:00:30", FPS_30)
        with self.assertRaises(ValueError):
            timecode_to_frames("00:00:00:60", FPS_60)
        with self.assertRaises(ValueError):
            frames_to_timecode(0, Fraction(125, 10))
        with self.assertRaises(ValueError):
            frames_to_timecode(0, 120)

    def test_dropped_df_labels_and_separator_mismatches(self) -> None:
        for bad_2997_df in ("00:01:00;00", "00:01:00;01", "00:02:00;00", "00:09:00;01", "01:01:00;00"):
            with self.subTest(tc=bad_2997_df):
                with self.assertRaises(ValueError):
                    timecode_to_frames(bad_2997_df, FPS_29_97)
        for bad_5994_df in ("00:01:00;00", "00:01:00;01", "00:01:00;02", "00:01:00;03"):
            with self.subTest(tc=bad_5994_df):
                with self.assertRaises(ValueError):
                    timecode_to_frames(bad_5994_df, FPS_59_94)

        self.assertEqual(timecode_to_frames("00:01:00;04", FPS_59_94), 3600)
        self.assertEqual(timecode_to_frames("00:10:00;03", FPS_59_94), 35967)

        for non_df_fps in (FPS_23_976, FPS_24, FPS_25, FPS_30, FPS_50, FPS_60):
            with self.subTest(fps=non_df_fps):
                with self.assertRaises(ValueError):
                    timecode_to_frames("00:00:00;00", non_df_fps)
        with self.assertRaises(ValueError):
            timecode_to_frames("00:00:00;00", FPS_29_97, drop_frame=False)
        with self.assertRaises(ValueError):
            timecode_to_frames("00:00:00:00", FPS_29_97, drop_frame=True)


class TestNegativeAndSignedOffsets(unittest.TestCase):
    def test_disallowed_by_default(self) -> None:
        with self.assertRaises(ValueError):
            frames_to_ms(-1, FPS_24)
        with self.assertRaises(ValueError):
            ms_to_frames(-1, FPS_24)
        with self.assertRaises(ValueError):
            seconds_to_ms(-0.001)
        with self.assertRaises(ValueError):
            frames_to_timecode(-1, FPS_24)
        for bad_tc in ("-00:00:00:01", "-00:00:00:00", "-00:01:00;02"):
            with self.subTest(tc=bad_tc):
                with self.assertRaises(ValueError):
                    timecode_to_frames(bad_tc, FPS_29_97)

    def test_allowed_when_enabled(self) -> None:
        self.assertEqual(frames_to_ms(-1, FPS_24, allow_negative=True), -42)
        self.assertEqual(ms_to_frames(-42, FPS_24, allow_negative=True), -1)
        self.assertEqual(frames_to_timecode(-1, FPS_24, allow_negative=True), "-00:00:00:01")
        self.assertEqual(timecode_to_frames("-00:00:00:01", FPS_24, allow_negative=True), -1)
        self.assertEqual(
            frames_to_timecode(-1800, FPS_29_97, drop_frame=True, allow_negative=True),
            "-00:01:00;02",
        )
        self.assertEqual(
            timecode_to_frames("-00:01:00;02", FPS_29_97, allow_negative=True),
            -1800,
        )
        self.assertEqual(frames_to_timecode(0, FPS_24, allow_negative=True), "00:00:00:00")
        self.assertEqual(timecode_to_frames("-00:00:00:00", FPS_24, allow_negative=True), 0)
        with self.assertRaises(ValueError):
            timecode_to_frames("00:-01:00:00", FPS_24, allow_negative=True)


class TestBoolAndNonFiniteInputs(unittest.TestCase):
    def test_bool_and_float_rejected_on_int_slots(self) -> None:
        for bad_int in (True, False, 1.0, 1.5, float("nan"), float("inf"), "1", None):
            with self.subTest(bad_int=bad_int):
                with self.assertRaises(ValueError):
                    frames_to_ms(bad_int, FPS_24)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    ms_to_frames(bad_int, FPS_24)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    ms_to_seconds(bad_int)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    frames_to_seconds(bad_int, FPS_24)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    frame_tolerance_ms(FPS_24, bad_int)  # type: ignore[arg-type]

        with self.assertRaises(ValueError):
            frames_to_ms(0, FPS_24, allow_negative=1)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            frames_to_timecode(0, FPS_24, drop_frame=1)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            timecode_to_frames("00:00:00:00", FPS_24, drop_frame="no")  # type: ignore[arg-type]

    def test_json_safety_and_dataclass(self) -> None:
        tc = Timecode.from_ms(1001, "29.97", drop_frame=True)
        self.assertEqual(tc.frames, 30)
        self.assertEqual(tc.fps, FPS_29_97)
        self.assertEqual(tc.to_ms(), 1001)
        self.assertEqual(str(tc), "00:00:01;00")
        self.assertEqual(Timecode.parse("00:01:00;02", "29.97").frames, 1800)
        self.assertTrue(Timecode.from_seconds(1.001, "29.97").within_tolerance("00:00:01:01"))
        self.assertTrue(
            Timecode(0, FPS_24).within_tolerance(Timecode(0, FPS_30))
        )
        payload = {"ms": tc.to_ms(), "seconds": tc.to_seconds(), "tc": tc.to_string()}
        self.assertIn('"tc": "00:00:01;00"', json.dumps(payload, allow_nan=False))


class TestToleranceHelpers(unittest.TestCase):
    def test_frame_tolerance_ms_values(self) -> None:
        self.assertEqual(frame_tolerance_ms(FPS_23_976), 42)
        self.assertEqual(frame_tolerance_ms(FPS_29_97), 34)
        self.assertEqual(frame_tolerance_ms(FPS_59_94), 17)
        self.assertEqual(frame_tolerance_ms(FPS_24), 42)
        self.assertEqual(frame_tolerance_ms(FPS_25), 40)
        self.assertEqual(frame_tolerance_ms(FPS_30), 34)
        self.assertEqual(frame_tolerance_ms(FPS_50), 20)
        self.assertEqual(frame_tolerance_ms(FPS_60), 17)
        self.assertEqual(frame_tolerance_ms(FPS_29_97, 0), 0)

    def test_ntsc_1_frame_step_and_2_frame_rejection(self) -> None:
        # Critical 29.97 case: frame 1 = 33ms, frame 2 = 67ms (34ms apart)
        self.assertTrue(ms_within_tolerance(33, 67, FPS_29_97, 1))
        self.assertTrue(ms_within_tolerance(0, 42, FPS_23_976, 1))
        self.assertTrue(ms_within_tolerance(0, 17, FPS_59_94, 1))
        self.assertTrue(seconds_within_tolerance(0.033, 0.067, FPS_29_97, 1))
        self.assertTrue(seconds_within_tolerance(0.0, 0.042, FPS_23_976, 1))

        # 2-frame gaps must fail at tolerance_frames=1 and pass at tolerance_frames=2
        self.assertFalse(ms_within_tolerance(0, 83, FPS_23_976, 1))
        self.assertFalse(ms_within_tolerance(0, 67, FPS_29_97, 1))
        self.assertFalse(ms_within_tolerance(17, 83, FPS_29_97, 1))
        self.assertFalse(ms_within_tolerance(0, 33, FPS_59_94, 1))
        self.assertTrue(ms_within_tolerance(0, 67, FPS_29_97, 2))

        # Zero tolerance
        self.assertTrue(frames_within_tolerance(10, 10, 0))
        self.assertFalse(frames_within_tolerance(10, 11, 0))
        self.assertTrue(timecodes_within_tolerance("00:00:59;29", "00:01:00;02", FPS_29_97, 1))
        self.assertFalse(timecodes_within_tolerance("00:00:59;28", "00:01:00;02", FPS_29_97, 1))

    def test_invalid_tolerance_rejected(self) -> None:
        for bad_tol in (-1, True, False, 1.0, 1.5, float("nan"), float("inf"), "1"):
            with self.subTest(bad_tol=bad_tol):
                with self.assertRaises(ValueError):
                    frame_tolerance_ms(FPS_29_97, bad_tol)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    frames_within_tolerance(0, 0, bad_tol)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    ms_within_tolerance(0, 0, FPS_29_97, bad_tol)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    seconds_within_tolerance(0.0, 0.0, FPS_29_97, bad_tol)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    timecodes_within_tolerance("00:00:00:00", "00:00:00:00", FPS_30, bad_tol)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
