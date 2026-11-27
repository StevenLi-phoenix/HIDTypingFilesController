#!/usr/bin/env python3
"""Cut a repair patch for Patch.java out of a good hid_pack payload.

The patch carries fresh copies of just the damaged data lines, in the same
"0001<256 base64><8 crc32>" format; Patch.java overlays them onto the typed copy.

Usage:
  hid_patch.py MAIN.txt "16,747-750,1518" -o patch.1.txt        # explicit seq spec
  hid_patch.py MAIN.txt --from-needs needs.txt -o patch.1.txt   # a paste of Patch.java's output
  hid_patch.py MAIN.txt ... -n                                  # preview only
  hid_patch.py MAIN.txt ... --split 15000 -o patch-parts        # parts under CHARS chars

--from-needs understands any pasted diagnostic text: every "seq NNNN" and
"seq NNNN-NNNN" occurrence, plus a "NEED: 0016,0747-0750,..." line, is collected.
The main payload is fully validated first (per-line CRC, line count, sha256), so
patch lines are guaranteed to be the canonical ones.
"""
import argparse, base64, gzip, hashlib, re, sys, zlib
from pathlib import Path

LINE_RE = re.compile(r"^(\d{4})([A-Za-z0-9+/=]{1,})([0-9a-fA-F]{8})$")


def read_text(p: Path) -> str:
    b = p.read_bytes()
    if b[:2] == b"\xff\xfe":
        return b[2:].decode("utf-16-le", errors="replace")
    if b[:2] == b"\xfe\xff":
        return b[2:].decode("utf-16-be", errors="replace")
    return b.decode("latin-1")


def parse_payload(text: str):
    lines = text.splitlines()
    begin = end = None
    for i, l in enumerate(lines):
        t = l.strip()
        if begin is None and t.endswith("-----BEGIN HID PAYLOAD-----"):
            begin = i
        elif begin is not None and t.endswith("-----END HID PAYLOAD-----"):
            end = i
            break
    if begin is None or end is None:
        sys.exit("not a hid_pack payload")
    head, data = {}, {}
    for i in range(begin + 1, end):
        l = lines[i].strip()
        if not l:
            continue
        m = LINE_RE.match(l)
        if not m:
            if ": " in l:
                k, v = l.split(": ", 1)
                head[k] = v
            continue
        seq, data_b64, crc = int(m.group(1)), m.group(2), m.group(3).lower()
        if zlib.crc32(data_b64.encode("ascii")) & 0xFFFFFFFF != int(crc, 16):
            sys.exit(f"main payload seq {seq:04d}: CRC mismatch - this copy is not canonical")
        if seq in data:
            sys.exit(f"main payload: seq {seq:04d} appears twice")
        data[seq] = data_b64
    total = int(head.get("lines", "0"))
    if not data or min(data) != 1 or max(data) != total or len(data) != total:
        sys.exit(f"main payload incomplete: {len(data)} data lines, header claims {total}")
    try:
        gz = base64.b64decode("".join(data[q] for q in range(1, total + 1)))
    except Exception as e:
        sys.exit(f"main payload base64 broken: {e}")
    sha = hashlib.sha256(gz).hexdigest()
    if sha != head.get("sha256", "").lower():
        sys.exit(f"main payload sha256 mismatch: header {head.get('sha256')}, computed {sha} - not canonical")
    try:
        blob = gzip.decompress(gz)
        assert blob[:5] == b"HIDP\x01"
    except Exception as e:
        sys.exit(f"main payload archive broken: {e}")
    return head, data


def parse_seqspec(spec: str):
    out = set()
    for tok in spec.split(","):
        tok = tok.strip()
        if not tok:
            continue
        if "-" in tok:
            a, b = tok.split("-", 1)
            out.update(range(int(a), int(b) + 1))
        else:
            out.add(int(tok))
    return out


def seqs_from_needs(text: str):
    out = set()
    for a, b in re.findall(r"seq\s+(\d{4})(?:-(\d{4}))?", text):
        out.add(int(a))
        if b:
            out.update(range(int(a), int(b) + 1))
    m = re.search(r"NEED:\s*([0-9,\-]+)", text)
    if m:
        out |= parse_seqspec(m.group(1))
    return sorted(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("main", type=Path)
    ap.add_argument("seqspec", nargs="?", help="e.g. 16,747-750,1518")
    ap.add_argument("--from-needs", type=Path, help="file with pasted Patch.java diagnostics")
    ap.add_argument("-o", "--out", type=Path, default=Path("patch.1.txt"))
    ap.add_argument("--split", type=int, metavar="CHARS", help="split into parts of at most CHARS chars")
    ap.add_argument("-n", "--dry-run", action="store_true", help="preview only")
    a = ap.parse_args()

    head, data = parse_payload(read_text(a.main))
    sha8 = head.get("sha256", "?")[:8]
    if a.from_needs:
        seqs = seqs_from_needs(a.from_needs.read_text(errors="replace"))
    elif a.seqspec:
        seqs = sorted(parse_seqspec(a.seqspec))
    else:
        ap.error("give a seq spec or --from-needs")
    missing = [q for q in seqs if q not in data]
    if missing:
        sys.exit(f"seqs outside payload: {missing}")
    bad = [q for q in seqs if not (1 <= q <= int(head["lines"]))]
    if bad:
        sys.exit(f"seqs out of range 1..{head['lines']}: {bad}")

    lines = [f"{q:04d}{data[q]}{zlib.crc32(data[q].encode('ascii')) & 0xFFFFFFFF:08x}" for q in seqs]
    body = ["-----BEGIN HID PAYLOAD-----",
            f"note: repair patch of {a.main.name} (sha256 {sha8}), {len(lines)} lines",
            "note: type into the same folder as the damaged payload, then: java Patch <main> --apply <this>",
            *lines,
            "-----END HID PAYLOAD-----"]
    chars = sum(len(x) + 1 for x in body)
    est = chars / 61.5 / 60
    print(f"{len(lines)} lines, {chars} chars, ~{est:.0f} min at 61.5 char/s")
    if a.dry_run:
        return

    parts = [body]
    if a.split:
        parts = []
        cur = ["-----BEGIN HID PAYLOAD-----", "note: repair patch part of " + a.main.name]
        cur_chars = sum(len(x) + 1 for x in cur)
        for l in lines:
            if cur_chars + len(l) + 1 > a.split and len(cur) > 2:
                parts.append(cur + ["-----END HID PAYLOAD-----"])
                cur = ["-----BEGIN HID PAYLOAD-----", "note: repair patch part of " + a.main.name]
                cur_chars = sum(len(x) + 1 for x in cur)
            cur.append(l)
            cur_chars += len(l) + 1
        parts.append(cur + ["-----END HID PAYLOAD-----"])
    if len(parts) == 1:
        a.out.write_text("\n".join(parts[0]) + "\n", encoding="ascii")
        print(f"wrote {a.out} ({chars} chars)")
    else:
        out = a.out
        stem = out.stem if out.suffix else out.name
        parent = out.parent if out.suffix else Path(".")
        for i, part in enumerate(parts, 1):
            p = parent / f"{stem}.{i}.txt"
            n = sum(1 for x in part if not x.startswith("note:") and not x.startswith("-"))
            c = sum(len(x) + 1 for x in part)
            p.write_text("\n".join(part) + "\n", encoding="ascii")
            print(f"wrote {p} ({n} lines, {c} chars)")


if __name__ == "__main__":
    main()
