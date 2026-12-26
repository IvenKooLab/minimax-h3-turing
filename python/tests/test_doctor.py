"""Offline tests for ComfyUI queue and local model preflight checks."""

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from h3turing.doctor import check_queue_clean, check_weights  # noqa: E402


class TestQueue(unittest.TestCase):
    def check(self, payload):
        response = io.BytesIO(json.dumps(payload).encode())
        with patch("urllib.request.urlopen", return_value=response):
            return check_queue_clean()

    def test_only_two_empty_arrays_mean_clean(self):
        self.assertTrue(self.check({"queue_running": [], "queue_pending": []}).ok)
        for key in ("queue_running", "queue_pending"):
            with self.subTest(key=key):
                payload = {"queue_running": [], "queue_pending": []}
                payload[key].append(["job"])
                result = self.check(payload)
                self.assertFalse(result.ok)
                self.assertIn(key.removeprefix("queue_") + "=1", result.detail)

    def test_missing_or_malformed_queue_is_not_clean(self):
        for payload in ({}, [], {"queue_running": []}, {"queue_pending": []},
                        {"queue_running": {}, "queue_pending": []},
                        {"queue_running": [], "queue_pending": ""},
                        {"queue_running": None, "queue_pending": []}):
            with self.subTest(payload=payload):
                result = self.check(payload)
                self.assertFalse(result.ok)
                self.assertIn("/queue", result.detail)


class TestWeights(unittest.TestCase):
    def test_skip_empty_files_directories_and_partial_downloads(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "text_encoders"
            folder.mkdir()
            (folder / "qwen3vl_4b.safetensors").touch()
            (folder / "qwen3vl_4b_fp8.safetensors").mkdir()
            (folder / "qwen3vl_4b.safetensors.part").write_bytes(b"partial")
            self.assertFalse(any(c.ok for c in check_weights(tmp)))

    def test_find_nested_weights_case_insensitively(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "loras" / "MiniMax" / "Turbo"
            folder.mkdir(parents=True)
            (folder / "h3_FL2V_Turbo_4Step_v1.SafeTensors").write_bytes(b"weight")
            self.assertEqual([c.name for c in check_weights(tmp) if c.ok],
                             ["weights:loras/fl2v_turbo_4step"])
