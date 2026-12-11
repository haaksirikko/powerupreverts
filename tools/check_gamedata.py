#!/usr/bin/env python3
"""Verify gamedata/powerupreverts.txt against a pair of TF2 server binaries.

Everything is derived from the binaries, except where a previous gamedata is
the only possible baseline (Windows vtable indices cannot be read out of a
symbol-less DLL):

  Signatures  linux    the mangled symbol must still exist
              windows  the byte pattern must match exactly once, and land on
                       the function the baseline pattern matched in the
                       baseline DLL (not on the same bytes: the pattern itself
                       may have been re-anchored)
  Offsets     linux    the vtable slot must demangle to the class/method the
                       entry is named after (exact, no baseline needed)
              windows  the function the baseline gamedata pointed at must be
                       at the index the new gamedata claims; when it is not,
                       the index it moved to is reported
  MemPatches  both     verify bytes must match at signature + offset, and the
                       patch must be as long as the verify

Windows vftables are found through MSVC RTTI: the type descriptor name is
inline, and the complete object locator sits at vftable[-1]. Function identity
is decided on normalized disassembly (immediates and absolute operands
masked), tolerating recompiles: an exact prologue match first, then a
whole-function shape score. A byte-shingle fingerprint only shortlists
candidates.

Usage:
  tools/check_gamedata.py --linux server_srv.so --windows server.dll \\
                          --baseline-dll server-previous.dll

The baseline gamedata defaults to `git show HEAD:gamedata/powerupreverts.txt`,
i.e. the version that worked against --baseline-dll. If the update is already
committed, point it at the tag instead: --baseline-ref v0.5.

Needs binutils (nm, readelf, objdump, c++filt) and Python 3.8+.
"""

from __future__ import annotations

import argparse
import difflib
import re
import struct
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
GAMEDATA = REPO / "gamedata" / "powerupreverts.txt"
ENV = {"LC_ALL": "C"}
PROLOGUE = 10       # instructions compared for an exact prologue match
SEQUENCE = 40       # instructions compared for the tolerant shape match
FINGERPRINT = 256   # bytes hashed to shortlist candidates (64 was swamped by
                    # shared alloca prologues and shortlisted the wrong slots)
SHINGLE = 5
SHAPE = 0.55        # minimum shape score for "same function"
MARGIN = 0.05       # how far the winner must lead the runner-up
SIG_SHAPE = 0.60    # minimum shape score for "same function" behind a pattern


# ---------------------------------------------------------------- gamedata ---

def kv_tokens(text):
    """Tokenize the KeyValues subset SourceMod gamedata uses."""
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c in " \t\r\n":
            i += 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j + 1
        elif c in "{}":
            yield c
            i += 1
        elif c == '"':
            j = i + 1
            buf = []
            while j < n:
                if text[j] == "\\" and j + 1 < n:
                    buf.append(text[j:j + 2])
                    j += 2
                    continue
                if text[j] == '"':
                    break
                buf.append(text[j])
                j += 1
            yield "".join(buf)
            i = j + 1
        else:
            j = i
            while j < n and text[j] not in ' \t\r\n"{}':
                j += 1
            yield text[i:j]
            i = j


def kv_parse(text):
    toks = list(kv_tokens(text))
    pos = 0

    def block():
        nonlocal pos
        out = {}
        while pos < len(toks):
            key = toks[pos]
            pos += 1
            if key == "}":
                return out
            if key == "{":
                continue
            if pos >= len(toks):
                break
            value = toks[pos]
            pos += 1
            out[key] = block() if value == "{" else value
        return out

    root = {}
    while pos < len(toks):
        key = toks[pos]
        pos += 1
        if key == "{":
            continue
        if pos < len(toks) and toks[pos] == "{":
            pos += 1
            root[key] = block()
    return root


def byte_string(s):
    """'\\x83\\xB9\\x22' -> [0x83, 0xb9, 0x22]; 0x2a stays the wildcard."""
    out, i = [], 0
    while i < len(s):
        if s.startswith("\\x", i):
            out.append(int(s[i + 2:i + 4], 16))
            i += 4
        elif s[i] == "\\" and i + 1 < len(s):
            out.append(ord(s[i + 1]))
            i += 2
        else:
            out.append(ord(s[i]))
            i += 1
    return out


def section(config, name):
    return config.get("Games", {}).get("tf", {}).get(name, {})


def offsets_of(config):
    return section(config, "Offsets")


# --------------------------------------------------------------------- ELF ---

class Elf:
    def __init__(self, path):
        self.path = str(path)
        self.by_name, self.by_addr, self.vtables = {}, {}, {}
        for line in run(["nm", "-f", "posix", self.path]).splitlines():
            parts = line.split()
            if len(parts) < 3:
                continue
            try:
                addr = int(parts[2], 16)
            except ValueError:
                continue
            self.by_name.setdefault(parts[0], addr)
            self.by_addr.setdefault(addr, parts[0])
            if parts[0].startswith("_ZTV") and parts[1] in "dDrR" and len(parts) > 3:
                self.vtables[parts[0]] = (addr, int(parts[3], 16))
        self._sections = self._read_sections()
        self._data = Path(self.path).read_bytes()
        self._demangled = {}

    def _read_sections(self):
        out = []
        for line in run(["readelf", "-SW", self.path]).splitlines():
            line = line.strip()
            if not line.startswith("["):
                continue
            parts = line.split()
            i = 0
            while i < len(parts) and not parts[i].endswith("]"):
                i += 1
            if i + 5 >= len(parts):
                continue
            try:
                out.append((parts[i + 2], int(parts[i + 3], 16),
                            int(parts[i + 4], 16), int(parts[i + 5], 16)))
            except ValueError:
                pass
        return out

    def read(self, va, n):
        for typ, addr, off, size in self._sections:
            if addr <= va < addr + size and typ != "NOBITS":
                start = off + (va - addr)
                return self._data[start:start + n]
        return None

    def vtable(self, cls):
        """Return (vaddr, [slots]) for _ZTV<len><cls>, or (None, None)."""
        sym = f"_ZTV{len(cls)}{cls}"
        if sym not in self.vtables:
            return None, None
        vaddr, size = self.vtables[sym]
        raw = self.read(vaddr, size) or b""
        return vaddr, [struct.unpack("<I", raw[i:i + 4])[0]
                       for i in range(0, len(raw) - 3, 4)]

    def demangle(self, names):
        todo = [n for n in names if n and n not in self._demangled]
        if todo:
            out = subprocess.run(["c++filt"], input="\n".join(todo), capture_output=True,
                                 text=True, env=ENV).stdout.splitlines()
            for name, dem in zip(todo, out):
                self._demangled[name] = dem
        return [self._demangled.get(n, n) for n in names]


# ---------------------------------------------------------------------- PE ---

class PE:
    def __init__(self, path):
        self.path = str(path)
        self.data = Path(self.path).read_bytes()
        d = self.data
        pe_off = struct.unpack_from("<I", d, 0x3C)[0]
        if d[pe_off:pe_off + 4] != b"PE\0\0":
            raise SystemExit(f"{self.path}: not a PE image")
        nsect = struct.unpack_from("<H", d, pe_off + 6)[0]
        opt = pe_off + 24
        self.image_base = struct.unpack_from("<I", d, opt + 28)[0]
        self.sections = []
        off = opt + 224
        for _ in range(nsect):
            name = d[off:off + 8].rstrip(b"\0").decode(errors="replace")
            vsize, vaddr, rawsize, rawptr = struct.unpack_from("<IIII", d, off + 8)
            chars = struct.unpack_from("<I", d, off + 36)[0]
            self.sections.append(dict(name=name, va=vaddr, vsize=vsize, raw=rawptr,
                                      rawsize=rawsize, code=bool(chars & 0x20000000)))
            off += 40

    def _rva(self, va):
        rva = va - self.image_base
        for s in self.sections:
            if s["va"] <= rva < s["va"] + max(s["vsize"], s["rawsize"]):
                return s, rva - s["va"]
        return None, None

    def off(self, va):
        s, delta = self._rva(va)
        if s is None or s["raw"] + delta >= len(self.data):
            return None
        return s["raw"] + delta

    def read(self, va, n):
        o = self.off(va)
        return None if o is None else self.data[o:o + n]

    def u32(self, va):
        raw = self.read(va, 4)
        return None if raw is None else struct.unpack("<I", raw)[0]

    def is_code(self, va):
        s, _ = self._rva(va)
        return bool(s and s["code"])

    def va_of_fileoff(self, fo):
        for s in self.sections:
            if s["raw"] <= fo < s["raw"] + s["rawsize"]:
                return self.image_base + s["va"] + (fo - s["raw"])
        return None

    def find_u32(self, value):
        pat = struct.pack("<I", value)
        out, i = [], self.data.find(pat)
        while i >= 0:
            out.append(i)
            i = self.data.find(pat, i + 1)
        return out


def vftable(pe, cls):
    """Locate the primary vftable of a class through MSVC RTTI."""
    needle = f".?AV{cls}@@".encode()
    i = pe.data.find(needle)
    while i >= 0:
        name_va = pe.va_of_fileoff(i)
        if name_va is None:
            i = pe.data.find(needle, i + 1)
            continue
        td = name_va - 8  # TypeDescriptor {vfptr, spare, name[]}
        vfptr = pe.u32(td)
        first_virtual = pe.u32(vfptr) if vfptr else None
        if pe.u32(td + 4) != 0 or first_virtual is None or not pe.is_code(first_virtual):
            i = pe.data.find(needle, i + 1)
            continue
        for fo in pe.find_u32(td):
            col = pe.va_of_fileoff(fo) - 12  # {sig, offset, cdOffset, pTD, pCHD}
            if pe.u32(col) != 0:
                continue
            for ref in pe.find_u32(col):
                vt = pe.va_of_fileoff(ref) + 4  # the COL sits at vftable[-1]
                entries = []
                while True:
                    fn = pe.u32(vt + 4 * len(entries))
                    if fn is None or not pe.is_code(fn):
                        break
                    entries.append(fn)
                if entries:
                    return vt, entries
        i = pe.data.find(needle, i + 1)
    return None, None


def scan(pe, pattern):
    """Byte-pattern search with 0x2a wildcards; returns a list of VAs."""
    hits = []
    first = next((k for k, b in enumerate(pattern) if b != 0x2A), None)
    if first is None:
        return hits
    head = bytes([pattern[first]])
    for s in pe.sections:
        blob = pe.data[s["raw"]:s["raw"] + s["rawsize"]]
        i = blob.find(head, first)
        while i >= 0:
            start = i - first
            if start + len(pattern) <= len(blob) and all(
                    p == 0x2A or blob[start + k] == p for k, p in enumerate(pattern)):
                hits.append(pe.image_base + s["va"] + start)
            i = blob.find(head, i + 1)
    return hits


# ---------------------------------------------------------- function match ---

def fingerprint(pe, addr):
    """Byte shingles of the first bytes: survives operand relocation."""
    raw = pe.read(addr, FINGERPRINT) or b""
    return {raw[i:i + SHINGLE] for i in range(len(raw) - SHINGLE + 1)}


def similarity(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


IMMEDIATE = re.compile(r"0x[0-9a-f]+")
INSTRUCTION = re.compile(r"\s*([0-9a-f]+):\t(.*)")


class Dis:
    """Per-address objdump runs: a linear pass desyncs on data inside .text."""

    def __init__(self, path):
        self.path = str(path)
        self._cache = {}

    def prologue(self, addr, count=PROLOGUE):
        if addr not in self._cache:
            # always read enough for the longest request, so a later call with
            # a bigger count is not served from a shorter cached fetch
            span = max(400, SEQUENCE * 20)
            out = run(["objdump", "-d", "-M", "intel", "--no-show-raw-insn",
                       f"--start-address={addr:#x}", f"--stop-address={addr + span:#x}",
                       self.path])
            seq = []
            for line in out.splitlines():
                m = INSTRUCTION.match(line)
                if m:
                    asm = re.sub(r"\s+", " ", IMMEDIATE.sub("X", m.group(2).strip()))
                    seq.append(asm)
            self._cache[addr] = tuple(seq) or None
        seq = self._cache[addr]
        return tuple(seq[:count]) if seq else None


def compatible(a, b):
    """Exact prologue match after masking immediates."""
    if not a or not b:
        return False
    n = min(len(a), len(b))
    return n >= 4 and a[:n] == b[:n]


def alike(a, b):
    """How alike two instruction streams are, tolerant of codegen changes.

    A rebuilt binary re-allocates registers, swaps x87 for SSE and folds
    pushes into stack adjustments, so whole instructions stop matching while
    the function stays the same. The ordered ratio is used rather than a set
    overlap: unrelated functions in one vftable share plenty of generic
    instructions, which a set overlap scores far too generously.
    """
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


# ------------------------------------------------------------------ checks ---

class Report:
    def __init__(self):
        self.failures = 0

    def row(self, name, linux, windows, ok):
        if not ok:
            self.failures += 1
        print(f"  {name:38} {linux:44} {windows:28} {'ok' if ok else 'FAIL'}")

    def line(self, text, ok):
        if not ok:
            self.failures += 1
        print(f"  {text:110} {'ok' if ok else 'FAIL'}")


def check_signatures(rep, cfg, old_cfg, elf, new_dll, old_dll, old_dis, new_dis):
    print("signatures")
    old_sigs = section(old_cfg, "Signatures") if old_cfg else {}
    for name, entry in section(cfg, "Signatures").items():
        sym = entry.get("linux", "").lstrip("@")
        pat = byte_string(entry.get("windows", ""))

        lin = elf.by_name.get(sym)
        lin_text = f"{lin:#010x}" if lin else "symbol missing"

        hits = scan(new_dll, pat) if pat else []
        if len(hits) != 1:
            win_ok, win_text = False, (f"{len(hits)} matches" if hits else "no match")
        else:
            win_ok, win_text = True, f"{hits[0]:#010x} unique"
            # the pattern itself may have been re-anchored, so compare against
            # what the baseline pattern pointed at in the baseline image
            old_pat = byte_string(old_sigs.get(name, {}).get("windows", ""))
            old_hits = scan(old_dll, old_pat) if old_dll is not None and old_pat else []
            if old_dll is not None:
                if len(old_hits) != 1:
                    win_text += ", no baseline function"
                else:
                    score = alike(old_dis.prologue(old_hits[0], SEQUENCE),
                                  new_dis.prologue(hits[0], SEQUENCE))
                    if score < SIG_SHAPE:
                        win_ok = False
                        win_text += f", different code ({score:.2f})"
                    elif score < 1.0:
                        win_text += f", shape {score:.2f}"

        rep.row(name, lin_text, win_text, lin is not None and win_ok)


def check_offsets(rep, cfg, old_cfg, elf, new_dll, old_dll, old_dis, new_dis):
    print("offsets")
    for name in offsets_of(cfg):
        cls, _, method = name.partition("::")
        entry = offsets_of(cfg)[name]
        lin_ok, lin_text = check_linux_slot(elf, cls, method, entry.get("linux"))

        if old_cfg is None or old_dll is None:
            win_ok, win_text = True, f"{entry.get('windows')} (not checked)"
        else:
            win_ok, win_text = check_windows_slot(
                new_dll, old_dll, old_dis, new_dis, cls, entry.get("windows"),
                offsets_of(old_cfg).get(name, {}).get("windows"))

        rep.row(name, lin_text, win_text, lin_ok and win_ok)


def check_linux_slot(elf, cls, method, index):
    if index is None:
        return False, "missing"
    vaddr, slots = elf.vtable(cls)
    if slots is None:
        return False, f"no _ZTV{len(cls)}{cls}"
    slot = int(index) + 2  # skip offset-to-top and typeinfo
    if slot >= len(slots):
        return False, f"{index} out of range ({len(slots) - 2} slots)"
    fn = slots[slot]
    mangled = elf.by_addr.get(fn)
    if mangled is None:
        return False, f"{index} -> unnamed {fn:#x}"
    demangled = elf.demangle([mangled])[0]
    clean = re.sub(r"^(non-)?virtual thunk to ", "", demangled)
    ok = clean.startswith(f"{cls}::{method}(")
    return ok, f"{index} -> {clean.split('(')[0]}"


def check_windows_slot(new_dll, old_dll, old_dis, new_dis, cls, index, old_index):
    if index is None or old_index is None:
        return False, f"{index} (no baseline index)"
    old_slots = vftable(old_dll, cls)[1] or []
    new_slots = vftable(new_dll, cls)[1] or []
    if not old_slots or not new_slots:
        return False, f"{index} (no {cls} vftable)"
    if int(old_index) >= len(old_slots) or int(index) >= len(new_slots):
        return False, f"{index} (out of range)"

    claimed = int(index)
    old_fn = old_slots[int(old_index)]
    old_seq = old_dis.prologue(old_fn, SEQUENCE)

    # a rebuild shuffles registers and float codegen wholesale, so the code is
    # the only reliable identity; the fingerprint just narrows the field
    old_fp = fingerprint(old_dll, old_fn)
    ranked = sorted(((similarity(old_fp, fingerprint(new_dll, fn)), i)
                     for i, fn in enumerate(new_slots)), reverse=True)
    shortlist = [i for score, i in ranked if score >= 0.15][:6]
    if claimed not in shortlist:
        shortlist.append(claimed)

    if compatible(old_seq, new_dis.prologue(new_slots[claimed])):
        return True, f"{claimed} (derived {claimed})"

    scored = sorted(((alike(old_seq, new_dis.prologue(new_slots[i], SEQUENCE)), i)
                     for i in shortlist), reverse=True)
    top = scored[0]
    runner = scored[1][0] if len(scored) > 1 else 0.0
    if top[0] < SHAPE:
        return False, f"{claimed} (function not found in vftable)"
    if top[1] == claimed and top[0] - runner >= MARGIN:
        return True, f"{claimed} (derived {claimed}, shape {top[0]:.2f})"
    if top[1] == claimed:
        return False, (f"{claimed} (ambiguous, shape {top[0]:.2f} vs "
                       f"{runner:.2f} at {scored[1][1]})")
    return False, f"{claimed} (derived {top[1]}, shape {top[0]:.2f})"


def check_mempatch(rep, cfg, elf, new_dll):
    print("mempatches")
    signatures = section(cfg, "Signatures")
    for name, entry in section(cfg, "MemPatches").items():
        sig = signatures.get(entry.get("signature", ""), {})
        sym = sig.get("linux", "").lstrip("@")
        pat = byte_string(sig.get("windows", ""))
        bases = {
            "linux": elf.by_name.get(sym),
            "windows": (scan(new_dll, pat) or [None])[0] if pat else None,
        }
        for platform, base in bases.items():
            spec = entry.get(platform)
            if not spec:
                continue
            verify = byte_string(spec.get("verify", ""))
            patch = byte_string(spec.get("patch", ""))
            if base is None:
                rep.line(f"{name} ({platform}): signature not found", False)
                continue
            image = elf if platform == "linux" else new_dll
            actual = image.read(base + int(spec["offset"]), len(verify))
            matched = actual == bytes(verify)
            if matched and len(patch) != len(verify):
                detail = (f"{name} ({platform}): offset {spec['offset']} verify ok "
                          f"but patch is {len(patch)} bytes, not {len(verify)}")
                rep.line(detail, False)
                continue
            got = actual.hex(" ") if actual else "nothing"
            rep.line(f"{name} ({platform}): offset {spec['offset']}, "
                     f"expected {bytes(verify).hex(' ')}"
                     + ("" if matched else f", got {got}"), matched)


# -------------------------------------------------------------------- main ---

def run(cmd):
    proc = subprocess.run(cmd, capture_output=True, text=True, env=ENV)
    if proc.returncode != 0:
        raise SystemExit(f"{' '.join(cmd)} failed:\n{proc.stderr.strip()}")
    return proc.stdout


def baseline_text(path, ref):
    """Baseline gamedata from `ref`.

    A copy of the file outside the repo (a mutated one, say) still maps onto
    the tracked path, so a scratch --gamedata does not silently lose the
    baseline and report the Windows column as unchecked.
    """
    for candidate in (path, GAMEDATA):
        try:
            rel = candidate.resolve().relative_to(REPO).as_posix()
        except ValueError:
            continue
        proc = subprocess.run(["git", "-C", str(REPO), "show", f"{ref}:{rel}"],
                              capture_output=True, text=True, env=ENV)
        if proc.returncode == 0:
            return proc.stdout
    return None


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--linux", required=True, help="new Linux server_srv*.so")
    ap.add_argument("--windows", required=True, help="new Windows server*.dll")
    ap.add_argument("--baseline-dll", help="previous Windows DLL; enables the vtable check")
    ap.add_argument("--gamedata", default=str(GAMEDATA), help="gamedata under test")
    ap.add_argument("--baseline-ref", default="HEAD",
                    help="git ref holding the gamedata that worked with --baseline-dll")
    ap.add_argument("--baseline-gamedata", help="previous gamedata as a file (overrides --baseline-ref)")
    args = ap.parse_args()

    text = Path(args.gamedata).read_text()
    cfg = kv_parse(text)
    if "Games" not in cfg:
        raise SystemExit(f"{args.gamedata}: no Games section")

    base_text = (Path(args.baseline_gamedata).read_text() if args.baseline_gamedata
                 else baseline_text(Path(args.gamedata), args.baseline_ref))
    old_cfg = kv_parse(base_text) if base_text else None
    stale_baseline = base_text is not None and base_text == text

    elf = Elf(args.linux)
    new_dll = PE(args.windows)
    old_dll = PE(args.baseline_dll) if args.baseline_dll else None
    old_dis = Dis(args.baseline_dll) if args.baseline_dll else None
    new_dis = Dis(args.windows)

    print(f"gamedata {args.gamedata}")
    print(f"linux    {args.linux}")
    print(f"windows  {args.windows}")
    print(f"baseline {args.baseline_dll or '-'}"
          f"{', gamedata from ' + args.baseline_ref if old_cfg else ', no baseline gamedata'}")
    if stale_baseline:
        print("WARNING: baseline gamedata is identical to the file under test, so the\n"
              "         Windows vtable check is meaningless; pass --baseline-ref <tag>")
    print()

    rep = Report()
    check_signatures(rep, cfg, old_cfg, elf, new_dll, old_dll, old_dis, new_dis)
    check_offsets(rep, cfg, old_cfg, elf, new_dll, old_dll, old_dis, new_dis)
    check_mempatch(rep, cfg, elf, new_dll)

    print()
    if rep.failures:
        print(f"{rep.failures} check(s) failed")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
