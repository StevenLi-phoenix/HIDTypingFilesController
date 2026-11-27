import java.io.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.*;
import java.security.MessageDigest;
import java.util.*;
import java.util.zip.*;

/*
 * Repairs a typed hid_pack payload whose lines were damaged in typing, using patch files that
 * carry fresh copies of just the damaged lines. ASCII only and no tabs: it is itself typed.
 *   cp Patch.txt Patch.java && javac Patch.java   (Java 8 compatible)
 *   java Patch main.txt                                          # diagnose only: what is wrong
 *   java Patch main.txt --apply patch.1.txt [--apply patch.2.txt] [--dry-run] [--out fixed.txt]
 * A patch file holds data lines ("0001<256 base64><8 crc32>") of the SAME payload, copied from a
 * fresh pack on the packing machine; the BEGIN/END markers and header lines may be present and
 * are ignored. Every patch line must pass its own CRC32. The repair walks the main file's data
 * lines in order with an expected seq counter: a line is kept if it parses, its CRC passes and its
 * seq is the expected one; otherwise that seq must come from the patch. A run of missing seqs is
 * filled from the patch when it covers them wholesale. Extra unparseable lines (editor garbage)
 * are dropped when the file has more data lines than the header claims. Success is proven by the
 * header's sha256 over the rebuilt stream. --dry-run writes nothing. Output defaults to
 * <main>-fixed.txt; validate it with "java Unpack <fixed> . --dry-run" before unpacking.
 * Exit 0 ok / 1 usage or IO / 2 still broken (a NEED: line names the seqs to retype next).
 */
public class Patch {
  static final String BEGIN = "-----BEGIN HID PAYLOAD-----";
  static final String END = "-----END HID PAYLOAD-----";

  static class Slot { int seq = -1; String data; boolean crcOk; }

  public static void main(String[] args) {
    String mainFile = null, outFile = null;
    List<String> patches = new ArrayList<>();
    boolean dry = false;
    for (int i = 0; i < args.length; i++) {
      String a = args[i];
      if (a.equals("--dry-run")) dry = true;
      else if (a.equals("--apply") && i + 1 < args.length) patches.add(args[++i]);
      else if (a.equals("--out") && i + 1 < args.length) outFile = args[++i];
      else if (mainFile == null) mainFile = a;
      else { usage(); }
    }
    if (mainFile == null) usage();
    if (outFile == null) {
      String n = Paths.get(mainFile).getFileName().toString();
      int dot = n.lastIndexOf('.');
      outFile = (dot > 0 ? n.substring(0, dot) : n) + "-fixed.txt";
    }
    try {
      Map<Integer, String> patch = new TreeMap<>();
      for (String p : patches) loadPatch(Paths.get(p), patch);
      System.exit(run(Paths.get(mainFile), Paths.get(outFile), patch, dry));
    } catch (IOException e) {
      System.err.println("ERROR: " + e);
      System.exit(1);
    }
  }

  static void usage() {
    System.err.println("usage: java Patch main.txt [--apply patch.txt]... [--dry-run] [--out fixed.txt]");
    System.exit(1);
  }

  // Same lenient read as Unpack: Notepad may have saved UTF-8 (BOM) or "Unicode" (UTF-16).
  static String readText(Path p) throws IOException {
    byte[] b = Files.readAllBytes(p);
    int b0 = b.length > 0 ? b[0] & 0xFF : 0, b1 = b.length > 1 ? b[1] & 0xFF : 0;
    if (b0 == 0xFF && b1 == 0xFE) return new String(b, 2, b.length - 2, StandardCharsets.UTF_16LE);
    if (b0 == 0xFE && b1 == 0xFF) return new String(b, 2, b.length - 2, StandardCharsets.UTF_16BE);
    return new String(b, StandardCharsets.ISO_8859_1);
  }

  static void loadPatch(Path file, Map<Integer, String> patch) throws IOException {
    String[] raw = readText(file).split("\r?\n", -1);
    int n = 0, first = -1, last = -1;
    for (int i = 0; i < raw.length; i++) {
      String l = raw[i].trim();
      if (l.isEmpty() || l.endsWith(BEGIN) || l.endsWith(END)) continue;
      if (l.indexOf(": ") > 0) continue;  // header or comment line, ignored
      if (l.length() < 13 || !l.substring(0, 4).matches("[0-9]{4}")) {
        die(file, i + 1, "not a payload line: " + shortOf(l));
      }
      int seq = Integer.parseInt(l.substring(0, 4));
      String data = l.substring(4, l.length() - 8);
      CRC32 c32 = new CRC32();
      c32.update(data.getBytes(StandardCharsets.US_ASCII));
      if (!String.format("%08x", c32.getValue()).equalsIgnoreCase(l.substring(l.length() - 8))) {
        die(file, i + 1, String.format("seq %04d fails its own CRC32 -- the patch itself is mistyped, retype it", seq));
      }
      if (patch.containsKey(seq)) die(file, i + 1, String.format("seq %04d given twice", seq));
      patch.put(seq, data);
      n++;
      if (first < 0) first = seq;
      last = seq;
    }
    System.out.println("patch " + file.getFileName() + ": " + n + " lines"
        + (n > 0 ? " (seq " + String.format("%04d", first) + ".." + String.format("%04d", last) + ")" : ""));
  }

  static void die(Path f, int line, String msg) {
    System.err.println("patch " + f.getFileName() + " line " + line + ": " + msg);
    System.exit(2);
  }

  static int run(Path src, Path dst, Map<Integer, String> patch, boolean dry) throws IOException {
    String[] raw = readText(src).split("\r?\n", -1);
    int begin = -1, end = -1;
    for (int i = 0; i < raw.length; i++) {
      String t = raw[i].trim();
      if (begin < 0 && t.endsWith(BEGIN)) begin = i;
      else if (begin >= 0 && t.endsWith(END)) { end = i; break; }
    }
    if (begin < 0) { System.err.println("no BEGIN marker: is this a hid_pack payload?"); return 2; }
    if (end < 0) { System.err.println("no END marker: the payload was cut off, retype the tail"); return 2; }

    Map<String, String> head = new HashMap<>();
    List<Integer> slotFile = new ArrayList<>();   // 1-based file line of each physical data line
    List<Slot> slots = new ArrayList<>();
    for (int i = begin + 1; i < end; i++) {
      String l = raw[i].trim();
      if (l.isEmpty()) continue;
      if (l.indexOf(':') >= 0) {  // header line; base64 never contains ':'
        int c = l.indexOf(": ");
        if (c > 0) head.put(l.substring(0, c), l.substring(c + 2).trim());
        continue;
      }
      Slot s = new Slot();
      if (l.length() >= 13 && l.substring(0, 4).matches("[0-9]{4}")) {
        s.seq = Integer.parseInt(l.substring(0, 4));
        s.data = l.substring(4, l.length() - 8);
        CRC32 c32 = new CRC32();
        c32.update(s.data.getBytes(StandardCharsets.US_ASCII));
        s.crcOk = String.format("%08x", c32.getValue()).equalsIgnoreCase(l.substring(l.length() - 8));
      }
      slotFile.add(i + 1);
      slots.add(s);
    }
    int total = parseInt(head.get("lines"));
    if (total < 0) { System.err.println("header has no usable lines: value"); return 2; }

    List<String> notes = new ArrayList<>(), problems = new ArrayList<>();
    List<Integer> need = new ArrayList<>();
    Map<Integer, String> rebuilt = new TreeMap<>();
    int expect = 1, kept = 0, fromPatch = 0, dropped = 0;
    boolean garbage = slots.size() > total;  // editor inserted lines: an unparseable one is garbage
    for (int j = 0; j < slots.size(); j++) {
      Slot s = slots.get(j);
      String at = "file line " + slotFile.get(j);
      if (expect > total) { problems.add(at + ": extra data line beyond lines=" + total); break; }
      if (s.seq == expect && s.crcOk) { rebuilt.put(expect++, s.data); kept++; continue; }
      if (s.seq > expect && s.crcOk) {
        boolean covered = true;
        for (int q = expect; q < s.seq && covered; q++) covered = patch.containsKey(q);
        if (covered) {
          for (int q = expect; q < s.seq; q++) { rebuilt.put(q, patch.get(q)); fromPatch++; }
          notes.add("filled " + missing(expect, s.seq - 1) + " before " + at + " from patch");
        } else {
          for (int q = expect; q < s.seq; q++) need.add(q);
        }
        rebuilt.put(s.seq, s.data); kept++;
        expect = s.seq + 1;
        continue;
      }
      if (patch.containsKey(expect)) {
        String d = patch.get(expect);
        rebuilt.put(expect, d);
        expect++;
        fromPatch++;
        if (s.seq >= 0 && s.seq != expect - 1)
          notes.add(at + " carries seq " + seq(s.seq) + " where " + seq(expect - 1)
              + " was expected; patch data used");
        continue;
      }
      if (s.seq < 0 && garbage) {
        notes.add(at + " is not a payload line (dropped as editor garbage)");
        dropped++;
        continue;
      }
      if (s.seq >= 0 && s.crcOk && s.seq < expect) {
        notes.add(at + " duplicates seq " + seq(s.seq) + " (dropped)");
        dropped++;
        continue;
      }
      problems.add(at + ": " + (s.seq < 0 ? "not a payload line"
          : (s.crcOk ? "unexpected seq " + seq(s.seq) : String.format("seq %04d checksum mismatch", s.seq)))
          + ", no patch data for " + seq(expect));
      need.add(expect++);
    }
    for (; expect <= total; expect++) need.add(expect);

    if (need.isEmpty() && problems.isEmpty()) {
      StringBuilder b64 = new StringBuilder();
      for (int q = 1; q <= total; q++) b64.append(rebuilt.get(q));
      byte[] gz;
      try {
        gz = Base64.getDecoder().decode(b64.toString());
      } catch (IllegalArgumentException e) {
        System.err.println("base64 decode failed after repair: " + e.getMessage());
        return 2;
      }
      String sha = hex(gz);
      if (!sha.equalsIgnoreCase(head.get("sha256"))) {
        System.err.println("sha256 mismatch after repair: header " + head.get("sha256") + ", computed " + sha);
        System.err.println("(every line CRC passed, so lines are misplaced -- see the notes above)");
        for (String nte : notes) System.err.println("  note: " + nte);
        return 2;
      }
      for (String nte : notes) System.out.println("note: " + nte);
      if (patch.isEmpty()) {
        System.out.println("payload is already OK: sha256 matches, no repair needed");
        return 0;
      }
      System.out.println("repaired: " + kept + " lines kept as typed, " + fromPatch + " from patch, "
          + dropped + " dropped, sha256 matches the header");
      if (dry) {
        System.out.println("[dry-run] would write " + dst);
        return 0;
      }
      StringBuilder out = new StringBuilder();
      CRC32 c32 = new CRC32();
      for (int i = 0; i <= end; i++) {
        String t = raw[i].trim();
        boolean dataLine = i > begin && i < end && !t.isEmpty() && t.indexOf(':') < 0;
        if (dataLine) continue;  // rebuilt below
        if (t.endsWith(END)) {  // rebuilt data lines go right before the END marker
          for (int q = 1; q <= total; q++) {
            String d = rebuilt.get(q);
            c32.reset();
            c32.update(d.getBytes(StandardCharsets.US_ASCII));
            out.append(seq(q)).append(d).append(String.format("%08x", c32.getValue())).append('\n');
          }
        }
        out.append(raw[i]).append('\n');
      }
      Files.write(dst, out.toString().getBytes(StandardCharsets.US_ASCII));
      System.out.println("wrote " + dst + " -- validate with: java Unpack " + dst.getFileName() + " . --dry-run");
      return 0;
    }
    System.err.println("STILL BROKEN, nothing written:");
    for (String nte : notes) System.err.println("  note: " + nte);
    for (String p : problems) System.err.println("  " + p);
    if (!need.isEmpty()) System.err.println("NEED: " + seqList(need));
    return 2;
  }

  static String seq(int q) { return String.format("%04d", q); }

  static String seqList(List<Integer> seqs) {
    Collections.sort(seqs);
    StringBuilder sb = new StringBuilder();
    int i = 0;
    while (i < seqs.size()) {
      int a = seqs.get(i), b = a;
      while (i + 1 < seqs.size() && seqs.get(i + 1) == b + 1) b = seqs.get(++i);
      if (sb.length() > 0) sb.append(',');
      sb.append(seq(a));
      if (b != a) sb.append('-').append(seq(b));
      i++;
    }
    return sb.toString();
  }

  static String missing(int from, int to) {
    return from == to ? String.format("seq %04d", from) : String.format("seq %04d-%04d", from, to);
  }

  static String shortOf(String s) { return s.length() > 40 ? s.substring(0, 40) + "..." : s; }

  static int parseInt(String s) {
    try { return Integer.parseInt(s.trim()); } catch (RuntimeException e) { return -1; }
  }

  static String hex(byte[] data) {
    try {
      StringBuilder sb = new StringBuilder();
      for (byte b : MessageDigest.getInstance("SHA-256").digest(data)) sb.append(String.format("%02x", b));
      return sb.toString();
    } catch (java.security.NoSuchAlgorithmException e) {
      throw new IllegalStateException(e);
    }
  }
}
