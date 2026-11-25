"""Resuming a stopped typing run: main.py --from-seq types the payload from data line SEQ on.

The HID device is a plain file here (HID_DEVICE), so the test can compare the exact reports sent.
Run:  .venv/bin/python -m unittest discover -s tests -v
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PACK = ROOT / "hid_pack.py"
MAIN = ROOT / "main.py"
DATA_LINE = re.compile(r"^(\d{4})[A-Za-z0-9+/=]+[0-9a-f]{8}$")

try:  # main.py needs the Pi's runtime deps; the rest of the suite does not
    import tqdm  # noqa: F401
    import dotenv  # noqa: F401

    HAVE_DEPS = True
except ModuleNotFoundError:
    HAVE_DEPS = False


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def git(repo: Path, *args: str) -> None:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    r = subprocess.run(["git", "-c", "commit.gpgsign=false", "-C", str(repo), *args], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr


def type_out(payload: Path, device: Path, *flags: str) -> subprocess.CompletedProcess:
    """Type `payload` into a fake /dev/hidg0 (a plain file) and return the run result."""
    device.write_bytes(b"")
    return run(
        [sys.executable, str(MAIN), str(payload), "--key-press-sleep", "0.0001", "--key-release-sleep", "0.0001", *flags],
        env={**os.environ, "HID_DEVICE": str(device)},
    )


@unittest.skipUnless(HAVE_DEPS, "main.py needs tqdm + python-dotenv (requirements.txt)")
class ResumeFromSeq(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="hidpack-resume-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        repo = self.tmp / "repo"
        (repo / "src").mkdir(parents=True)
        (repo / "src" / "A.java").write_text("class A {}\n")
        (repo / "README.md").write_text("hello\n")
        git(repo, "init", "-q", "-b", "main")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "base")
        (repo / "src" / "B.java").write_text("class B {}\n")
        import random

        (repo / "src" / "blob.bin").write_bytes(random.Random(3).randbytes(8_000))  # incompressible: several data lines
        self.payload = self.tmp / "payload.txt"
        r = run([sys.executable, str(PACK), "--repo", str(repo), "-o", str(self.payload)])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.lines = self.payload.read_text().split("\n")
        self.idx = [i for i, ln in enumerate(self.lines) if DATA_LINE.match(ln)]
        self.assertGreater(len(self.idx), 3, "payload too small to cut")

    def tail(self, seq: int) -> str:
        """The payload text from data line `seq` on, produced independently of main.py."""
        return "\n".join(self.lines[self.idx[seq - 1]:])

    def test_reports_match_typing_the_tail_alone(self) -> None:
        seq = 3
        whole, alone = self.tmp / "dev-whole", self.tmp / "dev-alone"
        r = type_out(self.payload, whole, "--from-seq", str(seq))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"resume at seq {seq:04d}", r.stderr)

        tail = self.tmp / "tail.txt"
        tail.write_text(self.tail(seq))
        r = type_out(tail, alone)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(whole.read_bytes(), alone.read_bytes(), "--from-seq must type exactly the tail")
        self.assertEqual(len(whole.read_bytes()), 16 * len(self.tail(seq)), "press + release (8 bytes each) per char")

    def test_seq_1_starts_at_the_first_data_line(self) -> None:
        whole, alone = self.tmp / "dev-whole", self.tmp / "dev-alone"
        self.assertEqual(type_out(self.payload, whole, "--from-seq", "1").returncode, 0)
        tail = self.tmp / "tail.txt"
        tail.write_text(self.tail(1))
        self.assertEqual(type_out(tail, alone).returncode, 0)
        self.assertEqual(whole.read_bytes(), alone.read_bytes(), "seq 0001 drops the header, nothing else")

    def test_unknown_seq_types_nothing(self) -> None:
        device = self.tmp / "dev"
        r = type_out(self.payload, device, "--from-seq", "9999")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no payload line starts with that number", r.stderr)
        self.assertEqual(device.read_bytes(), b"", "nothing may be typed on a bad seam")
