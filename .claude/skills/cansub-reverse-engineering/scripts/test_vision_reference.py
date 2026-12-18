"""Regression tests for vision_reference.py clock-test mode."""
from __future__ import annotations

import argparse
import importlib.util
import io
import sys
import types
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent


def _load_vision_reference():
    # Stub optional/heavy imports that the clock-test path does not need.
    matplotlib = types.ModuleType("matplotlib")
    matplotlib.use = lambda *args, **kwargs: None
    sys.modules.setdefault("matplotlib", matplotlib)
    sys.modules.setdefault("matplotlib.pyplot", types.ModuleType("matplotlib.pyplot"))
    common = types.ModuleType("common")
    common.COLOR_REFERENCE = "#000000"
    sys.modules.setdefault("common", common)
    spec = importlib.util.spec_from_file_location(
        "vision_reference", SCRIPTS_DIR / "vision_reference.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("offset", "expected_tz"),
    [(7.0, "UTC+07:00"), (-5.5, "UTC-05:30")],
)
def test_measure_clock_display_utc_offset(offset, expected_tz):
    v = _load_vision_reference()

    cv2 = types.ModuleType("cv2")
    cv2.CAP_PROP_POS_MSEC = 0
    cv2.createCLAHE = lambda **kwargs: None
    sys.modules["cv2"] = cv2
    rapidocr = types.ModuleType("rapidocr")
    rapidocr.RapidOCR = lambda: object()
    sys.modules["rapidocr"] = rapidocr

    v.probe_time_anchors = lambda video: {"creationdate": None, "creation_time": None}

    class FakeCapture:
        def read(self):
            return False, None

        def get(self, prop):
            return 0

        def release(self):
            pass

    v.open_video = lambda video: FakeCapture()
    args = argparse.Namespace(
        video="clip.mov",
        measure_clock="10,10,100,20",
        display_utc_offset=offset,
        start_epoch=1700000000.0,
        time_offset=0.0,
    )
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = v.measure_clock(args, args.start_epoch)

    # No frames in the fake clip: measure_clock reports the expected error
    # after resolving the display timezone.
    assert rc == 1
    assert f"display tz {expected_tz}" in out.getvalue()
