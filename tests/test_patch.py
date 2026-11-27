"""Patching a damaged typed payload: Patch.java overlays fresh copies of the damaged lines.

The flow is the real repair loop: pack a tiny repo, damage the payload the way a typing run does
(CRC-damaged lines, dropped runs, a line mangled to garbage), diagnose with Patch.java, cut a patch
with hid_patch.py, apply it, and require the repaired payload to unpack byte-identically.
Run:  .venv/bin/python -m unittest discover -s tests -v
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PACK = ROOT / "hid_pack.py"
PATCHER = ROOT / "hid_patch.py"
JAVA = ROOT / "Patch.java"


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    kw.setdefault("capture_output", True)
    kw.setdefault("text", True)
    return subprocess.run([str(c) for c in cmd], **kw)


def git(repo: Path, *args: str) -> None:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    r = subprocess.run(["git", "-c", "commit.gpgsign=false", "-C", str(repo), *args], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr


def pack(repo: Path, out: Path) -> Path:
    r = run([sys.executable, PACK, "--repo", repo, "-o", out], cwd=ROOT)
    assert r.returncode == 0, r.stderr
    return out


def data_lines(payload: Path) -> list[str]:
    lines = [l.strip() for l in payload.read_text().splitlines()]
    b = next(i for i, l in enumerate(lines) if l.endswith("-----BEGIN HID PAYLOAD-----"))
    e = next(i for i, l in enumerate(lines) if l.endswith("-----END HID PAYLOAD-----"))
    return [l for l in lines[b + 1:e] if l and ": " not in l]


def damage(payload: Path, damaged: Path, crc_seqs: list[int], drop: tuple[int, int], garbage: int) -> None:
    lines = payload.read_text().splitlines()
    b = next(i for i, l in enumerate(lines) if l.strip().endswith("-----BEGIN HID PAYLOAD-----"))
    e = next(i for i, l in enumerate(lines) if l.strip().endswith("-----END HID PAYLOAD-----"))
    out = lines[:b + 1]
    for l in lines[b + 1:e]:
        t = l.strip()
        if not t or ": " in t:
            out.append(l)
            continue
        seq = int(t[:4])
        if seq in crc_seqs:
            body = ("A" if t[4] != "A" else "B") + t[5:-8]
            out.append(f"{seq:04d}{body}{t[-8:]}")
        elif drop[0] <= seq <= drop[1]:
            continue
        elif seq == garbage:
            out.append("this line got eaten by the editor")
        else:
            out.append(l)
    out += lines[e:]
    damaged.write_text("\n".join(out) + "\n", encoding="ascii")


class TestPatch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp()
        r = run(["javac", "--release", "8", "-d", cls.tmpdir, JAVA, ROOT / "Unpack.java"], cwd=ROOT)
        assert r.returncode == 0, r.stderr
        cls.patch_cp = cls.tmpdir

    def repair(self, tmp: Path):
        repo = tmp / "repo"
        (repo / "src").mkdir(parents=True)
        git(repo, "init", "-q")
        (repo / "src" / "Main.java").write_text("class Main {}\n")
        (repo / "src" / "a.bin").write_bytes(os.urandom(2500))
        (repo / "src" / "b.bin").write_bytes(os.urandom(2500))
        (repo / "README.md").write_text("hi\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "t")
        payload = pack(repo, tmp / "payload.txt")
        dls = data_lines(payload)
        n = len(dls)
        self.assertGreater(n, 20, f"payload too small to damage in all ways: {n} lines")

        # damage it the way a typing run does
        damaged = tmp / "damaged.txt"
        crc_seqs = [2, n - 1]
        drop = (5, 8)
        damage(payload, damaged, crc_seqs=crc_seqs, drop=drop, garbage=10)

        # diagnose: Patch.java names every damaged seq
        r = run(["java", "-cp", self.patch_cp, "Patch", damaged], cwd=tmp)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        need = [l for l in r.stderr.splitlines() if l.startswith("NEED: ")][0][len("NEED: "):]

        # cut the patch from the canonical payload and apply
        patch = tmp / "patch.1.txt"
        r = run([sys.executable, PATCHER, payload, need, "-o", patch], cwd=tmp)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for seq_txt in patch.read_text().splitlines():
            if len(seq_txt) > 13 and seq_txt[:4].isdigit():
                body = seq_txt[4:-8]
                self.assertEqual(f"{zlib.crc32(body.encode()) & 0xFFFFFFFF:08x}", seq_txt[-8:].lower())
        r = run(["java", "-cp", self.patch_cp, "Patch", damaged, "--apply", patch], cwd=tmp)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        fixed = tmp / (damaged.stem + "-fixed.txt")
        self.assertTrue(fixed.exists())

        # the repaired payload unpacks byte-identically to the canonical one
        r = run(["java", "-cp", self.patch_cp, "Unpack", fixed, "out"], cwd=tmp)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = run(["java", "-cp", self.patch_cp, "Unpack", payload, "canonical"], cwd=tmp)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        cmp = run(["diff", "-r", tmp / "out", tmp / "canonical"])
        self.assertEqual(cmp.returncode, 0, cmp.stdout + cmp.stderr)

        # a second diagnose of the fixed payload is clean
        r = run(["java", "-cp", self.patch_cp, "Patch", fixed], cwd=tmp)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_repair_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            self.repair(Path(td))


if __name__ == "__main__":
    unittest.main()
