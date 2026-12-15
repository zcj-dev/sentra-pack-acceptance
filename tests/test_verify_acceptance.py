"""Offline tests for verify_acceptance.py (stdlib only)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from verify_acceptance import canonical_hash  # noqa: E402


class TestCanonicalHash(unittest.TestCase):
    def test_ignores_integrity_block(self):
        a = {"a": 1, "integrity": {"sha256": "deadbeef"}}
        b = {"a": 1, "integrity": {"sha256": "other"}}
        self.assertEqual(canonical_hash(a), canonical_hash(b))

    def test_is_order_independent(self):
        a = {"a": 1, "b": 2}
        b = {"b": 2, "a": 1}
        self.assertEqual(canonical_hash(a), canonical_hash(b))

    def test_changes_when_content_changes(self):
        a = {"a": 1, "body": "hello"}
        b = {"a": 1, "body": "hello!"}
        self.assertNotEqual(canonical_hash(a), canonical_hash(b))

    def test_is_deterministic(self):
        d = {"x": [1, 2, {"y": "z"}], "n": 3}
        self.assertEqual(canonical_hash(d), canonical_hash(d))


class TestVerifyAcceptanceCli(unittest.TestCase):
    def _run(self, evidence_path):
        """Run verify_acceptance.py in a child process; force UTF-8 on Windows."""
        import os
        import subprocess

        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        return subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parent.parent / "verify_acceptance.py"),
             str(evidence_path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
        )

    def _write_evidence(self, tmp: Path, tamper: bool = False) -> Path:
        payload = {"a": 1, "body": "sample", "integrity": {}}
        payload["integrity"] = {"algorithm": "SHA-256", "sha256": canonical_hash(payload)}
        if tamper:
            payload["body"] = "changed"
        p = tmp / "evidence-test.json"
        p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return p

    def test_intact_evidence_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._write_evidence(Path(tmp))
            r = self._run(p)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("PASS", r.stdout)

    def test_tampered_evidence_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._write_evidence(Path(tmp), tamper=True)
            r = self._run(p)
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertIn("FAIL", r.stdout)


if __name__ == "__main__":
    unittest.main()
