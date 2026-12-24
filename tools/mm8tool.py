#!/usr/bin/env python3
"""
mm8tool.py - Mega Man 8 - Complete builder: ports the Saturn-only content into the US PlayStation version and builds
the patched PlayStation image from the user's own discs. Everything game-derived is read from the discs at build time.

Requires: python3, pycdlib, capstone>=6 (MIPS + SuperH), numpy; a mipsel-linux-gnu GCC + ld (MM8_CROSS = toolchain
prefix, default mipsel-linux-gnu-). A host C compiler (gcc/cc), if present, is used for the ADPCM encoder (same output).
helper_map.txt is read from this file's directory.

Usage:
    mm8tool.py [release] [--psx P] [--sat P] [--jp P --jp-sat P] [--out DIR] [--keep-work]
        finds the US PlayStation / US Saturn disc (.cue or folder; default discs/psx, discs/sat) and, for the Japanese
        version, both Japanese discs (default discs/psxjp, discs/satjp; one alone stops the builder), checks every track
        against the Redump md5s (Track 1 must match; audio tracks give a note), extracts them into $MM8_WORK (default
        ./mm8work), builds and checks the image, and writes a full bin/cue into --out (default ./output).

Contents of the build (build_image): track 1 extended; restored Search Man stage (map, sprites, text, doors,
placements) + Wood Man/leaf lifted to C in the STAGE08 overlay + PBGM46/PBGM47; restored Duo mini-stage (hidden room,
arena, placements) + Cut Man and the P5 0x34 alarm lifted to C in the STAGE09 overlay + PBGM48/PBGM49; play_bgm hook +
sound guard; the title menu with BONUS MODE as its 4th item and the Saturn bonus menu lifted to C with every
sub-screen; the Saturn placement list in every stage PAC + the Saturn bat (P2 0x22) lifted to C in the STAGE05
overlay; the credits hint; the boss-intro name in the Saturn's colors and letters; the HUD head icon and lives digit at the
Saturn's positions; the Saturn's Tengu Man stage song converted to a second bank for music 5; with both JP discs the
Japanese version (JP sound set, movies, ending, names, logos), GAME INFORMATION and the movie subtitles; ZNULL.DAT's
track left off. check_build then re-checks the image (sectors, EDC/ECC, music entries, DEMO/bonus/SLABO, SELECT.PAC, HUD list).
"""
import os, sys, re, struct, hashlib, argparse, collections, functools


WORK = os.path.abspath(os.environ.get('MM8_WORK', './mm8work'))
SAT_FILES = os.path.join(WORK, 'sat', 'files')
PSX_FILES = os.path.join(WORK, 'psx', 'files')

KNOWN_MD5 = {
    ('sat', '2NDREAD.PRG'): '2be6fd7b4cc6fa250c129caba96d5cae',
    ('sat', '1STREAD.PRG'): 'dd8007babc65f4d4ce46aecf65eccf41',
    ('psx', 'SLUS_004.53'): '4254a7176d09d5ad58bfc7c4eefbe20a',
    ('psx', 'OVL/STAGE08.BIN'): '7147c0c48c431bc7be2206b398925181',
    ('psx', 'OVL/STAGE09.BIN'): 'f0bca16e43a42a4cbedc7a552ec938b3',
    ('psx', 'OVL/STAGE05.BIN'): '899e7882145ad499100923cb2c5a1fdb',
    ('psx', 'OVL/STAGE00.BIN'): 'cc69ec64594e04b1e5626391639ee101',
    ('psx', 'OVL/STAGE06.BIN'): 'e8418d962715863c9b9d7bc29e669fa9',
    ('psx', 'OVL/STAGE07.BIN'): '11990761bcb509ace2514daa00e3ff35',
    ('psx', 'OVL/STAGE0D.BIN'): '4ef684f26d2bb5b91d5710eebd828241',
}

# ----------------------------------------------------------------- disc / PAC
def raw_to_iso(src, dst):
    """Convert a raw 2352-byte-sector track (or pass through a 2048 .iso). Returns 'saturn'|'psx'."""
    size = os.path.getsize(src)
    with open(src, 'rb') as f:
        head = f.read(2352 * 17)
    if size % 2352 == 0 and head[:12] == b'\x00' + b'\xff' * 10 + b'\x00':
        if head[16:32] == b'SEGA SEGASATURN ':
            off, kind = 16, 'saturn'          # MODE1/2352
        elif head[16 * 2352 + 24 + 1:16 * 2352 + 24 + 6] == b'CD001':
            off, kind = 24, 'psx'             # MODE2/2352 form 1
        else:
            raise SystemExit(f'{src}: unrecognized raw track')
        import numpy as np
        with open(src, 'rb') as f, open(dst, 'wb') as o:
            while True:
                s = f.read(2352 * 4096)
                n = len(s) // 2352
                if n: o.write(np.frombuffer(s, np.uint8, n * 2352).reshape(n, 2352)[:, off:off + 2048].tobytes())
                if len(s) < 2352 * 4096: break
        return kind
    # assume cooked ISO
    kind = 'saturn' if head[:16] == b'SEGA SEGASATURN ' else 'psx'
    if os.path.abspath(src) != os.path.abspath(dst):
        import shutil; shutil.copyfile(src, dst)
    return kind

def extract_iso(iso_path, outdir):
    """Extract every file of an ISO image into outdir, preserving the directory layout."""
    import pycdlib
    iso = pycdlib.PyCdlib(); iso.open(iso_path)
    n = 0
    for root, _, files in iso.walk(iso_path='/'):
        for fn in files:
            p = root.rstrip('/') + '/' + fn
            out = os.path.join(outdir, p.split(';')[0].lstrip('/'))
            os.makedirs(os.path.dirname(out), exist_ok=True)
            try:
                iso.get_file_from_iso(out, iso_path=p); n += 1
            except Exception as e:
                print('  skip', p, e)       # PSX XA/STR streams etc.
    iso.close()
    return n

def unpac_bytes(d):
    """PAC: u32 count, u32 total, count*(u32 type,u32 size); data from 0x800, each chunk padded to 0x800.
    Saturn = big-endian, PSX = little-endian (detected: the count's low byte comes first on PSX).
    Returns [(type, offset, bytes)]."""
    e = '<' if d[0] != 0 else '>'
    n = struct.unpack(e + 'I', d[:4])[0]
    off, out = 0x800, []
    for i in range(n):
        t, s = struct.unpack(e + 'II', d[8 + i * 8:16 + i * 8])
        out.append((t, off, d[off:off + s])); off += (s + 0x7ff) & ~0x7ff
    return out

@functools.lru_cache(maxsize=None)
def _file(path):
    """Return the full contents of a file as bytes."""
    return open(path, 'rb').read()

def unpac(path):
    """Parse a PAC file from disk into its chunk list (see unpac_bytes)."""
    return unpac_bytes(_file(path))

def pac_chunks(side, name):
    """{type: bytes} of a stage/bank PAC from the extracted workspace (file reads are cached)."""
    base = SAT_FILES if side == 'sat' else os.path.join(PSX_FILES, 'STDATA')
    return {t: b for t, o, b in unpac(os.path.join(base, name if name.endswith('.PAC') else name + '.PAC'))}

def placements(side, stage):
    """Chunk 0x0A records: (type, flags, x, y). flags low byte = pool (1 = enemy pool P2)."""
    # Bytes 0-3 are single bytes (0, type, variant, pool) in the same order on both systems;
    # only x/y are byte-swapped halfwords. flags = variant << 8 | pool.
    b = pac_chunks(side, stage)[0xA]
    e = '>' if side == 'sat' else '<'
    # The list ends at the first record whose pool byte is 0xFF (`00 00 00 FF`); the game copies the
    # whole 0x800-byte chunk to RAM 0x801C2B3C and scans until that terminator.
    out = []
    for i in range(0, len(b) - 7, 8):
        if b[i + 3] == 0xFF: break
        out.append(struct.unpack('>2H', b[i:i + 4]) + struct.unpack(e + '2H', b[i + 4:i + 8]))
    return out

def place_rec(side, stage, i):
    """Record i of a stage's placement list (chunk 0x0A), read from the disc, in the PSX byte layout."""
    t = placements(side, stage)[i]
    return struct.pack('>2H', t[0], t[1]) + struct.pack('<2H', t[2], t[3])

def fp(v):
    """Short fingerprint (SHA-256 of repr) of a value read from a disc. The tool checks game code and data against
    fingerprints, never against copies of the bytes: no game-derived literals in the tool (03 §7)."""
    return hashlib.sha256(repr(v).encode()).hexdigest()[:12]

def placement_terminator(chunk):
    """Byte offset of the `00 00 00 FF` terminator record in a chunk-0x0A blob."""
    for i in range(0, len(chunk) - 7, 8):
        if chunk[i + 3] == 0xFF: return i
    raise ValueError('no terminator')

def md5(path):
    """Return the MD5 hex digest of a file."""
    return hashlib.md5(open(path, 'rb').read()).hexdigest()
def md5_bytes(b):
    """Return the MD5 hex digest of a bytes object."""
    return hashlib.md5(b).hexdigest()

# ----------------------------------------------------------------- build cache
# The release builds the image and then checks it in the same run. check_build rebuilds the music banks, the bonus
# overlays and the converted Bonus Mode files to compare them with the disc; inside `build_cache()` those builders
# return the result of their first call (a copy) instead of building twice. The developer `build` command keeps the
# independent rebuild.
_MEMO = None

def _memo_key(v):
    """A hashable stand-in for an argument value (dicts, lists and sets become sorted tuples) for _memo's key."""
    if isinstance(v, dict): return ('dict',) + tuple(sorted(((_memo_key(k), _memo_key(x)) for k, x in v.items()), key=repr))
    if isinstance(v, (list, tuple)): return (type(v).__name__,) + tuple(_memo_key(x) for x in v)
    if isinstance(v, (set, frozenset)): return ('set',) + tuple(sorted((_memo_key(x) for x in v), key=repr))
    return v

def _memo(fn):
    """Decorator: cache a function's results by argument (ignoring workdir) while a build_cache context is active."""
    import inspect
    sig = inspect.signature(fn)
    def key_of(args, kw):
        ba = sig.bind(*args, **kw); ba.apply_defaults()
        return (fn.__name__,) + tuple(_memo_key(v) for k, v in ba.arguments.items() if k != 'workdir')
    @functools.wraps(fn)
    def w(*args, **kw):
        if _MEMO is None: return fn(*args, **kw)
        import copy
        key = key_of(args, kw)
        if key not in _MEMO: _MEMO[key] = fn(*args, **kw)
        return copy.deepcopy(_MEMO[key])
    w.memo_key = key_of
    return w

def _memo_store(w, result, *args, **kw):
    """Put a result computed elsewhere (a worker process) into the build_cache as the result of w(*args, **kw)."""
    if _MEMO is not None: _MEMO[w.memo_key(args, kw)] = result

class build_cache:
    def __enter__(self):
        """Start the build-wide memo cache."""
        global _MEMO
        _MEMO = {}
    def __exit__(self, *_):
        """Drop the build-wide memo cache."""
        global _MEMO
        _MEMO = None

# ----------------------------------------------------------------- raw PSX disc patching
# Mode 2 Form 1 EDC/ECC (ECMA-130). Reproduces the original disc's sectors byte for byte.
_EDC = []
for _i in range(256):
    _e = _i
    for _ in range(8): _e = (_e >> 1) ^ (0xD8018001 if _e & 1 else 0)
    _EDC.append(_e)
_ECC_F = [((i << 1) ^ (0x11D if i & 0x80 else 0)) & 0xFF for i in range(256)]
_ECC_B = [0] * 256
for _i in range(256): _ECC_B[_i ^ _ECC_F[_i]] = _i

def fix_m2f1(s):
    """Recompute EDC + ECC of one raw 2352-byte Mode 2 Form 1 sector (bytearray, in place)."""
    s[:] = fix_m2f1_many([bytes(s)])[0]
    return s

_ECC_TABLES = None
def _ecc_tables():
    """numpy tables for fix_m2f1_many: EDC table, GF(2^8) tables and the P / Q byte index matrices."""
    global _ECC_TABLES
    if _ECC_TABLES is None:
        import numpy as np
        def idx(major_count, minor_count, major_mult, minor_inc):
            size = major_count * minor_count
            return np.array([[((m >> 1) * major_mult + (m & 1) + k * minor_inc) % size for k in range(minor_count)]
                             for m in range(major_count)], np.intp) + 0xC
        _ECC_TABLES = (np.array(_EDC, np.uint32), np.array(_ECC_F, np.uint8), np.array(_ECC_B, np.uint8),
                       idx(86, 24, 2, 86), idx(52, 43, 86, 88))
    return _ECC_TABLES

def fix_m2f1_many(sectors):
    """EDC + ECC of many raw Mode 2 Form 1 sectors at once (numpy; the same bytes as the ECMA-130
    per-sector EDC / ECC loops). `sectors` = list of 2352-byte strings; returns a list of fixed bytes."""
    import numpy as np
    if not sectors: return []
    T, F, B, IP, IQ = _ecc_tables()
    a = np.frombuffer(b''.join(sectors), np.uint8).reshape(len(sectors), 2352).copy()
    d = np.ascontiguousarray(a[:, 0x10:0x818].T); e = np.zeros(len(sectors), np.uint32)
    for row in d: e = (e >> 8) ^ T[(e ^ row) & 0xFF]
    a[:, 0x818:0x81C] = e.astype('<u4').view(np.uint8).reshape(-1, 4)
    hdr = a[:, 0xC:0x10].copy(); a[:, 0xC:0x10] = 0
    for I, dest in ((IP, 0x81C), (IQ, 0x8C8)):
        v = a[:, I]; x = np.zeros(v.shape[:2], np.uint8); y = np.zeros(v.shape[:2], np.uint8)
        for k in range(I.shape[1]):
            t = v[:, :, k]; x ^= t; y ^= t; x = F[x]
        x = B[F[x] ^ y]; n = I.shape[0]
        a[:, dest:dest + n] = x; a[:, dest + n:dest + 2 * n] = x ^ y
    a[:, 0xC:0x10] = hdr
    return [r.tobytes() for r in a]

class RawDisc:
    """Raw MODE2/2352 track 1 image held in memory (PSX: user data at +24). LBA n = sector n of the file."""
    UD = 24
    def __init__(self, path):
        """Load a raw 2352-byte-sector disc image into memory and start with no touched sectors."""
        self.d = bytearray(os.path.getsize(path))
        with open(path, 'rb') as f: f.readinto(self.d)
        self.touched = set(); self.free = PSX_FREE_LBA
    def read(self, lba, n, off=0):
        """n bytes at byte `off` of the file that starts at `lba`."""
        out = bytearray(); lba += off // 2048; off %= 2048
        for k in range((off + n + 2047) // 2048):
            o = (lba + k) * 2352 + self.UD; out += self.d[o:o + 2048]
        return bytes(out[off:off + n])
    def write(self, lba, off, data):
        """Write `data` at byte `off` of the file starting at `lba`; finish() fixes EDC/ECC of every touched sector."""
        p = 0
        while p < len(data):
            sec, so = lba + (off + p) // 2048, (off + p) % 2048
            n = min(2048 - so, len(data) - p); o = sec * 2352 + self.UD + so
            self.d[o:o + n] = data[p:p + n]; self.touched.add(sec); p += n
    def finish(self):
        """Recompute EDC/ECC for every touched sector (all must be Form 1) and write them back into the image."""
        secs = sorted(self.touched)
        raw = [bytes(self.d[sec * 2352:(sec + 1) * 2352]) for sec in secs]
        for sec, r in zip(secs, raw): assert r[18] & 0x20 == 0, f'sector {sec} is not Form 1'
        for sec, r in zip(secs, fix_m2f1_many(raw)): self.d[sec * 2352:(sec + 1) * 2352] = r
    def save(self, path):
        """Finish the touched sectors and write the image to path."""
        self.finish(); open(path, 'wb').write(self.d)
    def iso_record(self, path):
        """(record_lba, record_offset_in_sector, extent, size) of an ISO9660 file, e.g. 'OVL/STAGE08.BIN'."""
        pvd = self.read(16, 2048); ext, size = struct.unpack('<I', pvd[158:162])[0], struct.unpack('<I', pvd[166:170])[0]
        parts = path.upper().split('/')
        for k, name in enumerate(parts):
            want = (name + (';1' if k == len(parts) - 1 else '')).encode()
            for s in range((size + 2047) // 2048):
                sec = self.read(ext + s, 2048); i = 0; hit = None
                while i < 2048 and sec[i]:
                    L = sec[i]; nl = sec[i + 32]
                    if sec[i + 33:i + 33 + nl] == want: hit = (ext + s, i, struct.unpack('<I', sec[i + 2:i + 6])[0], struct.unpack('<I', sec[i + 10:i + 14])[0])
                    i += L
                if hit: break
            if not hit: raise KeyError(path)
            ext, size = hit[2], hit[3]
        return hit
    # ---- PSX EXE helpers
    def exe_read(self, addr, n):
        """Read n bytes of the main executable at a RAM address."""
        return self.read(PSX_EXE_LBA, n, exe_file_off(addr))
    def exe_words(self, addr, n):
        """Read n little-endian 32-bit words of the main executable at a RAM address."""
        return list(struct.unpack('<%dI' % n, self.exe_read(addr, 4 * n)))
    def exe_write(self, addr, data):
        """Write bytes into the main executable at a RAM address."""
        self.write(PSX_EXE_LBA, exe_file_off(addr), data)
    def exe_write_words(self, addr, words):
        """Write a list of 32-bit words into the main executable at a RAM address."""
        self.exe_write(addr, struct.pack('<%dI' % len(words), *words))
    def file_entry(self, i):
        """EXE file-table entry i: (LBA, size, type)."""
        return tuple(self.exe_words(PSX_FILETAB + 12 * i, 3))
    def set_file_entry(self, i, lba, size, typ=None):
        """Set entry i of the executable's file table: LBA, size and optionally the type."""
        self.exe_write_words(PSX_FILETAB + 12 * i, [lba, size] + ([typ] if typ is not None else []))

# PSX file table in the EXE: 139 x (u32 LBA, u32 size, u32 type) at 0x80136F7C, indexed by file number.
PSX_FILETAB = 0x80136F7C
PSX_FILE_COUNT = 139
PSX_EXE_LBA = 23
PSX_FREE_LBA = (141946, 142095)      # empty Form-1 sectors at the end of track 1 (142095 has a ripper-quirk ECC: not used)
PSX_TRACK1_SECTORS = 142096
PSX_EXTEND_SECTORS = 2048             # sectors added to track 1 by extend_track1 (1024 for Cut Man + 1024 for Bonus Mode)
PSX_ZNULL_TRACK = 3                   # CD track of ZNULL.DAT (silence, read by nothing): left off the release (drop_znull)
SILENT_TAIL_SECTORS = 150 + 300       # the release's last track instead: a 2-s pregap + 4 s of digital silence (the
                                      # CD minimum). Read by nothing, but a disc whose last track is the ending song never
                                      # starts it on an XStation (the credits wait for Play forever); with any track after
                                      # it, the song plays. Not in the ISO directory (no file of the game names it).
PSX_END1_FILE = 138                   # file-table entry of END1.DA (CD audio track 2); played via 0x800FC78C only

def _bcd(v):
    """Convert a number below 100 to packed BCD."""
    return (v // 10) << 4 | v % 10
def m2_header(lba):
    """Sector header bytes 12..15 (BCD MSF of lba + 150, mode 2)."""
    a = lba + 150
    return bytes([_bcd(a // 4500), _bcd(a // 75 % 60), _bcd(a % 75), 2])

def extend_track1(disc, n=PSX_EXTEND_SECTORS):
    """Grow PSX track 1 by n empty Form-1 sectors, inserted before its last sector (LBA 142095, kept byte for byte
    apart from its header address) so the free area stays one range: disc.free = (141946, 142095 + n). Mode 2 EDC/ECC
    don't cover the header, so the copied empty sector only needs a new address. Everything after the data moves by n:
    PVD volume size, the ISO records of END1.DA / ZNULL.DAT (CD audio tracks 2/3) and file-table entry 138, which is
    how the game finds END1.DA (0x800FC78C: entry 138 -> CdIntToPos -> CdlPlay; no other reference, `verify`).
    Must run first, on an unmodified image. With separate track files the .cue needs no change; a single-file
    multi-track image would need the sectors inserted the same way at the end of track 1."""
    assert len(disc.d) == PSX_TRACK1_SECTORS * 2352 and not disc.touched and disc.free == PSX_FREE_LBA
    q = PSX_FREE_LBA[1]
    tmpl = bytearray(disc.d[PSX_FREE_LBA[0] * 2352:(PSX_FREE_LBA[0] + 1) * 2352])
    assert not any(tmpl[16:2072]) and fix_m2f1(bytearray(tmpl)) == tmpl
    new = bytearray()
    for k in range(n):
        tmpl[12:16] = m2_header(q + k); new += tmpl
    disc.d[q * 2352:q * 2352] = new
    disc.d[(q + n) * 2352 + 12:(q + n) * 2352 + 16] = m2_header(q + n)
    pvd = disc.read(16, 2048); vs = struct.unpack('<I', pvd[80:84])[0]
    disc.write(16, 80, struct.pack('<I', vs + n) + struct.pack('>I', vs + n))
    for path in ('END1.DA', 'ZNULL.DAT'):
        rl, ro, ext, sz = disc.iso_record(path)
        disc.write(rl, ro + 2, struct.pack('<I', ext + n) + struct.pack('>I', ext + n))
    lba, size, typ = disc.file_entry(PSX_END1_FILE)
    assert lba == disc.iso_record('END1.DA')[2] - n
    disc.set_file_entry(PSX_END1_FILE, lba + n, size)
    disc.free = (PSX_FREE_LBA[0], q + n)
    return disc.free

def exe_file_off(addr):
    """Map a RAM address of the main executable to its offset in the file."""
    return 0x800 + addr - 0x800C0000

def pac_build(entries):
    """(type, data) list -> PAC bytes in the original layout (header sector, chunks 0x800-aligned, zero padding)."""
    body, hdr = b'', b''
    for t, b in entries:
        hdr += struct.pack('<2I', t, len(b)); body += b + b'\0' * (-len(b) % 0x800)
    total = 0x800 + len(body)
    head = struct.pack('<2I', len(entries), total) + hdr
    assert len(head) <= 0x800
    return head + b'\0' * (0x800 - len(head)) + body

def pac_entries(path):
    """List (type, bytes) for each chunk of a PAC file on disk."""
    return [(t, b) for t, o, b in unpac(path)]

def pac_merge_grids(entries):
    """Merge chunks 0, 1, 2 (dests 0x8016EF34/F334/F734, contiguous, 0x400 each) into one type-0 chunk:
    same RAM contents, one sector less. Frees the sector chunk 3 needs to grow from 64 to 68 screens."""
    d = {t: b for t, b in entries}
    assert [t for t, _ in entries[:3]] == [0, 1, 2] and len(d[0]) == len(d[1]) == 0x400
    return [(0, d[0] + d[1] + d[2])] + entries[3:]

# MIPS encoders (only what the patches need)
def m_i(op, rs, rt, imm):
    """Assemble a MIPS I-type instruction word."""
    return op << 26 | rs << 21 | rt << 16 | (imm & 0xFFFF)
def m_r(rs, rt, rd, sa, fn):
    """Assemble a MIPS R-type instruction word."""
    return rs << 21 | rt << 16 | rd << 11 | sa << 6 | fn
def hi_lo(addr):
    """Split an address into the (hi, lo) halves for a lui/addiu pair, compensating for lo's sign extension."""
    lo = addr & 0xFFFF; return ((addr + 0x8000) >> 16) & 0xFFFF, lo - 0x10000 if lo & 0x8000 else lo
def patch_lui_addiu(word_lo, word_hi_insn, addr):
    """Keep registers of an existing lui/addiu pair, replace the address."""
    h, l = hi_lo(addr); return (word_hi_insn & 0xFFFF0000) | h, (word_lo & 0xFFFF0000) | (l & 0xFFFF)

# ----------------------------------------------------------------- Saturn image
class Sat:
    BASE2, BASE1 = 0x00200000, 0x06008000
    CODE_END = 0x0027C000
    def __init__(self):
        """Load the Saturn program files and create the SH-2 disassembler."""
        import capstone as c
        self.p2 = open(os.path.join(SAT_FILES, '2NDREAD.PRG'), 'rb').read()
        self.p1 = open(os.path.join(SAT_FILES, '1STREAD.PRG'), 'rb').read()
        self.md = c.Cs(c.CS_ARCH_SH, c.CS_MODE_SH2 | c.CS_MODE_BIG_ENDIAN)
    def _seg(self, a):
        """Return (data, base) of the Saturn program file containing address a, or (None, None)."""
        if self.BASE2 <= a < self.BASE2 + len(self.p2): return self.p2, self.BASE2
        if self.BASE1 <= a < self.BASE1 + len(self.p1): return self.p1, self.BASE1
        return None, None
    def has(self, a):
        """True if address a lies inside a loaded Saturn program file."""
        return self._seg(a)[0] is not None
    def raw(self, a, n):
        """Return n raw bytes at Saturn address a."""
        d, b = self._seg(a); return d[a - b:a - b + n]
    def u32(self, a):
        """Read a big-endian unsigned 32-bit value at Saturn address a."""
        d, b = self._seg(a); return struct.unpack('>I', d[a - b:a - b + 4])[0]
    def u16(self, a):
        """Read a big-endian unsigned 16-bit value at Saturn address a."""
        d, b = self._seg(a); return struct.unpack('>H', d[a - b:a - b + 2])[0]
    def s16(self, a):
        """Read a big-endian signed 16-bit value at Saturn address a."""
        d, b = self._seg(a); return struct.unpack('>h', d[a - b:a - b + 2])[0]
    def dis_lines(self, a, n):
        """Disassemble n SH-2 instructions from address a into text lines, annotating literal-pool loads with the loaded value."""
        d, b = self._seg(a); out = []
        for _ in range(n):
            try:
                _, _, mn, ops = next(self.md.disasm_lite(d[a - b:a - b + 2], a))
                s = f"{a:08x}: {self.u16(a):04x}  {mn} {ops}"
                if ops.startswith('0x') and mn in ('mov.l', 'mov.w'):
                    t = int(ops.split(',')[0], 16)
                    if self.has(t):
                        s += f"    ; ={self.u32(t):08x}" if mn == 'mov.l' else f"    ; ={self.s16(t):#x}"
            except StopIteration:
                s = f"{a:08x}: {self.u16(a):04x}  .word"
            out.append(s); a += 2
        return out
    def dis(self, a, n=40):
        """Disassemble n SH-2 instructions from address a as one text block."""
        return '\n'.join(self.dis_lines(a, n))
    def calls(self, lo, hi):
        """Ordered external call targets (jsr/jmp via literal pool) in [lo,hi)."""
        out, regs = [], {}
        for ln in self.dis_lines(lo, (hi - lo) // 2):
            m = re.search(r'mov\.l 0x([0-9a-f]+),(r\d+)\s+; =([0-9a-f]{8})', ln)
            if m: regs[m.group(2)] = int(m.group(3), 16)
            m = re.search(r'(jsr|jmp) @(r\d+)', ln)
            if m and m.group(2) in regs:
                t = regs[m.group(2)]
                if (self.BASE1 <= t < self.BASE1 + len(self.p1)) or (self.BASE2 <= t < self.CODE_END and not lo <= t < hi):
                    out.append(t)
        return out

# ----------------------------------------------------------------- PSX image
class Img:
    def __init__(s, data, base):
        """Wrap a code/data image together with its load base address."""
        s.d, s.b, s.e = data, base, base + len(data)
    def has(s, a):
        """True if address a (with room for a word) lies inside the image."""
        return s.b <= a < s.e - 3
    def u32(s, a):
        """Read a little-endian unsigned 32-bit value at address a."""
        return struct.unpack('<I', s.d[a - s.b:a - s.b + 4])[0]

class Psx:
    EXE_BASE, OVL_BASE = 0x800C0000, 0x801D8000
    def __init__(self):
        """Load the PSX main executable and create the MIPS disassembler."""
        import capstone as c
        raw = open(os.path.join(PSX_FILES, 'SLUS_004.53'), 'rb').read()
        self.exe = Img(raw[0x800:], self.EXE_BASE)
        self.md = c.Cs(c.CS_ARCH_MIPS, c.CS_MODE_MIPS32 | c.CS_MODE_LITTLE_ENDIAN); self.md.skipdata = True
    def ovl(self, name):
        """Load the named overlay as an Img at the overlay base."""
        return Img(open(os.path.join(PSX_FILES, 'OVL', name + '.BIN'), 'rb').read(), self.OVL_BASE)
    def dis(self, img, a, n=40):
        """Disassemble n MIPS instructions of an image from address a as one text block."""
        return '\n'.join(f"{i.address:08x}: {i.mnemonic:8s} {i.op_str}" for i in self.md.disasm(img.d[a - img.b:a - img.b + 4 * n], a))
    def calls(self, img, lo, hi):
        """List the jal targets outside [lo, hi) called from code in that range."""
        out = []
        for _, _, mn, ops in self.md.disasm_lite(img.d[lo - img.b:hi - img.b], lo):
            if mn == 'jal':
                t = int(ops, 16)
                if not lo <= t < hi: out.append(t)
        return out
    @staticmethod
    def lui_addiu(img, a):
        """Decode `lui rX,H` at a followed by `addiu rX,rX,L` at a+4 -> full address."""
        x, y = img.u32(a), img.u32(a + 4)
        assert x >> 26 == 0x0F and y >> 26 == 0x09, f'not lui/addiu at {a:#x}'
        lo = y & 0xFFFF; lo -= 0x10000 if lo & 0x8000 else 0
        return (((x & 0xFFFF) << 16) + lo) & 0xFFFFFFFF
    def find_enemy_table(self, img):
        """Each overlay holds 150 handler ptrs: P2 (98, types 0x00-0x61) then P3 (52). Unused = stub filler."""
        w = [struct.unpack('<I', img.d[i:i + 4])[0] for i in range(0, len(img.d) - 3, 4)]
        ok = lambda v: self.exe.b <= v < self.exe.e or img.b <= v < img.e
        for i in range(len(w) - 150):
            seg = w[i:i + 98]
            if all(ok(v) for v in seg):
                c = collections.Counter(seg).most_common(1)[0]
                if c[1] >= 30 and img.b <= c[0] < img.e:
                    return img.b + 4 * i
        return None

PSX_P2_LEN = 98                             # P2 entries per overlay table (types 0x00-0x61), then 52 P3
PSX_TABLE = {'STAGE09': (0x801DB784, 0x801D8198, 0x801D8220), 'STAGE08': (0x801E0CEC, 0x801D81B4, 0x801D823C)}
PSX_P5_TABLE, PSX_P5_LEN = 0x8015039C, 52   # EXE; e.g. P5[0x30] = 0x801E0C6C in STAGE08 (PSX-only Wood Man stand-in)

def load_helper_map(path=None):
    """Read the Saturn-to-PSX helper address map file into a dict."""
    path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'helper_map.txt')
    mp = {}
    for ln in open(path):
        if ln.startswith('#'): continue
        p = ln.split()
        if len(p) > 1 and p[1] != '--------': mp[int(p[0], 16)] = int(p[1], 16)
    return mp

# ----------------------------------------------------------------- stage map / graphics formats
# chunk 4 block = 4 bytes. Saturn (BE word): tile*4 (8x8-cell number) in the high halfword, attr byte (bit 6 set), byte 3.
# PSX: u16 LE tile, attr byte with bit 6 cleared, byte 3 unchanged. Exact for every unedited stage (STAGE03 has 13 blocks
# with Saturn bit 6 = 0 that convert differently: not studied).
def block_sat_to_psx(b4):
    """Convert one 4-byte Saturn map block record to the PSX layout."""
    hi = struct.unpack('>H', b4[0:2])[0]
    return struct.pack('<H', hi >> 2) + bytes([b4[2] & 0xBF, b4[3]])

def blocks_sat_to_psx(chunk):
    """Convert a whole chunk of Saturn map block records to the PSX layout."""
    return b''.join(block_sat_to_psx(chunk[i:i + 4]) for i in range(0, len(chunk), 4))

# Graphics chunks 0x102 / 0x103: 16x16 tiles, 4 bpp, 128 bytes each; pixel pairs nibble-swapped between systems.
# Saturn 0x103 (map tiles): each tile = four 8x8 cells (TL, TR, BL, BR; 32 B, 4 B/row). Saturn 0x102: linear (8 B/row).
# PSX (both): 8 texture pages of 256x256 px (128 B/line, 32 KB); tile t -> page t//256, tile row (t%256)//16, column t%16.
_NSW = bytes(((v & 15) << 4) | (v >> 4) for v in range(256))
_CELL_ORDER = [((y // 8) * 2 + (xb // 4)) * 32 + (y % 8) * 4 + (xb % 4) for y in range(16) for xb in range(8)]
def sat_tile(chunk, t, cells=True):
    """Saturn tile t -> 128 bytes in PSX order (linear rows, nibbles swapped)."""
    seg = chunk[t * 128:t * 128 + 128]
    if cells: seg = bytes(seg[i] for i in _CELL_ORDER)
    return bytes(seg).translate(_NSW)
def psx_tile_off(t, y):
    """Byte offset of row y of tile t in a PSX tile-sheet chunk."""
    page, tt = divmod(t, 256); return page * 32768 + ((tt // 16) * 16 + y) * 128 + (tt % 16) * 8
def psx_tile(chunk, t):
    """Extract tile t from a PSX tile-sheet chunk as one contiguous block of rows."""
    return b''.join(chunk[psx_tile_off(t, y):psx_tile_off(t, y) + 8] for y in range(16))
def psx_put_tile(buf, t, tile):
    """Write a tile into a PSX tile-sheet buffer at tile index t."""
    for y in range(16): o = psx_tile_off(t, y); buf[o:o + 8] = tile[y * 8:y * 8 + 8]
def gfx_sat_to_psx(chunk, cells):
    """Convert a Saturn tile-sheet chunk to the PSX layout, tile by tile."""
    out = bytearray(len(chunk))
    for t in range(len(chunk) // 128): psx_put_tile(out, t, sat_tile(chunk, t, cells))
    return bytes(out)

def stage_block_map(stage):
    """Saturn->PSX block-number map from aligning chunk-3 screens (same screen numbers on both systems)."""
    c3s, c3p = pac_chunks('sat', stage)[3], pac_chunks('psx', stage)[3]
    S3 = [struct.unpack('>256H', c3s[k * 512:k * 512 + 512]) for k in range(len(c3s) // 512)]
    P3 = [struct.unpack('<256H', c3p[k * 512:k * 512 + 512]) for k in range(len(c3p) // 512)]
    bm = collections.defaultdict(collections.Counter)
    for i in range(min(len(S3), len(P3))):
        for x, y in zip(S3[i], P3[i]): bm[x][y] += 1
    return {x: c.most_common(1)[0][0] for x, c in bm.items()}, S3, P3

# ----------------------------------------------------------------- M2a: restore Wood Man's hallway + arena
# Saturn STAGE08 grid cells cut on PSX (chunk, row, col) -> screen; screens 0x3E-0x43 deleted; screen 0x16 edited.
M2A_GRID_CELLS = {(0, 3, 0x12): 0x21, (0, 3, 0x13): 0x43, (0, 4, 0x11): 0x3E, (0, 4, 0x12): 0x3F, (0, 4, 0x13): 0x40,
                  (1, 4, 0x12): 0x41, (1, 4, 0x13): 0x42}
M2A_NEW_SCREENS = list(range(0x3E, 0x44))
M2A_REPLACED_SCREENS = [0x16]
M2A_TILE_FIRST = 0x6FE            # first blank PSX STAGE08 0x103 tile slot (0x6FE-0x7FF free)
# Placement records, read from the discs by position (PSX byte layout): the PSX stand-in P5 0x30 (PSX STAGE08 record
# 108) removed, the five Saturn records restored (Saturn STAGE08 records 96, 100, 98, 97, 101: two gates, P5 0x04,
# P5 0x0A, Wood Man; 03 §3).
M2A_STANDIN_IDX, M2A_SAT_IDX, M2A_FP = 108, (96, 100, 98, 97, 101), 'a2d3f8e4fdd6'
def m2a_standin():
    """Return the PSX stand-in placement record for the stage 8 mid-section port."""
    return place_rec('psx', 'STAGE08', M2A_STANDIN_IDX)
def m2a_records():
    """Return the Saturn placement records ported for the stage 8 mid-section."""
    return [place_rec('sat', 'STAGE08', i) for i in M2A_SAT_IDX]

def restore_stage_map(stage, cells, new_screens, replaced_screens, tile_first, door_blocks=0):
    """Rebuild a PSX stage PAC's chunks 0, 1, 3, 4, 0x103 with screens the PSX cut restored from the Saturn.
    cells = {(chunk, row, col): screen} grid cells to set back; new_screens = Saturn screens appended (in order, at
    their own numbers); replaced_screens = PSX screens replaced by the Saturn version. Returns ({type: bytes}, info).
    Screen entries = block index (low 12 bits) | flags (bits 12-15, e.g. 0x1000 in STAGE09; kept as they are).
    A Saturn block is reused only as the PSX's own equivalent block (block map, same attribute bytes, pixel-identical
    tile); a new block uses the PSX's own equivalent tile (tile map from the block map) when pixel-identical, otherwise
    a fresh copy in the blank, unused 0x103 slots from tile_first (the chunk grows by whole tile rows = sectors if the
    slots lie past its end). door_blocks = n: Saturn blocks 1..n are appended consecutively (info['door_blocks'] =
    index of the first) for block patches whose numbers the PSX renumbered (STAGE08).
    Reusing ANY pixel-identical PSX tile is wrong: some of those slots (e.g. 0xB2, 0x1C7, 0x1BD, 0x1BE) are
    overwritten at run time (animated tiles), which garbles the background at both gates."""
    s, p = pac_chunks('sat', stage), pac_chunks('psx', stage)
    bm_full, S3, P3 = stage_block_map(stage)
    bm = {}
    for x, y in bm_full.items():
        assert x & 0xF000 == y & 0xF000, (stage, hex(x), hex(y))
        bm.setdefault(x & 0xFFF, y & 0xFFF)
    sblk = lambda n: s[4][4 * n:4 * n + 4]
    stile = lambda n: struct.unpack('>H', sblk(n)[:2])[0] >> 2
    spx = lambda t: sat_tile(s[0x103], t, True)
    g103 = bytearray(p[0x103]); blocks = bytearray(p[4])
    nb0 = len(blocks) // 4
    ptile = lambda y: struct.unpack('<H', p[4][4 * y:4 * y + 2])[0]
    used = {ptile(y) for y in range(nb0)}
    tmap = {}
    for x, y in bm.items():                               # Saturn tile -> the PSX's own tile for it
        if 4 * x < len(s[4]) and y < nb0: tmap.setdefault(stile(x), ptile(y))
    bidx = {}
    nxt_tile = tile_first; new_tiles = {}; new_blocks = {}; reused = 0
    def psx_tile_for(t):
        nonlocal nxt_tile
        if t in tmap and psx_tile(g103, tmap[t]) == spx(t): return tmap[t]
        if t in new_tiles: return new_tiles[t]
        assert nxt_tile < 0x800, 'out of tile slots'
        while len(g103) < psx_tile_off(nxt_tile, 15) + 8: g103.extend(bytes(0x800))
        assert nxt_tile not in used and not any(psx_tile(g103, nxt_tile)), f'tile slot {nxt_tile:#x} in use'
        psx_put_tile(g103, nxt_tile, spx(t)); new_tiles[t] = nxt_tile; nxt_tile += 1
        return nxt_tile - 1
    bmap = {}
    def psx_block_for(v):
        nonlocal reused
        x = v & 0xFFF
        if x in bmap: return bmap[x] | (v & 0xF000)
        conv = block_sat_to_psx(sblk(x))
        want = struct.pack('<H', psx_tile_for(stile(x))) + conv[2:]
        y = bm.get(x)
        if y is not None and y < nb0 and blocks[4 * y + 2:4 * y + 4] == conv[2:] and \
           psx_tile(g103, struct.unpack('<H', blocks[4 * y:4 * y + 2])[0]) == spx(stile(x)):
            reused += 1
        elif want in bidx: y = bidx[want]
        else:
            y = len(blocks) // 4; blocks.extend(want); bidx[want] = y; new_blocks[x] = y
        bmap[x] = y; return y | (v & 0xF000)
    scr = bytearray(p[3])
    for k in replaced_screens:
        scr[k * 512:k * 512 + 512] = struct.pack('<256H', *(psx_block_for(x) for x in S3[k]))
    for k in new_screens:
        assert len(scr) == k * 512
        scr += struct.pack('<256H', *(psx_block_for(x) for x in S3[k]))
    door0 = len(blocks) // 4
    for x in range(1, door_blocks + 1):
        conv = block_sat_to_psx(sblk(x))
        blocks.extend(struct.pack('<H', psx_tile_for(stile(x))) + conv[2:])
    grids = {0: bytearray(p[0]), 1: bytearray(p[1]), 2: bytearray(p[2])}
    for (c, r, col), v in cells.items():
        assert grids[c][r * 32 + col] == 0 and s[c][r * 32 + col] == v
        grids[c][r * 32 + col] = v
    assert len(blocks) <= 4 * 2048 and len(scr) <= 240 * 512
    info = dict(screens=len(scr) // 512, blocks=len(blocks) // 4, new_blocks=len(new_blocks), reused_blocks=reused,
                new_tiles=len(new_tiles), tile_range=(tile_first, nxt_tile - 1), bmap=bmap, tmap=new_tiles,
                door_blocks=door0, tiles_chunk=len(g103) // 128)
    return {0: bytes(grids[0]), 1: bytes(grids[1]), 2: bytes(grids[2]), 3: bytes(scr), 4: bytes(blocks), 0x103: bytes(g103)}, info

def restore_stage08_map():
    """Wood Man's hallway and arena (M2a): 7 grid cells, screens 0x3E-0x43 appended, screen 0x16 (the PSX closed the
    corridor there) replaced; new tiles from slot 0x6FE; the 32 door blocks appended (patch_wood_door_lists)."""
    return restore_stage_map('STAGE08', M2A_GRID_CELLS, M2A_NEW_SCREENS, M2A_REPLACED_SCREENS, M2A_TILE_FIRST, 0x20)

def swap32(b):
    """Reverse the byte order of every 32-bit word in a bytes object."""
    assert len(b) % 4 == 0
    return b''.join(b[i:i + 4][::-1] for i in range(0, len(b), 4))

def sprite_base_sat_to_psx(i, v):
    """Chunk 7 (u16 per sprite set) Saturn -> PSX. Rule from every stage pair: 0 -> 0 (entry 2: 0 -> 0x500),
    0x0B0-0xAD0 -> +0x500, 0xB40-0xD00 -> +0xA00. The Saturn sprite tiles from 0xB00 on are the 0x101 chunk
    (LABO / SLABO: 768 tiles, Saturn 0xB00-0xDFF -> PSX VRAM (0x140, 0x100) = tile 0x1500), so 0xB00 -> +0xA00 too
    (SLABO's text set 0xA9 = 0xB00; LABO 0xC00 -> 0x1600 on the PSX disc)."""
    if v == 0: return 0x500 if i == 2 else 0
    assert v <= 0xAD0 or v >= 0xB00, hex(v)
    return v + (0x500 if v < 0xB00 else 0xA00)

def restore_stage08_sprites():
    """PSX STAGE08 lost 14 sprite-set entries (0x9E-0xAB) with Wood Man: chunk 5 tail (sprite definitions), chunk 6/7/8
    tails, and 545 sprite tiles of 0x102 (0x330-0x5FF, blank on PSX). Entry 0xA8 is the tall boss-gate sprite read by
    the shared gate code (EXE 0x80129308: chunk-7 RAM 0x80170498), so restored gates need it. Returns {type: bytes}, info."""
    return restore_stage_sprites('STAGE08')

def restore_stage_sprites(stage):
    """Sprite sets the PSX cut off the end of a stage's chunks 5/6/7/8 (Saturn tails converted onto the PSX prefixes),
    0x102 sprite tiles blank on the PSX (converted Saturn chunk; every differing tile must be blank on the PSX) and
    palettes the PSX zeroed (restored with STP clear). STAGE08: Wood Man, leaves, tall gate; STAGE09: Cut Man (set 0xAA)."""
    s, p = pac_chunks('sat', stage), pac_chunks('psx', stage)
    out = {}
    c5 = swap32(s[5]); assert c5[:len(p[5])] == p[5]; out[5] = c5
    c6 = swap32(s[6]); assert c6[:len(p[6])] == p[6]; out[6] = c6
    n7 = len(s[7]) // 2; a7 = struct.unpack('>%dH' % n7, s[7])
    c7 = struct.pack('<%dH' % n7, *(sprite_base_sat_to_psx(i, v) for i, v in enumerate(a7))); assert c7[:len(p[7])] == p[7]; out[7] = c7
    assert s[8][:len(p[8])] == p[8]; out[8] = s[8]
    g = gfx_sat_to_psx(s[0x102], False)
    diff = [t for t in range(2048) if psx_tile(g, t) != psx_tile(p[0x102], t)]
    assert all(not any(psx_tile(p[0x102], t)) for t in diff)
    out[0x102] = g
    # palettes: the PSX zeroed STAGE08 chunk-9 palettes 0x30-0x33 (Wood Man's set 0xAB uses chunk-8 palette 0x30),
    # so the sprites drew fully transparent (only the hit flash showed). Colors are BGR555 on both systems; restored
    # with the STP bit clear, like the PSX's other sprite palettes copied unchanged from the Saturn (e.g. 0x2D).
    # STAGE09: the PSX zeroed Cut Man's sprite palettes 0x30-0x32 and replaced background palettes 0x5B / 0x61 (used
    # only by the cut screens 0x15 (Saturn version) / 0x19) with the filler ramp both systems keep in unused slots
    # (colors 1-15 = xx03); PSX background palettes (>= 0x40) have STP set on every non-zero color, sprite palettes not.
    # Shared background palettes the PSX recolored (STAGE09 0x48/0x4D/0x54/0x5A) keep the PSX colors.
    a9 = struct.unpack('>2048H', s[9]); p9 = list(struct.unpack('<2048H', p[9])); pals = []
    filler = lambda pal: all(v & 0x3FF == 3 for v in pal[1:])
    for k in range(128):
        sp, pp = a9[16 * k:16 * k + 16], p9[16 * k:16 * k + 16]
        if any(sp) and (not any(pp) or (filler(pp) and not filler(sp))):
            p9[16 * k:16 * k + 16] = [(v | 0x8000) if v and k >= 0x40 else v & 0x7FFF for v in sp]; pals.append(k)
    out[9] = struct.pack('<2048H', *p9)
    return out, dict(sprite_tiles=len(diff), tile_span=(diff[0], diff[-1]) if diff else None, palettes=pals,
                     sizes={t: (len(p[t]), len(out[t])) for t in (5, 6, 7, 8)})

def pac_strings(c):
    """Chunk 0x12 (stage text, RAM 0x800A0000): u16 LE offset table (first offset = table size) + strings."""
    n = struct.unpack('<H', c[:2])[0] // 2
    o = list(struct.unpack('<%dH' % n, c[:2 * n])) + [len(c)]
    return [c[o[k]:o[k + 1]] for k in range(n)]

def restore_stage08_text():
    """The PSX cut text entry 17 of STAGE08 chunk 0x12: Wood Man's conversation (h_0601346C(17) starts talk 17).
    Same text format on both systems (STAGE09 keeps Cut Man's talks unchanged), so the Saturn chunk is used as is."""
    s, p = pac_chunks('sat', 'STAGE08')[0x12], pac_chunks('psx', 'STAGE08')[0x12]
    ss, ps = pac_strings(s), pac_strings(p)
    assert len(ss) == 18 and len(ps) == 17 and ss[:17] == ps and b'Woodman' in ss[17]
    return {0x12: s}, dict(text_entries=(17, 18))

def pac_trim_vram(entries, typ, nsec):
    """Drop the last nsec sectors of a VRAM chunk (they must be zero). The VRAM streamer (0x800FBD94) uploads one
    64x16 rect per sector, column by column, and simply stops early: the trimmed VRAM keeps old contents (only safe
    for unused tile slots)."""
    out = []
    for t, b in entries:
        if t == typ:
            assert len(b) % 0x800 == 0 and not any(b[len(b) - nsec * 0x800:]); b = b[:len(b) - nsec * 0x800]
        out.append((t, b))
    return out

def m2a_placements(chunk):
    """Chunk 0x0A with the PSX stand-in removed and the Saturn gate/trigger/Wood Man records inserted before
    the terminator."""
    recs = [chunk[i:i + 8] for i in range(0, placement_terminator(chunk), 8)]
    standin, new = m2a_standin(), m2a_records()
    assert fp(standin + b''.join(new)) == M2A_FP, 'unexpected STAGE08 placement records'
    assert recs.count(standin) == 1
    recs.remove(standin)
    out = b''.join(recs + new) + bytes([0, 0, 0, 0xFF]) + bytes(4)
    assert len(out) <= len(chunk)
    return out + bytes(len(chunk) - len(out))

def pac_locate(disc, path):
    """(lba, size, [(type, offset_in_file, size)]) of a PAC on the raw disc."""
    rl, ro, ext, sz = disc.iso_record(path)
    head = disc.read(ext, 0x800); n = struct.unpack('<I', head[:4])[0]; off = 0x800; out = []
    for i in range(n):
        t, s = struct.unpack('<II', head[8 + 8 * i:16 + 8 * i]); out.append((t, off, s)); off += (s + 0x7FF) & ~0x7FF
    return ext, sz, out

# Block patches: write_patch(id, x, y) at EXE 0x80102EF4 takes per-stage patch lists (0x8013C620[stage] ->
# [id] -> 8-byte records u16 list, u8 flags, u8 count, s16 dx, s16 dy; end 0xFFFF) and writes the block numbers of EXE
# list 0x8013C33C[list] into the live screen (vertical, or horizontal if flags & 4). Stage 8 patches 4-7 = Wood Man's
# doors (closed / open, at (0x10E0, 0x420) and (0x1200, 0x490)), lists 176-183, Saturn block numbers 0x01-0x20.
WM_DOOR_LISTS = list(range(176, 184))
PSX_BLOCK_LISTS = 0x8013C33C

def patch_wood_door_lists(disc, door0):
    """Repoint the block numbers of EXE lists 176-183 (only used by Wood Man's doors) from Saturn numbering
    (0x01-0x20, which the PSX STAGE08 renumbered) to the appended door blocks door0 + n - 1."""
    for lid in WM_DOOR_LISTS:
        lp = disc.exe_words(PSX_BLOCK_LISTS + 4 * lid, 1)[0]
        cur = struct.unpack('<4H', disc.exe_read(lp, 8))
        assert all(1 <= v <= 0x20 for v in cur), (lid, cur)
        disc.exe_write(lp, struct.pack('<4H', *(door0 + v - 1 for v in cur)))
    return door0

def patch_m2a(disc):
    """Rebuild STAGE08.PAC in place (same LBA and size): hallway/arena map, cut sprite sets, palettes, Wood Man's
    talk, Saturn placement records, door blocks; patch STAGE08B.PAC's placement chunk in place."""
    ext, sz, _ = pac_locate(disc, 'STDATA/STAGE08.PAC')
    path = os.path.join(PSX_FILES, 'STDATA', 'STAGE08.PAC')
    assert disc.read(ext, sz) == _file(path), 'STAGE08.PAC already patched?'
    ents = pac_entries(path)
    new, info = restore_stage08_map()
    spr, sinfo = restore_stage08_sprites(); new.update(spr); info.update(sinfo)
    txt, tinfo = restore_stage08_text(); new.update(txt); info.update(tinfo)
    ents = [(t, new.get(t, b)) for t, b in ents]
    ents = [(t, m2a_placements(b) if t == 0xA else b) for t, b in ents]
    ents = pac_merge_grids(ents)
    over = (len(pac_build(ents)) - sz) // 0x800
    if over > 0:                                   # make room: trim blank sectors at the end of the map tiles
        ents = pac_trim_vram(ents, 0x103, over); info['trimmed_0x103_sectors'] = over
    pac = pac_build(ents)
    assert len(pac) == sz, f'restored STAGE08.PAC is {len(pac):#x} bytes, slot is {sz:#x}'
    disc.write(ext, 0, pac)
    patch_wood_door_lists(disc, info['door_blocks'])
    ext_b, _, chunks_b = pac_locate(disc, 'STDATA/STAGE08B.PAC')
    t, off, s = next(c for c in chunks_b if c[0] == 0xA)
    disc.write(ext_b, off, m2a_placements(disc.read(ext_b, s, off)))
    info.update(pac_lba=ext, pac_size=sz, pac08b_lba=ext_b)
    return info

# ----------------------------------------------------------------- C toolchain for PSX code (M2 prep)
_CROSS = os.environ.get('MM8_CROSS', 'mipsel-linux-gnu-')   # toolchain prefix (the Windows bundle ships its own mipsel-linux-gnu GCC)
CC = _CROSS + 'gcc'; LD = _CROSS + 'ld'

CFLAGS = ['-march=r3000', '-mabi=32', '-mfp32', '-msoft-float', '-EL', '-O2', '-G0', '-mno-abicalls', '-fno-pic',
          '-mno-check-zero-division', '-fno-builtin', '-ffreestanding', '-nostdlib', '-ffunction-sections',
          '-fno-asynchronous-unwind-tables']

def compile_c(sources, base, symbols, entry_first=None, workdir=None, include=None):
    """Compile C sources for the R3000 and link at `base`. `symbols` = {name: absolute address} for engine
    helpers / globals. Returns (bytes, {symbol: address})."""
    import subprocess, tempfile
    wd = workdir or tempfile.mkdtemp(prefix='mm8cc_')
    ld = os.path.join(wd, 'link.ld')
    with open(ld, 'w') as f:
        for k, v in symbols.items(): f.write(f'{k} = {v:#x};\n')
        first = f'*(.text.{entry_first}) ' if entry_first else ''
        f.write('SECTIONS {\n  . = %#x;\n  .text : { %s*(.text*) }\n  .rodata : { *(.rodata*) }\n  .data : { *(.data*) *(.sdata*) }\n'
                '  .bss : { *(.bss*) *(.sbss*) *(COMMON) }\n  /DISCARD/ : { *(.MIPS.*) *(.reginfo) *(.pdr) *(.comment) *(.gnu.attributes) *(.note*) *(.mdebug*) }\n}\n' % (base, first))
    objs = [os.path.join(wd, os.path.basename(src) + '.o') for src in sources]
    def cc(src, o): subprocess.run([CC] + CFLAGS + (['-I', include] if include else []) + ['-c', src, '-o', o], check=True)
    if len(sources) > 1:                                  # independent compiles run side by side
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(min(len(sources), os.cpu_count() or 2)) as ex: list(ex.map(cc, sources, objs))
    else:
        for src, o in zip(sources, objs): cc(src, o)
    elf = os.path.join(wd, 'out.elf'); binf = os.path.join(wd, 'out.bin')
    subprocess.run([LD, '-EL', '-T', ld, '-Map', os.path.join(wd, 'out.map')] + objs + ['-o', elf], check=True)
    data, syms = elf_image(elf)
    with open(binf, 'wb') as f: f.write(data)
    return data, syms

def elf_image(elf):
    """(binary, {symbol: address}) of a linked little-endian ELF32, read directly (what `objcopy -O binary` and `nm`
    give: the allocated sections with contents from the lowest address, gaps zero-filled; every defined symbol except
    file and section symbols). Saves two process starts per link."""
    d = open(elf, 'rb').read()
    shoff, = struct.unpack_from('<I', d, 0x20); shentsize, shnum = struct.unpack_from('<2H', d, 0x2E)
    sh = [struct.unpack_from('<10I', d, shoff + k * shentsize) for k in range(shnum)]
    load = [(addr, d[off:off + size]) for _, typ, flags, addr, off, size, *_ in sh if flags & 2 and typ != 8 and size]
    base = min(a for a, _ in load); out = bytearray(max(a + len(b) for a, b in load) - base)
    for a, b in load: out[a - base:a - base + len(b)] = b
    syms = {}
    for _, typ, _, _, off, size, link, _, _, ent in sh:
        if typ != 2: continue                                   # SHT_SYMTAB
        stro = sh[link][4]
        for q in range(off, off + size, ent):
            name, value, _, info, _, shndx = struct.unpack_from('<3I2BH', d, q)
            if not name or shndx == 0 or info & 15 in (3, 4): continue     # unnamed, undefined, section, file
            syms[d[stro + name:d.index(b'\0', stro + name)].decode()] = value
    return bytes(out), syms

MIPS1_BAD = {'beql', 'bnel', 'beqzl', 'bnezl', 'blezl', 'bgtzl', 'bltzl', 'bgezl', 'bltzall', 'bgezall', 'll', 'sc', 'sync', 'teq', 'tne',
             'tge', 'tgeu', 'tlt', 'tltu', 'teqi', 'tnei', 'movn', 'movz', 'mul', 'madd', 'maddu', 'msub', 'msubu', 'clz', 'clo',
             'ldc1', 'sdc1', 'lwc1', 'swc1'}
_LOADS = {'lb', 'lbu', 'lh', 'lhu', 'lw', 'lwl', 'lwr', 'mfc0', 'mfc2', 'cfc2'}
_JUMPS_ALWAYS = {'j', 'jal', 'jr', 'jalr', 'b', 'bal'}

def _reads(i):
    """Registers an instruction reads (Capstone's register access lists)."""
    r, _ = i.regs_access()
    return {i.reg_name(x) for x in r}

def check_r3000(data, base, code_end=None):
    """Static R3000 check of compiled code: no MIPS II+ opcodes, load-delay slot not reading the loaded
    register (any read: sources, branch operands, store data or base, jr / jalr, mtc0 / mtc2; an lwl / lwr pair
    merging into the same register is allowed; a load in an unconditional jump's delay slot is not followed by the next
    word), no mult/div within 2 instructions after mfhi/mflo. Returns a list of problems (empty = OK)."""
    import capstone as c
    md = c.Cs(c.CS_ARCH_MIPS, c.CS_MODE_MIPS32 | c.CS_MODE_LITTLE_ENDIAN); md.detail = True
    ins = list(md.disasm(data[:(code_end - base) if code_end else len(data)], base)); bad = []
    for k, i in enumerate(ins):
        if i.mnemonic in MIPS1_BAD: bad.append(f'{i.address:#x}: {i.mnemonic} is not MIPS I')
        if i.mnemonic in _LOADS and k + 1 < len(ins):
            dst = i.op_str.split(',')[0].strip().lstrip('$'); nxt = ins[k + 1]
            if k and ins[k - 1].address == i.address - 4 and ins[k - 1].mnemonic in _JUMPS_ALWAYS: dst = 'zero'
            if nxt.address != i.address + 4: dst = 'zero'
            reads = _reads(nxt)
            if nxt.mnemonic in ('lwl', 'lwr') and nxt.op_str.split(',')[0].strip().lstrip('$') == dst: reads.discard(dst)
            if dst != 'zero' and dst in reads:
                bad.append(f'{nxt.address:#x}: uses ${dst} in the load delay slot of {i.address:#x}')
        if i.mnemonic in ('mfhi', 'mflo'):
            for j in ins[k + 1:k + 3]:
                if j.mnemonic in ('mult', 'multu', 'div', 'divu', 'mthi', 'mtlo'): bad.append(f'{j.address:#x}: {j.mnemonic} too close to {i.mnemonic}')
    return bad

def helper_symbols(mp=None):
    """Linker symbols h_<satAddr> = PSX address for every mapped helper (plus MANUAL names)."""
    mp = mp or load_helper_map()
    return {f'h_{k:08x}': v for k, v in mp.items()}

# ----------------------------------------------------------------- SH-2 -> C lifter (M2)
# Wood Man (0x63) and his leaf (0x64) are ported by lifting the Saturn SH-2 code to C (one C function per handler,
# registers as locals, memory accesses translated at lift time) and compiling it with mipsel GCC; the result is checked
# against the original Saturn code by a differential test (SH-2 interpreter vs unicorn MIPS, `difftest-m2`).

def s8(v):
    """Sign-extend an 8-bit value."""
    v &= 0xFF; return v - 0x100 if v & 0x80 else v
def s12(v):
    """Sign-extend a 12-bit value."""
    v &= 0xFFF; return v - 0x1000 if v & 0x800 else v
def s16(v):
    """Sign-extend a 16-bit value."""
    v &= 0xFFFF; return v - 0x10000 if v & 0x8000 else v

DELAYED = {'bra', 'bsr', 'jmp', 'jsr', 'rts', 'bt/s', 'bf/s', 'braf', 'bsrf'}

class Ins:
    __slots__ = ('a', 'op', 'mn', 'n', 'm', 'imm', 'disp', 'tgt', 'pc')
    def __init__(s, a, op, mn, n=None, m=None, imm=None, disp=None, tgt=None, pc=None):
        """Store a decoded SH-2 instruction: address, opcode, mnemonic and its operand fields."""
        s.a, s.op, s.mn, s.n, s.m, s.imm, s.disp, s.tgt, s.pc = a, op, mn, n, m, imm, disp, tgt, pc
    def __repr__(s):
        """Format the instruction as address, mnemonic and its present operands."""
        f = [f'r{s.n}' if s.n is not None else None, f'r{s.m}' if s.m is not None else None,
             f'#{s.imm}' if s.imm is not None else None, f'd{s.disp}' if s.disp is not None else None,
             f'->{s.tgt:#x}' if s.tgt is not None else None, f'@pc{s.pc:#x}' if s.pc is not None else None]
        return f'{s.a:08x} {s.mn} ' + ','.join(x for x in f if x)

def decode(op, a):
    """Decode one 16-bit SH-2 opcode at address a into an Ins."""
    n, m = (op >> 8) & 15, (op >> 4) & 15
    h, l = op >> 12, op & 15
    I = lambda mn, **k: Ins(a, op, mn, **k)
    if h == 0:
        if op == 0x0009: return I('nop')
        if op == 0x000B: return I('rts')
        if op == 0x0008: return I('clrt')
        if op == 0x0018: return I('sett')
        if op == 0x0019: return I('div0u')
        if op == 0x0028: return I('clrmac')
        if l == 4: return I('mov.b Rm,@(R0,Rn)', n=n, m=m)
        if l == 5: return I('mov.w Rm,@(R0,Rn)', n=n, m=m)
        if l == 6: return I('mov.l Rm,@(R0,Rn)', n=n, m=m)
        if l == 7: return I('mul.l', n=n, m=m)
        if l == 0xC: return I('mov.b @(R0,Rm),Rn', n=n, m=m)
        if l == 0xD: return I('mov.w @(R0,Rm),Rn', n=n, m=m)
        if l == 0xE: return I('mov.l @(R0,Rm),Rn', n=n, m=m)
        lo = op & 0xFF
        if lo == 0x29: return I('movt', n=n)
        if lo == 0x0A: return I('sts mach', n=n)
        if lo == 0x1A: return I('sts macl', n=n)
        if lo == 0x2A: return I('sts pr', n=n)
        if lo == 0x03: return I('bsrf', n=n)
        if lo == 0x23: return I('braf', n=n)
    elif h == 1: return I('mov.l Rm,@(disp,Rn)', n=n, m=m, disp=l * 4)
    elif h == 2:
        t = {0: 'mov.b Rm,@Rn', 1: 'mov.w Rm,@Rn', 2: 'mov.l Rm,@Rn', 4: 'mov.b Rm,@-Rn', 5: 'mov.w Rm,@-Rn', 6: 'mov.l Rm,@-Rn',
             7: 'div0s', 8: 'tst', 9: 'and', 0xA: 'xor', 0xB: 'or', 0xD: 'xtrct', 0xE: 'mulu.w', 0xF: 'muls.w'}.get(l)
        if t: return I(t, n=n, m=m)
    elif h == 3:
        t = {0: 'cmp/eq', 2: 'cmp/hs', 3: 'cmp/ge', 4: 'div1', 5: 'dmulu.l', 6: 'cmp/hi', 7: 'cmp/gt', 8: 'sub', 0xA: 'subc',
             0xC: 'add', 0xD: 'dmuls.l', 0xE: 'addc'}.get(l)
        if t: return I(t, n=n, m=m)
    elif h == 4:
        lo = op & 0xFF
        t = {0x00: 'shll', 0x10: 'dt', 0x20: 'shal', 0x01: 'shlr', 0x11: 'cmp/pz', 0x21: 'shar', 0x04: 'rotl', 0x24: 'rotcl',
             0x05: 'rotr', 0x15: 'cmp/pl', 0x25: 'rotcr', 0x08: 'shll2', 0x18: 'shll8', 0x28: 'shll16', 0x09: 'shlr2',
             0x19: 'shlr8', 0x29: 'shlr16', 0x0B: 'jsr', 0x2B: 'jmp', 0x22: 'sts.l pr,@-Rn', 0x26: 'lds.l @Rm+,pr',
             0x12: 'sts.l macl,@-Rn', 0x16: 'lds.l @Rm+,macl', 0x1A: 'lds macl', 0x0A: 'lds mach', 0x2A: 'lds pr'}.get(lo)
        if t: return I(t, n=n)
    elif h == 5: return I('mov.l @(disp,Rm),Rn', n=n, m=m, disp=l * 4)
    elif h == 6:
        t = {0: 'mov.b @Rm,Rn', 1: 'mov.w @Rm,Rn', 2: 'mov.l @Rm,Rn', 3: 'mov', 4: 'mov.b @Rm+,Rn', 5: 'mov.w @Rm+,Rn',
             6: 'mov.l @Rm+,Rn', 7: 'not', 8: 'swap.b', 9: 'swap.w', 0xA: 'negc', 0xB: 'neg', 0xC: 'extu.b', 0xD: 'extu.w',
             0xE: 'exts.b', 0xF: 'exts.w'}[l]
        return I(t, n=n, m=m)
    elif h == 7: return I('add #imm', n=n, imm=s8(op))
    elif h == 8:
        if n == 0: return I('mov.b R0,@(disp,Rn)', n=m, disp=l)
        if n == 1: return I('mov.w R0,@(disp,Rn)', n=m, disp=l * 2)
        if n == 4: return I('mov.b @(disp,Rm),R0', m=m, disp=l)
        if n == 5: return I('mov.w @(disp,Rm),R0', m=m, disp=l * 2)
        if n == 8: return I('cmp/eq #imm', imm=s8(op))
        if n in (9, 0xB, 0xD, 0xF):
            return I({9: 'bt', 0xB: 'bf', 0xD: 'bt/s', 0xF: 'bf/s'}[n], tgt=a + 4 + s8(op) * 2)
    elif h == 9: return I('mov.w @(disp,PC),Rn', n=n, pc=a + 4 + (op & 0xFF) * 2)
    elif h == 0xA: return I('bra', tgt=a + 4 + s12(op) * 2)
    elif h == 0xB: return I('bsr', tgt=a + 4 + s12(op) * 2)
    elif h == 0xC:
        t = {8: 'tst #imm', 9: 'and #imm', 0xA: 'xor #imm', 0xB: 'or #imm'}.get(n)
        if t: return I(t, imm=op & 0xFF)
        if n == 7: return I('mova', pc=((a + 4) & ~3) + (op & 0xFF) * 4)
    elif h == 0xD: return I('mov.l @(disp,PC),Rn', n=n, pc=((a + 4) & ~3) + (op & 0xFF) * 4)
    elif h == 0xE: return I('mov #imm', n=n, imm=s8(op))
    raise ValueError(f'{a:08x}: unsupported SH-2 opcode {op:04x}')

class Code:
    """Read-only big-endian code/data image: dict of (base, bytes)."""
    def __init__(self, segs):
        """Hold a list of (base, bytes) code segments."""
        self.segs = segs
    def _f(self, a, n):
        """Return n bytes at address a from the segment that contains them; raise KeyError if none does."""
        for b, d in self.segs:
            if b <= a and a + n <= b + len(d): return d[a - b:a - b + n]
        raise KeyError(f'{a:#x}')
    def u8(self, a):
        """Read an unsigned byte at address a."""
        return self._f(a, 1)[0]
    def u16(self, a):
        """Read a big-endian unsigned 16-bit value at address a."""
        return struct.unpack('>H', self._f(a, 2))[0]
    def u32(self, a):
        """Read a big-endian unsigned 32-bit value at address a."""
        return struct.unpack('>I', self._f(a, 4))[0]
    def ins(self, a):
        """Decode the SH-2 instruction at address a."""
        return decode(self.u16(a), a)

def successors(i):
    """Control-flow successors of a branch/jump instruction (excluding its delay slot), as (kind, target)."""
    mn = i.mn
    if mn in ('bt', 'bf'): return [('br', i.tgt), ('ft', i.a + 2)]
    if mn in ('bt/s', 'bf/s'): return [('br', i.tgt), ('ft', i.a + 4)]
    if mn == 'bra': return [('br', i.tgt)]
    if mn == 'bsr': return [('call', i.tgt), ('ft', i.a + 4)]
    return None

def discover(code, entries, tables, stops=()):
    """Find all reachable instructions from `entries`. tables: {table_addr: n_entries} of code-pointer tables
    (their entries become entries too). stops = Saturn code
    addresses that are external functions (bsr / bra to them = call / tail call of a replacement; M7b).
    Returns (insns {addr: Ins}, entry set, call targets set)."""
    seen, work = {}, list(entries)
    ents = set(entries)
    for t, n in tables.items():
        for k in range(n):
            e = code.u32(t + 4 * k); ents.add(e); work.append(e)
    calls = set()
    # PC-relative literal jsr/jmp targets are resolved in analyze(), not here
    while work:
        a = work.pop()
        while a not in seen:
            i = code.ins(a); seen[a] = i
            mn = i.mn
            if mn in DELAYED:
                d = code.ins(a + 2); seen[a + 2] = d
                if d.mn in DELAYED: raise ValueError(f'{a:08x}: branch in delay slot')
            succ = successors(i)
            if mn == 'rts' or mn in ('jmp', 'braf'):
                break
            if mn == 'jsr' or mn == 'bsrf':
                a += 4; continue
            if succ is None:
                a += 2; continue
            for k, t in succ:
                if t in stops:
                    assert k in ('call', 'br') and (k == 'call' or mn == 'bra'), f'{a:08x}: conditional branch to external {t:08x}'
                    continue
                if k == 'call': calls.add(t); ents.add(t); work.append(t)
                elif k == 'br': work.append(t)
            ft = [t for k, t in succ if k == 'ft']
            if not ft: break
            a = ft[0]
    return seen, ents, calls

# ---------------------------------------------------------------- abstract interpretation
CALLER_SAVED = range(0, 8)

def _addr_like(v):
    """True if a constant looks like a Saturn code or data address."""
    return 0x00200000 <= v < 0x00300000 or 0x06000000 <= v < 0x06100000

class State:
    __slots__ = ('r', 'slots')
    def __init__(s, r, slots):
        """Hold abstract register values and stack slots for the lifter's data-flow pass."""
        s.r, s.slots = r, slots
    def copy(s):
        """Return an independent copy of the state."""
        return State(list(s.r), dict(s.slots))
    def join(s, o):
        """Merge another state into this one, dropping values that differ; return True if anything changed."""
        ch = False
        for k in range(16):
            if s.r[k] != o.r[k] and s.r[k] is not None: s.r[k] = None; ch = True
        for k in list(s.slots):
            if o.slots.get(k) != s.slots[k]: del s.slots[k]; ch = True
        return ch
    def key(s):
        """Hashable key identifying the state's contents."""
        return (tuple(s.r), tuple(sorted(s.slots.items())))

def _c(v):
    """Wrap a value as a 32-bit constant in the lifter's value form."""
    return ('c', v & 0xFFFFFFFF)

def combine(x, y):
    """Abstract sum of two values. Kinds: ('c', v) constant; ('sp', off) stack address; ('rt', k) runtime value + small
    constant k (an object pointer when used as a base); ('cx', B) runtime index + address-like constant B; None unknown."""
    if x is None and y is None: return None
    if y is not None and y[0] == 'c' and x is not None and x[0] == 'c': return _c(x[1] + y[1])
    for a, b in ((x, y), (y, x)):
        if a is not None and a[0] == 'c':
            v = a[1]; big = _addr_like(v)
            if b is None: return ('cx', v) if big else ('rt', s32(v))
            if b[0] == 'sp': return ('sp', b[1] + s32(v)) if not big else None
            if b[0] == 'rt': return ('cx', (v + b[1]) & 0xFFFFFFFF) if big else ('rt', b[1] + s32(v))
            if b[0] == 'cx': return None if big else ('cx', (b[1] + v) & 0xFFFFFFFF)
            if b[0] == 'tab': return None
    return None

def mem_ops(i):
    """(kind, size, base_reg, disp, index_by_r0, value_reg) for loads ('ld') / stores ('st'); else None.
    Post-increment / pre-decrement are reported with disp 0 / -size (the base update is separate)."""
    mn, n, m = i.mn, i.n, i.m
    sz = {'b': 1, 'w': 2, 'l': 4}
    if mn.startswith('mov.') and '@' in mn and 'PC' not in mn:
        s = sz[mn[4]]
        if mn.endswith(',@(R0,Rn)'): return ('st', s, n, 0, True, m)
        if mn.endswith('@(R0,Rm),Rn'): return ('ld', s, m, 0, True, n)
        if mn == 'mov.l Rm,@(disp,Rn)': return ('st', 4, n, i.disp, False, m)
        if mn == 'mov.l @(disp,Rm),Rn': return ('ld', 4, m, i.disp, False, n)
        if mn.endswith('R0,@(disp,Rn)'): return ('st', s, n, i.disp, False, 0)
        if mn.endswith('@(disp,Rm),R0'): return ('ld', s, m, i.disp, False, 0)
        if mn.endswith('Rm,@-Rn'): return ('st', s, n, -s, False, m)
        if mn.endswith('@Rm+,Rn'): return ('ld', s, m, 0, False, n)
        if mn.endswith('Rm,@Rn'): return ('st', s, n, 0, False, m)
        if mn.endswith('@Rm,Rn'): return ('ld', s, m, 0, False, n)
    if mn == 'sts.l pr,@-Rn' or mn == 'sts.l macl,@-Rn': return ('st', 4, n, -4, False, None)
    if mn == 'lds.l @Rm+,pr' or mn == 'lds.l @Rm+,macl': return ('ld', 4, n, 0, False, None)
    return None

def step(code, i, st, tables):
    """Abstract transfer of one instruction (no control flow). Returns new State."""
    s = st.copy(); r = s.r; mn, n, m = i.mn, i.n, i.m
    def setr(k, v): r[k] = v
    mo = mem_ops(i)
    if mo:
        kind, size, b, disp, idx, vr = mo
        base = r[b]
        addr = None
        if base and base[0] == 'sp' and not idx: addr = base[1] + disp
        if kind == 'st':
            if addr is not None: s.slots[addr] = r[vr] if (vr is not None and size == 4) else None
            # stores through non-stack pointers don't affect tracked slots
        else:
            if vr is not None:
                if addr is not None and size == 4: setr(vr, s.slots.get(addr))
                elif idx and base and base[0] == 'c' and base[1] in tables and size == 4: setr(vr, ('tab', base[1]))
                else: setr(vr, None)
        # pre-decrement / post-increment update the base
        if mn.endswith('@-Rn'):
            r[b] = ('sp', base[1] - size) if base and base[0] == 'sp' else None
            if r[b] and r[b][0] == 'sp': s.slots[r[b][1]] = r[vr] if (vr is not None and size == 4) else None
        if mn.endswith('@Rm+,Rn') or mn.startswith('lds.l'):
            if vr is None or vr != b: r[b] = ('sp', base[1] + size) if base and base[0] == 'sp' else None
        return s
    if mn == 'mov #imm': setr(n, _c(i.imm))
    elif mn == 'mov.l @(disp,PC),Rn': setr(n, _c(code.u32(i.pc)))
    elif mn == 'mov.w @(disp,PC),Rn': setr(n, _c(s16(code.u16(i.pc))))
    elif mn == 'mova': setr(0, _c(i.pc))
    elif mn == 'mov': setr(n, r[m])
    elif mn == 'add #imm': setr(n, combine(r[n], _c(i.imm)))
    elif mn == 'add': setr(n, combine(r[n], r[m]))
    elif mn == 'sub':
        a, b = r[n], r[m]
        setr(n, _c(a[1] - b[1]) if a and b and a[0] == 'c' and b[0] == 'c' else None)
    elif mn in ('shll', 'shll2', 'shll8', 'shll16', 'shlr', 'shlr2', 'shlr8', 'shlr16', 'extu.b', 'extu.w', 'exts.b', 'exts.w', 'neg', 'not'):
        src = r[n] if mn.startswith('sh') else r[m]
        if src and src[0] == 'c':
            v = src[1]
            f = {'shll': lambda v: v << 1, 'shll2': lambda v: v << 2, 'shll8': lambda v: v << 8, 'shll16': lambda v: v << 16,
                 'shlr': lambda v: v >> 1, 'shlr2': lambda v: v >> 2, 'shlr8': lambda v: v >> 8, 'shlr16': lambda v: v >> 16,
                 'extu.b': lambda v: v & 0xFF, 'extu.w': lambda v: v & 0xFFFF, 'exts.b': lambda v: s8(v), 'exts.w': lambda v: s16(v),
                 'neg': lambda v: -v, 'not': lambda v: ~v}[mn]
            setr(n, _c(f(v)))
        else: setr(n, None)
    elif mn in ('and #imm', 'or #imm', 'xor #imm'):
        v = r[0]
        if v and v[0] == 'c': setr(0, _c({'and #imm': v[1] & i.imm, 'or #imm': v[1] | i.imm, 'xor #imm': v[1] ^ i.imm}[mn]))
        else: setr(0, None)
    elif mn in ('and', 'or', 'xor'):
        a, b = r[n], r[m]
        if a and b and a[0] == 'c' and b[0] == 'c':
            setr(n, _c({'and': a[1] & b[1], 'or': a[1] | b[1], 'xor': a[1] ^ b[1]}[mn]))
        else: setr(n, None)
    elif mn in ('movt', 'sts macl', 'sts mach', 'sts pr', 'rotcl', 'rotcr', 'rotl', 'rotr', 'shar', 'shal', 'dt', 'negc',
                'subc', 'addc', 'swap.b', 'swap.w', 'xtrct', 'div1', 'div0s'):
        setr(n, None)
    elif mn in ('jsr', 'bsr', 'bsrf'):
        for k in CALLER_SAVED: r[k] = None
    # compares, tst, nop, branches, mul (macl), clrt/sett, lds: no register change
    return s

def s32(v):
    """Sign-extend a 32-bit value."""
    v &= 0xFFFFFFFF; return v - (1 << 32) if v & 0x80000000 else v

def analyze(code, insns, func_entries, tables, stops=()):
    """Per-function dataflow. Returns {func_entry: {addr: State-before}} for every instruction reachable from that
    entry without following calls (jmp through a known table and plain branches are followed)."""
    res = {}
    for fe in func_entries:
        states = {fe: State([None] * 15 + [('sp', 0)], {})}
        dstates = {}
        work = [fe]
        while work:
            a = work.pop()
            st = states[a]; i = insns[a]
            mn = i.mn
            nxt = []
            if mn in DELAYED:
                d = insns[a + 2]
                # target register value read before the delay slot
                tv = st.r[i.n] if mn in ('jmp', 'jsr', 'braf', 'bsrf') else None
                s1 = step(code, d, st, tables)
                if a + 2 in dstates: dstates[a + 2].join(st)
                else: dstates[a + 2] = st.copy()
                if mn == 'rts': pass
                elif mn == 'bra':
                    if i.tgt not in stops: nxt.append((i.tgt, s1))      # bra to an external function = tail call
                elif mn in ('bt/s', 'bf/s'): nxt += [(i.tgt, s1), (a + 4, s1)]
                elif mn == 'bsr': nxt.append((a + 4, step(code, i, s1, tables)))
                elif mn == 'jsr': nxt.append((a + 4, step(code, i, s1, tables)))
                elif mn == 'jmp':
                    if tv and tv[0] == 'tab':
                        for e in tables[tv[1]]: nxt.append((e, s1))
                    elif tv and tv[0] == 'c' and tv[1] in insns: nxt.append((tv[1], s1))
                    # jmp to helper constant = tail call: function ends
                else: raise ValueError(f'{a:08x}: {mn} not handled')
            elif mn in ('bt', 'bf'):
                nxt += [(i.tgt, st), (a + 2, st)]
            else:
                nxt.append((a + 2, step(code, i, st, tables)))
            for t, s in nxt:
                if t not in insns: raise ValueError(f'{a:08x}: successor {t:08x} not discovered')
                _put(states, work, t, s)
        for k, v in dstates.items():
            if k in states: raise ValueError(f'{k:08x}: delay slot also reached directly')
            states[k] = v
        res[fe] = states
    return res

def _put(states, work, a, s):
    """Merge state s at address a into the work-list analysis, queueing a if its state is new or changed."""
    if a not in states: states[a] = s.copy(); work.append(a)
    elif states[a].join(s): work.append(a)

def classify_mem(i, st):
    """Classify a memory instruction given the abstract state before it.
    Returns dict(kind, size, how, sat=, field=, base_expr=) where how is:
      'stack' : native access through r15-derived pointer
      'const' : absolute Saturn address `sat`
      'cx'    : Saturn address `sat` (= B + disp) plus a runtime index; runtime base expression already holds T(B)+idx
      'obj'   : object field `field` (= k + disp) of the runtime pointer; base expression holds obj + k
    """
    mo = mem_ops(i)
    kind, size, b, disp, idx, vr = mo
    base = st.r[b]
    expr = f'r{b}'
    if idx:
        base = combine(base, st.r[0]); expr = f'(r{b} + r0)'
        if base is None and st.r[b] is None and st.r[0] is None:
            return dict(kind=kind, size=size, how='unknown', expr=expr, vr=vr, mo=mo)
    pre = i.mn.endswith('@-Rn') or i.mn.startswith('sts.l')
    eff_disp = -size if pre else disp
    d = dict(kind=kind, size=size, expr=expr, vr=vr, mo=mo, disp=eff_disp)
    if base is None: base = ('rt', 0)
    k = base[0]
    if k == 'sp': d.update(how='stack')
    elif k == 'c': d.update(how='const', sat=(base[1] + eff_disp) & 0xFFFFFFFF)
    elif k == 'cx': d.update(how='cx', sat=(base[1] + eff_disp) & 0xFFFFFFFF, B=base[1])
    elif k == 'rt': d.update(how='obj', field=base[1] + eff_disp, k=base[1])
    else: d.update(how='unknown')
    return d

# ---------------------------------------------------------------- lifter
INLINE_HELPERS = {
    0x06019800: 'r0 = (r0 == 0) ? 0 : (u32)((s32)r1 % (s32)r0);',                                  # SH runtime: signed r1 % r0
    0x060196A4: 'r0 = (r0 == 0) ? 0 : (u32)((s32)r1 / (s32)r0);',                                  # SH runtime: signed r1 / r0
    0x06019A98: 'r0 = ((s32)r1 < 0) ? r0 : (((s32)r1 >= 32) ? 0 : (r0 << r1));',                   # SH runtime: r0 << r1
}

def _ctype(size, signed=True):
    """C type name for a memory access of the given size and signedness."""
    return {1: 's8' if signed else 'u8', 2: 's16' if signed else 'u16', 4: 'u32'}[size]

def lift(code, name, entry, tables, port, extra_entries=(), stops=(), stack_words=48, nargs=1):
    """Lift the handler at `entry` into a C function `void name(u32 obj)`. tables: {addr: n}. stops = Saturn functions
    reached by bsr / bra that are not lifted into this function but called as port.helper(addr) (another lifted
    function or a hand-written replacement; M7b). Returns C source."""
    stops = set(stops)
    ins, ents, calls = discover(code, [entry] + list(extra_entries), tables, stops)
    tabs = {t: [code.u32(t + 4 * k) for k in range(n)] for t, n in tables.items()}
    fes = [entry] + sorted(calls) + list(extra_entries)
    res = analyze(code, ins, fes, tabs, stops)
    more = set()
    for fe, st in res.items():
        for a, s in st.items():
            i = ins[a]
            if i.mn == 'jsr':
                v = s.r[i.n]
                if v and v[0] == 'tab': more |= set(tabs[v[1]])
                elif v and v[0] == 'c' and v[1] in ins: more.add(v[1])
    fes = fes + sorted(more - set(fes))
    res = analyze(code, ins, fes, tabs, stops)
    # merge contexts: per address list of states
    ctx = {}
    for fe, st in res.items():
        for a, s in st.items(): ctx.setdefault(a, []).append(s)
    targets = set(fes)
    for a, i in ins.items():
        if i.tgt is not None and i.tgt not in stops: targets.add(i.tgt)
        if i.mn in ('bt/s', 'bf/s', 'jsr', 'bsr'): targets.add(a + 4)
        if i.mn == 'bt' or i.mn == 'bf': targets.add(a + 2)
    for t in tabs.values(): targets |= set(t)
    retids = {}
    out = []
    E = out.append
    def one(a, what):
        vals = set()
        for s in ctx[a]: vals.add(what(s))
        if len(vals) != 1: raise ValueError(f'{a:08x}: context-dependent translation {vals}')
        return vals.pop()
    def cval(v, a):
        return port.value(v, a)
    def mem(i, a):
        d0 = None
        for s in ctx[a]:
            d = classify_mem(i, s)
            key = (d['how'], d.get('sat'), d.get('field'), d.get('k'))
            if d0 is None: d0 = (key, d)
            elif d0[0] != key: raise ValueError(f'{a:08x}: memory classification differs by context {d0[0]} {key}')
        d = d0[1]
        how, size, kind = d['how'], d['size'], d['kind']
        if how == 'stack': addr = f'({d["expr"]} + ({d["disp"]}))' if not i.mn.endswith('@-Rn') else None
        elif how == 'const':
            addr = port.const_addr(d['sat'], size, kind, a)
        elif how == 'cx':
            addr = port.cx_addr(d['B'], d['sat'], size, kind, a, d['expr'], d['disp'])
        elif how == 'obj':
            f = port.field(d['field'], size, a)
            addr = f'({d["expr"]} + ({f - d["k"]}))'
        else: raise ValueError(f'{a:08x}: cannot classify memory access {i}')
        return d, addr
    def emit_ins(i, a, ind='  '):
        mn, n, m = i.mn, i.n, i.m
        if mem_ops(i):
            kind, size, b, disp, idx, vr = mem_ops(i)
            if mn.startswith('sts.l'):
                E(f'{ind}r{b} -= 4; *(u32 *)r{b} = 0;'); return
            if mn.startswith('lds.l'):
                if mn == 'lds.l @Rm+,macl': E(f'{ind}macl = *(u32 *)r{b}; r{b} += 4;')
                else: E(f'{ind}r{b} += 4;')
                return
            d, addr = mem(i, a)
            ty = _ctype(size)
            if mn.endswith('@-Rn'):
                assert d['how'] == 'stack', f'{a:08x}: pre-decrement through non-stack pointer'
                E(f'{ind}r{b} -= {size}; *({ty} *)r{b} = ({ty})r{vr};'); return
            if kind == 'ld':
                E(f'{ind}r{vr} = (u32)(s32)*(volatile {ty} *){addr};')
                if mn.endswith('@Rm+,Rn') and vr != b: E(f'{ind}r{b} += {size};')
            else:
                if addr is None: E(f'{ind}/* {a:08x}: store dropped (no PSX counterpart) */'); return
                E(f'{ind}*(volatile {ty} *){addr} = ({ty})r{vr};')
            return
        if mn == 'mov #imm': E(f'{ind}r{n} = {i.imm & 0xFFFFFFFF:#x};')
        elif mn in ('mov.l @(disp,PC),Rn', 'mov.w @(disp,PC),Rn', 'mova'):
            v = code.u32(i.pc) if mn.startswith('mov.l') else (s16(code.u16(i.pc)) & 0xFFFFFFFF if mn.startswith('mov.w') else i.pc)
            E(f'{ind}r{0 if mn == "mova" else n} = {cval(v, a)};')
        elif mn == 'mov': E(f'{ind}r{n} = r{m};')
        elif mn == 'add #imm':
            res_c = one(a, lambda s: step(code, i, s, tabs).r[n])
            if res_c and res_c[0] == 'c' and _addr_like(res_c[1]): E(f'{ind}r{n} = {cval(res_c[1], a)};')
            else: E(f'{ind}r{n} += {i.imm & 0xFFFFFFFF:#x};')
        elif mn in ('add', 'sub'):
            res_c = one(a, lambda s: step(code, i, s, tabs).r[n])
            if res_c and res_c[0] == 'c' and _addr_like(res_c[1]): E(f'{ind}r{n} = {cval(res_c[1], a)};')
            else: E(f'{ind}r{n} {"+" if mn == "add" else "-"}= r{m};')
        elif mn == 'neg': E(f'{ind}r{n} = -r{m};')
        elif mn == 'not': E(f'{ind}r{n} = ~r{m};')
        elif mn in ('and', 'or', 'xor'): E(f'{ind}r{n} {dict(and_="&", or_="|", xor_="^")[mn + "_"]}= r{m};')
        elif mn in ('and #imm', 'or #imm', 'xor #imm'): E(f'{ind}r0 {dict(a="&", o="|", x="^")[mn[0]]}= {i.imm:#x};')
        elif mn == 'tst': E(f'{ind}T = (r{n} & r{m}) == 0;')
        elif mn == 'tst #imm': E(f'{ind}T = (r0 & {i.imm:#x}) == 0;')
        elif mn == 'cmp/eq': E(f'{ind}T = r{n} == r{m};')
        elif mn == 'cmp/eq #imm': E(f'{ind}T = r0 == {i.imm & 0xFFFFFFFF:#x};')
        elif mn == 'cmp/hs': E(f'{ind}T = r{n} >= r{m};')
        elif mn == 'cmp/hi': E(f'{ind}T = r{n} > r{m};')
        elif mn == 'cmp/ge': E(f'{ind}T = (s32)r{n} >= (s32)r{m};')
        elif mn == 'cmp/gt': E(f'{ind}T = (s32)r{n} > (s32)r{m};')
        elif mn == 'cmp/pz': E(f'{ind}T = (s32)r{n} >= 0;')
        elif mn == 'cmp/pl': E(f'{ind}T = (s32)r{n} > 0;')
        elif mn == 'extu.b': E(f'{ind}r{n} = r{m} & 0xFF;')
        elif mn == 'extu.w': E(f'{ind}r{n} = r{m} & 0xFFFF;')
        elif mn == 'exts.b': E(f'{ind}r{n} = (u32)(s32)(s8)r{m};')
        elif mn == 'exts.w': E(f'{ind}r{n} = (u32)(s32)(s16)r{m};')
        elif mn in ('shll', 'shal'): E(f'{ind}T = r{n} >> 31; r{n} <<= 1;')
        elif mn == 'shlr': E(f'{ind}T = r{n} & 1; r{n} >>= 1;')
        elif mn == 'shar': E(f'{ind}T = r{n} & 1; r{n} = (u32)((s32)r{n} >> 1);')
        elif mn in ('shll2', 'shll8', 'shll16'): E(f'{ind}r{n} <<= {mn[4:]};')
        elif mn in ('shlr2', 'shlr8', 'shlr16'): E(f'{ind}r{n} >>= {mn[4:]};')
        elif mn == 'rotl': E(f'{ind}T = r{n} >> 31; r{n} = (r{n} << 1) | T;')
        elif mn == 'rotr': E(f'{ind}T = r{n} & 1; r{n} = (r{n} >> 1) | ((u32)T << 31);')
        elif mn == 'rotcl': E(f'{ind}{{ int t2 = r{n} >> 31; r{n} = (r{n} << 1) | T; T = t2; }}')
        elif mn == 'rotcr': E(f'{ind}{{ int t2 = r{n} & 1; r{n} = (r{n} >> 1) | ((u32)T << 31); T = t2; }}')
        elif mn == 'dt': E(f'{ind}r{n} -= 1; T = r{n} == 0;')
        elif mn == 'movt': E(f'{ind}r{n} = T;')
        elif mn == 'clrt': E(f'{ind}T = 0;')
        elif mn == 'sett': E(f'{ind}T = 1;')
        elif mn == 'mul.l': E(f'{ind}macl = r{n} * r{m};')
        elif mn == 'mulu.w': E(f'{ind}macl = (u32)(u16)r{n} * (u32)(u16)r{m};')
        elif mn == 'muls.w': E(f'{ind}macl = (u32)((s32)(s16)r{n} * (s32)(s16)r{m});')
        elif mn == 'sts macl': E(f'{ind}r{n} = macl;')
        elif mn == 'lds macl': E(f'{ind}macl = r{n};')
        elif mn == 'swap.b': E(f'{ind}r{n} = (r{m} & 0xFFFF0000) | ((r{m} & 0xFF) << 8) | ((r{m} >> 8) & 0xFF);')
        elif mn == 'swap.w': E(f'{ind}r{n} = (r{m} << 16) | (r{m} >> 16);')
        elif mn == 'xtrct': E(f'{ind}r{n} = (r{n} >> 16) | (r{m} << 16);')
        elif mn == 'negc': E(f'{ind}{{ u32 t1 = -r{m}; u32 t2 = t1 - T; T = (r{m} != 0) || (t1 < t2); r{n} = t2; }}')
        elif mn == 'subc': E(f'{ind}{{ u32 t1 = r{n} - r{m}; u32 t2 = t1 - T; T = (r{n} < t1) || (t1 < t2); r{n} = t2; }}')
        elif mn == 'addc': E(f'{ind}{{ u32 t1 = r{n} + r{m}; u32 t2 = t1 + T; T = (t1 < r{n}) || (t2 < t1); r{n} = t2; }}')
        elif mn == 'nop': pass
        else: raise ValueError(f'{a:08x}: no C for {mn}')
    def call_target(i, a):
        v = one(a, lambda s: s.r[i.n])
        return v
    def emit_call(v, a, tail):
        if v and v[0] == 'c' and v[1] in INLINE_HELPERS:
            E('  ' + INLINE_HELPERS[v[1]])
            E('  goto RET;' if tail else '')
            return
        if v and v[0] == 'c' and v[1] not in ins:
            h = port.helper(v[1], a)
            E(f'  r0 = {h}(r4, r5, r6, r7);')
            if tail: E('  goto RET;')
            return
        if v and v[0] == 'c':
            tgt_list = [v[1]]
        elif v and v[0] == 'tab':
            tgt_list = None
        else: raise ValueError(f'{a:08x}: unknown call/jump target {v}')
        if not tail:
            rid = retids.setdefault(a + 4, len(retids) + 1)
            E(f'  RS[rsp++] = {rid};')
        if tgt_list: E(f'  goto L_{tgt_list[0]:06x};')
        else:
            E(f'  switch (r{i.n}) {{')
            for e in sorted(set(tabs[v[1]])): E(f'    case {e:#x}: goto L_{e:06x};')
            E('    default: goto BAD;\n  }')
    addrs = sorted(ins)
    skip = set()
    body_start = len(out)
    for a in addrs:
        if a in skip: continue
        i = ins[a]
        if a in targets: E(f'L_{a:06x}:')
        mn = i.mn
        if mn in DELAYED:
            d = ins[a + 2]; skip.add(a + 2)
            if mn in ('bt/s', 'bf/s'):
                E(f'  {{ int c = {"T" if mn == "bt/s" else "!T"};')
                emit_ins(d, a + 2, '    ')
                E(f'    if (c) goto L_{i.tgt:06x}; }}')
            elif mn == 'bra' and i.tgt in stops:
                emit_ins(d, a + 2); E(f'  r0 = {port.helper(i.tgt, a)}(r4, r5, r6, r7);'); E('  goto RET;')
            elif mn == 'bsr' and i.tgt in stops:
                emit_ins(d, a + 2); E(f'  r0 = {port.helper(i.tgt, a)}(r4, r5, r6, r7);')
            elif mn == 'bra':
                emit_ins(d, a + 2); E(f'  goto L_{i.tgt:06x};')
            elif mn == 'bsr':
                emit_ins(d, a + 2)
                rid = retids.setdefault(a + 4, len(retids) + 1)
                E(f'  RS[rsp++] = {rid}; goto L_{i.tgt:06x};')
            elif mn in ('jsr', 'jmp'):
                v = call_target(i, a)
                if v and v[0] == 'tab' or (v and v[0] == 'c' and v[1] in ins):
                    E(f'  tgt = r{i.n};') if v[0] == 'tab' else None
                    emit_ins(d, a + 2)
                    if v[0] == 'tab':
                        if mn == 'jsr':
                            rid = retids.setdefault(a + 4, len(retids) + 1); E(f'  RS[rsp++] = {rid};')
                        E('  switch (tgt) {')
                        for e in sorted(set(tabs[v[1]])): E(f'    case {e:#x}: goto L_{e:06x};')
                        E('    default: goto BAD;\n  }')
                    else:
                        if mn == 'jsr':
                            rid = retids.setdefault(a + 4, len(retids) + 1); E(f'  RS[rsp++] = {rid};')
                        E(f'  goto L_{v[1]:06x};')
                else:
                    emit_ins(d, a + 2)
                    emit_call(v, a, mn == 'jmp')
            elif mn == 'rts':
                emit_ins(d, a + 2); E('  goto RET;')
            else: raise ValueError(f'{a:08x}: {mn}')
            continue
        if mn in ('bt', 'bf'):
            E(f'  if ({"T" if mn == "bt" else "!T"}) goto L_{i.tgt:06x};'); continue
        emit_ins(i, a)
    body = out[body_start:]
    del out[body_start:]
    hdr = [f'void {name}(u32 obj{", u32 a1" if nargs > 1 else ""})', '{',      # nargs 2 (M7e player): r5 = second argument
           f'  u32 r0 = 0, r1 = 0, r2 = 0, r3 = 0, r4 = obj, r5 = {"a1" if nargs > 1 else "0"}, r6 = 0, r7 = 0, r8 = 0, r9 = 0, r10 = 0, r11 = 0, r12 = 0, r13 = 0, r14 = 0, r15;',
           f'  u32 macl = 0, tgt = 0; int T = 0; u32 stk[{stack_words}]; unsigned char RS[16]; int rsp = 0;',
           f'  r15 = (u32)&stk[{stack_words}];', f'  goto L_{entry:06x};']
    tail = ['RET:', '  if (rsp == 0) return;', '  switch (RS[--rsp]) {']
    for ra, rid in sorted(retids.items(), key=lambda x: x[1]): tail.append(f'    case {rid}: goto L_{ra:06x};')
    tail += ['  }', 'BAD:', '  return;', '}']
    # labels referenced but at addresses that were skipped (delay slots) are an error
    return '\n'.join(hdr + body + tail) + '\n', dict(insns=len(ins), funcs=[hex(x) for x in fes], returns=len(retids))

# ---- Wood Man port: address translation, data region

OBJ_WORD_FIELDS = (0x08, 0x0C, 0x10, 0x14, 0x18, 0x1C, 0x20, 0x28, 0x38, 0x3C, 0x4C)
def wm_field(off, size, a=None, words=OBJ_WORD_FIELDS):
    """Map an object field offset and access size to the PSX offset, adjusting for fields stored as words."""
    for w in words:
        if w <= off < w + 4 and size < 4:
            return w + (4 - (off - w) - size)
    return off

WM_DATA_LO, WM_DATA_HI = 0x2933B8, 0x2934E0
WM_STRUCTS = {'camera': (0x0602FEF0, 0xA8, 0x801D2914), 'player': (0x0602FF98, 0xA8, 0x8015E23C)}
WM_GLOBALS = {0x0602DA73: 0x80170574, 0x0602DA97: 0x801C337F, 0x0602DA98: 0x801B297C, 0x0602DAA7: 0x801B298B,
           0x0602DAA8: 0x801B298C, 0x0602DAAE: 0x801B2992, 0x0602DAAF: 0x801B2993, 0x0602DAB0: 0x801B2994,
           0x0602DAB1: 0x801B2995, 0x0602DABA: 0x801B299E, 0x0602DAC1: 0x801B29A5, 0x0602DAE9: 0x8016D2FD,
           0x0602E1B3: 0x8015A00F, 0x0603622E: 0x80158F5C, 0x0605F088: 0x801C73E8, 0x06073356: 0x801CF53C,
           0x06036230: 0x8016DC08}   # current weapon (without it the weapon bar stays on)
WM_DROP = set()                       # Saturn globals with no PSX counterpart (stores dropped); none left
WM_BITMASK = (0x00296C84, 8, 0x80139548)
# camera halfword fields, same offsets on both systems (globals_map.txt votes: +6 85/85, +8 65/67, +0x12 6/6, +0x14 123/125,
# +0x16 90/92, +0x18 14/14, +0x1A..+0x20 1-2 each, +0x22 62/62, +0x24 5/5, +0x26 23/23, +0x28 7/7; +6/+0x14/+0x16 also by gate code)
WM_CAMERA_HALF = {o: 0x801D2914 + o for o in (0x06, 0x08, 0x12, 0x14, 0x16, 0x18, 0x1A, 0x1C, 0x1E, 0x20, 0x22, 0x24, 0x26, 0x28)}

# Saturn -> PSX address blocks for lifted code (value / const_addr): (sat_lo, sat_hi, psx_lo, label)
PORT_BLOCKS = [(0x0602DA98, 0x0602DAC4, 0x801B297C, 'DA98 block'), (0x0602E108, 0x0602E1B4, 0x80159F64, 'chunk 8')]

class BossPort:
    """Saturn -> PSX translation for the SH-2 lifter. spec keys: data (lo, hi) = Saturn data region copied into the
    overlay as sat_data; globals {sat: psx} (byte globals, plus 0x0602DA98 as a word); blocks = extra PORT_BLOCKS
    entries; custom {sat helper: C source} = helpers with no PSX function, implemented in the generated C file.
    word_fields = object fields that are 32-bit words (sub-word accesses are byte-swapped), set per handler."""
    def __init__(self, spec):
        """Set up a boss port from its spec: data range, globals, blocks, custom helpers and the helper map."""
        self.spec = spec; self.lo, self.hi = spec['data']; self.globals = spec['globals']
        self.blocks = spec.get('blocks', []) + PORT_BLOCKS; self.custom = spec.get('custom', {})
        self.hm = load_helper_map()
        self.used_helpers = set(); self.used_custom = set(); self.word_fields = OBJ_WORD_FIELDS
    def helper(self, sat, a):
        """Return the C name of the PSX helper for a Saturn helper address; raise if it is not mapped."""
        if sat in self.custom: self.used_custom.add(sat); return f'h_{sat:08x}'
        if sat not in self.hm: raise ValueError(f'{a:08x}: helper {sat:08x} not mapped')
        self.used_helpers.add(sat); return f'h_{sat:08x}'
    def value(self, v, a):
        """Translate a Saturn constant into a C expression: data pointer, mapped address or plain number."""
        if not _addr_like(v): return f'{v:#x}'
        if self.lo <= v < self.hi: return f'((u32)sat_data + {v - self.lo:#x})'
        if v in self.hm or v in INLINE_HELPERS or v in self.custom or 0x00200000 <= v < 0x00280000: return f'{v:#x} /* code */'
        if v in WM_DROP: return f'{v:#x} /* dropped global, only used as a store base */'
        if WM_BITMASK[0] <= v < WM_BITMASK[0] + WM_BITMASK[1]: return f'{WM_BITMASK[2] + v - WM_BITMASK[0]:#x}'
        for nm, (b, n, p) in WM_STRUCTS.items():
            if b <= v < b + n: return f'{p + (v - b):#x} /* {nm} */'
        if v in self.globals: return f'{self.globals[v]:#x}'
        for lo, hi, p, nm in self.blocks:
            if lo <= v < hi: return f'{p + v - lo:#x} /* {nm} */'
        return f'{v:#x} /* UNTRANSLATED */'
    def const_addr(self, sat, size, kind, a):
        """C expression for a constant Saturn address used by a load or store; None for stores to dropped globals."""
        if sat in WM_DROP:
            if kind == 'st': return None
            raise ValueError(f'{a:08x}: load from dropped {sat:08x}')
        if self.lo <= sat < self.hi: return f'((u32)sat_data + {sat - self.lo:#x})'
        for nm, (b, n, p) in WM_STRUCTS.items():
            if b <= sat < b + n:
                off = sat - b
                if nm == 'camera':           # camera struct: halfword fields at the same offsets (02 §Fixed objects)
                    assert size == 2 and off in WM_CAMERA_HALF, f'{a:08x}: camera +{off:#x} size {size}'
                    return f'{p + off:#x}'
                return f'{p + wm_field(off, size):#x}'
        if size == 1 and sat in self.globals: return f'{self.globals[sat]:#x}'
        if size == 4 and sat == 0x0602DA98: return f'{self.globals[sat]:#x}'
        if WM_BITMASK[0] <= sat < WM_BITMASK[0] + WM_BITMASK[1] and size == 1: return f'{WM_BITMASK[2] + sat - WM_BITMASK[0]:#x}'
        if size == 1:
            for lo, hi, p, nm in self.blocks:
                if lo <= sat < hi: return f'{p + sat - lo:#x}'
        raise ValueError(f'{a:08x}: no PSX address for {sat:08x} size {size}')
    def cx_addr(self, B, sat, size, kind, a, expr, disp):
        """C expression for an indexed access base+index inside a mapped data region; raise if outside any."""
        if self.lo <= B < self.hi and self.lo <= sat < self.hi: return f'({expr} + ({disp}))'
        if size == 1 and any(lo <= B < hi and lo <= sat < hi for lo, hi, p, nm in self.blocks):
            return f'({expr} + ({disp}))'          # byte table in a block (e.g. chunk 8 [+0x27]); expr holds the PSX base
        raise ValueError(f'{a:08x}: indexed access outside data region {B:08x}/{sat:08x}')
    def field(self, off, size, a):
        """Map an object field offset and size to the PSX offset, unless the access is listed as raw."""
        if a in self.spec.get('raw_at', ()): return off    # not an object (e.g. a data record), no word-field rule
        return wm_field(off, size, words=self.word_fields)

WM_HALF_TABLES = [(0x29347A, 4)]                    # (addr, count) halfword tables read by the leaf
WM_CODE_TABLES = {0x2933DC: 4, 0x2933EC: 5, 0x293400: 8, 0x293420: 4, 0x293430: 4, 0x293440: 3,
               0x2934A0: 5, 0x2934B4: 3, 0x2934C0: 3, 0x2934CC: 5}
def _wood_state(rnd):
    """Random object state for the Wood Man test trials."""
    ph = rnd.randrange(4); st = {0: 0, 1: rnd.randrange(5), 2: rnd.randrange(8), 3: rnd.randrange(3)}[ph]
    return {1: ph, 2: st, 3: rnd.randrange(4), 6: 0x63, 7: 0, 0x54: rnd.randrange(5)}
def _leaf_state(rnd):
    """Random object state for the leaf-boss test trials."""
    ph = rnd.randrange(5); st = {0: 0, 1: rnd.randrange(3), 2: rnd.randrange(3), 3: rnd.randrange(3), 4: rnd.randrange(5)}[ph]
    return {1: ph, 2: st, 3: rnd.randrange(4), 6: 0x64, 7: rnd.randrange(4), 0x53: rnd.randrange(4), 0x32: rnd.randrange(15)}
def _wood_cam(rnd):
    """Random camera settings for the Wood Man test trials."""
    cx = rnd.choice([0x1200, 0x1210, 0x1100, rnd.randrange(0x1100, 0x1300)])
    return [(6, cx), (0x14, rnd.choice([0x1200, cx])), (0x16, 0x400)]
WOOD_TRIALS = {'wood': dict(fn='wood_man', entry=0x258F00, pool='P2', layout='wood', state=_wood_state, children=[0x63, 0x64, 0x39],
                            player_x=(0x1180, 0x1400), cam=_wood_cam),
               'leaf': dict(fn='wood_leaf', entry=0x259B7C, pool='P2', layout='leaf', state=_leaf_state, children=[0x63, 0x64, 0x39],
                            player_x=(0x1180, 0x1400), cam=_wood_cam)}
WOOD_SPEC = dict(name='wood', data=(WM_DATA_LO, WM_DATA_HI), globals=WM_GLOBALS, code_tables=WM_CODE_TABLES, trials=WOOD_TRIALS,
                 half_tables=WM_HALF_TABLES, cfile='m2_wood.c',
                 handlers=[('wood_man', 0x258F00, 0x63, [k for k in WM_CODE_TABLES if k < 0x29344C], OBJ_WORD_FIELDS),
                           ('wood_leaf', 0x259B7C, 0x64, [k for k in WM_CODE_TABLES if k >= 0x29344C], OBJ_WORD_FIELDS)])

# ---- M4: Cut Man (P2 type 0x62, variants 0 boss / 1 / 2) and the Saturn-only P5 type 0x34 of STAGE09
CUT_DATA = (0x29331C, 0x2933B8)                 # Saturn data used by Cut Man (byte data + 7 code-pointer tables)
CUT_CODE_TABLES = {0x293330: 3, 0x29333C: 4, 0x29334C: 6, 0x293364: 7, 0x293380: 5, 0x293394: 5, 0x2933A8: 4}
CUT_GLOBALS = {**WM_GLOBALS, 0x0602DAEB: 0x8016D2FF, 0x0602E1B2: 0x8015A00E}
CUT_BLOCKS = [(0x0602DA84, 0x0602DA98, 0x801C336C, 'DA84 block'),            # 02 §Global map (stage, phase, ...)
              (0x0602DAF0, 0x0602DAFC, 0x8015D224, 'DAF0 block (fade)'),     # same struct: fade task 0x0600E298 / 0x80109CB8
              (0x06035EE0, 0x060361E1, 0x801CF540, 'P5 pool (+ end pointer)')]  # 32 x 0x18 (02 §Pools)
CUT_BRIGHT_C = r"""
/* Saturn 0x06010B50(level, mask): color offset on the channels in mask (1 = red, 2 = green, 4 = blue). The PSX kept
   only the all-channel version (0x06010A24 = 0x8010BB88 -> 0x8010BBE4: brightness bytes 0x801B299B/C/D = R/G/B of the
   textured-primitive color, 0x80 = neutral, level a -> 0x80 + 4(a - 1) for a > 0, 0x80 + 4a for a < 0, dirty flag
   0x8016CA90) and emptied this one (0x8010BC40 = jr ra). Same level law, on the masked channels; the others neutral. */
__attribute__((noinline, noipa)) u32 h_06010b50(u32 level, u32 mask, u32 c, u32 d)
{
  int a = (s8)level; u8 v = a == 0 ? 0x80 : a > 0 ? 0x80 + 4 * (a - 1) : 0x80 + 4 * a;
  *(volatile u8 *)0x801B299B = (mask & 1) ? v : 0x80;
  *(volatile u8 *)0x801B299C = (mask & 2) ? v : 0x80;
  *(volatile u8 *)0x801B299D = (mask & 4) ? v : 0x80;
  *(volatile u8 *)0x8016CA90 = 1;
  return 0;
}
"""
def _cut_state(rnd):
    """Random object state for the Cut Man test trials."""
    v = rnd.choice([0, 0, 0, 1, 1, 2])
    if v == 0:
        ph = rnd.randrange(4); st = rnd.randrange((4, 6, 5, 5)[ph]); sub = rnd.randrange(7 if (ph, st) == (1, 3) else 4)
    elif v == 1: ph, st, sub = rnd.randrange(4), rnd.randrange(4), rnd.randrange(4)
    else: ph, st, sub = rnd.randrange(256), rnd.randrange(4), rnd.randrange(4)
    return {1: ph, 2: st, 3: sub, 6: 0x62, 7: v}
def _cut_cam(rnd):
    """Random camera settings for the Cut Man test trials."""
    cx = rnd.choice([0xD00, 0x700, 0x600, rnd.randrange(0x600, 0xE00)])
    return [(6, cx), (8, rnd.choice([0x400, 0x500])), (0x14, rnd.choice([0xD00, cx])), (0x16, 0x400)]
def _alarm_state(rnd):
    """Random object state for the alarm-object test trials."""
    return {1: rnd.randrange(2), 6: 0x34, 7: 0, 0x14: rnd.randrange(4), 0x15: rnd.randrange(10), 0x16: rnd.randrange(2)}
def _alarm_cam(rnd):
    """Random camera settings for the alarm-object test trials."""
    return [(6, rnd.choice([0x8B0, 0xD00, rnd.randrange(0x600, 0xE00)])), (8, rnd.choice([0xA00, 0x400, rnd.randrange(0x400, 0xB00)]))]
CUT_WORD_FIELDS = OBJ_WORD_FIELDS + (0x54,)     # Cut Man <-> his variant-1 child (Rolling Cutter?) pointer at +0x54 (0x258E90 / 0x258E92)
CUT_TRIALS = {'cut': dict(fn='cut_man', entry=0x257E60, pool='P2', layout='cut', state=_cut_state, children=[0x62, 0x62, 0x39],
                          player_x=(0x600, 0xE00), cam=_cut_cam, ptr_fields=(0x4C, 0x54), child_ptr_fields=(0x54,)),
              'alarm': dict(fn='p5_alarm', entry=0x2083E0, pool='P5', layout='p5', state=_alarm_state, children=[0x62, 0x39],
                            player_x=(0x600, 0xE00), cam=_alarm_cam)}
CUT_SPEC = dict(name='cut', data=CUT_DATA, globals=CUT_GLOBALS, code_tables=CUT_CODE_TABLES, half_tables=[], cfile='m4_cut.c',
                blocks=CUT_BLOCKS, custom={0x06010B50: CUT_BRIGHT_C}, custom_arity={0x06010B50: 2}, trials=CUT_TRIALS,
                glob_bytes=[(0x0602DA84, 0x14, 0x801C336C), (0x0602DAF0, 6, 0x8015D224)],
                handlers=[('cut_man', 0x257E60, 0x62, list(CUT_CODE_TABLES), CUT_WORD_FIELDS),
                          ('p5_alarm', 0x2083E0, 0x34, [], (0x08, 0x0C, 0x10))])

def wm_data_bytes(sat, spec=None):
    """Return the Saturn data region of a boss spec with its code and half-word tables byte-swapped for the PSX."""
    spec = spec or WOOD_SPEC; lo, hi = spec['data']
    d = bytearray(sat.p2[lo - sat.BASE2:hi - sat.BASE2])
    for t, n in spec['code_tables'].items():
        for k in range(n):
            o = t - lo + 4 * k; d[o:o + 4] = d[o:o + 4][::-1]
    for t, n in spec.get('half_tables', []):
        for k in range(n):
            o = t - lo + 2 * k; d[o:o + 2] = d[o:o + 2][::-1]
    return bytes(d)

def wm_c_file(sat, port, bodies):
    """Generate the C source for a lifted boss: helper declarations, converted data table and function bodies."""
    hm = port.hm; lo, hi = port.spec['data']
    out = ['/* Generated by mm8tool (SH-2 lifter) from Saturn 2NDREAD.PRG - do not edit. */',
           'typedef signed char s8; typedef unsigned char u8; typedef short s16; typedef unsigned short u16;',
           'typedef int s32; typedef unsigned int u32;']
    for h in sorted(port.used_helpers): out.append(f'extern u32 h_{h:08x}(u32, u32, u32, u32);   /* PSX {hm[h]:#010x} */')
    for h in sorted(port.used_custom): out.append(port.custom[h].strip())
    d = wm_data_bytes(sat, port.spec)
    out.append(f'const u8 sat_data[{len(d)}] __attribute__((aligned(4))) = {{  /* Saturn {lo:#x}-{hi - 1:#x}, tables converted */')
    for k in range(0, len(d), 16): out.append('  ' + ', '.join(f'{b:#04x}' for b in d[k:k + 16]) + ',')
    out.append('};')
    return '\n'.join(out) + '\n\n' + '\n'.join(bodies)
M2_MAGIC = b'MM8R-M2\0'

def boss_lift(spec):
    """Lift every handler of a port spec to C. Returns (C source, BossPort with used_helpers)."""
    sat = Sat(); code = Code([(sat.BASE2, sat.p2), (sat.BASE1, sat.p1)])
    port = BossPort(spec); bodies = []
    for name, entry, typ, tabkeys, words in spec['handlers']:
        port.word_fields = words
        src, _ = lift(code, name, entry, {k: spec['code_tables'][k] for k in tabkeys}, port); bodies.append(src)
    port.word_fields = OBJ_WORD_FIELDS
    return wm_c_file(sat, port, bodies), port

def boss_compile(spec, base, workdir=None):
    """Lift a boss spec to C, compile and link it at base, and check for illegal instructions; return (image, symbols, port, source path)."""
    import tempfile
    wd = workdir or tempfile.mkdtemp(prefix='mm8' + spec['name'] + '_')
    csrc, port = boss_lift(spec)
    path = os.path.join(wd, spec['cfile']); open(path, 'w').write(csrc)
    syms = helper_symbols(); syms.update({f'h_{h:08x}': a for h, a in spec.get('helper_addr', {}).items()})
    data, sy = compile_c([path], base, syms, workdir=wd)
    probs = check_r3000(data, base, sy['sat_data'])
    assert not probs, probs[:5]
    return data, sy, port, path

def wm_compile(base, workdir=None):
    """Compile the Wood Man port at base."""
    return boss_compile(WOOD_SPEC, base, workdir)

def relocate_enemy_table(ovl, stage, extra):
    """Append a 153-entry copy of the overlay's P2/P3 table (16-byte aligned): P2 0x00-0x61, then `extra` = handlers
    for types 0x62-0x64 (None = the overlay's stub), then the 52 P3 entries; repoint the two lui/addiu pairs.
    Returns (bytearray, new table address, stub)."""
    base, (tab, lui2, lui3) = Psx.OVL_BASE, PSX_TABLE[stage]
    img = Img(ovl, base)
    old = [img.u32(tab + 4 * k) for k in range(150)]
    stub = collections.Counter(old[:PSX_P2_LEN]).most_common(1)[0][0]
    end = base + len(ovl); new_tab = (end + 0xF) & ~0xF
    entries = old[:PSX_P2_LEN] + [stub if e is None else e for e in extra] + old[PSX_P2_LEN:]
    out = bytearray(ovl) + bytes(new_tab - end) + struct.pack('<153I', *entries)
    for lui_at, target in ((lui2, new_tab), (lui3, new_tab + 101 * 4)):
        o = lui_at - base
        hi_w, lo_w = struct.unpack('<2I', out[o:o + 8])
        out[o:o + 8] = struct.pack('<2I', *patch_lui_addiu(lo_w, hi_w, target))
    return out, new_tab, stub

def build_m2_overlay(ovl, workdir=None, n_vfiles=0):
    """STAGE08.BIN + 153-entry P2/P3 table (0x63 = Wood Man, 0x64 = leaf, 0x62 = stub) + marker + lifted code + data,
    then n_vfiles zeroed 'virtual' file-table entries for music 0x46, 0x47, ... at an address E with
    (E - PSX_FILETAB) % 12 == 0 (see patch_music_hook): info['vf0'] = (E - PSX_FILETAB) / 12 - 0x46, info['vf_off'] =
    their offset in the returned bytearray (the caller fills them in once the LBAs are known)."""
    base = Psx.OVL_BASE
    new_tab = (base + len(ovl) + 0xF) & ~0xF
    magic = new_tab + 153 * 4
    code_base = (magic + len(M2_MAGIC) + 0xF) & ~0xF
    data, sy, port, path = wm_compile(code_base, workdir)
    out, tab, stub = relocate_enemy_table(ovl, 'STAGE08', [None, sy['wood_man'], sy['wood_leaf']])
    assert tab == new_tab
    out += M2_MAGIC + bytes(code_base - (magic + len(M2_MAGIC))) + data
    while len(out) % 4: out.append(0)
    vf0 = vf_off = None
    if n_vfiles:
        while (base + len(out) - PSX_FILETAB) % 12: out += bytes(4)
        vf_off = len(out); vf0 = (base + vf_off - PSX_FILETAB) // 12 - PSX_BGM_FIRST_NEW
        assert 0 <= vf0 <= 0xFFFF
        out += bytes(12 * n_vfiles)
    end2 = base + len(out)
    assert end2 <= 0x801F8000, f'overlay ends at {end2:#x}'
    return out, dict(table=new_tab, code=code_base, wood_man=sy['wood_man'], wood_leaf=sy['wood_leaf'], sat_data=sy['sat_data'],
                     code_bytes=len(data), end=end2, stub=stub, csrc=path, helpers=len(port.used_helpers), vf0=vf0, vf_off=vf_off)

def place_file(disc, lba, data):
    """Write a new file into the free sectors at `lba` (must be empty); returns the sector count."""
    nsec = (len(data) + 2047) // 2048
    assert disc.free[0] <= lba and lba + nsec <= disc.free[1]
    assert disc.read(lba, nsec * 2048) == bytes(nsec * 2048), 'free area not empty'
    disc.write(lba, 0, data + bytes(nsec * 2048 - len(data)))
    return nsec

def place_overlay(disc, idx, new, iso_path, lba):
    """Write a grown overlay into the free sectors at `lba`, repoint file-table entry `idx` and the ISO record."""
    nsec = place_file(disc, lba, new)
    disc.set_file_entry(idx, lba, len(new))
    rl, ro, ext, sz = disc.iso_record(iso_path)
    disc.write(rl, ro + 2, struct.pack('<I', lba) + struct.pack('>I', lba) + struct.pack('<I', len(new)) + struct.pack('>I', len(new)))
    return nsec

def place_moved_file(disc, idx, data, iso_path, lba):
    """Write a grown file (overlay or PAC) into the free sectors at `lba`, repoint file-table entry `idx` and its
    ISO record (the game reads files only through the EXE file table; the ISO record is kept consistent)."""
    nsec = place_file(disc, lba, data)
    disc.set_file_entry(idx, lba, len(data))
    rl, ro, ext, sz = disc.iso_record(iso_path)
    disc.write(rl, ro + 2, struct.pack('<I', lba) + struct.pack('>I', lba) + struct.pack('<I', len(data)) + struct.pack('>I', len(data)))
    return nsec

# ----------------------------------------------------------------- M4: Cut Man in STAGE09
# Map (02 §PSX data compared, STAGE09): grid row 4 cols 5-7 / 0xC-0xE zeroed on PSX; screens 0x18-0x1C deleted; screen
# 0x15 (row 5 col 6, under the hidden room) edited by the PSX (ceiling closed); screen 0x10 kept (also at row 5 col 5).
M4_GRID_CELLS = {(0, 4, 5): 0x10, (0, 4, 6): 0x18, (0, 4, 7): 0x19, (0, 4, 0xC): 0x1A, (0, 4, 0xD): 0x1B, (0, 4, 0xE): 0x1C}
M4_NEW_SCREENS = list(range(0x18, 0x1D))
M4_REPLACED_SCREENS = [0x15]
M4_TILE_FIRST = 0x4A6            # PSX STAGE09 0x103 slots 0x4A6-0x4AF blank and unused; the chunk (0x4B0 tiles) grows after
# Placements (PSX byte layout): bolt 38's floor record removed (Cut Man drops it, 0x258E9E); the five Saturn-only records:
# Cut Man, three P5 0x34 (red alarm flash + siren, ported: p5_alarm) and the P5 0x11 camera trigger v0x0B (bounds 0x7B/0x4A)
# (read from the discs by position: PSX STAGE09 record 58 = bolt 38; Saturn STAGE09 records 59, 69, 70, 71, 72)
M4_BOLT38_IDX, M4_SAT_IDX, M4_FP = 58, (59, 69, 70, 71, 72), '6f6288ec00d4'
def m4_bolt38():
    """Return the PSX stage 9 placement record replaced by the port."""
    return place_rec('psx', 'STAGE09', M4_BOLT38_IDX)
def m4_records():
    """Return the Saturn stage 9 placement records to port."""
    return [place_rec('sat', 'STAGE09', i) for i in M4_SAT_IDX]
PSX_STAGE09_FILE = 18
PSX_STAGE09_PAC_FILE = 131
M4_MAGIC = b'MM8R-M4\0'
PSX_P5_LUI = {'STAGE09': 0x801D8340}       # lui s1,0x8015 / addiu s1,s1,0x39C: the overlay's P5 loop -> EXE table

def m4_placements(chunk):
    """Chunk 0x0A of STAGE09 with bolt 38's floor record removed and the Saturn records inserted before the terminator."""
    recs = [chunk[i:i + 8] for i in range(0, placement_terminator(chunk), 8)]
    bolt, new = m4_bolt38(), m4_records()
    assert fp(bolt + b''.join(new)) == M4_FP, 'unexpected STAGE09 placement records'
    assert recs.count(bolt) == 1
    recs.remove(bolt)
    out = b''.join(recs + new) + bytes([0, 0, 0, 0xFF]) + bytes(4)
    assert len(out) <= len(chunk)
    return out + bytes(len(chunk) - len(out))

def restore_stage09():
    """STAGE09.PAC entries with Cut Man's hidden room and arena (map, sprite set 0xA9-0xAA, 0x102 tiles 0x500-0x67F,
    palettes 0x30-0x32 / 0x5B / 0x61) and placements restored; grids merged. Text: unchanged (the PSX kept talks 31-35)."""
    new, info = restore_stage_map('STAGE09', M4_GRID_CELLS, M4_NEW_SCREENS, M4_REPLACED_SCREENS, M4_TILE_FIRST)
    spr, sinfo = restore_stage_sprites('STAGE09'); new.update(spr); info.update(sinfo)
    assert pac_chunks('sat', 'STAGE09')[0x12] == pac_chunks('psx', 'STAGE09')[0x12]
    ents = [(t, new.get(t, b)) for t, b in pac_entries(os.path.join(PSX_FILES, 'STDATA', 'STAGE09.PAC'))]
    ents = [(t, m4_placements(b) if t == 0xA else b) for t, b in ents]
    return pac_merge_grids(ents), info

def patch_m4a(disc, lba):
    """Rebuild STAGE09.PAC (restore_stage09) and move it to the free sectors at `lba` (it grows by ~10 sectors and its
    neighbor STAGE09 file follows directly): file-table entry 131 + ISO record repointed. Returns info."""
    ext, sz, _ = pac_locate(disc, 'STDATA/STAGE09.PAC')
    assert disc.read(ext, sz) == _file(os.path.join(PSX_FILES, 'STDATA', 'STAGE09.PAC')), 'STAGE09.PAC already patched?'
    assert disc.file_entry(PSX_STAGE09_PAC_FILE)[:2] == (ext, sz)
    ents, info = restore_stage09()
    pac = pac_build(ents)
    info.update(pac09_lba=lba, pac09_size=len(pac), pac09_sectors=place_moved_file(disc, PSX_STAGE09_PAC_FILE, pac, 'STDATA/STAGE09.PAC', lba))
    return info

# ----------------------------------------------------------------- M5: floor bolt 19
# The PSX placed bolt 19 on a floor of Sword Man's stage (STAGE05 and STAGE05B share the same chunk 0x0A); on the
# Saturn it is Wood Man's drop (0x259B56). Removing the record the same way as bolt 38 (M4a) leaves Wood Man as its
# only source. Both PACs keep their size and LBA: the chunk is patched in place.
M5_BOLT19_IDX, M5_FP = 12, 'd65cff91fc59'           # PSX STAGE05 record 12 = P3 0x25 variant 19 (read from the disc)
def m5_bolt19():
    """Return the PSX stage 5 placement record replaced by the port, checking its fingerprint."""
    r = place_rec('psx', 'STAGE05', M5_BOLT19_IDX); assert fp(r) == M5_FP, 'unexpected STAGE05 record 12'; return r

# ---- Credits hint (Phase 3 item 11): the Saturn's last credits page adds "BONUS MODE (L+R+START BUTTON)" under "AND
# CAPCOM ALL STAFF". ENDING.PAC (same chunk 5 on both discs) holds the line as frame 0xC7 of the credits text sets
# 0xA3-0xA6 (one frame table; 26 pieces of the 16 x 16 credits font, 4 bytes each: glyph, palette bits, x, y); the Saturn's
# page builder 0x2750F0 spawns it as a second P4 0x3A text object at (0xC0, 0x88) when the page's text frame is 0x91,
# the PSX's builder doesn't. The PSX port changes data only: frame 0x91 (only used by that page; its object stands at
# (0xBC, 0x60)) gets the 0xC7 pieces appended, moved by (+4, +0x28), with "1" (glyph 40) after L and R (the port's
# L1 + R1 + Start) and the rest of the line moved right to make room. The new piece list goes to the end of chunk 5
# (still inside the chunk's sectors, so ENDING.PAC keeps its size and LBA; the chunk-5 buffer 0x80078000 takes
# STAGE0D's 135,884 bytes).
M8C_SET, M8C_PAGE_FRAME, M8C_HINT_FRAME = 0xA6, 0x91, 0xC7
M8C_PAGE_FP, M8C_HINT_FP = '60f8d90e831a', '11fd30bbff8a'
M8C_HINT_DX, M8C_HINT_DY = 0xC0 - 0xBC, 0x88 - 0x60
M8C_GLYPH_ONE, M8C_GLYPH_L, M8C_GLYPH_R = 40, 11, 18

def m8c_hint_pieces(pcs):
    """The hint frame's pieces [(glyph, pal, x, y)] -> the PSX wording: "1" after the first L and the first R of the
    second line (L+R -> L1+R1; START keeps its R). The second line grows by two glyphs, so it starts 16 px further left
    and ends where the Saturn's ends (any further right runs into the page's frame)."""
    line2 = [p for p in pcs if p[3]]
    x0 = -8 * 2
    out, shift, todo = [], x0, [M8C_GLYPH_L, M8C_GLYPH_R]
    for g, pal, x, y in pcs:
        if not y: out.append((g, pal, x, y)); continue
        out.append((g, pal, x + shift, y))
        if todo and g == todo[0]:
            todo.pop(0); shift += 8; out.append((M8C_GLYPH_ONE, pal, x + shift, y))
    assert not todo and len(out) == len(pcs) + 2 and max(p[2] for p in out if p[3]) == max(p[2] for p in line2)
    return out

def m8c_ending_pac(pac):
    """ENDING.PAC bytes (PSX) -> the same file with the credits hint on the last page (above)."""
    ent = [(t, b) for t, o, b in unpac_bytes(pac)]
    d = dict(ent)
    c5 = bytearray(d[5]); fo = struct.unpack_from('<I', d[6], 4 * M8C_SET)[0]
    s8 = lambda v: v - 256 if v > 127 else v
    def frame(f):
        cnt, po = struct.unpack_from('<HH', c5, fo + 4 * f)
        raw = bytes(c5[fo + po:fo + po + 4 * cnt])
        return raw, [(raw[k], raw[k + 1], s8(raw[k + 2]), s8(raw[k + 3])) for k in range(0, len(raw), 4)]
    page_raw, page = frame(M8C_PAGE_FRAME); hint_raw, hint = frame(M8C_HINT_FRAME)
    assert fp(page_raw) == M8C_PAGE_FP and fp(hint_raw) == M8C_HINT_FP, 'unexpected ENDING.PAC credits frames'
    new = page + [(g, p, x + M8C_HINT_DX, y + M8C_HINT_DY) for g, p, x, y in m8c_hint_pieces(hint)]
    assert all(-128 <= x < 128 and -128 <= y < 128 for g, p, x, y in new)
    while len(c5) % 4: c5.append(0)
    at = len(c5)
    c5 += b''.join(bytes([g, p, x & 0xFF, y & 0xFF]) for g, p, x, y in new)
    assert at - fo < 0x10000
    struct.pack_into('<HH', c5, fo + 4 * M8C_PAGE_FRAME, len(new), at - fo)
    out = pac_build([(t, bytes(c5) if t == 5 else b) for t, b in ent])
    assert len(out) == len(pac), 'ENDING.PAC would grow'
    return out

def patch_m8_credits(disc):
    """Credits hint on the PSX's last credits page: ENDING.PAC rewritten in place. Returns info."""
    ext, sz, chunks = pac_locate(disc, 'STDATA/ENDING.PAC')
    old = disc.read(ext, sz)
    assert old == _file(os.path.join(PSX_FILES, 'STDATA', 'ENDING.PAC')), 'ENDING.PAC already patched?'
    new = m8c_ending_pac(old)
    disc.write(ext, 0, new)
    return dict(ending_lba=ext, ending_size=sz)

# ---- README item 4 (Phase 3): the boss-intro name ("FROST MAN") as on the Saturn. The name is drawn with the big italic
# font of SELECT.PAC on both systems: glyph tiles 0x1A0-0x1BE of chunk 0x102, one sprite frame per letter A-Z (chunk 5,
# from offset M8N_FRAMES_AT), palette 15 of chunk 9. Two differences, both ported:
#  - colors: entries 1-8 of palette 15 (the font's light-to-dark ramp, outline and shadow) are orange-gold on the
#    Saturn and pink-white on the PSX; entries 0 and 9-15 are 0 on both, and the other 127 palettes are the same.
#    The Saturn's 15-bit colors are written into palette 15, keeping each PSX entry's bit 15 (STP; 0 in every entry).
#  - letters: the Saturn's glyphs are bolder, with a heavy outline and two-tile M, Q and W; it has only the letters the
#    eight names use (the other slots hold a crossed filler, the only pixels in color 9) where the PSX has a redrawn
#    thin A-Z. The Saturn's 31 tiles (the only tiles of the chunk that differ after gfx_sat_to_psx) and its letter
#    frames (chunk 5 after front_pac_sat_to_psx differs only from M8N_FRAMES_AT on, 8 bytes longer: the 2-piece
#    M, Q, W) replace the PSX's. Chunks 6-8 stay the PSX's (chunk 7's one differing word is not one of the font's sets).
# Every chunk keeps its sector count, so SELECT.PAC keeps its size and LBA.
M8N_PAL, M8N_TILES, M8N_FRAMES_AT = 15, range(0x1A0, 0x1BF), 0x53E0
M8N_SAT_FP, M8N_PSX_FP, M8N_FRAME_DIFF_FP = 'ccbd688d2917', 'ee28ea1158e3', '25307111fb0d'

def m8n_palette():
    """(Saturn, PSX) palette M8N_PAL of SELECT.PAC chunk 9, 16 entries each, read from the discs."""
    s = pac_chunks('sat', 'SELECT')[9][32 * M8N_PAL:32 * M8N_PAL + 32]
    p = pac_chunks('psx', 'SELECT')[9][32 * M8N_PAL:32 * M8N_PAL + 32]
    return list(struct.unpack('>16H', s)), list(struct.unpack('<16H', p))

def m8n_select_pac(pac):
    """SELECT.PAC bytes (PSX) -> the same file with the Saturn's boss-name colors, glyphs and letter frames (above)."""
    sp, pp = m8n_palette()
    assert fp(sp) == M8N_SAT_FP and fp(pp) == M8N_PSX_FP, 'unexpected SELECT.PAC palette 15'
    ent = [(t, b) for t, o, b in unpac_bytes(pac)]
    d = dict(ent); sat = pac_chunks('sat', 'SELECT')
    c9 = bytearray(d[9])
    assert c9[32 * M8N_PAL:32 * M8N_PAL + 32] == struct.pack('<16H', *pp)
    struct.pack_into('<16H', c9, 32 * M8N_PAL, *[(s & 0x7FFF) | (p & 0x8000) for s, p in zip(sp, pp)])
    c102 = gfx_sat_to_psx(sat[0x102], False)
    assert len(c102) == len(d[0x102]) and [t for t in range(len(c102) // 128) if psx_tile(c102, t) != psx_tile(d[0x102], t)] == list(M8N_TILES), 'SELECT.PAC font tiles'
    c5 = front_pac_sat_to_psx(5, sat[5])
    diff = [i for i in range(0, len(d[5]), 4) if c5[i:i + 4] != d[5][i:i + 4]]
    assert fp(diff) == M8N_FRAME_DIFF_FP and diff[0] == M8N_FRAMES_AT and len(c5) == len(d[5]) + 8, 'SELECT.PAC letter frames'
    assert (len(c5) + 0x7FF) // 0x800 == (len(d[5]) + 0x7FF) // 0x800
    rep = {9: bytes(c9), 0x102: c102, 5: c5}
    out = pac_build([(t, rep.get(t, b)) for t, b in ent])
    assert len(out) == len(pac), 'SELECT.PAC would change size'
    return out

def patch_m8_name_color(disc):
    """Boss-intro name as on the Saturn (colors, glyphs, letter frames): SELECT.PAC rewritten in place. Returns info."""
    ext, sz, chunks = pac_locate(disc, 'STDATA/SELECT.PAC')
    old = disc.read(ext, sz)
    assert old == _file(os.path.join(PSX_FILES, 'STDATA', 'SELECT.PAC')), 'SELECT.PAC already patched?'
    disc.write(ext, 0, m8n_select_pac(old))
    return dict(select_lba=ext, select_size=sz)

# ---- Proto Man's whistle (sound 0x198): one sample (a 4x upsample of the Saturn's 11,025-Hz whistle, so 1x = as
# recorded) in two banks: PBGM3E (Wily 4's scene) plays it at 1x (tone key = center), PBGM35 (BLS00; the voice test and
# whatever else loads music 0x35) gives its tone a center 4 semitones under its key, so it plays 4 semitones high and
# a second short. The Saturn plays it at 1x everywhere. PBGM35 is rewritten in place: the tone's center = its key.
M8W_PAC, M8W_SOUND = 'SOUND/PBGM35.PAC', 0x198
M8W_ENTRY_FP, M8W_TONE_FP = 'e229754f5b72', '081fb96f4789'    # sound 0x198's ID entry, its 32-byte tone

def m8w_pbgm35(pac):
    """PBGM35.PAC with the whistle's tone center set to its key (same size; only that byte changes)."""
    n = struct.unpack('<I', pac[:4])[0]; off = 0x800; ch = {}
    for i in range(n):
        ty, s = struct.unpack('<II', pac[8 + 8 * i:16 + 8 * i]); ch[ty] = (off, s); off += (s + 0x7FF) & ~0x7FF
    io, isz = ch[5]; ho, hsz = ch[4]
    e = pac[io + 4 * M8W_SOUND:io + 4 * M8W_SOUND + 4]
    assert fp(bytes(e)) == M8W_ENTRY_FP, 'unexpected PBGM35 sound entry'
    prog, tone = e[1] & 0x7F, e[2] >> 4
    hdr = pac[ho:ho + hsz]; assert hdr[:4] == b'pBAV'
    blk = sum(1 for i in range(prog) if hdr[0x20 + 16 * i] > 0)    # libsnd counts only programs with tones
    to = ho + 0x820 + 512 * blk + 32 * tone
    assert fp(bytes(pac[to:to + 32])) == M8W_TONE_FP, 'unexpected PBGM35 whistle tone'
    out = bytearray(pac); out[to + 4] = pac[to + 6]               # center = min key
    return bytes(out)

def patch_m8_whistle(disc):
    """Proto Man's whistle at 1x in PBGM35 (in place). Returns info."""
    ext, sz, _ = pac_locate(disc, M8W_PAC)
    old = disc.read(ext, sz)
    assert old == _file(os.path.join(PSX_FILES, *M8W_PAC.split('/'))), 'PBGM35.PAC already patched?'
    disc.write(ext, 0, m8w_pbgm35(old))
    return dict(whistle_lba=ext, whistle_size=sz)

# ---- Wily Appear (music 0x3D and 0x3F; 0x80125C14 picks one by a story byte): PBGM3D and PBGM3F hold the same song
# and the same music programs, but VAG 1, which only music programs use (SEQ channels 2-5), is the instrument sample in
# PBGM3D and in PBGM3F a copy of one of its own sound-effect samples, so four parts of the song play a sound effect from
# their first note on. The Saturn's two banks (WILY1 / WILY2B) are identical in the song and every music voice.
# PBGM3F is rewritten in place with PBGM3D's VAG 1 (read from the disc); its sound effects and ID table are unchanged.
WAP_PAC, WAP_SRC = 'SOUND/PBGM3F.PAC', 'SOUND/PBGM3D.PAC'
WAP_SEQ_FP, WAP_VAG_FP = '2963ca6f145c', '9a06dfa059d2'      # the shared song, PBGM3D's VAG 1

def wap_pbgm3f(pac, src):
    """PBGM3F.PAC with VAG 1 = PBGM3D's VAG 1 (same file size, zero padded). pac / src = the disc's PBGM3F / PBGM3D."""
    ch = [(t, b) for t, o, b in unpac_bytes(pac)]
    c = dict(ch); s = {t: b for t, o, b in unpac_bytes(src)}
    assert c[1] == s[1] and fp(bytes(c[1])) == WAP_SEQ_FP, 'unexpected Wily Appear song'
    v, w = vab_split(c[4], c[0x201]), vab_split(s[4], s[0x201])
    assert fp(bytes(w['vags'][0])) == WAP_VAG_FP and v['vags'][0] in v['vags'][1:], 'unexpected Wily Appear samples'
    for x in (v, w):                                     # VAG 1 is used by music programs only (program 16 = sounds)
        users = {p for p in range(len(x['tones'])) for t in range(x['progs'][p][0])
                 if struct.unpack_from('<H', x['tones'][p][t], 0x16)[0] == 1}
        assert users and max(users) < 16, 'VAG 1 used by a sound effect'
    assert all(v['progs'][p] == w['progs'][p] and v['tones'][p] == w['tones'][p] for p in range(16)), 'music programs differ'
    v['vags'][0] = w['vags'][0]
    h, b = vab_join(v)
    new = pac_build([(t, h if t == 4 else b if t == 0x201 else d) for t, d in ch])
    assert len(new) <= len(pac)
    return new + bytes(len(pac) - len(new))

def patch_wily_appear(disc):
    """Wily Appear's music 0x3F with PBGM3D's instrument sample (PBGM3F in place). Returns info."""
    ext, sz, _ = pac_locate(disc, WAP_PAC); se, ssz, _ = pac_locate(disc, WAP_SRC)
    old = disc.read(ext, sz)
    assert old == _file(os.path.join(PSX_FILES, *WAP_PAC.split('/'))), 'PBGM3F.PAC already patched?'
    disc.write(ext, 0, wap_pbgm3f(old, disc.read(se, ssz)))
    return dict(wap_lba=ext, wap_size=sz)

# ---- README item 5 (Phase 3): the HUD's Mega Man head icon at the Saturn's position. The life-bar panel is drawn from a
# list of 8-byte sprite records (u16 x, u16 y, then tile and palette bytes; terminator byte 7 = 0xFF): PSX EXE
# 0x80136DB0 (drawn by 0x800FADD8 from the life-bar code 0x800FA6AC), Saturn 1STREAD 0x0602B284 (drawn by the HUD
# 0x06011280). Both hold the same nine pieces: the frame pieces at the same positions, the head icon at y 0x53 (first
# on the PSX, last on the Saturn), its x one pixel further left on the PSX. The lives digit is a separate sprite: x set by
# `ori v0, zero, x` at PSX 0x800FA7D8 and by `mov #x, r3` at Saturn 0x060113BA (y 0x53 on both), one pixel further right
# on the PSX. So on the Saturn the head and the digit sit a pixel closer together. The port takes both x values from
# the Saturn disc: the head record's x and the digit's immediate.
M8H_PSX_LIST, M8H_SAT_LIST, M8H_PSX_HEAD, M8H_SAT_HEAD = 0x80136DB0, 0x0602B284, 0, 7    # list addresses, head record
M8H_PSX_FP, M8H_SAT_FP = '1d9882304234', 'bb04e6119ed1'                                    # the 9-record lists (72 bytes)
M8H_PSX_DIGIT, M8H_SAT_DIGIT = 0x800FA7D8, 0x060113BA                                      # lives digit x instructions
M8H_PSX_DIGIT_FP, M8H_SAT_DIGIT_FP = 'bb6ee4f21a5f', '62f16d7ea0ca'

def m8h_digit_x():
    """The Saturn's lives-digit x: the immediate of its `mov #x, r3` (read from the Saturn disc)."""
    w = Sat().u16(M8H_SAT_DIGIT)
    assert fp(w) == M8H_SAT_DIGIT_FP, 'unexpected Saturn HUD code'
    return w & 0xFF

def m8h_head_x():
    """The Saturn's head-icon x, read from the Saturn disc (record M8H_SAT_HEAD of the list at M8H_SAT_LIST)."""
    sat = Sat()
    assert fp(sat.raw(M8H_SAT_LIST, 72)) == M8H_SAT_FP, 'unexpected Saturn HUD list'
    return sat.u16(M8H_SAT_LIST + 8 * M8H_SAT_HEAD)

def patch_m8_hud_head(disc):
    """HUD head icon and lives digit at the Saturn's positions: the head record's x in the PSX EXE's life-bar panel list
    and the digit's `ori` immediate. Returns info."""
    assert fp(disc.exe_words(M8H_PSX_LIST, 18)) == M8H_PSX_FP, 'unexpected PSX HUD list (already patched?)'
    a = M8H_PSX_LIST + 8 * M8H_PSX_HEAD
    old = struct.unpack('<H', disc.exe_read(a, 2))[0]; new = m8h_head_x()
    assert new == old + 1, 'Saturn and PSX head-icon x not one pixel apart'
    disc.exe_write(a, struct.pack('<H', new))
    w = disc.exe_words(M8H_PSX_DIGIT, 1)[0]
    assert fp(w) == M8H_PSX_DIGIT_FP, 'unexpected PSX lives-digit code'
    dx = m8h_digit_x(); assert dx == (w & 0xFFFF) - 1, 'Saturn and PSX lives-digit x not one pixel apart'
    disc.exe_write_words(M8H_PSX_DIGIT, [(w & 0xFFFF0000) | dx])
    return dict(hud_head_x=(old, new), hud_digit_x=(w & 0xFFFF, dx))

# ---- Phase 3 items 1 + 2: the Saturn's enemy and item placements in every stage, with Sword Man's bats.
# Every STAGExx(B).PAC gets the Saturn's chunk 0x0A (records in the PSX byte layout, Saturn order; same 0x800-byte chunk,
# so every PAC keeps its size and LBA). This supersedes the Phase-1 placement edits (the Saturn lists hold Wood Man,
# Cut Man, their gates / triggers / alarms, and neither floor bolt 19 nor 38). The Saturn's P5 0x29 (line-scroll water,
# README item 8) is placed too: its four stages' overlays get the lifted handler (patch_m8_water).
# The attract demos (PDEMO00-04) get the Saturn lists with the Saturn's recorded input (patch_m8_demos). Every other type the Saturn
# places in a stage the PSX already places in that stage, except Sword Man's bat (P2 0x22): the PSX STAGE05 overlay
# table points it at the stub, so the Saturn handler 0x22442C is lifted to C (like the bosses) and appended to
# STAGE05.BIN (moved to the free sectors), with table entry 0x22 pointing at it.
M8P_STAGES = [f'STAGE0{c}{h}' for c in '0123456789ABCD' for h in ('', 'B')]   # filtered to the PACs on both discs
M8P_MAGIC = b'MM8R-M8\0'
PSX_STAGE05_FILE = 14
M8_ABS_C = """/* Saturn 0x06019C50 = abs(r4) (C library; cmp/pl, neg). */
__attribute__((noinline, noipa)) u32 h_06019c50(u32 a, u32 b, u32 c, u32 d) { s32 x = (s32)a; return (u32)(x > 0 ? x : -x); }"""
def _bat_state(rnd):
    """Random object state for the lifter's bat-enemy trial runs."""
    return {1: rnd.randrange(3), 2: rnd.randrange(4), 3: rnd.randrange(8), 6: 0x22, 7: rnd.choice([0, 1])}
def _bat_cam(rnd):
    """Random camera settings for the lifter's bat-enemy trial runs."""
    cx = rnd.randrange(0x800, 0x1000)
    return [(6, cx), (8, rnd.choice([0xA00, 0x1400, rnd.randrange(0x1400, 0x1700)])), (0x14, cx), (0x16, 0x1400)]
BAT_CODE_TABLES = {0x290CF8: 3, 0x290D04: 4}          # phase table (3), state table of phase 1 (4)
BAT_TRIALS = {'bat': dict(fn='bat', entry=0x22442C, pool='P2', layout='wood', state=_bat_state, children=[0x22, 0x22, 0x39],
                          player_x=(0x800, 0x1000), cam=_bat_cam)}
BAT_SPEC = dict(name='bat', data=(0x290CEC, 0x290D14), globals=CUT_GLOBALS, code_tables=BAT_CODE_TABLES, half_tables=[],
                cfile='m8_bat.c', blocks=CUT_BLOCKS, custom={0x06019C50: M8_ABS_C}, custom_arity={0x06019C50: 1},
                trials=BAT_TRIALS, handlers=[('bat', 0x22442C, 0x22, list(BAT_CODE_TABLES), OBJ_WORD_FIELDS)])

def m8p_stages():
    """Stage PACs present on both discs (STAGE09 and STAGE0D have no B half)."""
    return [st for st in M8P_STAGES if os.path.exists(os.path.join(SAT_FILES, st + '.PAC'))
            and os.path.exists(os.path.join(PSX_FILES, 'STDATA', st + '.PAC'))]

def m8p_chunk(stage):
    """The PSX chunk 0x0A for `stage` built from the Saturn's list (PSX byte layout), then the PSX's
    own terminator record and zero padding to the PSX chunk size."""
    sc, pc = pac_chunks('sat', stage)[0xA], pac_chunks('psx', stage)[0xA]
    recs = [sc[i:i + 4] + struct.pack('<2H', *struct.unpack('>2H', sc[i + 4:i + 8]))
            for i in range(0, placement_terminator(sc), 8)]
    t = placement_terminator(pc)
    assert set(pc[t + 8:]) <= {0} and len(recs) < 255, stage
    out = b''.join(recs) + pc[t:t + 8]
    out += bytes(len(pc) - len(out))
    d = ene_tail(stage)                                 # README item 13: the PSX enemies' difference, at the chunk's end
    assert not any(out[len(out) - len(d):]), stage
    return out[:len(out) - len(d)] + d

def build_m8_bat_overlay(ovl, workdir=None):
    """STAGE05.BIN + marker + lifted bat code + data; enemy-table entry 0x22 -> the bat (in place). Returns (bytes, info)."""
    base = Psx.OVL_BASE; img = Img(bytes(ovl), base)
    tab = Psx().find_enemy_table(img)
    stub = collections.Counter(img.u32(tab + 4 * k) for k in range(PSX_P2_LEN)).most_common(1)[0][0]
    assert img.u32(tab + 4 * 0x22) == stub, 'STAGE05 entry 0x22 is not the stub'
    magic = (base + len(ovl) + 0xF) & ~0xF
    code_base = (magic + len(M8P_MAGIC) + 0xF) & ~0xF
    data, sy, port, path = boss_compile(BAT_SPEC, code_base, workdir)
    out = bytearray(ovl) + bytes(magic - base - len(ovl)) + M8P_MAGIC + bytes(code_base - magic - len(M8P_MAGIC)) + data
    out[tab - base + 4 * 0x22:tab - base + 4 * 0x22 + 4] = struct.pack('<I', sy['bat'])
    assert base + len(out) <= 0x801F8000
    return bytes(out), dict(table=tab, bat=sy['bat'], code=code_base, code_bytes=len(data), end=base + len(out), csrc=path,
                            helpers=len(port.used_helpers))

def patch_m8_placements(disc, lba, workdir=None):
    """Saturn chunk 0x0A in every stage PAC (in place) + the bat overlay (STAGE05.BIN moved to `lba`). Returns info."""
    info = {}
    for st in m8p_stages():
        ext, sz, chunks = pac_locate(disc, f'STDATA/{st}.PAC')
        t, off, n = next(c for c in chunks if c[0] == 0xA)
        new = m8p_chunk(st); assert len(new) == n, st
        disc.write(ext, off, new)
    info['stages'] = len(m8p_stages())
    e05 = disc.file_entry(PSX_STAGE05_FILE); ovl = disc.read(e05[0], e05[1])
    assert md5_bytes(ovl) == KNOWN_MD5[('psx', 'OVL/STAGE05.BIN')], 'unexpected STAGE05 overlay (already patched?)'
    new5, i5 = build_m8_bat_overlay(ovl, workdir)
    info.update({'bat_' + k: v for k, v in i5.items()}, ovl05_lba=lba, ovl05_size=len(new5),
                ovl05_sectors=place_moved_file(disc, PSX_STAGE05_FILE, new5, 'OVL/STAGE05.BIN', lba))
    return info

# ---- Phase 3 item 7: the Saturn's attract demos. Title sub-state 5 plays PDEMO0n.PAC = stage n (02e §Attract demos).
# Each PDEMO0n.PAC gets the Saturn's chunk 0x0A (m8p_chunk, the Saturn stage list) and the Saturn's demo record
# (chunk 0x11) converted to the PSX layout: header words byte-swapped (frame index 0), the 3000 game-input words
# translated bit by bit (d-pad by direction, buttons by button-config slot; each system's slot -> bit table is read
# from its input routine on the disc), the raw-pad words rebuilt from the translated game words with the pad button
# that the PSX's own records pair with each game bit, the start state swapped field by field, the rest of the chunk
# (save area and run-time state of the demo routine) kept from the PSX. Same chunk sizes: in place, no sectors.
M8D_DEMOS = ['PDEMO0%d' % i for i in range(5)]
M8D_SAT_INPUT, M8D_PSX_INPUT = (0x06016BB8, 0x06016C18), (0x801019D0, 0x80101A9C)   # game word = pad + config table
M8D_SAT_FP, M8D_PSX_FP = '36b12747c1f6', 'e0ed1674d3c2'
M8D_FRAMES, M8D_RAW, M8D_GAME, M8D_STATE, M8D_SAVE = 3000, 0x0C, 0x177C, 0x2EEC, 0x2F84
M8D_STATE_SWAP = [(0x14, 'I'), (0x18, 'I'), (0x1C, 'I'), (0x20, 'H')] + [(0x58 + 4 * k + 2, 'H') for k in range(16)]
PAD_DPAD = {'sat': {'U': 0x1000, 'D': 0x2000, 'L': 0x4000, 'R': 0x8000},           # pad hardware bit layouts
            'psx': {'U': 0x1000, 'R': 0x2000, 'D': 0x4000, 'L': 0x8000}}

def m8d_slot_bits(side):
    """The 7 game-input bits of button-config slots 0-6, in slot order, read from the input routine's OR immediates."""
    if side == 'psx':
        exe = Psx().exe; lo, hi = M8D_PSX_INPUT; code = exe.d[lo - exe.b:hi - exe.b]
        assert fp(code) == M8D_PSX_FP, 'unexpected PSX input routine'
        ws = struct.unpack('<%dI' % (len(code) // 4), code)
        return [w & 0xFFFF for w in ws if w >> 26 == 0x0D and (w >> 16) & 31 == 3]          # ori v1, *, imm
    s = Sat(); lo, hi = M8D_SAT_INPUT
    assert fp(s.raw(lo, hi - lo)) == M8D_SAT_FP, 'unexpected Saturn input routine'
    regs, out = {}, []
    for a in range(lo, hi, 2):
        w = s.u16(a); n = (w >> 8) & 15
        if w >> 12 == 0xE: regs[n] = (w & 0xFF) - (0x100 if w & 0x80 else 0)                # mov #imm, Rn
        elif w >> 12 == 0x9: regs[n] = s.s16(a + 4 + 2 * (w & 0xFF))                        # mov.w @(disp, PC), Rn
        elif w & 0xF00F == 0x200B and n == 4: out.append(regs[(w >> 4) & 15])               # or Rm, r4
    return out

def m8d_tables():
    """(Saturn game bit -> PSX game bit, PSX game bit -> PSX raw pad bit)."""
    sb, pb = m8d_slot_bits('sat'), m8d_slot_bits('psx')
    assert len(sb) == len(pb) == 7 and sb[6] == pb[6] and len(set(sb)) == len(set(pb)) == 7
    g = dict(zip(sb, pb)); g.update({PAD_DPAD['sat'][d]: PAD_DPAD['psx'][d] for d in 'UDLR'})
    raw, game = [], []
    for st in M8D_DEMOS:
        c = pac_chunks('psx', st)[0x11]
        raw += struct.unpack_from('<%dH' % M8D_FRAMES, c, M8D_RAW); game += struct.unpack_from('<%dH' % M8D_FRAMES, c, M8D_GAME)
    r = {}
    for b in pb:
        hit = [1 << k for k in range(16) if all(bool(x & b) == bool(y >> k & 1) for x, y in zip(game, raw))]
        if any(x & b for x in game): assert len(hit) == 1, hex(b); r[b] = hit[0]
    r.update({PAD_DPAD['psx'][d]: PAD_DPAD['psx'][d] for d in 'UDLR'})
    return g, r

def m8d_chunk(st, tables=None):
    """The PSX chunk 0x11 of `st` built from the Saturn's demo record."""
    g, r = tables or m8d_tables()
    sat, psx = pac_chunks('sat', st)[0x11], pac_chunks('psx', st)[0x11]
    assert len(sat) == len(psx) and struct.unpack('>I', sat[:4])[0] == M8D_FRAMES, st
    out = bytearray(psx)
    out[0:12] = struct.pack('<3I', 0, *struct.unpack('>2I', sat[4:12]))
    game = []
    for v in struct.unpack_from('>%dH' % M8D_FRAMES, sat, M8D_GAME):
        assert all(1 << k in g for k in range(16) if v >> k & 1), (st, hex(v))
        game.append(sum(g[1 << k] for k in range(16) if v >> k & 1))
    rawv = [sum(r[1 << k] for k in range(16) if v >> k & 1) for v in game]
    struct.pack_into('<%dH' % M8D_FRAMES, out, M8D_GAME, *game)
    struct.pack_into('<%dH' % M8D_FRAMES, out, M8D_RAW, *rawv)
    state = bytearray(sat[M8D_STATE:M8D_SAVE])
    for o, f in M8D_STATE_SWAP:
        state[o:o + struct.calcsize(f)] = struct.pack('<' + f, *struct.unpack_from('>' + f, state, o))
    out[M8D_STATE:M8D_SAVE] = state
    d = ene_demo_data(st)                               # README item 13: the PSX's own record (ene_demo unpacks it)
    out[ENE_DEMO_DATA:ENE_DEMO_DATA + len(d)] = d
    return bytes(out)

def patch_m8_demos(disc):
    """Saturn chunks 0x0A and 0x11 in PDEMO00-04.PAC (in place). Returns info."""
    t = m8d_tables()
    for st in M8D_DEMOS:
        ext, sz, chunks = pac_locate(disc, f'STDATA/{st}.PAC')
        for typ, new in ((0xA, m8p_chunk(st)), (0x11, m8d_chunk(st, t))):
            ty, off, n = next(c for c in chunks if c[0] == typ); assert len(new) == n, (st, typ)
            disc.write(ext, off, new)
    return dict(m8_demos=len(M8D_DEMOS))

# ---- README item 13: the ENEMY LAYOUT row of CUSTOMIZE MODE (03 §Open plans "13 - ENEMIES row"): the Saturn's enemies (the
# build's lists, items 3 and 7) or the PSX's. A global choice, byte ENE_E of item 11's MUS_DATA (1 = Saturn; 0 = PSX,
# the image's value at power-on); the row's caption is ENEMY LAYOUT. PSX mode swaps the enemy records (pool byte 0 / 1 = P2) for the PSX's, in the PSX's
# order, the item pickups (P3 type 0x00, every stage, ENE_P3_ALL), Tengu Man's platforms (STAGE03 P3 type 0x13) and
# Frost Man's breakable pillars (STAGE01 P3 type 0x04) (ENE_P3), the intro stage's bird flocks (P4 type 0x04, ENE_P4)
# and the enemy spawners of STAGE07 (P5 type 0x27) and STAGE08 (P5 type 0x25) (ENE_P5) for the PSX's; every other record stays the Saturn's
# (the water records, Cut Man's alarm, Wood Man's arena; the two PSX floor bolts stay out); Wood Man and Cut Man stay;
# the PSX's type-0x22 records of STAGE05 (the
# PSX stub there, the build's bat) are dropped with the bats. The difference is data at the end of each chunk 0x0A
# (ene_tail); resident code applies it right after the stage loader (0x801014E8, the one reader of the stage files,
# called at ENE_STAGE_CALL only when a stage is loaded: a new stage, the second half, a save load, a continue; never on a
# respawn) and before the attract demo's init, which also unpacks the PSX's own demo record (ene_demo_data). The code
# lives on the disc in EXE code nothing reaches (ENE_BASE .. ENE_END: SDK routines with no reference from the EXE, any
# overlay or the build's own code; `verify`); at run time only the byte changes (00 item 117).
ENE_E, ENE_DEFAULT = 3, 0                              # power-on: the PSX's objects
ENE_AREA, ENE_FP = (0x800CD634, 0x800CDD3C), 'e16f642930f2'   # the unreached code (its fingerprint on the disc)
ENE_BASE, ENE_END = (ENE_AREA[0] + 15) & ~15, ENE_AREA[1]       # item 13's code (.text: 16-aligned)
ENE_STAGE_CALL, ENE_LOADER = 0x80100CB8, 0x801014E8   # stage start: jal loader (nop in the delay slot), only on a load
ENE_DEMO_CALL, ENE_DEMO_INIT = 0x800FF364, 0x8011D528 # title sub-state 5: jal demo init (nop), after PDEMO is in RAM
PSX_STAGE_DEST = 0x80137850                            # dest table of the stage PACs (chunk type -> RAM)
ENE_LIST, ENE_DEMO_REC = 0x801C2B3C, 0x80060000        # its entries 0x0A (the list) and 0x11 (the demo record)
JPN_TEXT = 0x800A0000                                  # its entry 0x12: the stage text (README items 14-16, step 5)
ENE_KEEP = {'STAGE08': {0x63}, 'STAGE08B': {0x63}, 'STAGE09': {0x62}}   # Saturn P2 types kept: Wood Man, Cut Man
ENE_DROP = {'STAGE05': {0x22}, 'STAGE05B': {0x22}}                      # PSX P2 types dropped: the bat's entry
ENE_P3 = {**{st: {0x13} for st in ('STAGE03', 'STAGE03B', 'PDEMO03')},    # P3 types swapped too: Tengu Man's platforms,
          **{st: {0x04} for st in ('STAGE01', 'PDEMO01')}}                # Frost Man's breakable pillars
ENE_P3_ALL = {0x00}                                    # P3 types swapped in every list: the item pickups
ENE_P4 = {st: {0x04} for st in ('STAGE00', 'PDEMO00')}                    # P4 types swapped too: the intro stage's bird flocks
ENE_P5 = {**{st: {0x27} for st in ('STAGE07', 'STAGE07B')},               # P5 types swapped too: the enemy spawners of
          **{st: {0x25} for st in ('STAGE08', 'STAGE08B')}}               # Astro Man's and Search Man's stages
ENE_DEMO_FRAMES = 2048                                 # frames of the PSX record unpacked (a demo reads at most 1864)
ENE_DEMO_DATA = M8D_RAW + 2 * ENE_DEMO_FRAMES          # the packed PSX record, in raw-input frames never read

def _ene_recs(side, st):
    """Records of a chunk 0x0A up to its terminator, in the PSX byte layout."""
    b = pac_chunks(side, st)[0xA]; out = []
    for i in range(0, placement_terminator(b), 8):
        r = b[i:i + 8]
        out.append(r[:4] + struct.pack('<2H', *struct.unpack('>2H', r[4:])) if side == 'sat' else r)
    return out

def _ene_lcs(a, b):
    """Index pairs of a longest common subsequence of a and b."""
    n, m = len(a), len(b); L = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            L[i][j] = L[i + 1][j + 1] + 1 if a[i] == b[j] else max(L[i + 1][j], L[i][j + 1])
    i = j = 0; out = []
    while i < n and j < m:
        if a[i] == b[j]: out.append((i, j)); i += 1; j += 1
        elif L[i + 1][j] >= L[i][j + 1]: i += 1
        else: j += 1
    return out

@_memo
def ene_plan(st):
    """(Saturn list, removed Saturn indices, [(final position, PSX record)] added, final PSX-mode list) of `st`: the
    Saturn's P2 records not in a longest common subsequence with the PSX's are removed, the PSX's not in it are added
    right before the next shared one, so the final order of the swapped records is the PSX's. Swapped: the P2 records
    (Wood Man and Cut Man kept, the PSX's STAGE05 bat entries dropped), the P3 item pickups (ENE_P3_ALL), in STAGE03 the P3
    platforms and in STAGE01 the P3 breakable pillars (ENE_P3), in
    STAGE00 the P4 bird flocks (ENE_P4), in STAGE07 / STAGE08 the P5 enemy spawners (ENE_P5)."""
    S, P = _ene_recs('sat', st), _ene_recs('psx', st)
    keep, drop, p3, p4, p5 = (ENE_KEEP.get(st, set()), ENE_DROP.get(st, set()), ENE_P3.get(st, set()) | ENE_P3_ALL, ENE_P4.get(st, set()),
                              ENE_P5.get(st, set()))
    swap = lambda r: ((r[3] < 2 and r[1] not in keep) or (r[3] == 2 and r[1] in p3) or (r[3] == 3 and r[1] in p4)
                      or (r[3] == 4 and r[1] in p5))   # enemies, item pickups, Tengu Man's platforms, Frost Man's pillars, the intro's birds, the spawners
    sidx = [i for i, r in enumerate(S) if swap(r)]
    ps = [r for r in P if swap(r) and not (r[3] < 2 and r[1] in drop)]
    pr = _ene_lcs([S[i] for i in sidx], ps)
    shared = {sidx[a]: b for a, b in pr}
    rm = [i for i in sidx if i not in shared]
    pend = [b for b in range(len(ps)) if b not in {b for a, b in pr}]
    F, adds = [], []
    for i, r in enumerate(S):
        if i in rm: continue
        while i in shared and pend and pend[0] < shared[i]: adds.append((len(F), ps[pend[0]])); F.append(ps[pend.pop(0)])
        F.append(r)
    for b in pend: adds.append((len(F), ps[b])); F.append(ps[b])
    assert [r for r in F if swap(r)] == ps and len(F) <= len(S) < 255, st
    return S, rm, adds, F

def ene_tail(st):
    """The PSX-mode difference stored at the end of `st`'s chunk 0x0A (ene_list applies it): ... mask (bit r = remove
    Saturn record r), added records (8 bytes each, word-aligned), their final positions (u8 each, ascending), u8 mask
    bytes, u8 records added, u8 pending flag (1; ene_list clears it). Empty when nothing changes."""
    S, rm, adds, F = ene_plan(st)
    if not rm and not adds: return b''
    mb = (len(S) + 7) // 8; mask = bytearray(mb)
    for i in rm: mask[i >> 3] |= 1 << (i & 7)
    tail = bytes(p for p, r in adds) + bytes((mb, len(adds), 1))
    recs = b''.join(r for p, r in adds)
    L = len(pac_chunks('psx', st)[0xA]); pos = L - len(tail)
    assert L == len(pac_chunks('psx', 'STAGE00')[0xA]), st               # ene_list is assembled for one list size
    out = bytes(mask) + recs + bytes(pos - (pos & ~3)) + tail
    assert L - len(out) >= 8 * (len(S) + 1) and (L - len(out) + mb) % 4 == 0, st
    return out

def ene_demo_data(st):
    """The PSX's own demo record of `st`, packed: u16 runs, 0; the record's words 1-2; its start state (M8D_STATE ..
    M8D_SAVE); runs of (u16 frames, raw word, game word) covering frames 0 .. ENE_DEMO_FRAMES - 1."""
    p = pac_chunks('psx', st)[0x11]
    raw = struct.unpack_from('<%dH' % ENE_DEMO_FRAMES, p, M8D_RAW); game = struct.unpack_from('<%dH' % ENE_DEMO_FRAMES, p, M8D_GAME)
    runs = []
    for k in range(ENE_DEMO_FRAMES):
        if runs and runs[-1][1:] == [raw[k], game[k]] and runs[-1][0] < 0xFFFF: runs[-1][0] += 1
        else: runs.append([1, raw[k], game[k]])
    out = struct.pack('<2H', len(runs), 0) + p[4:12] + p[M8D_STATE:M8D_SAVE] + b''.join(struct.pack('<3H', *r) for r in runs)
    assert ENE_DEMO_DATA + len(out) <= M8D_GAME and (M8D_SAVE - M8D_STATE) % 4 == 0
    return out

def ene_asm(L, rec):
    """Item 13's resident code for ENE_BASE: ene_stage (the stage start's loader call: loader, then ene_list, then
    step 5's jpn_apply),
    ene_demo (the demo init call: ene_list and, with the PSX enemies, the PSX's demo record unpacked into `rec`, then the
    demo init), ene_list (with the PSX enemies, the difference at the end of the L-byte list applied once: removals
    forward, then the added records merged in from the end; returns v0 = 1 with the PSX enemies)."""
    v = dict(MUS_HI=hi_lo(MUS_DATA)[0], MUS_E=hi_lo(MUS_DATA)[1] + ENE_E, LIST_HI=hi_lo(ENE_LIST)[0], LIST_LO=hi_lo(ENE_LIST)[1],
             REC_HI=hi_lo(rec)[0], REC_LO=hi_lo(rec)[1], LOADER=ENE_LOADER, INIT=ENE_DEMO_INIT, LEN=L,
             DATA=ENE_DEMO_DATA, STATE=M8D_STATE, NST=(M8D_SAVE - M8D_STATE) // 4, RAW=M8D_RAW, GAME=M8D_GAME,
             MUS_V=hi_lo(MUS_DATA)[1] + MUS_V, TXT_HI=hi_lo(JPN_TEXT)[0], MAGIC=JPN_MAGIC)
    t = r'''
    .set noreorder
    .set noat
    .text
    .globl ene_stage
ene_stage:
    addiu $sp, $sp, -24
    sw    $ra, 16($sp)
    jal   LOADER
    nop
    jal   ene_list
    nop
    jal   jpn_apply
    nop
    lw    $ra, 16($sp)
    addiu $sp, $sp, 24
    jr    $ra
    nop
    .globl ene_demo
ene_demo:
    addiu $sp, $sp, -24
    sw    $ra, 16($sp)
    jal   ene_list
    nop
    beqz  $v0, 9f
    lui   $t0, REC_HI
    addiu $t0, $t0, REC_LO
    addiu $a1, $t0, DATA
    lhu   $t2, 0($a1)            # runs
    addiu $a0, $t0, 4
    addiu $a1, $a1, 4
    jal   wcopy                  # the record's words 1-2
    ori   $a2, $zero, 2
    addiu $a0, $t0, STATE
    jal   wcopy                  # its start state
    ori   $a2, $zero, NST
    addiu $a0, $t0, RAW
    addiu $a3, $t0, GAME
1:  lhu   $t3, 0($a1)            # frames, raw word, game word
    lhu   $t4, 2($a1)
    lhu   $t5, 4($a1)
    addiu $a1, $a1, 6
    addiu $t2, $t2, -1
2:  sh    $t4, 0($a0)
    sh    $t5, 0($a3)
    addiu $a0, $a0, 2
    addiu $t3, $t3, -1
    bnez  $t3, 2b
    addiu $a3, $a3, 2
    bnez  $t2, 1b
    nop
9:  lw    $ra, 16($sp)
    addiu $sp, $sp, 24
    j     INIT
    nop
wcopy:                           # a2 words from a1 to a0 (both advanced); clobbers v1
    lw    $v1, 0($a1)
    addiu $a1, $a1, 4
    addiu $a2, $a2, -1
    sw    $v1, 0($a0)
    bnez  $a2, wcopy
    addiu $a0, $a0, 4
    jr    $ra
    nop
    .globl ene_list
ene_list:
    lui   $t0, MUS_HI
    lbu   $v0, MUS_E($t0)
    lui   $t0, LIST_HI
    addiu $t0, $t0, LIST_LO      # the list
    bnez  $v0, 8f                # the Saturn's enemies: nothing to do
    move  $v0, $zero
    lbu   $t1, LEN-1($t0)        # pending flag
    addiu $t9, $t0, LEN
    beqz  $t1, 7f
    nop
    sb    $zero, LEN-1($t0)
    lbu   $t2, LEN-2($t0)        # records added
    lbu   $t3, LEN-3($t0)        # mask bytes
    addiu $t4, $t9, -3
    subu  $t4, $t4, $t2          # their positions
    addiu $t5, $zero, -4
    and   $t5, $t4, $t5
    sll   $t6, $t2, 3
    subu  $t5, $t5, $t6          # the added records
    subu  $t6, $t5, $t3          # the mask
    move  $t7, $t0
    move  $t8, $t0
    move  $a0, $zero
1:  lbu   $a1, 3($t7)            # removals, forward: t7 reads, t8 writes
    ori   $a2, $zero, 0xff
    beq   $a1, $a2, 3f           # the terminator
    srl   $a2, $a0, 3
    addu  $a2, $t6, $a2
    lbu   $a2, 0($a2)
    andi  $a3, $a0, 7
    srlv  $a2, $a2, $a3
    andi  $a2, $a2, 1
    bnez  $a2, 2f
    addiu $a0, $a0, 1
    lw    $a1, 0($t7)
    lw    $a2, 4($t7)
    sw    $a1, 0($t8)
    sw    $a2, 4($t8)
    addiu $t8, $t8, 8
2:  b     1b
    addiu $t7, $t7, 8
3:  sll   $a1, $t2, 3
    addu  $a1, $t8, $a1          # the new terminator's slot
    lw    $a2, 0($t7)
    lw    $a3, 4($t7)
    sw    $a2, 0($a1)
    sw    $a3, 4($a1)
4:  beqz  $t2, 7f                # insertions, backward: a1 = the slot written, t8 = above the next kept record
    addiu $a1, $a1, -8
    addu  $a2, $t4, $t2
    lbu   $a2, -1($a2)
    subu  $a3, $a1, $t0
    srl   $a3, $a3, 3
    bne   $a2, $a3, 5f
    nop
    addiu $t2, $t2, -1
    sll   $a3, $t2, 3
    b     6f
    addu  $a3, $t5, $a3
5:  addiu $t8, $t8, -8
    move  $a3, $t8
6:  lw    $a2, 0($a3)
    lw    $v1, 4($a3)
    sw    $a2, 0($a1)
    b     4b
    sw    $v1, 4($a1)
7:  ori   $v0, $zero, 1
8:  jr    $ra
    nop
    .globl jpn_apply
jpn_apply:                       # JAPANESE: the stage text's name records (jpn_chunk) written over the loaded text
    lui   $t0, MUS_HI
    lbu   $t0, MUS_V($t0)
    lui   $t1, TXT_HI
    beqz  $t0, 9f
    nop
    lhu   $t2, 0($t1)            # the table's size = the first entry's offset
    nop
    addu  $t2, $t1, $t2
    lhu   $t2, -2($t2)           # the last entry = the records
    nop
    addu  $t2, $t1, $t2
    lhu   $t3, 0($t2)
    ori   $t4, $zero, MAGIC
    bne   $t3, $t4, 9f
    addiu $t2, $t2, 4            # (magic, the original size)
1:  lhu   $t3, 0($t2)            # record: offset, length, bytes (padded to a halfword)
    lhu   $t4, 2($t2)
    addiu $t2, $t2, 4
    beqz  $t4, 9f
    addu  $t3, $t1, $t3
2:  lbu   $t5, 0($t2)
    addiu $t2, $t2, 1
    addiu $t4, $t4, -1
    sb    $t5, 0($t3)
    bnez  $t4, 2b
    addiu $t3, $t3, 1
    addiu $t2, $t2, 1
    addiu $t5, $zero, -2
    b     1b
    and   $t2, $t2, $t5
9:  jr    $ra
    nop
'''
    for k in sorted(v, key=len, reverse=True): t = re.sub(r'\b%s\b' % k, str(v[k]), t)
    return t

@_memo
def ene_block(L, rec, workdir=None):
    """(bytes, symbols) of ene_asm assembled for ENE_BASE."""
    import tempfile
    wd = os.path.join(workdir or tempfile.mkdtemp(prefix='mm8e_'), 'ene'); os.makedirs(wd, exist_ok=True)
    data, sy = _m8w_asm(ene_asm(L, rec), ENE_BASE, wd, 'ene')
    assert sy['ene_stage'] == ENE_BASE and ENE_BASE + len(data) <= ENE_END, hex(ENE_BASE + len(data))
    return data, sy

# ---- Water effects (item 8): the intro's caustic backdrop. The Saturn's STAGE00 layer 1 (the backdrop behind the map,
# grid chunk 1) carries a net of light lines on screens 70 (row 5) and 72-78 (row 4), x 0x800-0xEFF, y 0x400-0x5FF:
# the rooms below the water line. The PSX made screen 70 one flat block and dropped the net from 72-78 (17 blocks and
# 16 tiles fewer). The screens are restored from the Saturn (restore_stage_map: new tiles from the blank slots 0x4D0 on,
# new blocks appended; the map is drawn semi-transparent over layer 1, so the net shows through it as on the Saturn).
# The map-tile chunk grows by one sector; merging the three grid chunks (pac_merge_grids) saves one, so STAGE00.PAC and
# PDEMO00.PAC (a copy of STAGE00) keep their size and LBA: in place, no sectors.
M8WC_STAGES = ('STAGE00', 'PDEMO00')
M8WC_SCREENS = (70, 72, 73, 74, 75, 76, 77, 78)
M8WC_TILE_FIRST = 0x4D0           # PSX STAGE00 0x103 slots 0x4D0-0x4DF blank and unused; the chunk (0x4E0 tiles) grows after

def m8wc_chunks(st):
    """{3, 4, 0x103: bytes} of `st` with the Saturn's caustic screens restored, and the restore info."""
    new, info = restore_stage_map(st, {}, [], list(M8WC_SCREENS), M8WC_TILE_FIRST)
    return {t: new[t] for t in (3, 4, 0x103)}, info

def m8wc_pac(pac, st):
    """A STAGE00 / PDEMO00 PAC (as on the disc, other chunks already patched) with the caustic screens restored and
    the grids merged; same size."""
    ents = [(t, b) for t, o, b in unpac_bytes(pac)]
    orig = pac_chunks('psx', st)
    assert [t for t, _ in ents[:3]] == [0, 1, 2] and all(b == orig[t] for t, b in ents if t in (0, 1, 2, 3, 4, 0x103)), \
        f'unexpected {st}.PAC (already patched?)'
    new, info = m8wc_chunks(st)
    out = pac_build(pac_merge_grids([(t, new.get(t, b)) for t, b in ents]))
    assert len(out) == len(pac), f'{st}.PAC with the caustics is {len(out):#x} bytes, slot is {len(pac):#x}'
    return out, info

def patch_m8_caustics(disc):
    """The Saturn's caustic backdrop in STAGE00.PAC and PDEMO00.PAC (rebuilt in place, same size). Returns info."""
    info = {}
    for st in M8WC_STAGES:
        ext, sz, _ = pac_locate(disc, f'STDATA/{st}.PAC')
        pac, i = m8wc_pac(disc.read(ext, sz), st)
        disc.write(ext, 0, pac)
        info[st.lower() + '_caustic_tiles'] = i['new_tiles']; info[st.lower() + '_caustic_blocks'] = i['new_blocks']
    return info

def relocate_p5_table(out, stage, extra, at):
    """Append a copy of the EXE P5 table (52 entries) + `extra` handlers (types 0x34...) at overlay offset `at` (out is
    extended as needed) and repoint the overlay's P5 loop (lui/addiu)."""
    base = Psx.OVL_BASE
    exe = Psx().exe
    tab = [exe.u32(PSX_P5_TABLE + 4 * k) for k in range(PSX_P5_LEN)] + list(extra)
    assert len(out) <= at
    out += bytes(at - len(out)) + struct.pack('<%dI' % len(tab), *tab)
    o = PSX_P5_LUI[stage] - base
    hi_w, lo_w = struct.unpack('<2I', out[o:o + 8])
    assert Psx.lui_addiu(Img(bytes(out), base), PSX_P5_LUI[stage]) == PSX_P5_TABLE
    out[o:o + 8] = struct.pack('<2I', *patch_lui_addiu(lo_w, hi_w, base + at))
    return base + at

def build_m4_overlay(ovl, vf_addr, workdir=None):
    """STAGE09.BIN + 153-entry P2/P3 table (0x62 = Cut Man) + marker + lifted Cut Man / P5 0x34 code + data + 53-entry
    P5 table (0x34 = p5_alarm), then 4 virtual file entries for music 0x46-0x49 at vf_addr (= the address STAGE08's
    overlay uses, since patch_music_hook has one vf0 for every stage; the caller fills them in)."""
    base = Psx.OVL_BASE
    new_tab = (base + len(ovl) + 0xF) & ~0xF
    magic = new_tab + 153 * 4
    code_base = (magic + len(M4_MAGIC) + 0xF) & ~0xF
    data, sy, port, path = boss_compile(CUT_SPEC, code_base, workdir)
    out, tab, stub = relocate_enemy_table(ovl, 'STAGE09', [sy['cut_man'], None, None])
    assert tab == new_tab
    out += M4_MAGIC + bytes(code_base - (magic + len(M4_MAGIC))) + data
    p5 = relocate_p5_table(out, 'STAGE09', [sy['p5_alarm']], (len(out) + 0xF) & ~0xF)
    assert base + len(out) <= vf_addr, f'STAGE09 overlay ends at {base + len(out):#x}, past the music entries at {vf_addr:#x}'
    vf_off = vf_addr - base
    out += bytes(vf_off - len(out)) + bytes(12 * BGM_VF_N)
    return out, dict(table=new_tab, code=code_base, cut_man=sy['cut_man'], p5_alarm=sy['p5_alarm'], p5_table=p5,
                     sat_data=sy['sat_data'], code_bytes=len(data), end=base + len(out), stub=stub, csrc=path,
                     helpers=len(port.used_helpers), vf_off=vf_off)

PSX_STAGE08_FILE, PSX_STAGE08_ENTRY = 17, (126370, 0x9394, 0xE)   # file-table index and original (LBA, size, type)
sectors = lambda n: (n + 2047) // 2048

# ---- README item 8 (Phase 3): the Saturn's water effects (02h). The Saturn's P5 0x29 (line-scroll water: the ripple
# below the surface in the intro stage and Aqua Man's stage, the wave in and out of space in Astro Man's room, regular
# and Wily 4) is lifted to C from the Saturn program on the disc (WaterPort: the sine table, the two 256-line tables,
# the VDP2 register shadow, the P2 pool, layer 1 and the DA98 block map to PSX addresses; the VDP2 VRAM fill and the
# table DMA are no-ops) and appended to the four overlays that place it (moved to the free sectors), with the P5
# table relocated so entry 0x29 points at it. Its SCRCTL value and tables drive the PSX side (M8W_RENDER_C): the
# ripple moves everything under the water line (map, backgrounds, sprites; not the HUD), layer 1 moves up / down,
# the transition shifts the backdrop with wrap-around. The dispatcher (in RES_ASM) lives in the EXE image's unused
# tail (patch_resident), and the layer renderer's three link calls and its return point at it on the disc; for an
# overlay without a hook it goes on to the game's own code. Nothing rewrites code at run time.
M8W_STAGES = [('STAGE00', 9, 0x801D84DC), ('STAGE06', 15, 0x801D8450), ('STAGE07', 16, 0x801D8384), ('STAGE0D', 22, 0x801D8370)]   # (overlay, file entry, P5 loop lui)
M8W_LIMIT = {'STAGE0D': 0x801FC000}             # STAGE0D already ends at 0x801F923C; nothing else uses up to the task slots
M8W_RR, M8W_RR_LEN = 0x800F96C0, 0x218          # the stage layer renderer
M8W_LINK = 0x800F9DD0                           # link a layer's buckets into the ordering table (scratch, depth, a, b)
M8W_LST, M8W_BUF = 0x801A9400, 0x801A1400       # line-scroll tables (0x1000 bytes), copy packets (free screen buffer)
WATER_CODE_TABLES = {0x27CA98: 5, 0x27CAAC: 2, 0x27CAB4: 2, 0x27CABC: 2, 0x27CAC4: 2, 0x27CACC: 6}
WATER_DATA = (0x27CA98, 0x27CAE4)
WATER_MEM = [(0x296D2C, 0x296DAE, '0x801395f0', 'quarter-wave sine table (same halfwords, PSX EXE)'),
             (0x06003000, 0x06004000, '(u32)w_lst', 'line-scroll tables A / B (Saturn high WRAM)'),
             (0x060673B4, 0x06067500, '(u32)w_vdp2', 'VDP2 register shadow (SCRCTL at +0x9A)'),
             (0x06031CE0, 0x060334E1, '0x8015b174', 'P2 pool (+ end pointer)'),
             (0x0602FF20, 0x0602FF50, '0x801d2944', 'layer 1 struct'),
             (0x0602DA98, 0x0602DAC4, '0x801b297c', 'DA98 block (boss bar word, water line +0xC)')]
WATER_NOP = r"""__attribute__((noinline, noipa)) u32 h_%08x(u32 a, u32 b, u32 c, u32 d) { return 0; }   /* %s */"""
WATER_CUSTOM = {0x06009DC2: WATER_NOP % (0x06009DC2, 'VDP2 VRAM fill: nothing to do on the PSX'),
                0x060094C0: WATER_NOP % (0x060094C0, 'DMA setup: the PSX side reads w_lst directly'),
                0x06009444: WATER_NOP % (0x06009444, 'DMA of the tables to VDP2 VRAM: not needed')}

class WaterPort(BossPort):
    """Saturn addresses of the water object mapped to PSX expressions (WATER_MEM), any access size."""
    def _mem(self, v):
        """C expression for a Saturn address inside a water-effect memory region, or None."""
        for lo, hi, p, nm in WATER_MEM:
            if lo <= v < hi: return f'({p} + {v - lo:#x})'
        return None
    def region(self, v):
        """Index of the water-effect memory region containing a Saturn address, or None."""
        for k, (lo, hi, p, nm) in enumerate(WATER_MEM):
            if lo <= v < hi: return k
        return None
    def value(self, v, a):
        """Translate a Saturn constant to C, trying the water-effect regions before the boss rules."""
        r = self._mem(v) if _addr_like(v) else None
        return r if r is not None else BossPort.value(self, v, a)
    def const_addr(self, sat, size, kind, a):
        """C expression for a constant address, trying the water-effect regions before the boss rules."""
        r = self._mem(sat)
        return r if r is not None else BossPort.const_addr(self, sat, size, kind, a)
    def cx_addr(self, B, sat, size, kind, a, expr, disp):
        """C expression for an indexed access; allowed when base and target are in the same water-effect region."""
        rb, rs = self.region(B), self.region(sat)
        if rb is not None and rb == rs: return f'({expr} + ({disp}))'
        return BossPort.cx_addr(self, B, sat, size, kind, a, expr, disp)

WATER_SPEC = dict(name='water', data=WATER_DATA, globals=WM_GLOBALS, code_tables=WATER_CODE_TABLES, half_tables=[],
                  cfile='m8w_water.c', blocks=CUT_BLOCKS, custom=WATER_CUSTOM,
                  custom_arity={0x06009DC2: 3, 0x060094C0: 3, 0x06009444: 3},
                  handlers=[('p5_water', 0x204E0C, 0x29, list(WATER_CODE_TABLES), (0x08, 0x0C, 0x10))])

@_memo
def water_lift():
    """(C source of the lifted P5 0x29 handler, the WaterPort used)."""
    sat = Sat(); code = Code([(sat.BASE2, sat.p2), (sat.BASE1, sat.p1)])
    port = WaterPort(WATER_SPEC); bodies = []
    for name, entry, typ, tabkeys, words in WATER_SPEC['handlers']:
        port.word_fields = words
        src, _ = lift(code, name, entry, {k: WATER_CODE_TABLES[k] for k in tabkeys}, port); bodies.append(src)
    src = wm_c_file(sat, port, bodies)
    head = 'typedef int s32; typedef unsigned int u32;'
    assert head in src
    return src.replace(head, head + '\nextern unsigned char w_vdp2[]; extern u32 w_lst[];', 1), port

M8W_RENDER_C = r'''/* README item 8 (water effects): the PSX side of the Saturn's line scroll. The lifted Saturn P5 0x29 handler writes
   the Saturn's SCRCTL value (w_vdp2 + 0x9A) and its two 256-line tables (w_lst: A = map / backdrop horizontal, B =
   layer-1 vertical or horizontal; 16.16); this code, called from the stage layer renderer's hook, turns them into
   drawing on the PSX (02h):
   - SCRCTL 0x402 (water ripple): everything below the surface except the HUD ripples sideways with table A: everything
     drawn before the HUD (backgrounds, map, sprites, the water layer: the copies go after the last packet of
     ordering-table entry 0x8C; the HUD renderer runs later and adds to entry 0x90) is shifted line by line on the
     frame buffer with VRAM copies. Table B (the Saturn's up / down movement of the background layer) is not used:
     its line copies were most of the ripple's GPU work, and the intro stage slowed down on real consoles with it.
   - SCRCTL 2 / 0x200 (Astro Man's transition into space / back to the lab): everything drawn before the map's back
     tiles is shifted line by line with wrap-around, with table A / table B.
   The copy packets live in the unused end of the pristine screen buffer (m8w_buf, two buffers up to w_lst; the water
   stages' screen chunks end below 0x801A1040); NWORDS covers the most copies a frame can need, so no pass is skipped. Ordering-table nodes stay <= 16 words. The renderer reaches the hook
   through the resident dispatcher in RES_ASM, written into the EXE image at build time (nothing is installed at run time). */
typedef signed char s8; typedef unsigned char u8; typedef short s16; typedef unsigned short u16;
typedef int s32; typedef unsigned int u32;

#define R8(a)  (*(volatile u8 *)(a))
#define R16(a) (*(volatile s16 *)(a))
#define R32(a) (*(volatile u32 *)(a))

extern void link_layer(u8 *scr, u32 depth, u32 *a, u32 *b);   /* 0x800F9DD0: link a layer's buckets */

#define BUFIDX    0x80162A8Cu      /* frame buffer index (0 / 1) */
#define DBPTR     0x80170334u      /* this frame's draw block: ordering table at +0x70.., E5 draw offset at +0x28 */
#define SCR0      496              /* free VRAM rows 496-503 (x 0-319): line scratch */

u8 w_vdp2[0x14C] __attribute__((aligned(4), section(".data"))) = { 0 };   /* Saturn VDP2 register shadow */
extern u32 w_lst[];        /* Saturn 0x06003000-0x06003FFF; linker symbol = 0x801A9400 (free screen buffer) */
#define SCRCTL  (*(volatile u16 *)(w_vdp2 + 0x9A))

extern u32 m8w_buf[];      /* linker symbol: two packet buffers of NWORDS words, ending at w_lst */
#define NWORDS  4096       /* hpass_ripple <= 160 copies, hpass_wrap <= 720 (5 words each) */
#define BUF(i)  (m8w_buf + (i) * NWORDS)

/* All state in .data (inside the loaded file, zero at every load; the overlay has no .bss). */
#define DATA __attribute__((section(".data")))
s16 w_oh[240] DATA;          /* whole pixels; the transition's offsets reach beyond +-127 */
static u32 *pool DATA, *pend DATA, mode DATA;   /* mode = this frame's SCRCTL (set at layer 0, cleared at the end) */

static void __attribute__((noinline)) convert(void)   /* whole pixels = the high halfword of each 16.16 word */
{
  const s16 *A = (const s16 *)w_lst + 1;
  s16 *oh = w_oh;
  s32 i;
  if (mode == 0x200) A += 0x400;                     /* back to the lab: table B */
  for (i = 0; i < 240; i++, A += 2) oh[i] = *A;
}

/* VRAM copy commands, 4 per ordering-table node, written straight into the packet pool; q / node / k kept in locals.
   CP_BEGIN reserves room for up to `max` copies (else the pass is skipped this frame). */
#define CP_BEGIN(max) u32 *q = pool, *node = 0, *first = 0, k = 4; if (q + (max) * 5 > pend) return
#define CP(sx, sy, dx, dy, w, h) do { if (k == 4) { if (node) node[0] |= (u32)q & 0xFFFFFF; else first = q; \
    node = q; *q++ = 0; k = 0; } q[0] = 0x80000000u; q[1] = ((u32)(sy) << 16) | (u32)(sx); \
    q[2] = ((u32)(dy) << 16) | (u32)(dx); q[3] = ((u32)(h) << 16) | (u32)(w); q += 4; node[0] += 4u << 24; k++; } while (0)
#define CP_END(otp) do { u32 *ot_ = (otp); pool = q; if (first) { node[0] |= ot_[0] & 0xFFFFFF; \
    ot_[0] = (ot_[0] & 0xFF000000) | ((u32)first & 0xFFFFFF); } } while (0)
static u32 fbuf(u32 db) { return (R32(db + 0x28) >> 11) & 0x7FF; }

static void __attribute__((noinline)) hpass_ripple(void)                         /* everything drawn before the HUD (entry 0x90), left by its offset */
{
  u32 db = R32(DBPTR), fb = fbuf(db);
  s32 l = 0;
  CP_BEGIN(160);
  while (l < 240) {
    s32 o = w_oh[l], m = l + 1;
    while (m < 240 && w_oh[m] == o) m++;
    if (o > 0 && o < 320) CP(o, fb + l, 0, fb + l, 320 - o, m - l);     /* in place: left to right */
    l = m;
  }
  {                                     /* after the last packet of entry 0x8C: the HUD is added to entry 0x90 later */
    u32 *t = (u32 *)(db + 0x8C), stop = (db + 0x90) & 0xFFFFFF, n = 0;
    while ((t[0] & 0xFFFFFF) != stop && n++ < 8192) t = (u32 *)((t[0] & 0xFFFFFF) | 0x80000000u);
    CP_END(t);
  }
}

static void hpass_wrap(void)                           /* transition: everything drawn before entry 0x78, wrapping */
{
  u32 db = R32(DBPTR), fb = fbuf(db), l;
  CP_BEGIN(720);
  for (l = 0; l < 240; l++) {                          /* per line, o = offset mod 320 (negative = to the right) */
    s32 o = w_oh[l] % 320;
    if (o < 0) o += 320;
    if (!o) continue;
    CP(0, fb + l, 0, SCR0 + (l & 7), o, 1);            /* the o pixels that wrap, saved */
    CP(o, fb + l, 0, fb + l, 320 - o, 1);              /* the rest, left in place */
    CP(0, SCR0 + (l & 7), 320 - o, fb + l, o, 1);      /* the saved pixels at the right end */
  }
  CP_END((u32 *)(db + 0x78));
}

/* The dispatcher's per-overlay hook table (resident, in the EXE image: RES_ASM; m8w_cfg.c gives its address). */
void m8w_hook(u8 *scr, u32 depth, u32 *a, u32 *b);
extern const u32 m8w_disp_table;
extern void p5_water(u8 *o);
#define OVLNO 0x801C738Cu                      /* overlay number */

/* P5 0x29 entry: register this overlay's hook in the resident dispatcher's table (data only), then the lifted
   Saturn handler. */
void p5_water_entry(u8 *o)
{
  ((volatile u32 *)m8w_disp_table)[R8(OVLNO) & 15] = (u32)m8w_hook;
  p5_water(o);
}

/* The stage layer renderer calls this instead of link_layer for each active layer (a, b = its two bucket lists), and
   once more after the three layers with a = 0. */
void m8w_hook(u8 *scr, u32 depth, u32 *a, u32 *b)
{
  u32 layer;
  if (!a) {
    if (mode == 0x402) hpass_ripple();
    else if (mode == 2 || mode == 0x200) hpass_wrap();
    mode = 0;
    return;
  }
  layer = ((u32)a - 0x8015C988u) / 0x180;
  if (layer == 0) {
    mode = SCRCTL;
    if (mode != 0x402 && mode != 2 && mode != 0x200) mode = 0;
    pool = BUF(R8(BUFIDX) & 1); pend = pool + NWORDS;
    if (mode) convert();
  }
  link_layer(scr, depth, a, b);
}
'''

# Resident code of the port (patch_resident): assembled for RES_BASE and written into the EXE image on the disc, so the
# BIOS loads it at boot with the rest of the EXE. No code is written at run time and the instruction cache is never
# flushed by the port: on real hardware, rewriting game code and flushing at run time froze ANIMATION even with
# interrupts off. RES_BASE..RES_END is the end of the EXE image: zero in the file, no fixed reference in the EXE or
# any overlay (`verify`), zero in stage RAM (02b §PSX RAM map); the debug images use 0x801D2BF0 and up.
RES_BASE, RES_END = 0x801D2A00, 0x801D2BF0
RES_DISP_TABLE = RES_BASE                       # the water dispatcher's 16 hook words, first in the block
RES_KEEP_TITLE_LOAD = 0x800FEC18                # title sub-state 0's DEMO.BIN load: the game's own (check_build)
RES_KEEP_MOVIE_SKIP = 0x800FD4AC                # movie player's skip-mask code: the game's own (check_build)
PSX_MOVIE_TABLE = 0x801378F4                    # (u8 entry, u8 flag, u16 frames) x 5; row n = file-table entry 3 + n
RES_ASM = r'''
    .set noreorder
    .set noat
    .macro HOOK_OF_OVERLAY       # t1 = disp_table[loaded overlay & 15] (0 = no hook)
    lui   $t0, 0x801c
    lbu   $t0, 0x738c($t0)
    lui   $t1, %hi(disp_table)
    andi  $t0, $t0, 15
    sll   $t0, $t0, 2
    addu  $t1, $t1, $t0
    lw    $t1, %lo(disp_table)($t1)
    nop
    .endm
    .text
    .globl disp_table
disp_table:                      # water: the hook of each water overlay by overlay number & 15, 0 for every other one
    .space 64
# Water dispatcher. The stage layer renderer's three link calls and its final return point here (on the disc).
    .globl disp_link
disp_link:                       # link_layer(scr, depth, a, b) or the overlay's hook with the same arguments
    HOOK_OF_OVERLAY
    beqz  $t1, 1f
    nop
    jr    $t1
    nop
1:  j     0x800F9DD0
    nop
    .globl disp_end
disp_end:                        # the renderer's return: hook(scratch, 0xFF, 0, 0) then back to its caller
    HOOK_OF_OVERLAY
    beqz  $t1, 2f
    lui   $a0, 0x1f80
    li    $a1, 0xff
    move  $a2, $zero
    jr    $t1
    move  $a3, $zero
2:  jr    $ra
    nop
'''

def _m8w_asm(text, base, wd, name):
    """Assemble and link MIPS assembly text at base inside workdir and return the linked image."""
    import subprocess
    s, o, elf, ld = (os.path.join(wd, name + x) for x in ('.S', '.o', '.elf', '.ld'))
    open(s, 'w').write(text)
    subprocess.run([_CROSS + 'as', '-EL', '-march=r3000', '-mabi=32', '-o', o, s], check=True)
    open(ld, 'w').write('SECTIONS { . = %#x; .text : { *(.text*) } /DISCARD/ : { *(.MIPS.*) *(.reginfo) *(.pdr) *(.gnu.attributes) *(.note*) } }\n' % base)
    subprocess.run([LD, '-EL', '-T', ld, o, '-o', elf], check=True)
    return elf_image(elf)

# README item 11: the music version (PSX or Saturn) of every level. A global choice G, set on a boot screen shown once
# per power-on between the Capcom logo and the intro movie (front-end mode 0), and one override per stage-select
# portrait (follow G / PSX / Saturn, flipped with Select on the stage select), all kept until power-off. A level's
# setting covers all of its music from the x on its portrait (the boss-intro banner's jingle, music 0x22, included)
# until the stage select is back; the stage select, the title and everything before them follow G. The switch is the
# Tengu Man method for every music number: mus_apply rewrites the file-table entries 0x17 + n (n < 0x46) to the PSX
# file or the converted Saturn bank and marks a loaded copy unloaded when its entry changes (02k §Selection).
# State and tables live in play_bgm's former file-number table (MUS_DATA, 0x46 words in the EXE image): since
# patch_music_hook play_bgm computes the file number itself and the bonus overlay's voice test does the same, so the
# table has no reader left (`verify`); being part of the EXE file, it holds the build's values at every power-on.
MUS_DATA = 0x80137714
MUS_N = 0x46                                    # music numbers with a file-table entry (= PSX_BGM_FIRST_NEW)
MUS_G, MUS_BOOTED, MUS_OV, MUS_PSXBASE, MUS_SATBASE, MUS_PSXSEC = 0, 1, 4, 0x14, 0x18, 0x1C   # byte offsets
MUS_SATSEC = MUS_PSXSEC + MUS_N                 # u8 x MUS_N each: sectors of every PSX file / Saturn bank (0 = none)
MUS_CODE = (MUS_DATA + MUS_SATSEC + MUS_N + 15) & ~15    # the boot hook (mus_boot_block) after the tables (.text: 16-aligned)
MUS_END = MUS_DATA + 4 * MUS_N
MUS_LEVELS = tuple(range(11)) + (0x0E,)        # stage-select cursor values with a toggle (= their stage numbers): the
                                                # intro stage 0, the eight Robot Masters 1-8, Duo's stage 9, the Wily
                                                # castle 0x0A, Dr. Light's lab 0x0E
MUS_DUO = 9
MUS_MODE0 = 0x8013791C                          # front-end mode table, entry 0 = 0x800FEB10 (the intro movie)
MUS_FE_INTRO = 0x800FEB10
MUS_TITLE_CALL = 0x800FEC60                     # title setup: jal play_bgm sync (a0 = 0x10 in the delay slot)
MUS_SS_CALL = 0x800FFA08                        # stage-select init: jal play_bgm (a0 = 0 in the delay slot)
MUS_DUO_SET = 0x80100ABC                        # sequencer, phases 2 and 3: ori v0, zero, 9 (then lui at; sb v0 = stage); Duo's stage started automatically follows G
PSX_PLAY_BGM_SYNC, PSX_PLAY_BGM = 0x800FCA4C, 0x800FCB80
PSX_OVL_LOAD, PSX_LOAD_DONE, PSX_YIELD, PSX_BANK_NUM = 0x800FC648, 0x800FC1E0, 0x800F7ECC, 0x801D28F8

def mus_asm():
    """Assembly of item 11's resident routines (appended to RES_ASM): mus_apply / mus_g_then (the entries) and the
    three hooks title_bgm, ss_bgm, duo_set (each applies the global choice)."""
    hl = lambda a: hi_lo(a)
    v = dict(MUS_HI=hl(MUS_DATA)[0], MUS_LO=hl(MUS_DATA)[1], FT_HI=hl(PSX_FILETAB + 12 * 0x17)[0], FT_LO=hl(PSX_FILETAB + 12 * 0x17)[1],
             BN_HI=hl(PSX_BANK_NUM)[0], BN_LO=hl(PSX_BANK_NUM)[1], SYNC_HI=hl(PSX_PLAY_BGM_SYNC)[0], SYNC_LO=hl(PSX_PLAY_BGM_SYNC)[1],
             BGM_HI=hl(PSX_PLAY_BGM)[0], BGM_LO=hl(PSX_PLAY_BGM)[1], G=MUS_G, DUO=MUS_OV + MUS_DUO, PB=MUS_PSXBASE, SB=MUS_SATBASE,
             PS=MUS_PSXSEC, SS=MUS_SATSEC, T5=MUS_SATSEC + PSX_TENGU_MUSIC, TENGU=PSX_TENGU_MUSIC, N=MUS_N)
    t = r'''
# ---- README item 11: every music file-table entry 0x17 + n (n < N) = the PSX file (flag a1 = 0) or the converted
# Saturn bank where there is one (a1 = 1); an entry that changes while its music is loaded marks it unloaded (play_bgm
# then reads it again). The PSX files lie back to back from PB (PS = their sectors), the Saturn banks from SB: the
# Tengu Man bank (music TENGU) first, then the others by music number (SS = their sectors, 0 = no bank). Returns to t9;
# keeps a0 and ra. Clobbers at, v0, v1, a1-a3, t0-t8.
mus_core:
    lui   $t0, MUS_HI
    addiu $t0, $t0, MUS_LO
    lw    $t1, PB($t0)
    lw    $t2, SB($t0)
    lbu   $t3, T5($t0)
    lui   $t4, FT_HI
    addiu $t4, $t4, FT_LO
    addu  $t3, $t2, $t3
    lui   $t8, BN_HI
    lbu   $t8, BN_LO($t8)
    move  $t5, $zero
1:  addu  $t6, $t0, $t5
    lbu   $t7, PS($t6)
    lbu   $a2, SS($t6)
    move  $v0, $t1
    move  $v1, $t7
    beqz  $a2, 2f
    addu  $t1, $t1, $t7
    xori  $a3, $t5, TENGU
    beqz  $a3, 3f
    move  $a3, $t2
    move  $a3, $t3
    addu  $t3, $t3, $a2
3:  beqz  $a1, 2f
    nop
    move  $v0, $a3
    move  $v1, $a2
2:  lw    $a3, 0($t4)
    sll   $v1, $v1, 11
    beq   $a3, $v0, 4f
    nop
    sw    $v0, 0($t4)
    sw    $v1, 4($t4)
    bne   $t8, $t5, 4f
    ori   $a3, $zero, 0xff
    lui   $at, BN_HI
    sb    $a3, BN_LO($at)
4:  addiu $t5, $t5, 1
    sltiu $a3, $t5, N
    bnez  $a3, 1b
    addiu $t4, $t4, 12
    jr    $t9
    nop
    .globl mus_apply
mus_apply:                       # C: mus_apply(any, flag)
    b     mus_core
    move  $t9, $ra
    .globl mus_g_then
mus_g_then:                      # the global choice, then jump to t9 (a0 and ra kept)
    lui   $a1, MUS_HI
    b     mus_core
    lbu   $a1, MUS_LO+G($a1)
    .globl title_bgm
title_bgm:                       # the title setup's play_bgm sync (title music): the global choice first
    lui   $t9, SYNC_HI
    b     mus_g_then
    addiu $t9, $t9, SYNC_LO
    .globl ss_bgm
ss_bgm:                          # the stage-select init's play_bgm (its music): the global choice first
    lui   $t9, BGM_HI
    b     mus_g_then
    addiu $t9, $t9, BGM_LO
    .globl duo_set
duo_set:                         # sequencer, Duo's stage started without the stage select (after the first four Robot
    lui   $t9, %hi(duo_ret)      # Masters): the global choice, as at a new game (a level's override counts only from
    b     mus_g_then             # its portrait); then v0 = 9 and at = 0x801C0000 as the replaced code leaves them
    addiu $t9, $t9, %lo(duo_ret)
duo_ret:
    ori   $v0, $zero, DUO_STAGE
    jr    $ra
    lui   $at, 0x801c
'''
    v['DUO_STAGE'] = MUS_DUO
    for k in sorted(v, key=len, reverse=True): t = re.sub(r'\b%s\b' % k, str(v[k]), t)
    return t

def mus_boot_asm(boot_screen):
    """The boot hook (front-end mode table entry 0) for MUS_CODE: once per power-on, load DEMO.BIN (overlay 0, as the
    title setup does) and run its boot screen (`boot_screen`, in the ticker code), then the game's mode 0 (the intro)."""
    hl = lambda a: hi_lo(a)
    return r'''
    .set noreorder
    .set noat
    .text
    .globl mus_boot
mus_boot:
    lui   $t0, %d
    lbu   $v0, %d($t0)
    addiu $sp, $sp, -24
    bnez  $v0, 9f
    sw    $ra, 16($sp)
    ori   $v0, $zero, 1
    sb    $v0, %d($t0)
    jal   %#x
    move  $a0, $zero
1:  jal   %#x
    nop
    bnez  $v0, 2f
    nop
    jal   %#x
    ori   $a0, $zero, 1
    b     1b
    nop
2:  jal   %#x
    nop
9:  lw    $ra, 16($sp)
    j     %#x
    addiu $sp, $sp, 24
''' % (hl(MUS_DATA)[0], hl(MUS_DATA)[1] + MUS_BOOTED, hl(MUS_DATA)[1] + MUS_BOOTED, PSX_OVL_LOAD, PSX_LOAD_DONE, PSX_YIELD,
       boot_screen, MUS_FE_INTRO)

@_memo
def resident_block(workdir=None):
    """(bytes, symbols) of RES_ASM + item 11's routines (mus_asm) assembled for RES_BASE."""
    import tempfile
    wd = os.path.join(workdir or tempfile.mkdtemp(prefix='mm8r_'), 'resident'); os.makedirs(wd, exist_ok=True)
    data, sy = _m8w_asm(RES_ASM + mus_asm(), RES_BASE, wd, 'resident')
    assert sy['disp_table'] == RES_DISP_TABLE, 'unexpected resident layout'
    assert RES_BASE + len(data) <= RES_END, hex(RES_BASE + len(data))
    return data, sy

def mus_boot_block(boot_screen, workdir=None):
    """(bytes, symbols) of the boot hook assembled for MUS_CODE."""
    import tempfile
    wd = os.path.join(workdir or tempfile.mkdtemp(prefix='mm8r_'), 'mus_boot'); os.makedirs(wd, exist_ok=True)
    data, sy = _m8w_asm(mus_boot_asm(boot_screen), MUS_CODE, wd, 'mus_boot')
    assert sy['mus_boot'] == MUS_CODE and MUS_CODE + len(data) <= MUS_END, hex(MUS_CODE + len(data))
    return data, sy

def mus_tables(od, tengu, sat):
    """Item 11's data block (MUS_DATA .. MUS_CODE) for a build: G = PSX, nothing booted, no overrides; the PSX music
    files' first LBA and sectors from the original disc `od` (they lie back to back, whole sectors); the Saturn banks'
    first LBA (tengu = (LBA, size) of the Tengu Man bank) and sectors (sat = {music: (LBA, size)}, placed right after
    it by music number)."""
    ents = [od.file_entry(0x17 + m) for m in range(MUS_N)]
    assert MUS_N == PSX_BGM_FIRST_NEW and all(e[1] % 2048 == 0 and e[1] // 2048 < 256 for e in ents)
    assert all(ents[m + 1][0] == ents[m][0] + ents[m][1] // 2048 for m in range(MUS_N - 1)), 'PSX music files not back to back'
    ss = [0] * MUS_N
    assert tengu[1] % 2048 == 0 and PSX_TENGU_MUSIC not in sat
    ss[PSX_TENGU_MUSIC] = tengu[1] // 2048
    nxt = tengu[0] + ss[PSX_TENGU_MUSIC]
    for m in sorted(sat):
        lba, size = sat[m]
        assert m < MUS_N and lba == nxt and size % 2048 == 0 and 0 < size // 2048 < 256, hex(m)
        ss[m] = size // 2048; nxt += ss[m]
    out = bytearray(MUS_CODE - MUS_DATA)
    struct.pack_into('<2I', out, MUS_PSXBASE, ents[0][0], tengu[0])
    out[MUS_PSXSEC:MUS_PSXSEC + MUS_N] = bytes(e[1] // 2048 for e in ents)
    out[MUS_SATSEC:MUS_SATSEC + MUS_N] = bytes(ss)
    out[ENE_E] = ENE_DEFAULT                            # item 13: the enemies at power-on
    return bytes(out)

def resident_writes(disc, tengu, sat, boot_screen, workdir=None):
    """[(EXE address, bytes)] of patch_resident, computed from the original EXE of `disc` (also used by check_build):
    the resident code (RES_ASM + mus_asm) in the EXE image's empty tail and the layer renderer's three `jal link` and its
    final `jr ra` (water dispatcher); item 11: its tables and the boot hook in MUS_DATA (mus_tables: tengu / sat = the
    Saturn banks as placed), the front-end mode table's entry 0 = the boot hook (boot_screen = its address in the ticker
    code), and the title's, the stage select's and the sequencer's Duo calls pointed at title_bgm / ss_bgm / duo_set."""
    w = lambda ws: struct.pack('<%dI' % len(ws), *ws)
    jal = lambda t: 3 << 26 | (t >> 2) & 0x3FFFFFF
    rd = lambda a: disc.exe_words(a, 1)[0]
    data, sy = resident_block(workdir)
    assert not any(disc.exe_read(RES_BASE, RES_END - RES_BASE)), 'EXE tail not empty (already patched?)'
    out = [(RES_BASE, data)]
    rr = disc.exe_words(M8W_RR, M8W_RR_LEN // 4)
    sites = [M8W_RR + 4 * k for k, x in enumerate(rr) if x == jal(M8W_LINK)]
    rets = [M8W_RR + 4 * k for k, x in enumerate(rr) if x == 0x03E00008]
    assert len(sites) == 3 and len(rets) == 1, 'unexpected layer renderer'
    out += [(a, w([jal(sy['disp_link'])])) for a in sites] + [(rets[0], w([2 << 26 | (sy['disp_end'] >> 2) & 0x3FFFFFF]))]
    # item 11 (the words replaced are the game's, checked as assembled from their addresses)
    assert disc.exe_words(MUS_DATA, MUS_N) == [0x17 + m for m in range(MUS_N)], 'play_bgm file-number table'
    assert rd(MUS_MODE0) == MUS_FE_INTRO and rd(MUS_TITLE_CALL) == jal(PSX_PLAY_BGM_SYNC) and rd(MUS_TITLE_CALL + 4) == m_i(0x0D, 0, 4, 0x10)
    assert rd(MUS_SS_CALL) == jal(PSX_PLAY_BGM) and rd(MUS_SS_CALL + 4) == m_r(0, 0, 4, 0, 0x21)
    assert rd(MUS_DUO_SET) == m_i(0x0D, 0, 2, MUS_DUO) and rd(MUS_DUO_SET + 4) == m_i(0x0F, 0, 1, 0x801C) and rd(MUS_DUO_SET + 8) == m_i(0x28, 1, 2, 0x336E)
    boot, bsy = mus_boot_block(boot_screen, workdir)
    out += [(MUS_DATA, mus_tables(disc, tengu, sat)), (MUS_CODE, boot), (MUS_MODE0, w([bsy['mus_boot']])),
            (MUS_TITLE_CALL, w([jal(sy['title_bgm'])])), (MUS_SS_CALL, w([jal(sy['ss_bgm'])])), (MUS_DUO_SET, w([jal(sy['duo_set'])]))]
    # item 13: its code over EXE code nothing reaches, the stage start's loader call and the demo init call pointed at it
    assert fp(disc.exe_read(ENE_AREA[0], ENE_AREA[1] - ENE_AREA[0])) == ENE_FP, 'item 13 code area'
    assert rd(PSX_STAGE_DEST + 4 * 0xA) == ENE_LIST and rd(PSX_STAGE_DEST + 4 * 0x11) == ENE_DEMO_REC and rd(PSX_STAGE_DEST + 4 * 0x12) == JPN_TEXT
    assert rd(ENE_STAGE_CALL) == jal(ENE_LOADER) and rd(ENE_STAGE_CALL + 4) == 0
    assert rd(ENE_DEMO_CALL) == jal(ENE_DEMO_INIT) and rd(ENE_DEMO_CALL + 4) == 0
    L = len(pac_chunks('psx', 'STAGE00')[0xA])
    ene, esy = ene_block(L, ENE_DEMO_REC, workdir)
    out += [(ENE_BASE, ene), (ENE_STAGE_CALL, w([jal(esy['ene_stage'])])), (ENE_DEMO_CALL, w([jal(esy['ene_demo'])]))]
    sy = dict(sy, **esy)
    return out, sy

def patch_resident(disc, tengu, sat, boot_screen, workdir=None):
    """EXE: resident_writes (the resident code and the game's code pointed at it, on the disc). Returns info."""
    ws, sy = resident_writes(disc, tengu, sat, boot_screen, workdir)
    for a, b in ws: disc.exe_write(a, b)
    return dict(res_end=RES_BASE + len(ws[0][1]), res_disp_link=sy['disp_link'], res_disp_end=sy['disp_end'],
                mus_apply=sy['mus_apply'], mus_boot=MUS_CODE)

def m8w_disp_cfg(disc, wd):
    """m8w_cfg.c: the address of the resident dispatcher's hook table."""
    return 'typedef unsigned int u32;\nconst u32 m8w_disp_table = %#x;\n' % RES_DISP_TABLE

def build_m8w_overlay(disc, name, idx, lui, workdir=None):
    """(overlay `name` with the lifted water handler + the PSX side appended and P5 entry 0x29 pointing at it, symbols)."""
    import tempfile
    wd = os.path.join(workdir or tempfile.mkdtemp(prefix='mm8w_'), name); os.makedirs(wd, exist_ok=True)
    e = disc.file_entry(idx); ovl = disc.read(e[0], e[1])
    assert md5_bytes(ovl) == KNOWN_MD5[('psx', f'OVL/{name}.BIN')], f'unexpected {name} overlay (already patched?)'
    base = Psx.OVL_BASE; out = bytearray(ovl)
    PSX_P5_LUI[name] = lui
    p5 = relocate_p5_table(out, name, [], (len(out) + 0xF) & ~0xF)
    code_base = (base + len(out) + 0xF) & ~0xF
    files = [('m8w_water.c', water_lift()[0]), ('m8w_render.c', M8W_RENDER_C),
             ('m8w_cfg.c', m8w_disp_cfg(disc, wd))]
    srcs = []
    for fn, txt in files:
        p = os.path.join(wd, fn); open(p, 'w').write(txt); srcs.append(p)
    syms = dict(helper_symbols(), link_layer=M8W_LINK, m8w_buf=M8W_BUF, w_lst=M8W_LST)
    old = CFLAGS[:]; CFLAGS[:] = old + ['-fno-common']
    try: data, sy = compile_c(srcs, code_base, syms, workdir=wd)
    finally: CFLAGS[:] = old
    bad = check_r3000(data, code_base, sy['sat_data']); assert not bad, bad[:5]
    end = code_base + len(data)
    past = [k for k, v in sy.items() if end <= v < base + 0x100000 and k not in syms]
    assert not past, f'symbols outside the loaded image (.bss?): {past}'
    assert end <= M8W_LIMIT.get(name, 0x801F8000), (name, hex(end))
    out += bytes(code_base - base - len(out)) + data
    struct.pack_into('<I', out, p5 - base + 4 * 0x29, sy['p5_water_entry'])
    return bytes(out), dict(code=code_base, end=end, p5=p5, p5_water=sy['p5_water'], hook=sy['m8w_hook'])

def patch_m8_water(disc, lba, workdir=None):
    """The four water overlays with the lifted P5 0x29 (moved to the free sectors from `lba`). The records come from
    patch_m8_placements / patch_m8_demos (the Saturn lists). Returns info (m8w_sectors = sectors used)."""
    info, used = {}, 0
    for name, idx, lui in M8W_STAGES:
        out, inf = build_m8w_overlay(disc, name, idx, lui, workdir)
        n = place_moved_file(disc, idx, out, f'OVL/{name}.BIN', lba + used)
        info.update({f'{name}_{k}': v for k, v in inf.items()}, **{f'{name}_lba': lba + used, f'{name}_size': len(out)})
        used += n
    info['m8w_sectors'] = used
    return info

def sat_music_numbers():
    """{PSX music number: Saturn bank file} for every bank of the SAT_TUNES sets other than the shipped three (Saturn
    bank n + 1 = PBGMn, the bank number read from the bank's sound-ID table). Music 5 (the Tengu Man bank) is left out."""
    tuned = {b for v in SAT_TUNES.values() if not v.get('shipped') for b in v['banks']}
    out = {}
    for f in sorted(tuned):
        tab = pac_chunks('sat', f)[0x201]
        ids = {k for k in range(len(tab) // 8) if any(tab[8 * k:8 * k + 8])} - {0}
        bank = collections.Counter(tab[8 * k] for k in ids).most_common(1)[0][0] if ids else tab[0]
        n = bank - 1
        assert os.path.exists(os.path.join(PSX_FILES, 'SOUND', f'PBGM{n:02X}.PAC')) and n not in out, f
        if n != PSX_TENGU_MUSIC: out[n] = f
    return out

def sat_music_banks():
    """{PSX music number: converted bank} for every Saturn bank of sat_music_numbers, the PSX stage sounds kept
    (psx_sfx). Music 5 (the shipped Tengu Man bank) and 0x46-0x49 are placed by their own build steps."""
    items = sorted(sat_music_numbers().items()); out = {}
    for i, (n, f) in enumerate(items):
        progress('music', i, len(items), f'Saturn music {i}/{len(items)}')
        out[n] = build_music_bank(f, psx_sfx=True)[0]
    progress('music', len(items), len(items), f'Saturn music {len(items)}/{len(items)}')
    return out

def _music_bank_jobs():
    """Worker processes for the release's Saturn banks: one per CPU, at most 8 (each holds its own caches);
    MM8_JOBS overrides (1 = convert them in this process)."""
    try: n = int(os.environ.get('MM8_JOBS', '0'))
    except ValueError: n = 0
    return n if n >= 1 else max(1, min(os.cpu_count() or 1, 8))

def _music_bank_worker():
    """A worker of sat_music_banks_parallel: reads "bank file<TAB>result path" lines on stdin, converts each bank as
    sat_music_banks does, pickles the whole build_music_bank result to the path and answers "ok <bank file>"."""
    import pickle
    for line in sys.stdin:
        line = line.rstrip('\r\n')
        if not line: break
        f, path = line.split('\t')
        r = build_music_bank(f, psx_sfx=True)
        with open(path + '.part', 'wb') as fo: pickle.dump(r, fo, protocol=4)
        os.replace(path + '.part', path)
        sys.stdout.write('ok ' + f + '\n'); sys.stdout.flush()

def sat_music_banks_parallel(jobs, tmpdir):
    """sat_music_banks with the banks converted by `jobs` worker processes (this file run as `_music-bank-worker`;
    plain subprocesses, so the bundle needs no multiprocessing). Each bank is built exactly as in sat_music_banks, so
    the result is the same; the results also go into the build_cache, so check_build does not convert them again.
    A bank no worker finished (a worker that could not start or stopped) is converted here afterwards."""
    items = sorted(sat_music_numbers().items())
    if jobs <= 1 or len(items) < 2: return sat_music_banks()
    import subprocess, threading, queue, pickle, time
    todo = queue.Queue()
    for it in items: todo.put(it)
    res, failed, lock = {}, [], threading.Lock()
    cmd = [sys.executable] + subprocess._args_from_interpreter_flags() + [os.path.abspath(__file__), '_music-bank-worker']
    def run(k):
        """One worker: hand it banks until none are left; stop at the first problem (its banks go back to the queue)."""
        err = open(os.path.join(tmpdir, f'bank_worker_{k}.err'), 'w')
        try:
            p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err, text=True)
        except OSError:
            err.close(); return
        try:
            while True:
                try: n, f = todo.get_nowait()
                except queue.Empty: break
                path = os.path.join(tmpdir, f'bank_{n:02x}.pkl')
                try:
                    p.stdin.write(f'{f}\t{path}\n'); p.stdin.flush()
                    ok = p.stdout.readline().strip() == 'ok ' + f
                    if ok:
                        with open(path, 'rb') as fi: r = pickle.load(fi)
                        os.remove(path)
                except (OSError, EOFError, pickle.UnpicklingError):
                    ok = False
                if not ok:
                    with lock: failed.append((n, f))
                    break
                with lock: res[n] = (f, r)
        finally:
            try: p.stdin.close()
            except OSError: pass
            try: p.wait(timeout=30)
            except subprocess.TimeoutExpired: p.kill()
            err.close()
    threads = [threading.Thread(target=run, args=(k,), daemon=True) for k in range(min(jobs, len(items)))]
    for t in threads: t.start()
    while any(t.is_alive() for t in threads):
        with lock: d = len(res)
        progress('music', d, len(items), f'Saturn music {d}/{len(items)}')
        time.sleep(0.25)
    out = {}
    for n, f in items:
        if n in res:
            _memo_store(build_music_bank, res[n][1], f, psx_sfx=True); out[n] = res[n][1][0]
        else:
            progress('music', len(out), len(items), f'Saturn music {len(out)}/{len(items)}')
            out[n] = build_music_bank(f, psx_sfx=True)[0]
    progress('music', len(items), len(items), f'Saturn music {len(items)}/{len(items)}')
    return out

def build_image(src_bin, out_bin, workdir=None, extra_patches=(), saturn_music=None, jp=None, jp_sat=None):
    """The current patch on a raw PSX track 1 (all in place, sector EDC/ECC fixed):
      - track 1 extended by PSX_EXTEND_SECTORS empty sectors (extend_track1);
      - STAGE08 overlay with the relocated enemy table + lifted Wood Man / leaf code (build_m2_overlay) in the free
        sectors, followed by PBGM46 (WOOD1 on Capcom's PBGM29, build_boss_intro_bank) and PBGM47 (WOOD2 converted
        whole, build_music_bank); music 0x46/0x47 reach them through virtual file entries in the overlay;
      - STAGE09 overlay with Cut Man (P2 0x62) and the alarm (P5 0x34) lifted to C (build_m4_overlay) and the
        restored STAGE09.PAC (patch_m4a), both moved to the free sectors, with PBGM48 (CUT1 on PBGM29) and PBGM49
        (CUT2 converted whole) between them; music 0x48/0x49 reach them through the overlay's virtual file entries;
      - the Saturn Tengu Man stage song (ST03A converted, PSX stage sounds kept) in the free sectors
        (patch_m8_tengu_bank); music 5 still loads the PSX's PBGM05 until the switch rewrites its file-table entry;
      - play_bgm hook (patch_music_hook), sound bank-mismatch guard (patch_sound_guard), the SPU noise bits cleared at
        every song change (patch_music_noise_off);
      - STAGE08.PAC rebuilt in place + STAGE08B placements + Wood Man's door lists (patch_m2a);
      - every stage's placement list = the Saturn's (patch_m8_placements; also drops floor bolts 19 and 38) and the
        STAGE05 overlay with the lifted Saturn bat (P2 0x22), moved to the free sectors;
      - the last credits page gets "BONUS MODE (L1+R1+START BUTTON)" (ENDING.PAC in place, patch_m8_credits);
      - the boss-intro name as on the Saturn: orange-gold, the Saturn's letters (SELECT.PAC in place, patch_m8_name_color);
      - Proto Man's whistle at its recorded speed in PBGM35, as in PBGM3E and on the Saturn (in place, patch_m8_whistle);
      - Wily Appear's PBGM3F with PBGM3D's instrument sample for its VAG 1, as on the Saturn (in place, patch_wily_appear);
      - the HUD's head icon and lives digit at the Saturn's positions, each moved 1 px (EXE, patch_m8_hud_head);
      - the attract demos = the Saturn's: placement lists and converted demo records (PDEMO00-04.PAC in place, patch_m8_demos);
      - the intro's caustic backdrop (layer 1 below the water line) from the Saturn (STAGE00 / PDEMO00.PAC in place,
        patch_m8_caustics);
      - the stage-select ticker (patch_m8_ticker);
      - the Saturn's water effects: STAGE00 / 06 / 07 / 0D overlays with the lifted P5 0x29 handler, moved to the free
        sectors (patch_m8_water);
      - the resident code in the EXE image's empty tail (the water dispatcher), with the layer renderer's calls
        pointed at it on the disc (patch_resident);
      - extra_patches: callables f(disc, next_free_lba, workdir) -> (sectors used, info dict), applied after
        every port (none in the release build);
      - with the JP discs (jp, jp_sat: both or neither), the Japanese version (steps 1-5, GAME INFORMATION) and last
        the movie subtitles (patch_movie_subs: the EXE grows and moves);
      - every converted Saturn song (saturn_music = {music number: bank bytes}; None = sat_music_banks()): each bank
        placed after the Tengu Man bank (track 1 extended by enough more sectors), the sound test with both versions of
        every song, the music bank right after the common sound bank (patch_music_spu_low) and the SEQ room
        (patch_music_seq_room); disc.sat_music = {music: (LBA, size)} incl. music 5."""
    if saturn_music is None: saturn_music = sat_music_banks()
    assert (jp is None) == (jp_sat is None), 'the Japanese discs: both or neither'
    disc = RawDisc(src_bin)
    assert all(0 <= m < PSX_BGM_FIRST_NEW and m != PSX_TENGU_MUSIC for m in saturn_music)
    sat_jp = jp_sat_music_banks(jp, saturn_music) if jp else None        # README items 14-16, step 2: the JP sound set
    cw_jp = jp_cw_banks(jp, jp_sat) if jp else None                       # and Wood Man's / Cut Man's music
    jsec = jp_sound_sectors(jp, sat_jp) + sum(sectors(len(b)) for b in cw_jp.values()) if jp else 0
    ext = PSX_EXTEND_SECTORS + -(-(sum(sectors(len(b)) for b in saturn_music.values()) + jsec + SAT_MUSIC_SPARE) // 1024) * 1024
    if jp: ext += -(-jp_movie_sectors(jp) // 1024) * 1024                 # step 3: the JP movies (rounded on their own)
    if jp: ext += -(-jp_gi_sectors(jp) // 1024) * 1024                    # item 14: GAME INFORMATION's advert (on its own)
    extend_track1(disc, ext)
    drop_znull(disc)                                                      # step 3: the new disc layout
    assert disc.file_entry(PSX_STAGE08_FILE) == PSX_STAGE08_ENTRY, 'unexpected STAGE08 table entry (already patched?)'
    nxt = disc.free[0]
    progress('build', 0, 6, 'Building the image')
    pbgm46, binfo = build_boss_intro_bank('WOOD1.PAC')
    pbgm47, finfo = build_music_bank('WOOD2.PAC')
    sat46, s46 = build_appear_bank('WOOD1.PAC', pbgm46)          # music 0x46 with Saturn music (placed after the others)
    sat48, _ = build_appear_bank('CUT1.PAC', build_boss_intro_bank('CUT1.PAC')[0])
    bgm = bgm_sel_blob(workdir)
    new, info = build_m2_overlay(disc.read(*PSX_STAGE08_ENTRY[:2]), workdir, BGM_VF_N)
    assert Psx.OVL_BASE + info['vf_off'] == M7E_MUSIC_VF and len(new) == info['vf_off'] + 12 * BGM_VF_N
    new += bytes(BGM_SEL - Psx.OVL_BASE - len(new)) + bgm
    lba46 = nxt + sectors(len(new)); lba47 = lba46 + sectors(len(pbgm46))
    vf = [(lba46, len(pbgm46), 4), (lba47, len(pbgm47), 4)]                                  # music 0x46/0x47
    info['overlay_sectors'] = place_overlay(disc, PSX_STAGE08_FILE, bytes(new), 'OVL/STAGE08.BIN', nxt)
    info.update(new_lba=nxt, new_size=len(new), pbgm46_lba=lba46, pbgm46_size=len(pbgm46),
                pbgm46_sectors=place_file(disc, lba46, pbgm46), **{'bank_' + k: v for k, v in binfo.items()})
    info.update(pbgm47_lba=lba47, pbgm47_size=len(pbgm47), pbgm47_sectors=place_file(disc, lba47, pbgm47),
                **{'bank47_' + k: v for k, v in finfo.items() if k not in ('layers', 'sfx')})
    nxt = lba47 + info['pbgm47_sectors']
    progress('build', 1, 6, 'Building the image')
    # ---- M4: Cut Man (STAGE09)
    e09 = disc.file_entry(PSX_STAGE09_FILE)
    ovl09 = disc.read(e09[0], e09[1])
    assert md5_bytes(ovl09) == KNOWN_MD5[('psx', 'OVL/STAGE09.BIN')], 'unexpected STAGE09 overlay (already patched?)'
    new9, info9 = build_m4_overlay(ovl09, Psx.OVL_BASE + info['vf_off'], workdir)
    new9 += bytes(BGM_SEL - Psx.OVL_BASE - len(new9)) + bgm
    pbgm48, i48 = build_boss_intro_bank('CUT1.PAC')       # music 0x48: CUT1 on PBGM29
    pbgm49, i49 = build_music_bank('CUT2.PAC')            # music 0x49: CUT2 converted whole
    lba48 = nxt + sectors(len(new9)); lba49 = lba48 + sectors(len(pbgm48))
    vf += [(lba48, len(pbgm48), 4), (lba49, len(pbgm49), 4)]                                 # music 0x48/0x49
    # both overlays: the four entries now, the PSX / Saturn pairs of 0x46 / 0x48 once the Saturn ones are placed
    new[info['vf_off']:info['vf_off'] + 48] = new9[info9['vf_off']:info9['vf_off'] + 48] = struct.pack('<12I', *[x for e in vf for x in e])
    assert info9['vf_off'] == info['vf_off']                                                 # one vf0 for every stage
    disc.write(info['new_lba'], info['vf_off'], new[info['vf_off']:info['vf_off'] + 48])      # STAGE08 is placed already
    info.update({'ovl09_' + k: v for k, v in info9.items()}, ovl09_lba=nxt, ovl09_size=len(new9),
                ovl09_sectors=place_moved_file(disc, PSX_STAGE09_FILE, bytes(new9), 'OVL/STAGE09.BIN', nxt))
    assert lba48 == nxt + info['ovl09_sectors']
    info.update(pbgm48_lba=lba48, pbgm48_size=len(pbgm48), pbgm48_sectors=place_file(disc, lba48, pbgm48),
                pbgm49_lba=lba49, pbgm49_size=len(pbgm49), pbgm49_sectors=place_file(disc, lba49, pbgm49),
                **{'bank48_' + k: v for k, v in i48.items()}, **{'bank49_' + k: v for k, v in i49.items() if k not in ('layers', 'sfx')})
    nxt = lba49 + info['pbgm49_sectors']
    m4 = patch_m4a(disc, nxt); nxt += m4['pac09_sectors']
    info.update({k if k.startswith('pac09') else 'm4_' + k: v for k, v in m4.items()})
    m8t = patch_m8_tengu_bank(disc, nxt); nxt += m8t['tengu_sectors']               # M8t3: the Saturn Tengu Man bank
    info.update(m8t)
    progress('build', 2, 6, 'Building the image')
    sat = {}                                                                        # every converted Saturn bank
    for m in sorted(saturn_music):
        sat[m] = (nxt, len(saturn_music[m])); nxt += place_file(disc, nxt, saturn_music[m])
    info['sat_music_sectors'] = sum(sectors(v[1]) for v in sat.values())
    lb46 = nxt; nxt += place_file(disc, nxt, sat46); lb48 = nxt; nxt += place_file(disc, nxt, sat48)   # music 0x46 / 0x48, Saturn
    pairs = struct.pack('<12I', lba46, len(pbgm46), 4, lb46, len(sat46), 4, lba48, len(pbgm48), 4, lb48, len(sat48), 4)
    for ol in (info['new_lba'], info['ovl09_lba']): disc.write(ol, info['vf_off'] + 48, pairs)
    info.update(sat46_lba=lb46, sat46_size=len(sat46), sat48_lba=lb48, sat48_size=len(sat48), pbgm46_lead=binfo['lead'],
                **{'sat46_' + k: v for k, v in s46.items() if k not in ('layers', 'sfx', 'size')})
    m7 = patch_m7a(disc, nxt, workdir, info['vf0'], (m8t['tengu_lba'], m8t['tengu_size']), sat); nxt += m7['m7_sectors']          # M7a/M7b: title BONUS MODE, bonus overlay, SLABO
    info.update({'m7_' + k: v for k, v in m7.items()})
    progress('build', 3, 6, 'Building the image')
    patch_music_hook(disc, info['vf0'])
    patch_sound_guard(disc)
    info.update(patch_music_noise_off(disc))
    info.update(patch_m2a(disc))
    m8p = patch_m8_placements(disc, nxt, workdir); nxt += m8p['ovl05_sectors']    # also drops floor bolts 19 and 38
    info.update({'m8p_' + k: v for k, v in m8p.items()})
    info.update(patch_m8_credits(disc))
    info.update(patch_m8_name_color(disc))
    info.update(patch_m8_whistle(disc))
    info.update(patch_wily_appear(disc))
    info.update(patch_m8_hud_head(disc))
    info.update(patch_m8_demos(disc))
    info.update(patch_m8_caustics(disc))                                        # item 8: the intro's caustic backdrop
    progress('build', 4, 6, 'Building the image')
    m8k = patch_m8_ticker(disc, nxt, workdir, jp); nxt += m8k['tk_sectors']   # M8t4 / item 11: stage-select toggles, boot screen
    info.update({'m8k_' + k: v for k, v in m8k.items()})
    m8w = patch_m8_water(disc, nxt, workdir); nxt += m8w['m8w_sectors']                # item 8: water effects
    if jp:                                                                         # step 2: the JP sound set
        js = patch_jp_sound(disc, nxt, jp, sat_jp, m8k, list(saturn_music.values()) + [m8t_tengu_bank()[0], pbgm47, pbgm49, sat46, sat48], cw_jp)
        nxt += js['jp_snd_sectors']; info.update(js)
        ents = struct.pack(f'<{3 * len(JP_CW_ORDER)}I', *[x for k in JP_CW_ORDER for x in (*js['jp_cw'][k], 4)])
        for ol in (info['new_lba'], info['ovl09_lba']): disc.write(ol, info['vf_off'] + 96, ents)
        bj = struct.pack('<12I', *[x for k in JP_CW_BONUS for x in (*js['jp_cw'][k], 4)])   # Bonus Mode's JP 0x46-0x49
        disc.write(info['m7_bonus_lba'], info['m7_music_vf_off'] + 48, bj)
        jm = patch_jp_movies(disc, nxt, jp, m8k); nxt += jm['jp_movie_sectors']; info.update(jm)   # step 3: the movies
        disc.write(info['m7_bonus_lba'], info['m7_gi_off'], struct.pack('<3I', *jp_gi_words(disc, jp, jm['jp_gi'][0])))   # item 14
        je = patch_jp_ending(disc, nxt, jp, m8k, jp_sat); nxt += je['jp_end_sectors']; info.update(je)     # step 4: the ending
        info.update(patch_jp_names(disc, jp, m8k))                                          # step 5: the names in the dialogue
    info.update(patch_resident(disc, (m8t['tengu_lba'], m8t['tengu_size']), sat, m8k['boot_screen'], workdir))   # resident code: water dispatcher, item 11
    info.update({'m8w_' + k if not k.startswith('m8w') else k: v for k, v in m8w.items()})
    info.update(patch_music_spu_low(disc))
    info.update(patch_music_seq_room(disc))
    progress('build', 5, 6, 'Building the image')
    for m, b in saturn_music.items():
        ch = {t: c for t, o, c in unpac_bytes(b)}
        assert len(ch[1]) <= info['seq_room'] and len(ch[0x201]) <= SPU_MUSIC_BODY_MAX_LOW, (hex(m), len(ch[1]), len(ch[0x201]))
    disc.sat_music = {**sat, PSX_TENGU_MUSIC: (m8t['tengu_lba'], m8t['tengu_size'])}
    info['sat_music'] = disc.sat_music
    for f in extra_patches:
        used, more = f(disc, nxt, workdir); nxt += used; info.update(more)
    if jp:                                                                         # items 15-16: the movie subtitles
        used, more = patch_movie_subs(disc, nxt, SUB_CARDS); nxt += used; info.update(more)   # (last: the EXE moves)
    disc.save(out_bin)
    progress('build', 6, 6, 'Building the image')
    info.update(sectors_changed=len(disc.touched), free_lba=nxt, free_sectors_left=disc.free[1] - nxt)
    return info

SAT_MUSIC_SPARE = 256                 # sectors kept free past the Saturn banks for the overlays that follow

def _check_build_sectors(new_bin, orig_bin):
    """check_build: the changed sectors (MSF header, Mode 2 Form 1, EDC/ECC), the music 0x46-0x49 files and the Tengu
    Man bank. Returns (S, disc, ins, n, out, tg, vf) for the later parts (n = the new image's bytes, out = the result)."""
    o = open(orig_bin, 'rb').read(); n = open(new_bin, 'rb').read(); S = 2352
    last = len(o) // S - 1; ins = (len(n) - len(o)) // S; assert ins > PSX_EXTEND_SECTORS and ins % 1024 == 0
    assert len(n) == len(o) + ins * S
    changed = 0; to_fix = []; form2 = []
    for k in range(len(n) // S):
        sec = n[k * S:(k + 1) * S]; m = k + 150
        src = o[k * S:(k + 1) * S] if k < last else (None if k < last + ins else o[(k - ins) * S:(k - ins + 1) * S])
        if k < last and sec == src: continue
        changed += 1
        assert sec[:12] == b'\x00' + b'\xff' * 10 + b'\x00' and sec[12:16] == bytes([_bcd(m // 4500), _bcd(m // 75 % 60), _bcd(m % 75), 2]), k
        if src is not None and k >= last:
            assert sec[16:] == src[16:], k              # track 1's last sector (ripper-quirk ECC): moved unchanged
            continue
        if sec[18] & 0x20: form2.append(k); continue     # only the JP movies' audio (_check_jp_movies)
        to_fix.append((k, sec))
    for (k, sec), fixed in zip(to_fix, fix_m2f1_many([x for _, x in to_fix])):
        assert fixed == sec, f'EDC/ECC sector {k}'
    disc = RawDisc(new_bin)
    vf, tails = {}, set()
    vf0 = disc.exe_words(PSX_BGM_FILE_SITES[0] + 12, 1)[0] & 0xFFFF    # ori a0, zero, vf0
    assert PSX_FILETAB + 12 * (vf0 + PSX_BGM_FIRST_NEW) == M7E_MUSIC_VF
    for idx in (PSX_STAGE08_FILE, PSX_STAGE09_FILE):
        lba, size, typ = disc.file_entry(idx); ovl = disc.read(lba, size)
        k = ovl.find(M2_MAGIC if idx == PSX_STAGE08_FILE else M4_MAGIC); assert k > 0
        a = M7E_MUSIC_VF - Psx.OVL_BASE
        for m in range(BGM_VF_N):                  # music 0x46-0x49, then 0x46 PSX / Saturn, 0x48 PSX / Saturn, then JP
            vf.setdefault(0x46 + m if m < 4 else ('pair', m - 4) if m < 8 else ('jp', m - 8), set()).add(struct.unpack('<3I', ovl[a + 12 * m:a + 12 * m + 12]))
        tails.add(ovl[BGM_SEL - Psx.OVL_BASE:])
    p46, p48 = build_boss_intro_bank('WOOD1.PAC')[0], build_boss_intro_bank('CUT1.PAC')[0]
    want = {0x46: p46, 0x47: build_music_bank('WOOD2.PAC')[0], 0x48: p48, 0x49: build_music_bank('CUT2.PAC')[0],
            ('pair', 0): p46, ('pair', 1): build_appear_bank('WOOD1.PAC', p46)[0],
            ('pair', 2): p48, ('pair', 3): build_appear_bank('CUT1.PAC', p48)[0]}
    for m, es in vf.items():
        assert len(es) == 1, (m, es)               # one vf0 for every stage: same entries in both overlays
        if m[0] == 'jp' if isinstance(m, tuple) else False: continue    # the JP entries: _check_jp_sound
        lba, size, typ = next(iter(es))
        assert typ == 4 and size == len(want[m]) and disc.read(lba, size) == want[m], m
    assert tails == {bgm_sel_blob()}, 'bgm_sel in the stage overlays'
    assert next(iter(vf[('pair', 1)]))[0] >= disc.exe_words(MUS_DATA + MUS_SATBASE, 1)[0] > next(iter(vf[('pair', 0)]))[0]
    jvf = [next(iter(vf[('jp', k)])) for k in range(BGM_VF_N - 8)]
    vf = {m: e for m, e in vf.items() if not isinstance(m, tuple)}
    out = dict(sectors_checked=changed, music={hex(m): next(iter(e)) for m, e in sorted(vf.items())}, jp_vf=jvf, form2=form2)
    tg = find_m8_tengu_bank(disc)                    # M8t3: the Saturn Tengu Man bank = a fresh build; the music-5
    assert tg is not None, 'Saturn Tengu Man bank'   # entry is the PSX's (default) or points at that bank
    e5 = disc.file_entry(PSX_TENGU_FILE)
    assert e5 == RawDisc(orig_bin).file_entry(PSX_TENGU_FILE) or e5 == (*tg, 4), 'music 5 file entry'
    out['tengu_bank'] = tg; out['tengu_saturn'] = e5[:2] == tg
    return S, disc, ins, n, out, tg, vf

def _check_build_layout(S, disc, ins, n, orig_bin, out):
    """check_build: the full-disc layout (track 2 after the new track 1 and its pregap; entry 138, the ISO extents and
    the PVD size moved by the inserted sectors). Returns (od,), the original disc."""
    # full-disc layout: with separate track files track 2 (END1.DA) starts after the new track 1 plus its
    # 150-sector pregap; entry 138, END1.DA's ISO extent and the PVD size moved by the inserted sectors (ZNULL.DAT's
    # record is cleared: drop_znull)
    od = RawDisc(orig_bin); pv = lambda d: struct.unpack('<I', d.read(16, 84)[80:84])[0]
    lba138 = disc.file_entry(PSX_END1_FILE)[0]
    assert lba138 == len(n) // S + 150 == disc.iso_record('END1.DA')[2] == od.file_entry(PSX_END1_FILE)[0] + ins, 'END1.DA position'
    try: disc.iso_record('ZNULL.DAT'); assert False, 'ZNULL.DAT record'          # step 3: track 3 left off
    except KeyError: pass
    rl_, ro_ = od.iso_record('ZNULL.DAT')[:2]
    assert not any(disc.read(rl_, 2048)[ro_:]), 'root directory without ZNULL.DAT'
    assert pv(disc) == lba138 + -(-disc.iso_record('END1.DA')[3] // 2048) == od.iso_record('ZNULL.DAT')[2] - 150 + ins, 'PVD size'
    out['end1_lba'] = lba138
    for st in m8p_stages():                              # M8 items 1/2: chunk 0x0A = the Saturn's list; other chunks
        ext, sz, chunks = pac_locate(disc, f'STDATA/{st}.PAC'); oe, osz, _ = pac_locate(od, f'STDATA/{st}.PAC')
        t, off, cn = next(c for c in chunks if c[0] == 0xA)
        new_pac = jpn_unpac(disc.read(ext, sz))         # (with the JP disc the text carries step 5's records: _check_jp_names)
        assert new_pac[off:off + cn] == m8p_chunk(st), st
        assert m5_bolt19() not in new_pac[off:off + cn], st
        if st in M8WC_STAGES:                            # (item 8: rebuilt with the caustic backdrop, same size and LBA)
            old_pac = bytearray(od.read(oe, osz)); _, ooff, ocn = next(c for c in pac_locate(od, f'STDATA/{st}.PAC')[2] if c[0] == 0xA)
            old_pac[ooff:ooff + ocn] = m8p_chunk(st)
            assert (ext, sz) == (oe, osz) and new_pac == m8wc_pac(bytes(old_pac), st)[0], st
        elif st[:7] not in ('STAGE08', 'STAGE09'):        # (STAGE08/09.PAC are rebuilt by M2a / M4a)
            old_pac = od.read(oe, osz)
            assert (ext, sz) == (oe, osz) and new_pac[:off] == old_pac[:off] and new_pac[off + cn:] == old_pac[off + cn:], st
    e5 = disc.file_entry(PSX_STAGE05_FILE)
    want5, i5 = build_m8_bat_overlay(od.read(*od.file_entry(PSX_STAGE05_FILE)[:2]))
    assert disc.read(e5[0], e5[1]) == want5 and disc.iso_record('OVL/STAGE05.BIN')[2:] == (e5[0], e5[1]), 'STAGE05 overlay (bat)'
    out['m8_placements'] = len(m8p_stages()); out['m8_bat'] = (e5[0], e5[1])
    t8 = m8d_tables()                                      # item 7: PDEMO00-04 = Saturn lists + converted records
    for st in M8D_DEMOS:
        ext, sz, chunks = pac_locate(disc, f'STDATA/{st}.PAC'); oe, osz, ochunks = pac_locate(od, f'STDATA/{st}.PAC')
        assert (ext, sz) == (oe, osz) and (chunks == ochunks or st in M8WC_STAGES), st
        new_pac, old_pac = disc.read(ext, sz), od.read(oe, osz); want = bytearray(old_pac)
        for typ, c in ((0xA, m8p_chunk(st)), (0x11, m8d_chunk(st, t8))):
            ty, off, n = next(x for x in ochunks if x[0] == typ); want[off:off + n] = c
        if st in M8WC_STAGES: want = m8wc_pac(bytes(want), st)[0]
        assert new_pac == bytes(want), st
    out['m8_demos'] = len(M8D_DEMOS)
    for name, idx, lui in M8W_STAGES:                     # item 8: the water overlays = fresh builds
        e = disc.file_entry(idx)
        assert disc.read(e[0], e[1]) == build_m8w_overlay(od, name, idx, lui)[0] and disc.iso_record(f'OVL/{name}.BIN')[2:] == (e[0], e[1]), name
    out['m8_water'] = [disc.file_entry(idx)[:2] for _, idx, _ in M8W_STAGES]
    for a, n in ((RES_KEEP_TITLE_LOAD, 2), (RES_KEEP_MOVIE_SKIP, 7)):   # the title's DEMO.BIN load and the movie player: the game's own
        assert disc.exe_words(a, n) == od.exe_words(a, n), f'game code at {a:#x} changed'
    rr_new, rr_old = disc.exe_words(M8W_RR, M8W_RR_LEN // 4), od.exe_words(M8W_RR, M8W_RR_LEN // 4)
    assert sum(x != y for x, y in zip(rr_new, rr_old)) == 4, 'layer renderer: only the four dispatcher words change'
    return od,

def _check_build_patches(demo_tail, disc, od, out, saturn_music, tg, vf, jp=None, jp_sat=None):
    """check_build: the patched code and data: DEMO.BIN and its slot, the overlays' hooks, the layer renderer, the HUD;
    adds to out."""
    # M7a: DEMO.BIN rebuilt; its virtual entry points at the bonus overlay. M8t4: the ticker code follows the M7 code and
    # DEMO.BIN sits in a PSX_DEMO_SLOT_M8K-sector slot in the free area (the rest of the slot zero but a test image's own tail)
    e8, o8 = disc.file_entry(PSX_DEMO_FILE), od.file_entry(PSX_DEMO_FILE)
    assert e8[0] >= PSX_FREE_LBA[0] and e8[2] == o8[2] and e8[1] <= PSX_DEMO_SLOT_M8K * 2048, 'DEMO.BIN entry'
    assert disc.iso_record('OVL/DEMO.BIN')[2:] == (e8[0], e8[1]), 'DEMO.BIN ISO record'
    assert disc.read(e8[0], PSX_DEMO_SLOT_M8K * 2048)[e8[1]:] == bytes(PSX_DEMO_SLOT_M8K * 2048 - e8[1]), 'DEMO.BIN slot'
    pairs = tuple(sorted(saturn_music))
    want_demo, want_bonus, i7 = build_m7_overlays(od.read(*o8[:2]), None, pairs)
    demo = disc.read(*e8[:2])
    m7len = len(want_demo)
    tail, ti = m8k_demo_tail(m7len)
    bdata, _ = boot_data(jp)                               # item 11: the boot screen's data after DEMO.BIN's slot
    vo = ti['boot_vf_off']
    assert demo[m7len + vo:m7len + vo + 12] == struct.pack('<3I', e8[0] + PSX_DEMO_SLOT_M8K, len(bdata), 0), 'boot data entry'
    assert disc.read(e8[0] + PSX_DEMO_SLOT_M8K, len(bdata)) == bdata, 'boot data'
    tail = tail[:vo] + demo[m7len + vo:m7len + vo + 12] + tail[vo + 12:]
    nw_ = 5 * JP_SWITCH_N; lo_ = ti['boot_labo_off']; lw_ = struct.unpack_from(f'<{nw_}I', demo, m7len + lo_)
    jm_, js_, jc_ = ti['boot_jmus_off'], ti['boot_jspu_off'], ti['jcred_off']
    if jp:                                                 # README item 15: the JP-logo files and their switch
        jl_ = e8[0] + PSX_DEMO_SLOT_M8K + (len(bdata) + 2047) // 2048
        for k_, (name, (b_, i_)) in enumerate(jp_logo_files(jp)):
            w_ = lw_[5 * k_:5 * k_ + 5]; ent_ = disc.exe_words(w_[0], 2)
            assert w_ == (w_[0], ent_[0], ent_[1], jl_, len(b_)) \
                and (w_[0] - PSX_FILETAB) % 12 == 0 and tuple(ent_) == disc.iso_record(name)[2:] \
                and disc.read(jl_, len(b_)) == b_, 'JP file ' + name
            jl_ += (len(b_) + 2047) // 2048
        pr_ = 5 * len(JP_LOGO_FILES)
        out.update(_check_jp_sound(disc, jp, saturn_music, lw_[pr_:pr_ + 5], demo[m7len + jm_:m7len + jm_ + JP_MUS_N],
                                   struct.unpack_from('<I', demo, m7len + js_)[0], jp_sat, out['jp_vf']))
        pe_ = pr_ + 5 + 5 * (PSX_MOVIE_N + 1)
        out.update(_check_jp_movies(disc, jp, lw_[pr_ + 5:pe_], out['form2']))
        assert tuple(lw_[pe_ + 5 * JP_END_ROWS:]) == tuple(jp_name_rows(disc, jp)), 'JP pause name rows'
        out.update(_check_jp_ending(disc, jp, lw_[pe_:pe_ + 5 * JP_END_ROWS], demo[m7len + jc_:m7len + jc_ + 4 * JP_CRED_W], Psx.OVL_BASE + m7len + jc_, jp_sat))
    else: assert out['jp_vf'] == [(0, 0, 0)] * (BGM_VF_N - 8) and lw_ == (0,) * nw_ and not out['form2'] and not any(demo[m7len + jm_:m7len + jm_ + JP_MUS_N] + demo[m7len + js_:m7len + js_ + 4] + demo[m7len + jc_:m7len + jc_ + 4 * JP_CRED_W]), 'JP words without the JP disc'
    out.update(_check_jp_names(disc, jp))
    tv_ = ti['tv_off']; assert list(struct.unpack_from('<4I', demo, m7len + tv_)) == title_voice_words(od, jp), 'title voice words'
    assert disc.exe_words(M8K_TITLE_VOICE, 5) == [3 << 26 | (ti['title_voice'] >> 2) & 0x3FFFFFF, m_r(3, 0, 4, 0, 0x21), 0, 0, 0], 'title voice call'
    for o_, n_ in ((lo_, 4 * nw_), (jm_, JP_MUS_N), (js_, 4), (jc_, 4 * JP_CRED_W), (tv_, 16)): tail = tail[:o_] + demo[m7len + o_:m7len + o_ + n_] + tail[o_ + n_:]
    assert demo[m7len:m7len + len(tail)] == tail, 'DEMO.BIN: M8t4 ticker code'
    sat_pl, nxt = {}, tg[0] + sectors(tg[1])               # item 11: the Saturn banks as build_image places them
    for m in sorted(saturn_music): sat_pl[m] = (nxt, len(saturn_music[m])); nxt += sectors(len(saturn_music[m]))
    rw, _ = resident_writes(od, tg, sat_pl, ti['boot_screen'])   # resident code + tables + the words pointed at it
    for a, b in rw: assert disc.exe_read(a, len(b)) == b, f'resident write at {a:#x}'
    out['resident'] = [(hex(a), len(b)) for a, b in rw]
    assert disc.exe_words(M8K_INIT_CALL, 1) == od.exe_words(M8K_INIT_CALL, 1), 'stage-select init call (the game\'s stream of file 0x72)'
    assert disc.exe_words(M8K_RENDER_CALL, 1)[0] == 3 << 26 | (ti['tk_frame'] >> 2) & 0x3FFFFFF, 'stage-select render call (tk_frame)'
    assert disc.exe_words(M8K_REC3_CALL, 1)[0] == 3 << 26 | (ti['title_rec3'] >> 2) & 0x3FFFFFF, 'title record 3 call (title_rec3)'
    assert all(disc.exe_words(a, 1)[0] == 0 and fp(od.exe_words(a, 1)[0]) == f for a, f in M8K_REC_ALL), 'title init: title_rec3 for every record'
    out['m8_ticker'] = (e8[0], ti['tk_frame'], ti['tk_ovl_size'])
    full = m7len + len(tail)
    if demo_tail is not None and len(demo) > full: out.update(demo_tail(disc, full, demo))
    else: assert len(demo) == full, 'DEMO.BIN size'
    demo = demo[:m7len]
    vl, vs, vt = struct.unpack('<3I', demo[i7['vf_off']:i7['vf_off'] + 12])
    want_demo[i7['vf_off']:i7['vf_off'] + 12] = struct.pack('<3I', vl, vs, vt)
    bonus = disc.read(vl, vs); so = i7['slabo_vf_off']; sl, ss, _ = struct.unpack('<3I', bonus[so:so + 12])
    io = i7['ill_vf_off']; ill = [struct.unpack('<3I', bonus[io + 12 * k:io + 12 * k + 12]) for k in range(M7C_ILL_COUNT)]
    lo_ = i7['letter_vf_off']; lfiles = m7d_letter()[0]
    let = [struct.unpack('<3I', bonus[lo_ + 12 * k:lo_ + 12 * k + 12]) for k in range(len(lfiles))]
    want_bonus = bytearray(want_bonus); want_bonus[so:so + 12] = bonus[so:so + 12]
    want_bonus[io:io + 12 * M7C_ILL_COUNT] = bonus[io:io + 12 * M7C_ILL_COUNT]
    want_bonus[lo_:lo_ + 12 * len(lfiles)] = bonus[lo_:lo_ + 12 * len(lfiles)]
    mo = i7['music_vf_off']                       # M7e: the overlay's copy of the music 0x46-0x49 entries = the stage overlays'
    assert [struct.unpack_from('<3I', bonus, mo + 12 * k) for k in range(4)] == [next(iter(vf[m])) for m in range(0x46, 0x4A)], 'bonus music entries'
    jvf = dict(zip(JP_CW_ORDER, out.pop('jp_vf')))       # with JAPANESE: the stage overlays' JP entries (zero without the JP disc)
    assert [struct.unpack_from('<3I', bonus, mo + 48 + 12 * k) for k in range(4)] == [jvf[k] for k in JP_CW_BONUS], 'bonus JP music entries'
    want_bonus[mo:mo + 96] = bonus[mo:mo + 96]
    go_ = i7['gi_off']                            # item 14: GAME INFORMATION's advert (zero without the JP disc)
    assert list(struct.unpack_from('<3I', bonus, go_)) == (jp_gi_words(disc, jp, out['jp_gi'][0]) if jp else [0, 0, 0]), 'GAME INFORMATION entry'
    want_bonus[go_:go_ + 12] = bonus[go_:go_ + 12]
    so_, ne = i7['st_off'], i7['st_entries']; satm = {}   # the sound test's table = the placed banks / the user's PSX entries
    for k, (i, m, v) in enumerate(m8s_names(pairs)['entries']):
        a, l, z = struct.unpack_from('<3I', bonus, so_ + 12 * k)
        if v == 2: assert (a, l, z) == (0, 0, 0); continue
        assert a == PSX_FILETAB + 12 * (0x17 + m)
        if v == 0: assert (l, z) == od.file_entry(0x17 + m)[:2], hex(m)
        else: satm[m] = (l, z)
    assert satm.pop(PSX_TENGU_MUSIC) == tg and set(satm) <= set(pairs)
    for m, (l, z) in satm.items(): assert disc.read(l, z) == saturn_music[m] and (l, z) == sat_pl[m], hex(m)
    want_bonus[so_:so_ + 12 * ne] = bonus[so_:so_ + 12 * ne]
    out['sat_music'] = satm
    assert demo == bytes(want_demo) and bonus == bytes(want_bonus), 'DEMO.BIN / bonus overlay'
    assert sl == vl + (vs + 2047) // 2048 and disc.read(sl, ss) == m7b_slabo_pac(pairs), 'converted SLABO.PAC'
    il0 = sl + (ss + 2047) // 2048                       # M7c: ILL00-29 follow SLABO, 33 sectors each
    for k, (l, sz, t) in enumerate(ill):
        assert (l, sz) == (il0 + 33 * k, M7C_ILL_BYTES) and disc.read(l, sz) == m7c_ill_file(k), f'ILL{k:02d}'
    out['m7c_ill'] = (il0, 33 * M7C_ILL_COUNT)
    l0 = lb = il0 + 33 * M7C_ILL_COUNT                    # M7d: the LETTER files follow ILL29
    for k, (l, sz, t) in enumerate(let):
        assert (l, sz, t) == (lb, len(lfiles[k]), 0x14) and disc.read(l, sz) == lfiles[k], f'LETTER file {k}'
        lb += (sz + 2047) // 2048
    out['m7d_letter'] = (l0, lb - l0)
    assert disc.exe_words(0x800FF1B0, 1)[0] == 2 << 26 | (i7['title_hook'] >> 2) & 0x3FFFFFF, 'title hook'
    assert disc.exe_words(0x800FEFD4, 1)[0] == 3 << 26 | (i7['title_confirm'] >> 2) & 0x3FFFFFF, 'title confirm (ANIMATION input)'
    out['m7_bonus'] = (vl, vs); out['m7b_slabo'] = (sl, ss)
    ext, sz, _ = pac_locate(disc, 'STDATA/SELECT.PAC'); oe, osz, _ = pac_locate(od, 'STDATA/SELECT.PAC')
    assert (ext, sz) == (oe, osz) and disc.read(ext, sz) == m8n_select_pac(od.read(oe, osz)), 'SELECT.PAC (boss-intro name)'
    out['m8_name_color'] = (ext, sz)
    ext, sz, _ = pac_locate(disc, M8W_PAC); oe, osz, _ = pac_locate(od, M8W_PAC)
    assert (ext, sz) == (oe, osz) and disc.read(ext, sz) == m8w_pbgm35(od.read(oe, osz)), 'PBGM35.PAC (whistle)'
    out['m8_whistle'] = (ext, sz)
    ext, sz, _ = pac_locate(disc, WAP_PAC); oe, osz, _ = pac_locate(od, WAP_PAC); se, ssz, _ = pac_locate(od, WAP_SRC)
    assert (ext, sz) == (oe, osz) and disc.read(ext, sz) == wap_pbgm3f(od.read(oe, osz), od.read(se, ssz)), 'PBGM3F.PAC (Wily Appear)'
    out['wily_appear'] = (ext, sz)
    hx = M8H_PSX_LIST + 8 * M8H_PSX_HEAD                  # README item 5: the head icon's x = the Saturn's, the rest of the list as on the disc
    assert struct.unpack('<H', disc.exe_read(hx, 2))[0] == m8h_head_x() and disc.exe_read(M8H_PSX_LIST, 72)[2:] == od.exe_read(M8H_PSX_LIST, 72)[2:], 'HUD head icon'
    ow, nw = od.exe_words(M8H_PSX_DIGIT, 1)[0], disc.exe_words(M8H_PSX_DIGIT, 1)[0]
    assert nw == (ow & 0xFFFF0000) | m8h_digit_x(), 'HUD lives digit'
    out['m8_hud'] = (m8h_head_x(), m8h_digit_x())

def _check_jp_names(disc, jp):
    """check_build: every stage PAC = its US PAC with step 5's text records (with the JP disc) or the US PAC (without)."""
    n = 0
    for st in m8p_stages():
        ext, sz, _ = pac_locate(disc, f'STDATA/{st}.PAC'); pac = disc.read(ext, sz); us = jpn_unpac(pac)
        assert pac == (jpn_pac(us, st) if jp else us), 'step 5 text ' + st
        n += pac != us
    return dict(jpn_pacs=n)

def _check_jp_movies(disc, jp, rows, form2):
    """check_build, step 3: the JP movies (raw sectors byte for byte from the JP disc after the header, every Form-2
    sector of the build one of theirs) and their switch rows."""
    lbas = [rows[5 * k + 3] for k in range(PSX_MOVIE_N)]
    assert tuple(rows) == tuple(jp_movie_rows(disc, jp, lbas)), 'JP movie rows'
    secs = set()
    for (e, ext, n), l_ in zip(jp_movie_list(jp), lbas):
        raw = jp_movie_raw(jp, ext, n); secs.update(range(l_, l_ + n))
        for k in range(n):
            o = (l_ + k) * 2352
            assert disc.d[o + 12:o + 16] == m2_header(l_ + k) and disc.d[o + 16:o + 2352] == raw[k * 2352 + 16:(k + 1) * 2352], f'JP movie {e} sector {k}'
    gx, gn = jp_gi_extent(jp); gl = lbas[-1] + jp_movie_list(jp)[-1][2]   # item 14: GAME INFORMATION's advert after them
    raw = jp_movie_raw(jp, gx, gn); secs.update(range(gl, gl + gn))
    for k in range(gn):
        o = (gl + k) * 2352
        assert disc.d[o + 12:o + 16] == m2_header(gl + k) and disc.d[o + 16:o + 2352] == raw[k * 2352 + 16:(k + 1) * 2352], f'JP advert sector {k}'
    assert set(form2) <= secs and len(secs) == sum(n for _, _, n in jp_movie_list(jp)) + gn, 'Form-2 sectors outside the JP movies'
    return dict(jp_movies=list(zip(lbas, [n for _, _, n in jp_movie_list(jp)])), jp_gi=(gl, gn), jp_movie_form2=len(form2))

def _check_jp_ending(disc, jp, rows, cred, cred_at, jp_sat):
    """check_build, step 4: the JP ENDING.PAC copy (= a fresh build from the image's own ENDING.PAC), the credits'
    page state copy in DEMO.BIN and the three switch rows."""
    rl, ro, ext, sz = disc.iso_record('STDATA/ENDING.PAC')
    pac = jp_ending_pac(disc.read(ext, sz), jp, jp_sat)
    assert tuple(rows) == tuple(jp_end_rows(disc, jp, rows[3], len(pac), cred_at)), 'JP ending rows'
    assert disc.read(rows[3], len(pac)) == pac, 'JP ENDING.PAC'
    assert cred == struct.pack(f'<{JP_CRED_W}I', *jp_cred_words(disc, jp, cred_at, jp_sat)), 'JP credits page state'
    bad = check_r3000(cred, cred_at); assert not bad, bad
    return dict(jp_ending=(rows[3], len(pac)), jp_end_song=tuple(rows[8:10]), jp_cred=cred_at)

def _check_jp_sound(disc, jp, saturn_music, row, tab, spu, jp_sat, jvf):
    """check_build, step 2: the JP sound set as patch_jp_sound places it (PCOMMON's switch row, the JP tables and
    every file they reach, the music bank's JP SPU address)."""
    jf, pc = jp_sound(jp); sat_jp = jp_sat_music_banks(jp, saturn_music)
    ent = PSX_FILETAB + 12 * psx_pcommon_file()
    assert row == (ent, *disc.exe_words(ent, 2), row[3], len(pc)) and disc.read(row[3], len(pc)) == pc, 'JP PCOMMON row'
    assert spu == jp_music_spu(jp)[0], 'JP music SPU address'
    pl, sl = struct.unpack_from('<2I', tab, 0); l_ = pl
    for n in range(MUS_N):
        e = disc.file_entry(0x17 + n); us = open(os.path.join(PSX_FILES, 'SOUND', f'PBGM{n:02X}.PAC'), 'rb').read()
        want = jf[n] if jf[n] != us else disc.read(e[0], e[1])
        assert tab[MUS_PSXSEC - MUS_PSXBASE + n] == sectors(len(want)) and disc.read(l_, len(want)) == want, f'JP PBGM{n:02X}'
        l_ += sectors(len(want))
    assert row[3] == l_ and sl == l_ + sectors(len(pc)), 'JP sound set layout'
    l_ = sl
    for m in [PSX_TENGU_MUSIC] + sorted(m for m in sat_jp if m != PSX_TENGU_MUSIC):
        assert tab[MUS_SATSEC - MUS_PSXBASE + m] == sectors(len(sat_jp[m])) and disc.read(l_, len(sat_jp[m])) == sat_jp[m], f'JP Saturn bank {m:#x}'
        l_ += sectors(len(sat_jp[m]))
    assert sum(tab[MUS_SATSEC - MUS_PSXBASE:]) == l_ - sl, 'JP Saturn sectors'
    cw = jp_cw_banks(jp, jp_sat)                         # music 0x46-0x49 with JAPANESE: the overlays' JP entries
    for k, e in zip(JP_CW_ORDER, jvf):
        assert e == (l_, len(cw[k]), 4) and disc.read(l_, len(cw[k])) == cw[k], 'JP music ' + k
        l_ += sectors(len(cw[k]))
    return dict(jp_sound=(pl, l_ - pl), jp_sat_changed=sum(1 for m in sat_jp if m != PSX_TENGU_MUSIC and sat_jp[m] != saturn_music[m]))

def check_build(orig_bin, new_bin, demo_tail=None, saturn_music=None, jp=None, jp_sat=None):
    """Independent check of a build: every sector that differs from the original (after the track-1 insertion) has a
    valid MSF header for its position, Mode 2 Form 1 (Form 2 only in the JP movies' audio) and valid EDC/ECC (inserted
    sectors included; track 1's moved last sector unchanged apart from its header);
    the stage overlays' music entries 0x46-0x49 point at files equal to freshly built PBGM46-49. demo_tail(disc,
    want_len, demo) -> info: accepts code appended to DEMO.BIN (none in the release build). saturn_music: the converted
    Saturn banks the build placed (None = sat_music_banks()). jp, jp_sat: the JP discs' Track 1s when the build had them
    (the JP sets and the subtitle EXE are checked too). Returns a dict (raises AssertionError on a failure)."""
    if saturn_music is None: saturn_music = sat_music_banks()
    S, disc, ins, n, out, tg, vf = _check_build_sectors(new_bin, orig_bin)
    od, = _check_build_layout(S, disc, ins, n, orig_bin, out)
    _check_build_patches(demo_tail, disc, od, out, saturn_music, tg, vf, jp, jp_sat)
    if jp: out.update(_check_subs(disc))                  # items 15-16: the subtitle EXE
    return out

# ----------------------------------------------------------------- sound banks (audio survey)
# Saturn "sound bank" PACs (STxx, BSxxB/C, WOOD1/2, CUT1/2, ...): chunk 0x201 = sound-ID table (8 bytes per ID; byte 0 =
# bank number, byte 3 = sequence number in the bank) and chunk 0x203 = Sega TON (tones; sample addresses relative to
# the chunk) + a Sega SEQ bank at offset 0x26000 (u16 song count, u32 song offsets). COMMON.PAC: 0x200 table + 0x202.
# Music command n (h_0600C610 / PSX 0x800FCB80) loads bank n+1; sound IDs >= 0x50 (PSX: >= 0x51) index the current
# bank's table at id - 0x50. PSX: SOUND/PBGMnn.PAC = Saturn bank n+1 (chunks 5 table, 4 VAB header, 0x201 VAB body,
# 1 SEQ), file-table entries 23 + n (70 files: n = 0x00-0x45). WOOD1/WOOD2/CUT1/CUT2 (banks 0x47-0x4A = music
# 0x46-0x49) have no PSX counterpart.
SAT_SEQ_OFFSET = 0x26000

def sat_bank_chunks(name):
    """(ID table chunk 0x201/0x200, TON+SEQ chunk 0x203/0x202) of a Saturn sound bank."""
    ch = pac_chunks('sat', name)
    return ch.get(0x201) or ch.get(0x200), ch.get(0x203) or ch.get(0x202)

@functools.lru_cache(maxsize=None)
def sat_sound_bank(name):
    """Summarize a Saturn sound bank: bank number, sound ids, song list and sample byte count."""
    tab, ton = sat_bank_chunks(name)
    ids = {k: tab[8 * k:8 * k + 8] for k in range(len(tab) // 8) if any(tab[8 * k:8 * k + 8])}
    seq = None
    if ton and len(ton) > SAT_SEQ_OFFSET + 2:
        n = struct.unpack('>H', ton[SAT_SEQ_OFFSET:SAT_SEQ_OFFSET + 2])[0]
        seq = [struct.unpack('>I', ton[SAT_SEQ_OFFSET + 2 + 4 * k:SAT_SEQ_OFFSET + 6 + 4 * k])[0] for k in range(n)] if 0 < n < 64 else None
    return dict(bank=tab[0], ids=ids, songs=seq, sample_bytes=len(ton[:SAT_SEQ_OFFSET].rstrip(b'\0')) if ton else 0)

def sat_ton_voices(name):
    """Saturn TON voices of a sound bank: list per voice of layers (lo_note, hi_note, sa, nbytes, is_8bit, sample_bytes).
    Layer = 0x20 bytes: note range, u16 flags (bit 4 = 8-bit PCM, bits 0-3 = SA 19:16), SA, LSA, LEA (sample count)."""
    t = sat_bank_chunks(name)[1]
    o = struct.unpack('>H', t[0:2])[0]
    hdr = [struct.unpack('>H', t[i:i + 2])[0] for i in range(0, o, 2)]
    out = []
    for v in hdr[4:]:
        lay = []
        for l in range(t[v + 2] + 1):
            L = t[v + 4 + 0x20 * l:v + 4 + 0x20 * (l + 1)]
            fl, sa, lsa, lea = struct.unpack('>4H', L[2:10]); sa |= (fl & 0xF) << 16
            nb = lea * (1 if fl & 0x10 else 2)
            lay.append((L[0], L[1], sa, nb, bool(fl & 0x10), t[sa:sa + nb]))
        out.append(lay)
    return out

def sat_bank_song(name, k):
    """Raw Sega SEQ bytes of song k in a Saturn sound bank (up to the next song's offset)."""
    t = sat_bank_chunks(name)[1]; songs = sat_sound_bank(name)['songs']
    end = songs[k + 1] if k + 1 < len(songs) else len(t) - SAT_SEQ_OFFSET
    return t[SAT_SEQ_OFFSET + songs[k]:SAT_SEQ_OFFSET + end]

# ----------------------------------------------------------------- PSX sound banks (PBGM46 / music hook)
# PSX PBGMnn.PAC (file-table entry 23 + n, loaded by play_bgm 0x800FCB80 / 0x800FCA4C into dest table 0x801378BC):
#   chunk 5 -> 0x8016FB34 sound-ID table, 4 bytes per ID (index = sound ID; Saturn bank ID i -> index i + 0x50):
#             [bank | 0x80, 0x10 + note // 15 (VAB program; bit 7 = take pan from the tone), (note % 15) << 4 | priority,
#              0x10 | Saturn byte 1 (SPU voice, & 0x1F)]; play 0x800FCEB4 keys on tone (program, note % 15) with
#              SsUtKeyOnV(voice, vab, prog, tone, key = tone min key (= 60 + tone), fine = tone shift, vol = tone vol).
#   chunk 4 -> 0x801BE9AC VAB header ('pBAV' v7), chunk 0x201 -> SPU (VAB body), chunk 1 -> 0x801B29AC SEQ ('pQES').
# Saturn TON voice 0 = the bank's one-shot sounds (note k played by the one-sound song of each ID); its layer byte 25
# = base note B: Saturn rate = 44100 * 2^((k - B) / 12). Capcom upsampled these 2x (Saturn 8-bit signed -> 16-bit).
VAG_FILTERS = ((0, 0), (60, 0), (115, -52), (98, -55), (122, -60))
PSX_BGM_FILE_SITES = (0x800FCABC, 0x800FCC70)            # sll/lui/addu/lw a0,0x7714(at) ... jal 0x800FB9C0; nop
PSX_BGM_LOOP_SITES = ((0x800FCB2C, 2), (0x800FCC0C, 3), (0x800FCD28, 3))   # (site, index register: 2 = v0, 3 = v1)
PSX_BGM_FIRST_NEW = 0x46              # music numbers >= this use our virtual file entries

def vag_encode(pcm):
    """16-bit samples -> one-shot PSX ADPCM in Capcom's layout: a zero block, data blocks (first flagged 4, last
    flagged 1 = end + mute), then the silent block 00 07 77..77."""
    pcm = list(pcm) + [0] * (-len(pcm) % 28)
    out = bytearray(16); s1 = s2 = 0
    nblk = len(pcm) // 28
    for b in range(nblk):
        err, f, sh, nib, s1, s2 = _vag_block(pcm[28 * b:28 * b + 28], s1, s2)
        flag = 4 if b == 0 else (1 if b == nblk - 1 else 0)
        if nblk == 1: flag = 5
        blk = bytearray([(f << 4) | sh, flag]) + bytes(((nib[2 * k] & 15) | ((nib[2 * k + 1] & 15) << 4)) for k in range(14))
        out += blk
    out += bytes([0, 7]) + bytes([0x77] * 14)
    return bytes(out)

def psx_pbgm(n):
    """Return the chunks of the PSX music PAC with the given number as a {type: bytes} dict."""
    return {t: b for t, o, b in unpac(os.path.join(PSX_FILES, 'SOUND', f'PBGM{n:02X}.PAC'))}

def sound_id_table(sat_name, size, tone_of):
    """PSX chunk-5 sound-ID table for a converted bank (index = Saturn ID + 0x50; reference §Sound): one-shot note ->
    program 16 + tone // 15, tone % 15; muted notes (not in tone_of) get no entry (play 0x800FCEB4 ignores them)."""
    bank = sat_sound_bank(sat_name)['bank']; ids = bytearray(size)
    for i, e, prog, note in sat_bank_sounds(sat_name):
        assert prog == 0 and 4 * (i + 0x50) + 4 <= size
        if note not in tone_of: continue
        k = tone_of[note]
        ids[4 * (i + 0x50):4 * (i + 0x50) + 4] = bytes([bank | 0x80, 0x10 + k // 15, ((k % 15) << 4) | (e[4] & 15), 0x10 | e[1]])
    return bytes(ids)

def vab_split(hdr, body):
    """VAB header + body -> dict(head, progs, tones, vags): the header fields, the 128 programs (16 bytes each), 16 tones
    per program (32 bytes each) and the VAG list."""
    magic, ver, vid, _, res, ps, ts, vs = struct.unpack('<4sIIIHHHH', hdr[:0x18])
    assert magic == b'pBAV' and ver in (6, 7)
    progs = [bytearray(hdr[0x20 + 16 * i:0x30 + 16 * i]) for i in range(128)]
    tones = [[bytearray(hdr[0x820 + 512 * p + 32 * t:0x820 + 512 * p + 32 * t + 32]) for t in range(16)] for p in range(ps)]
    so = 0x820 + 512 * ps
    sizes = [8 * v for v in struct.unpack('<256H', hdr[so:so + 512])]
    vags, off = [], 0
    for k in range(1, vs + 1): vags.append(body[off:off + sizes[k]]); off += sizes[k]
    assert off == len(body)
    return dict(head=bytearray(hdr[:0x20]), progs=progs, tones=tones, vags=vags)

def vab_join(v):
    """Inverse of vab_split (recomputes ps / ts / vs / file size / VAG size table)."""
    ps = len(v['tones']); vs = len(v['vags'])
    assert all(len(g) % 16 == 0 for g in v['vags']) and vs < 255
    sizes = [0] + [len(g) // 8 for g in v['vags']] + [0] * (255 - vs)
    ts = struct.unpack('<H', v['head'][0x14:0x16])[0]     # kept as given (PBGM3E's program 0 count is 0 with ts 1)
    body = b''.join(v['vags'])
    hsize = 0x820 + 512 * ps + 512
    h = bytearray(v['head']); h[12:16] = struct.pack('<I', hsize + len(body)); h[0x12:0x18] = struct.pack('<3H', ps, ts, vs)
    out = h + b''.join(v['progs']) + b''.join(b''.join(t) for t in v['tones']) + struct.pack('<256H', *sizes)
    assert len(out) == hsize
    return bytes(out), body

def sat_bank_sounds(name):
    """Saturn bank IDs (other than 0 = music) -> (id, entry, program, note) from their one-sound songs."""
    out = []
    for i, e in sorted(sat_sound_bank(name)['ids'].items()):
        if i == 0: continue
        s = sat_bank_song(name, e[3])
        assert s[0x10:0x14] == b'\xb0\x20\x01\x00' and s[0x14] == 0xC0 and s[0x1C:0x1E] == b'\x83\x00', (name, hex(i), s.hex())
        out.append((i, e, s[0x15], s[0x18]))
    return out

@_memo
def build_boss_intro_bank(sat_name, tpl_n=0x29, tpl_sat='BS08B.PAC', unmute=()):
    """New PSX boss-intro bank (PBGM46 from WOOD1, later PBGM48 from CUT1) built on Capcom's own conversion of a
    robot master's boss-intro bank (PBGM29 = BS08B): its jingle SEQ and music programs 0-15 stay as they are (identical
    on the Saturn, reference §Sound); program 16 gets the Saturn bank's voice-0 sounds. A sample Capcom already converted
    (same bytes in the template's voice 0) reuses Capcom's VAG and tone; the others are encoded at their original rate
    with center = 60 + base note (no resampling). unmute: notes the US Saturn mutes that play anyway (JAPANESE: its
    Japanese voice lines). Returns (pac bytes, info)."""
    bank = sat_sound_bank(sat_name)['bank']
    pc = psx_pbgm(tpl_n)
    v = vab_split(pc[4], pc[0x201])
    tpl_tones = v['tones'][16]
    # template: Saturn note k (BS08B voice 0) -> PSX tone k (keys 60 + k), VAG number
    tsat = sat_ton_voices(tpl_sat)[0]
    tpl_by_sample = {}
    for lay in tsat:
        k = lay[0]; t = tpl_tones[k]
        tpl_by_sample[lay[5]] = (k, lay, bytes(t))
    music_vags = v['vags'][:2]                      # VAG 1 (drums), 2 (instrument) used by programs 0-15
    assert all(struct.unpack('<H', t[0x16:0x18])[0] in (0, 1, 2) for p in range(16) for t in v['tones'][p])
    vags = list(music_vags); vag_of = {}
    new_tones = [bytearray(32) for _ in range(16)]
    lays = sat_ton_voices(sat_name)[0]
    assert len(lays) <= 15
    info = dict(reused=[], encoded=[], muted=[])
    tone_of = {}
    for lay in lays:
        k, hi, sa, nb, is8, smp = lay
        assert k == hi and is8
        ton = sat_layer_raw(sat_name, 0, k)
        if ton[24] >> 5 == 0 and k not in unmute:     # direct level 0: silent on the US Saturn (voice lines it never plays)
            info['muted'].append((k, len(smp))); continue
        B = ton[25]; fine = ton[26] - 256 if ton[26] > 127 else ton[26]   # CUT1 notes 2/3: fine 0x7E
        tone_of[k] = len(tone_of)
        key = 60 + tone_of[k]
        if smp in tpl_by_sample:                     # Capcom converted this exact sample: reuse VAG + tone
            tk, _, traw = tpl_by_sample[smp]
            tB = sat_layer_raw(tpl_sat, 0, tk)[25]
            if sa not in vag_of:
                vags.append(v['vags'][struct.unpack('<H', traw[0x16:0x18])[0] - 1]); vag_of[sa] = len(vags)
            t = bytearray(traw)
            t[4] = key - (k - B) - ((traw[6] - traw[4]) - (tk - tB))   # Capcom's resampling offset kept
            info['reused'].append((k, len(smp)))
        else:
            if sa not in vag_of:
                pcm = [(x - 256 if x > 127 else x) << 8 for x in smp]
                vags.append(vag_encode(pcm)); vag_of[sa] = len(vags)
                info['encoded'].append((k, len(smp), len(vags[-1])))
            t = bytearray(tpl_tones[0]); t[2] = 127; t[3] = 64
            t[4], t[5] = _center_shift(key + B - k - fine / 256.0)    # = key + B - k, shift 0 when fine = 0 (PBGM46)
        t[6] = t[7] = key
        t[0x14:0x18] = struct.pack('<2H', 16, vag_of[sa])
        new_tones[tone_of[k]] = t
    v['tones'][16] = new_tones
    n_old, n_new = v['progs'][16][0], sum(1 for t in new_tones if any(t))
    v['progs'][16][0] = n_new
    v['head'][0x14:0x16] = struct.pack('<H', struct.unpack('<H', v['head'][0x14:0x16])[0] - n_old + n_new)
    v['vags'] = vags
    hdr, body = vab_join(v)
    # the jingle starts where the Saturn's does: Capcom's PSX jingle holds one more bar of rest before its first note
    # (regular bosses wait before they appear; Wood Man / Cut Man appear as soon as the music is loaded)
    A = sega_seq_decode(sat_bank_song(sat_name, 0))
    first = min(e[0] for e in A['ev'] if e[1] == 'note')
    assert struct.unpack('>H', pc[1][8:10])[0] == A['res'] and all(
        int.from_bytes(pc[1][10:13], 'big') == u for _, u in A['tempos']), 'jingle resolution / tempo'
    seq, old_first = sony_seq_lead(pc[1], first)
    pac = pac_build([(5, sound_id_table(sat_name, len(pc[5]), tone_of)), (4, hdr), (0x201, body), (1, seq)])
    info.update(bank=bank, hdr=len(hdr), body=len(body), seq=len(seq), size=len(pac), vags=len(vags), lead=(old_first, first))
    return pac, info

def sony_seq_lead(seq, first):
    """Sony SEQ with the rest before its first note-on shortened so that note sounds at tick `first`: the delta of the
    first event at that note's tick (the step from the opening setup into the song) is cut by the difference, so every
    later event keeps its distance to it. Returns (new SEQ, old first-note tick)."""
    i, t, rs, ev, first_on = 15, 0, None, [], None
    while i < len(seq):
        j, dt = i, 0
        while True:
            b = seq[i]; i += 1; dt = dt << 7 | b & 0x7F
            if not b & 0x80: break
        t += dt; ev.append((t, j, i, dt))
        if seq[i] & 0x80: rs = seq[i]; i += 1
        if rs == 0xFF:
            ty, ln = seq[i], seq[i + 1]; i += 2 + ln; rs = None
            if ty == 0x2F: break
            continue
        if rs & 0xF0 == 0x90 and seq[i + 1] and first_on is None: first_on = t
        i += 1 if rs & 0xF0 in (0xC0, 0xD0) else 2
    t0, j0, j1, dt = next(e for e in ev if e[0] == first_on)
    cut = first_on - first
    assert 0 <= cut <= dt, (first_on, first, dt)
    v = dt - cut; enc = [v & 0x7F]
    while v >> 7: v >>= 7; enc.insert(0, v & 0x7F | 0x80)
    return seq[:j0] + bytes(enc) + seq[j1:], first_on

APPEAR_TUNE_BANK = 'BS01B.PAC'        # Stage Boss Appear: song 0 and its voices = WOOD1's / CUT1's (02d, Boss-intro banks)

def build_appear_bank(sat_name, psx_pac):
    """Music 0x46 / 0x48 with Saturn music: WOOD1 / CUT1 converted whole with Stage Boss Appear's tune (the same song
    and music voices), program 16 and the sound-ID table taken from the PSX-music bank psx_pac (PBGM46 / PBGM48), so
    Wood Man's / Cut Man's sounds are the same in both modes. Returns (pac bytes, info)."""
    assert sat_bank_song(sat_name, 0) == sat_bank_song(APPEAR_TUNE_BANK, 0), sat_name
    a, b = ton_voices_raw(sat_name)[1], ton_voices_raw(APPEAR_TUNE_BANK)[1]
    assert len(a) == len(b) and all(a[v][0] == b[v][0] and [ton_layer(r)['lo'] for r in a[v][1]] == [ton_layer(r)['lo'] for r in b[v][1]]
                                    for v in range(1, len(a))), sat_name
    return build_music_bank(sat_name, tune=MUSIC_TUNE[APPEAR_TUNE_BANK], psx_sfx=True,
                            sfx_pac={t: d for t, o, d in unpac_bytes(psx_pac)})

def sat_layer_raw(name, voice, note):
    """Raw 0x20-byte TON layer of `voice` that covers `note`."""
    t = sat_bank_chunks(name)[1]
    v = struct.unpack('>H', t[8 + 2 * voice:10 + 2 * voice])[0]
    for l in range(t[v + 2] + 1):
        L = t[v + 4 + 0x20 * l:v + 4 + 0x20 * (l + 1)]
        if L[0] <= note <= L[1]: return L
    raise KeyError((name, voice, note))

# ----------------------------------------------------------------- Sega SEQ -> Sony SEQ
# Sega SEQ song (big-endian): u16 resolution, u16 tempo-event count, u16 data offset, u16 tempo loop offset (byte offset of
# the tempo event the loop returns to), then tempo events (u32 steps, u32 microseconds per beat), then the event stream.
# Every event ends with a step byte = the time SINCE THE PREVIOUS EVENT (it is added before the event takes effect):
#   00-7F  note: ch = bits 0-4; key, velocity, gate, step. Bit 0x40 = gate + 0x100, bit 0x20 = step + 0x100; the
#          one-byte prefixes 0x88-0x8F extend the next note's gate / step (sega_seq_decode).
#   Bn c v step (control), Cn p step (program = TON voice), Dn v step (pressure), En v step (pitch bend, 7-bit, 64 = center)
#   81 u16 off, u8 n   play n events at data offset `off` (a reference; not nested)
#   82 step            no-op with a step (the songs put one at the loop point and one at the end)
#   83                 end of track
# Checked on all 72 Saturn songs 0: the step sum equals the tempo-track length on every song that uses no extension codes,
# and the decoded BS08C theme equals Capcom's PSX SEQ (PBGM2A) note for note on its kept channels (Capcom moved it 10
# steps earlier, merged/dropped doubling channels and raised some bass voices an octave).

def sega_seq_decode(s):
    """-> dict(res, tempos [(steps, usec)], loop_t, end_t, ev [(t, kind, ch, a, b, c)]); kind note (key, vel, gate),
    cc (ctl, val), prog (p), press (v), bend (v), mark (step byte of an 82 event).
    Note status 0x00-0x7F (as the Saturn sound driver reads it): channel = bits 0-4 (16-31: STBOS only), bit 0x40 =
    gate + 0x100, bit 0x20 = step + 0x100. One-byte prefixes 0x88-0x8B add 0x200 / 0x800 / 0x1000 / 0x2000 to the
    next note's gate, 0x8C-0x8F add 0x100 / 0x200 / 0x800 / 0x1000 to the step (they accumulate).
    Controller / program / pressure / bend events: bit 7 of the first data byte = channel + 16 (driver 0x5AF0 / 0x5AFA /
    0x5B06), the value is the low 7 bits.
    0x82 (sound driver 0x5AC8): the first one stores the reader position as the loop start, every later one jumps back
    there, so the reader stops at the second 0x82; anything after it is never played (WILY3C: one note, then 0x83;
    dead = number of events skipped)."""
    res, nt, do, lo = struct.unpack('>4H', s[:8])
    tempos = [struct.unpack('>II', s[8 + 8 * k:16 + 8 * k]) for k in range(nt)]
    ev, T, G, MK = [], [0], [0], [0]
    def run(i, lim=None, depth=0):
        n = 0
        while (lim is None or n < lim) and MK[0] < 2:
            b = s[i]
            if b < 0x80:
                key, vel, gate, dt = s[i + 1:i + 5]
                gate += (0x100 if b & 0x40 else 0) + G[0]; G[0] = 0
                dt += 0x100 if b & 0x20 else 0
                T[0] += dt; ev.append((T[0], 'note', b & 0x1F, key, vel, gate)); i += 5
            elif 0x88 <= b <= 0x8F:                       # gate / step prefix of the next note
                x = (0x200, 0x800, 0x1000, 0x2000, 0x100, 0x200, 0x800, 0x1000)[b - 0x88]
                if b < 0x8C: G[0] += x
                else: T[0] += x
                i += 1; continue
            elif b >> 4 in (0xA, 0xB):
                assert b >> 4 == 0xB, 'polyphonic pressure not handled'
                x = s[i + 1]; T[0] += s[i + 3]; ev.append((T[0], 'cc', (b & 15) | (x >> 3 & 0x10), x & 0x7F, s[i + 2], 0)); i += 4
            elif b >> 4 in (0xC, 0xD, 0xE):
                x = s[i + 1]; T[0] += s[i + 2]
                ev.append((T[0], {0xC: 'prog', 0xD: 'press', 0xE: 'bend'}[b >> 4], (b & 15) | (x >> 3 & 0x10), x & 0x7F, 0, 0)); i += 3
            elif b == 0x81:
                assert depth == 0
                run(do + struct.unpack('>H', s[i + 1:i + 3])[0], s[i + 3], 1); i += 4
            elif b == 0x82:
                T[0] += s[i + 1]; ev.append((T[0], 'mark', 0, s[i + 1], 0, 0)); i += 2; MK[0] += 1
            elif b == 0x83:
                return i
            else:
                raise NotImplementedError(f'Sega SEQ event {b:#x} at {i:#x}')
            n += 1
        return i
    j = run(do); dead = 0
    if MK[0] >= 2:                                # count what the driver never reaches (top level only)
        while s[j] != 0x83:
            b = s[j]
            if b < 0x80: j += 5
            elif 0x88 <= b <= 0x8F: j += 1; continue
            elif b >> 4 in (0xA, 0xB): j += 4
            elif b >> 4 in (0xC, 0xD, 0xE): j += 3
            elif b == 0x81: j += 4
            elif b == 0x82: j += 2
            else: break
            dead += 1
    li = (lo - 8) // 8
    loop_t = sum(d for d, u in tempos[:li]); end_t = sum(d for d, u in tempos)
    return dict(res=res, tempos=tempos, loop_t=loop_t, end_t=end_t, ev=ev, last_t=T[0], dead=dead)

def sega_seq_fold_channels(A):
    """Fit a decoded Sega song (sega_seq_decode) into the 16 channels of a Sony SEQ, in place: events on channels
    16-31 that play no notes are dropped (they reach no sounding note on the Saturn either: ST00A / STCHU / ST05A /
    ST05B set-up, bend and pan events, single bend-0 events in FORTE2 / ST07A / ST11A / TITLE_); a channel 16-31 that
    plays notes (STBOS: 16) moves to the lowest channel below 16 that plays none, whose own events are dropped.
    Channels 0-15 are otherwise unchanged. Returns {old channel: new channel} for the moved ones."""
    play = {e[2] for e in A['ev'] if e[1] == 'note'}
    free = [c for c in range(16) if c not in play]
    move = {}
    for c in sorted(x for x in play if x >= 16):
        assert free, 'more than 16 channels play notes'
        move[c] = free.pop(0)
    taken = set(move.values())
    A['ev'] = [(t, k, move.get(ch, ch), a, b, c) for t, k, ch, a, b, c in A['ev']
               if k == 'mark' or (ch < 16 and ch not in taken) or ch in move]
    return move

def _vlq(v):
    """Encode an integer as a MIDI variable-length quantity."""
    out = [v & 0x7F]; v >>= 7
    while v: out.append(0x80 | (v & 0x7F)); v >>= 7
    return bytes(out[::-1])

def _cc7_mid(A, mode):
    """The Saturn driver's handling of a CC 7 change while a note sounds on the channel (measured in the one-part
    recordings; libsnd instead re-levels the sounding voices): mode {channel: 'cut' | 'hold'} per decoded channel.
    'cut': the held note goes silent at the change (-43 ... -62 dB within 10 ms, until its key-off) -> its gate ends
    there. 'hold': the held note keeps its level; only notes started later take the new volume -> the CC 7 moves to the
    first time no note sounds on the channel. A (channel, key): 'cut' entry cuts that key's held notes on that channel
    (applied first; the channel's own mode then acts on the rest). ('hold', law): as 'hold', but at every change under the held note
    its level moves to law(new value) dB re its level before the first change (law = dB, or [(value, dB), ...]
    interpolated; measured on the Saturn: a held note does not follow the volume law but a shallow per-channel one) ->
    a CC 7 at that time with the run's first value and the dB in the event's last field (sega_to_sony_seq writes it
    through lfo_level). Changes the event list in place; returns (notes cut, CC 7 moved)."""
    ncut = nmov = 0
    kcut = collections.defaultdict(set)                # (channel, key): 'cut' -> that key's held notes cut on that channel
    for ck, m in mode.items():
        if isinstance(ck, tuple):
            if m != 'cut': raise ValueError(('cc7_mid', ck, m))
            kcut[ck[0]].add(ck[1])
    for ch, m in [(c, mm) for c, mm in mode.items() if not isinstance(c, tuple)] + [(c, None) for c in sorted(kcut) if c not in mode]:
        notes = [(k, e) for k, e in enumerate(A['ev']) if e[1] == 'note' and e[2] == ch and e[5]]
        prev = None; chg = []
        for k, e in enumerate(A['ev']):
            if e[1] == 'cc' and e[2] == ch and e[3] == 7:
                if prev is not None and e[4] != prev: chg.append((k, e[0]))
                prev = e[4]
        for k, (t, kind, c, a, b, g) in notes:          # per-key cuts first: those notes then end at the change
            if a in kcut.get(ch, ()):
                hit = [tc for _, tc in chg if t < tc < t + g]
                if hit: A['ev'][k] = (t, kind, c, a, b, hit[0] - t); ncut += 1
        if kcut.get(ch):
            notes = [(k, A['ev'][k]) for k, e in notes]
        if m is None: continue
        if m == 'cut':
            for k, (t, kind, c, a, b, g) in notes:
                hit = [tc for _, tc in chg if t < tc < t + g]
                if hit: A['ev'][k] = (t, kind, c, a, b, hit[0] - t); ncut += 1
        elif m == 'hold' or isinstance(m, tuple) and len(m) == 2 and m[0] == 'hold':
            law = None if m == 'hold' else (lambda v, L=m[1]: float(L) if isinstance(L, (int, float)) else _interp_db(sorted(L), v))
            run_end = run_pre = None; add_ev = []
            cc_k = [k for k, e in enumerate(A['ev']) if e[1] == 'cc' and e[2] == ch and e[3] == 7]
            for k, tc in chg:
                t2 = tc
                while True:
                    ends = [t + g for _, (t, kind, c, a, b, g) in notes if t < t2 < t + g]
                    if not ends: break
                    t2 = max(ends)
                if t2 != tc:
                    if law:                                   # the held note follows the measured law, re the run's start
                        if run_end is None or tc >= run_end:
                            run_pre = A['ev'][max(kk for kk in cc_k if kk < k)][4]; run_end = t2
                        add_ev.append((tc, 'cc', ch, 7, run_pre, law(A['ev'][k][4])))   # 0 dB -> cc7_map
                    e = A['ev'][k]; A['ev'][k] = (t2,) + tuple(e[1:]); nmov += 1
            A['ev'] += add_ev
            A['ev'].sort(key=lambda e: e[0])
        else: raise ValueError(('cc7_mid', ch, m))
    return ncut, nmov

def sega_to_sony_seq(s, prog_map=None, drop_cc=(0x20,), vel_map=None, cc7_map=None, key_map=None, tempo_scale=1.0,
                     lfo=None, lfo_level=None, res_scale=1, gate_frames=None, time_scale=1.0, pan_route=None, cc10_map=None, gate_add=0.0,
                     keyoff_clamp=False, cc7_mid=None, chan_prog=None, keyoff_join=False, chan_db=None):
    """Convert one Sega SEQ song to a Sony SEQ (libsnd): same resolution, times and channels; notes become note-on /
    note-on velocity 0 after the gate (clipped at the loop end); program numbers through prog_map (default: same);
    pitch bend 7-bit -> MSB (chan_prog = {(channel, program): new program}: that channel's program changes written as
    the new program, a copy with the same tones); bank select (CC 0x20) dropped; velocity / CC 7 through vel_map / cc7_map when given
    (build_music_bank passes the measured Saturn laws); tempo changes as FF 51; loop = CC 99 = 20 + CC 6 = 127 at the
    loop point and CC 99 = 30 at the end (Capcom's markers).
    lfo = {Saturn program: scsp_lfo(...)} imitates the SCSP's LFO on channels playing those programs (the SPU has none):
    pitch bend (in steps of the tone's bend range / 64) and CC 7 (lfo_level(Saturn CC 7, LFO dB) replaces cc7_map
    there) on a grid of ~1/32 LFO period, emitted only when the value changes, while the channel's notes sound (+ 0.25 s;
    gaps under 1 s bridged) and again at the loop point. The LFO restarts at every note-on on the channel (measured on
    the Saturn: the vibrato starts at the same point on every note).
    gate_frames = video frames per second: every note's length becomes a whole number of frames (at least one), so that
    libsnd, which acts once per frame, plays each note the same length (otherwise a short note loses up to a frame).
    res_scale: the Sony SEQ's resolution and every time are multiplied by it (libsnd rounds its playback rate in coarse
    steps; a finer resolution brings a song's tempo closer). time_scale stretches every event time by that factor at
    the finer resolution (an exact tempo correction where libsnd's own tempo steps miss; libsnd keeps a whole number of
    beats per minute).
    pan_route = {program: (channel pan, [(new program, pan), ...])}: libsnd (measured in Mednafen) keeps a VAB tone's pan
    only until the channel's next CC 7: any volume change re-pans the channel's sounding voices by the channel pan alone
    (ST00A voice 3's left-only layer came out in both speakers). A channel playing such a program gets the pan as CC 10
    (it survives CC 7); a layer with another pan plays on a free channel (the channel's events copied, its own program
    and CC 10). Channels that play no notes are emptied first (their events reach no note).
    keyoff_join: a key-off that the frame rounding of gate_frames puts before a note-on which the Saturn note still
    reaches moves to that note-on's tick (the Saturn ends a note on the step the next notes start; libsnd keying off in
    one frame and on in the next leaves a silent frame between them); in a looped song the loop end counts as such a
    note-on when the loop's first key-ons follow the loop point within 2.5 frames, and the key-offs at the loop end then
    move to those key-ons (libsnd plays the loop's first events a frame after the loop end's), except where the same
    program and key sound across that tick on the first pass.
    chan_db = {channel: dB}: every CC 7 of that channel written that much louder (through cc7_map: a part whose tones
    already sit at the tone-volume ceiling reaches its level through the channel volume); the channel must carry its
    own CC 7, take no LFO, not be pan-routed and stay under 127. Returns (bytes, info)."""
    A = sega_seq_decode(s); c7cut, c7mov = _cc7_mid(A, cc7_mid) if cc7_mid else (0, 0)   # cc7_mid: _cc7_mid
    sega_seq_fold_channels(A)
    routed = {}
    if pan_route:
        play = {e[2] for e in A['ev'] if e[1] == 'note'}
        A['ev'] = [e for e in A['ev'] if e[1] == 'mark' or e[2] in play]
        free = [c for c in range(16) if c not in play]
        pr_ch = collections.defaultdict(set)
        for e in A['ev']:
            if e[1] == 'prog': pr_ch[e[2]].add(e[3])
        new = []
        for ch in sorted(play):
            hit = pr_ch[ch] & set(pan_route)
            if not hit: continue
            if any(e[1] == 'cc' and e[2] == ch and e[3] == 10 for e in A['ev']): continue   # the song pans this channel itself
            assert pr_ch[ch] == hit and len(hit) == 1, ('pan_route: channel plays other programs too', ch, pr_ch[ch])
            p = next(iter(hit)); main, extra = pan_route[p]
            t0 = min(e[0] for e in A['ev'] if e[2] == ch and e[1] != 'mark')
            if main != 64: new.append((t0, 'cc', ch, 10, main, 0))
            routed[ch] = (p, main, [])
            for q, pan in extra:
                assert free, 'pan_route: no free channel'
                c2 = free.pop(0); routed[ch][2].append((c2, q, pan))
                new += [(e[0], e[1], c2, q if e[1] == 'prog' else e[3], e[4], e[5]) for e in A['ev'] if e[2] == ch and e[1] != 'mark']
                new.append((t0, 'cc', c2, 10, pan, 0))
        A['ev'] = sorted(A['ev'] + new, key=lambda e: e[0])
    loop_t, end_t = A['loop_t'], A['end_t']
    marks = [e[0] for e in A['ev'] if e[1] == 'mark']
    looped = len(A['tempos']) > 1 or loop_t > 0
    # a one-shot song (jingle) may end its events before the tempo track: its last notes sound up to the track's end
    # (BSCLR: last note-on 234, note end = track end 494; WILYMAP 628 / 676)
    n_end = max([e[0] + e[5] for e in A['ev'] if e[1] == 'note'] + [A['last_t']])
    assert A['last_t'] == end_t or not looped and A['last_t'] < end_t and n_end <= end_t, \
        ('song length != tempo track', A['last_t'], end_t)
    out = []                                  # (t, order, bytes-without-status..., status)
    def add(t, order, st, data): out.append((t, order, len(out), st, bytes(data)))
    # tempo changes (the header carries the first)
    A['tempos'] = [(d, round(u * tempo_scale)) for d, u in A['tempos']]     # tempo_scale: measured playback-rate match
    tt = 0; cur = A['tempos'][0][1]
    for d, u in A['tempos']:
        if u != cur: add(tt, 0, 0xFF, b'\x51\x03' + u.to_bytes(3, 'big')); cur = u
        tt += d
    if looped:
        if len(set(u for d, u in A['tempos'])) > 1:   # tempo at the loop point must be restored on every pass
            li = next(k for k in range(len(A['tempos'])) if sum(d for d, u in A['tempos'][:k]) == loop_t)
            add(loop_t, 0, 0xFF, b'\x51\x03' + A['tempos'][li][1].to_bytes(3, 'big'))
        add(loop_t, 1, 0xB0, (99, 20)); add(loop_t, 2, 0xB0, (6, 127))
        add(end_t, 9, 0xB0, (99, 30))
    nnotes = clipped = nclamp = njoin = nloopj = nchan = 0; cprog = {}
    lfo_ch = set()
    if lfo:
        step_at = []                                    # (first step, seconds per step) per tempo segment
        tt = 0
        for d, u in A['tempos']: step_at.append((tt, u / 1e6 / A['res'])); tt += d
        def sec(x):
            r = 0.0
            for k, (t0, sp) in enumerate(step_at):
                t1 = step_at[k + 1][0] if k + 1 < len(step_at) else None
                if t1 is None or x < t1: return r + (x - t0) * sp
                r += (t1 - t0) * sp
            return r
        sp0 = min(sp for t0, sp in step_at)
        span = collections.defaultdict(list); cc7 = collections.defaultdict(list); pp = {}; ons = collections.defaultdict(list)
        for t, kind, ch, a, b, c in A['ev']:
            if kind == 'prog': pp[ch] = a
            elif kind == 'cc' and a == 7: cc7[ch].append((t, b))
            elif kind == 'note' and c and pp.get(ch) in lfo:
                span[ch].append((t, min(end_t, t + c + round(0.25 / sp0)), pp[ch])); ons[ch].append(t)
        for ch, sp in span.items():
            lfo_ch.add(ch)
            merged = []
            for a0, b0, pr in sorted(sp):
                if merged and a0 - merged[-1][1] < 1.0 / sp0 and merged[-1][2] == pr:
                    merged[-1][1] = max(merged[-1][1], b0)
                else: merged.append([a0, b0, pr])
            def c7_at(x):
                v = 127
                for t, b in cc7[ch]:
                    if t <= x: v = b
                return v
            for t, b in cc7[ch]:                         # the song's own CC 7 outside the LFO spans
                if not any(a0 <= t <= b0 for a0, b0, pr in merged): add(t, 5, 0xB0 | ch, (7, lfo_level(b, 0.0)))
            for a0, b0, pr in merged:
                L = lfo[pr]; g = max(1, round(1.0 / (32 * L['hz']) / sp0))
                on_ch = sorted(ons[ch]); on_set = set(on_ch)
                pts = set(range(a0, b0 + 1, g)) | {t for t, b in cc7[ch] if a0 <= t <= b0} | {t for t in on_ch if a0 <= t <= b0}
                if a0 <= loop_t <= b0: pts.add(loop_t)
                last = None
                import bisect
                for x in sorted(pts):
                    t_on = on_ch[max(0, bisect.bisect_right(on_ch, x) - 1)]   # the LFO restarts at each note-on
                    i = int(256 * (((sec(x) - sec(t_on)) * L['hz']) % 1.0))
                    p = i if i < 128 else i - 256                          # MAME's saw waveforms
                    bend = max(0, min(127, 64 + round(L['cents'] * p / 128 / (L['pb'] * 100 / 64))))
                    lev = lfo_level(c7_at(x), -L['db'] * (255 - i) / 256)
                    if x == a0 or x == loop_t or x in on_set: last = None
                    if L['cents'] and (last is None or bend != last[0]): add(x, 5, 0xE0 | ch, (0, bend))
                    if L['db'] and (last is None or lev != last[1]): add(x, 5, 0xB0 | ch, (7, lev))
                    last = (bend, lev)
    nxt_on = {}                                          # keyoff_clamp: next note-on time per (channel, written key)
    if keyoff_clamp:
        kp, seen = {}, {}
        for t, kind, ch, a, b, c in A['ev']:
            if kind == 'prog': kp[ch] = a
            elif kind == 'note' and c:
                k2 = key_map(kp.get(ch, 0), a) if key_map else a; seen.setdefault((ch, k2), []).append(t)
        nxt_on = {k2: sorted(v) for k2, v in seen.items()}
    on_ticks, lj, lj_busy = [], None, set()               # keyoff_join: note-on ticks; the loop's first key-on tick
    if keyoff_join:
        fr0 = 1.0 / (gate_frames or 59.94) / (A['tempos'][0][1] / 1e6 / A['res'])
        on_ticks = sorted({e[0] for e in A['ev'] if e[1] == 'note' and e[5]})
        first = [x for x in on_ticks if x >= loop_t]
        if looped and first and first[0] < end_t and first[0] - loop_t < 2.5 * fr0:
            lj = first[0]; on_ticks = sorted(set(on_ticks) | {end_t})
            kp = {}
            for t, kind, ch, a, b, c in A['ev']:
                if kind == 'prog': kp[ch] = a
                elif kind == 'note' and c and t < lj and t + c > lj + fr0:     # ends more than a frame after it
                    lj_busy.add((kp.get(ch, 0), key_map(kp.get(ch, 0), a) if key_map else a))
    import bisect
    for t, kind, ch, a, b, c in A['ev']:
        if kind == 'note':
            off = t + c
            if gate_frames and c:
                fr = 1.0 / gate_frames / (A['tempos'][0][1] / 1e6 / A['res'])          # one frame in steps
                ga = gate_add.get(ch, 0.0) if isinstance(gate_add, dict) else gate_add      # {channel: frames} or one value
                off = t + max(1, round(c / fr + ga)) * fr      # gate_add: frames (measured key-off timing)
            if keyoff_join and c and off < t + c:
                i = bisect.bisect_right(on_ticks, off)
                if i < len(on_ticks) and on_ticks[i] <= t + c: off = on_ticks[i]; njoin += 1
            if looped and off > end_t: off = end_t; clipped += 1
            if c == 0: continue
            if vel_map: b = vel_map(cprog.get(ch, 0), b)
            if key_map: a = key_map(cprog.get(ch, 0), a)
            if keyoff_clamp:                             # a rounded gate must not reach past the next note on the same key:
                import bisect                            # libsnd's key-off would end that new note
                v = nxt_on.get((ch, a), []); i = bisect.bisect_right(v, t)
                if i < len(v) and off > v[i]: off = v[i]; nclamp += 1
            if lj is not None and off == end_t and (cprog.get(ch, 0), a) not in lj_busy: off = lj; nloopj += 1
            add(t, 6, 0x90 | ch, (a, b)); add(off, 4 if off != t else 7, 0x90 | ch, (a, 0)); nnotes += 1
        elif kind == 'cc':
            if a in drop_cc: continue
            if a == 7 and ch in lfo_ch: continue        # written with the LFO above
            if a == 7 and chan_db and ch in chan_db:
                assert ch not in lfo_ch and not c and cc7_map and ch not in routed, ('chan_db', ch)
                b0 = b; b = cc7_map(b, chan_db[ch]); assert b < 127, ('chan_db reaches 127', ch, b0); nchan += 1
            elif a == 7 and c and lfo_level: b = lfo_level(b, c)   # cc7_mid ('hold', law): the held note's measured level
            elif a == 7 and cc7_map: b = cc7_map(b)
            if a == 10 and cc10_map: b = cc10_map(cprog.get(ch, 0), b)   # song pan through the measured per-voice map
            add(t, 5, 0xB0 | ch, (a, b))
        elif kind == 'prog':
            cprog[ch] = a
            add(t, 3, 0xC0 | ch, ((chan_prog or {}).get((ch, a), (prog_map or {}).get(a, a)),))
        elif kind == 'press':
            add(t, 5, 0xD0 | ch, (a,))
        elif kind == 'bend':
            add(t, 5, 0xE0 | ch, (0, a))
    out.sort(key=lambda e: (e[0], e[1], e[2]))
    u0 = A['tempos'][0][1]
    body = bytearray(b'pQES' + struct.pack('>IH', 1, A['res'] * res_scale) + u0.to_bytes(3, 'big') + b'\x04\x02')
    t, rs = 0, None
    for et, order, _, st, data in out:
        body += _vlq(round(et * res_scale * time_scale) - round(t * res_scale * time_scale)); t = et
        if st == 0xFF: body += b'\xff' + data; rs = None
        else:
            if st != rs: body.append(st); rs = st
            body += data
    body += _vlq(max(0, round(end_t * res_scale * time_scale) - round(t * res_scale * time_scale))) + b'\xff\x2f\x00'
    if chan_db: assert nchan, ('chan_db: no CC 7 on', sorted(chan_db))
    info = dict(res=A['res'], tempo=u0, loop_t=loop_t, end_t=end_t, marks=marks, notes=nnotes, clipped=clipped, chan_db_cc7=nchan,
                channels=sorted({e[2] for e in A['ev'] if e[1] == 'note'}), size=len(body), lfo_channels=sorted(lfo_ch),
                pan_routed=routed, keyoff_clamped=nclamp, keyoff_joined=njoin, loop_joined=nloopj, **({'cc7_cut': c7cut, 'cc7_moved': c7mov} if cc7_mid else {}))
    return bytes(body), info

# ----------------------------------------------------------------- Saturn TON -> PSX VAB
# TON layer (0x20 bytes, BE; SCSP slot registers from byte 2): 0 lo key, 1 hi key, 2-3 [SSCTL 7-8 | LPCTL 5-6 | PCM8B 4 |
# SA 19:16], 4-5 SA, 6-7 LSA, 8-9 LEA (samples), 0x0A-0B [D2R 15-11 | D1R 10-6 | EGHOLD 5 | AR 4-0], 0x0C-0D
# [LPSLNK 14 | KRS 13-10 | DL 9-5 | RR 4-0], 0x0E-0F [STWINH | SDIR | TL 7-0], 0x10-0x17 modulation/LFO/DSP input (all 0 in
# WOOD2), 0x18 DISDL << 5 | DIPAN, 0x19 base note B (at key B the sample plays at 44.1 kHz), 0x1A fine tune (signed,
# *hypothesis: 1/256 semitone*; Capcom's conversions of fine 0x7E samples agree within 5 cents). Voice header (4 bytes):
# byte 0 = pitch-bend range in semitones (BS08C voice 1 = 12 = Capcom's pbmin/pbmax), byte 2 = layers - 1.
SCSP_DR_MS = (1e9, 1e9, 118200.0, 101300.0, 88600.0, 70900.0, 59100.0, 50700.0, 44300.0, 35500.0, 29600.0, 25300.0,
              22200.0, 17700.0, 14800.0, 12700.0, 11100.0, 8900.0, 7400.0, 6300.0, 5500.0, 4400.0, 3700.0, 3200.0, 2800.0,
              2200.0, 1800.0, 1600.0, 1400.0, 1100.0, 920.0, 790.0, 690.0, 550.0, 460.0, 390.0, 340.0, 270.0, 230.0,
              200.0, 170.0, 140.0, 110.0, 98.0, 85.0, 68.0, 57.0, 49.0, 43.0, 34.0, 28.0, 25.0, 22.0, 18.0, 14.0, 12.0,
              11.0, 8.5, 7.1, 6.1, 5.4, 4.3, 3.6, 3.1)      # ms for the full 96 dB envelope range (MAME scsp.cpp)

SCSP_AR_MS = (1e9, 1e9, 8100.0, 6900.0, 6000.0, 4800.0, 4000.0, 3400.0, 3000.0, 2400.0, 2000.0, 1700.0, 1500.0, 1200.0,
              1000.0, 860.0, 760.0, 600.0, 500.0, 430.0, 380.0, 300.0, 250.0, 220.0, 190.0, 150.0, 130.0, 110.0, 95.0, 76.0,
              63.0, 55.0, 47.0, 38.0, 31.0, 27.0, 24.0, 19.0, 15.0, 13.0, 12.0, 9.4, 7.9, 6.8, 6.0, 4.7, 3.8, 3.4, 3.0, 2.4,
              2.0, 1.8, 1.6, 1.3, 1.1, 0.93, 0.85, 0.65, 0.53, 0.44, 0.40, 0.35, 0.0, 0.0)  # attack ms (MAME scsp.cpp)
# SCSP LFO (slot register 0x12 = TON layer bytes 0x14-0x15: LFORE 15, LFOF 14-10, PLFOWS 9-8, PLFOS 7-5, ALFOWS 4-3,
# ALFOS 2-0): frequency (Hz), pitch depth (cents) and amplitude depth (dB) per setting (MAME scsp.cpp / scsplfo.hxx).
SCSP_LFO_HZ = (0.17, 0.19, 0.23, 0.27, 0.34, 0.39, 0.45, 0.55, 0.68, 0.78, 0.92, 1.10, 1.39, 1.60, 1.87, 2.27, 2.73,
               3.13, 3.65, 4.43, 5.46, 6.28, 7.33, 8.89, 10.97, 12.60, 14.69, 17.84, 21.82, 25.15, 29.40, 35.17)
SCSP_PLFO_CENTS = tuple(round(c * 0.437, 2) for c in (0.0, 7.0, 13.5, 27.0, 55.0, 112.0, 230.0, 494.0))
# (MAME's pitch depths scaled to the Saturn as measured in Mednafen: PLFOS 2 swings 11.2-12.6 cents peak to peak, not
# MAME's +-13.5; the other settings are scaled the same way, *hypothesis*)
SCSP_ALFO_DB = (0.0, 0.4, 0.8, 1.5, 3.0, 6.0, 12.0, 24.0)
assert len(SCSP_AR_MS) == 64 and len(SCSP_LFO_HZ) == 32

def scsp_lfo(w, pb):
    """SCSP LFO register word + the voice's pitch-bend range (semitones) -> dict for sega_to_sony_seq's lfo (sawtooth
    waveforms only, the only ones the US banks use with a depth)."""
    pws, ps, aws, as_ = (w >> 8) & 3, (w >> 5) & 7, (w >> 3) & 3, w & 7
    assert (pws == 0 or ps == 0) and (aws == 0 or as_ == 0) and not w & 0x8000, ('LFO waveform / reset not handled', hex(w))
    return dict(hz=SCSP_LFO_HZ[(w >> 10) & 31], cents=SCSP_PLFO_CENTS[ps], db=SCSP_ALFO_DB[as_], pb=pb)

def ton_layer(L):
    """Decode a raw 0x20-byte TON layer."""
    w = lambda o: struct.unpack('>H', L[o:o + 2])[0]
    f0, eg1, eg2, tl = w(2), w(0x0A), w(0x0C), w(0x0E)
    return dict(lo=L[0], hi=L[1], ssctl=(f0 >> 7) & 3, lpctl=(f0 >> 5) & 3, pcm8=bool(f0 & 0x10),
                sa=((f0 & 0xF) << 16) | w(4), lsa=w(6), lea=w(8),
                d2r=eg1 >> 11, d1r=(eg1 >> 6) & 31, eghold=(eg1 >> 5) & 1, ar=eg1 & 31,
                lpslnk=(eg2 >> 14) & 1, krs=(eg2 >> 10) & 15, dl=(eg2 >> 5) & 31, rr=eg2 & 31,
                tl=tl & 0xFF, mod=L[0x10:0x18], disdl=L[0x18] >> 5, dipan=L[0x18] & 31, base=L[0x19],
                fine=L[0x1A] - 256 if L[0x1A] > 127 else L[0x1A], extra=L[0x1B:0x20])

def ton_voices_raw(name):
    """[(voice header 4 bytes, [raw layers])] of a Saturn bank's TON."""
    t = sat_bank_chunks(name)[1]
    o = struct.unpack('>H', t[0:2])[0]
    hdr = [struct.unpack('>H', t[i:i + 2])[0] for i in range(0, o, 2)]
    return t, [(t[v:v + 4], [t[v + 4 + 0x20 * l:v + 4 + 0x20 * (l + 1)] for l in range(t[v + 2] + 1)]) for v in hdr[4:]]

def ton_pcm(t, lay):
    """Layer sample (up to LEA) as a list of 16-bit values (8-bit samples are signed, << 8)."""
    n = lay['lea']
    if lay['pcm8']: return [(x - 256 if x > 127 else x) << 8 for x in t[lay['sa']:lay['sa'] + n]]
    return list(struct.unpack('>%dh' % n, t[lay['sa']:lay['sa'] + 2 * n]))

def scsp_rate_db_per_sample(R, base):
    """SCSP decay/release rate register R (0-31) at key-scaling base -> dB per 44.1 kHz sample (MAME's table)."""
    if R == 0: return 0.0
    r = max(0, min(63, base + 2 * R))
    return -96.0 / (SCSP_DR_MS[r] * 44.1)

def spu_rate_db_per_sample(shift, step):
    """PSX SPU exponential decrease: level -= (step << max(0, 11 - shift)) * level / 0x8000 every 1 << max(0, shift - 11)
    samples (psx-spx). -> dB per sample."""
    import math
    p = (step * (1 << max(0, 11 - shift)) / 32768.0) / (1 << max(0, shift - 11))
    return 20 * math.log10(max(1e-9, 1 - p)) if p < 1 else -200.0

def _best(cands, want):
    """Pick the candidate whose value is closest on a log scale to the wanted value (candidates are (key, value) pairs)."""
    import math
    if want == 0: return max(cands, key=lambda c: (c[1] == 0, -abs(c[1])))[0]
    return min(cands, key=lambda c: abs(math.log(max(1e-12, -c[1]) / -want)) if c[1] < 0 else 1e9)[0]

SPU_DR = [(d, spu_rate_db_per_sample(d, 8)) for d in range(16)]
SPU_SR = [(r, spu_rate_db_per_sample(r >> 2, 8 - (r & 3))) for r in range(127)]
SPU_RR = [(r, spu_rate_db_per_sample(r, 8)) for r in range(32)]
# Sustain-decrease rates measured in Mednafen (a 112-sample sine tone held 2.1 s per rate), dB per second.
# The model above is 7-24 % off (and the steps between shift groups are uneven), so these replace it where measured.
SPU_SR_MEASURED_DBPS = {52: -41.6, 53: -32.4, 54: -31.5, 55: -27.0, 56: -14.46, 57: -12.60, 58: -10.84, 59: -9.05,
                        60: -6.51, 61: -5.73, 62: -4.94, 63: -4.16, 64: -3.16, 65: -2.78, 66: -2.43, 67: -2.04,
                        68: -1.57, 69: -1.38, 70: -1.21, 71: -1.01, 72: -0.78}
SPU_SR_BEST = [(r, SPU_SR_MEASURED_DBPS[r] / 44100 if r in SPU_SR_MEASURED_DBPS else d) for r, d in SPU_SR]

# eg_fix (tune): the SCSP decay / release rate model above runs fast against Mednafen's Saturn (D1R 16 / 20 / 22
# measured at 0.83 / 0.92 / 0.90 of the model; the mean is used for D1R, D2R and RR), and the SPU decay rates are taken
# from the measured sustain-decrease table where it covers them (decay shift d = sustain rate 4 d, step 8)
SCSP_RATE_MEASURED_FACTOR = 0.88
SPU_DR_BEST = [(d, SPU_SR_MEASURED_DBPS[4 * d] / 44100 if 4 * d in SPU_SR_MEASURED_DBPS else x) for d, x in SPU_DR]

def scsp_to_spu_adsr(lay, octave, eg_fix=False):
    """SCSP EG (AR, D1R, DL, D2R, RR, key scaling at `octave`) -> PSX (adsr1, adsr2). Attack: AR 0x1F = instant (all
    WOOD2 / CUT2 layers); a slower AR -> the SPU linear attack rate whose rise time is nearest the SCSP's (MAME's
    table). Decay 1 -> SPU decay at the same dB rate down to Sl (DL in 3 dB steps; the SPU's lowest sustain level is
    -24 dB, so a deeper DL continues at the D1R slope in the sustain phase instead of D2R); D2R -> sustain decrease;
    RR -> release (SPU exponential)."""
    import math
    assert lay['ar'] >= 1 and not lay['eghold'] and lay['krs'] != 15
    base = octave + 2 * lay['krs']
    Ar = 0
    if lay['ar'] < 0x1F:
        ms = SCSP_AR_MS[max(0, min(63, base + 2 * lay['ar']))]
        if ms > 0:
            n = ms * 44.1                                # samples to full level
            rise = lambda r: 32767 / ((7 - (r & 3)) << max(0, 11 - (r >> 2))) * (1 << max(0, (r >> 2) - 11))
            Ar = min(range(128), key=lambda r: abs(math.log(rise(r) / n)))
    k_ = SCSP_RATE_MEASURED_FACTOR if eg_fix else 1.0
    d1 = scsp_rate_db_per_sample(lay['d1r'], base) * k_
    d2 = scsp_rate_db_per_sample(lay['d2r'], base) * k_
    rr = scsp_rate_db_per_sample(lay['rr'], base) * k_
    if lay['dl'] == 0 or lay['d1r'] == 0:          # never leaves decay 1 (or no decay at all): hold, then D2R
        Dr, Sl = 15, 15        # Dr 15, not 0: the SPU applies one decay step before testing Sl (Dr 0 = -6 dB at once)
        sus = d2 if lay['dl'] == 0 else 0.0
    else:
        Dr = _best(SPU_DR_BEST if eg_fix else SPU_DR, d1)
        a = 10 ** (-3 * lay['dl'] / 20)
        Sl = max(0, min(15, round(a * 16) - 1))
        sus = d1 if (Sl + 1) / 16 > a else d2       # SPU can't go as deep as DL: keep the D1R slope below -24 dB
    Sr = 0x7F if sus == 0 else _best(SPU_SR_BEST if eg_fix else SPU_SR, sus)
    Rr = _best(SPU_RR, rr) if rr < 0 else 31
    adsr1 = 0x0000 | (Ar << 8) | (Dr << 4) | Sl          # linear attack (rate 0 = instant)
    adsr2 = 0x8000 | 0x4000 | (Sr << 6) | 0x20 | Rr       # exponential sustain decrease, exponential release
    return adsr1, adsr2

def _pcm16(y):
    """Float samples -> list of 16-bit ints: rounded half to even (as round()) and clamped, in one numpy pass."""
    import numpy as np
    return np.clip(np.rint(np.asarray(y, float)), -32768, 32767).astype(np.int64).tolist()

def _memo_put(d, key, val, cap):
    """Store val in the bounded cache d (emptied when it reaches cap entries); returns val."""
    if len(d) >= cap: d.clear()
    d[key] = val
    return val

_RESAMPLE_MEMO = {}

def resample_loop(pcm, lsa, lea, new_len, taps=24):
    """Windowed-sinc resample so the loop [lsa, lea) becomes exactly new_len samples (loop treated as periodic, so the
    seam stays seamless). Returns (out, out_loop_start) with out[out_loop_start:] = the loop. The converter tries
    several storage lengths per sample, often the same one twice: results are cached by a SHA-256 of their inputs
    (16-bit samples stored compactly)."""
    import array
    key = (hashlib.sha256(array.array('i', pcm[:lea]).tobytes()).digest(), lsa, lea, new_len, taps)
    r = _RESAMPLE_MEMO.get(key)
    if r is None:
        out, nls = _resample_loop(pcm, lsa, lea, new_len, taps)
        r = _memo_put(_RESAMPLE_MEMO, key, (array.array('h', out), nls), 1000)
    return r[0].tolist(), r[1]

def _resample_loop(pcm, lsa, lea, new_len, taps):
    """Resample a looped PCM sample to a new loop length with a windowed-sinc filter, keeping the loop start and end aligned."""
    import numpy as np
    x = np.asarray(pcm[:lea], float); L = lea - lsa; q = new_len / L
    n_ls = int(np.ceil(lsa * q))
    n = np.arange(n_ls + new_len)
    tau = lsa + (n - n_ls) / q                          # input time of each output sample
    k0 = np.floor(tau).astype(int)
    out = np.zeros(len(n))
    fc = min(1.0, q)                                    # anti-alias when shrinking
    for j in range(-taps + 1, taps + 1):
        idx = k0 + j
        d = tau - idx
        w = fc * np.sinc(fc * d) * (0.5 + 0.5 * np.cos(np.pi * d / taps))
        src = np.where(idx >= lea, lsa + (idx - lsa) % L, idx)
        val = np.where((src >= 0) & (src < lea), x[np.clip(src, 0, lea - 1)], 0.0)
        out += w * val
    return tuple(_pcm16(out)), n_ls

def resample_oneshot(pcm, q, taps=24):
    """Windowed-sinc resample of a one-shot sample by q (output length ~ len * q); used for the tiny pitch corrections
    that put a tone on libsnd's 1/16-semitone grid (|q - 1| < 0.2 %)."""
    import numpy as np
    x = np.asarray(pcm, float); n = np.arange(int(round(len(x) * q)))
    tau = n / q; k0 = np.floor(tau).astype(int); out = np.zeros(len(n)); fc = min(1.0, q)
    for j in range(-taps + 1, taps + 1):
        idx = k0 + j; d = tau - idx
        w = fc * np.sinc(fc * d) * (0.5 + 0.5 * np.cos(np.pi * d / taps))
        out += w * np.where((idx >= 0) & (idx < len(x)), x[np.clip(idx, 0, len(x) - 1)], 0.0)
    return _pcm16(out)

_VAG_DQ = [[(n << 12) >> sh for n in range(-8, 8)] for sh in range(13)]   # [shift][nibble + 8] -> decoded step
_VAG_DQS = [[((n - 16 if n >= 8 else n) << 12) >> sh if sh <= 12 else 0 for n in range(16)] for sh in range(16)]   # [shift][raw nibble]

_VAG_CANDS = [(f, sh) for f in range(5) for sh in range(13)]   # the search order of (filter, shift)
_VAG_SEED = [0]                                                  # index of the last block's winner (search speed only)

def _vag_block_py(x, s1, s2, filters=range(5)):
    """Best (err, filter, shift, nibbles, s1, s2) for one 28-sample block: the first (filter, shift) in search order
    with the smallest squared error (the Python version; _vag_block uses the C version when it can; `verify` checks
    both against the reference search). Rounding: (q + 2048) >> 12 rounds half up for every sign of q. For speed the
    previous block's winner is tried first, so the other candidates stop early; a candidate before the current best in
    search order also wins on an equal error, one after it only on a smaller one, so the result is the same."""
    cands = _VAG_CANDS if filters == range(5) else [(f, sh) for f in filters for sh in range(13)]
    def run(f, sh, thr):                         # squared error, or -1 once it reaches thr
        f0, f1 = VAG_FILTERS[f]; dq = _VAG_DQ[sh]; a1 = s1; a2 = s2; err = 0
        for v in x:
            p = (a1 * f0 + a2 * f1 + 32) >> 6
            n = (((v - p) << sh) + 2048) >> 12
            if n > 7: n = 7
            elif n < -8: n = -8
            d = dq[n + 8] + p
            if d > 32767: d = 32767
            elif d < -32768: d = -32768
            e = v - d; err += e * e
            if err >= thr: return -1
            a2 = a1; a1 = d
        return err
    bk = _VAG_SEED[0] if filters == range(5) else 0
    be = run(*cands[bk], 1 << 62); k0 = bk
    for k, c in enumerate(cands):
        if k != k0:
            e = run(*c, be + 1 if k < bk else be)
            if e >= 0: be, bk = e, k
    if filters == range(5): _VAG_SEED[0] = bk
    f, sh = cands[bk]; f0, f1 = VAG_FILTERS[f]; dq = _VAG_DQ[sh]; a1, a2, nib = s1, s2, []
    for v in x:                                  # the winner's nibbles and history
        p = (a1 * f0 + a2 * f1 + 32) >> 6
        n = min(7, max(-8, (((v - p) << sh) + 2048) >> 12))
        a2 = a1; a1 = min(32767, max(-32768, dq[n + 8] + p)); nib.append(n)
    return (be, f, sh, nib, a1, a2)

_VAG_C = r"""
typedef long long i64;
static const int F0[5] = {0, 60, 115, 98, 122}, F1[5] = {0, 0, -52, -55, -60};
/* same search as _vag_block_py: first (f, sh) with the smallest error, early exit once err >= best */
int vag_block(const int *x, int s1, int s2, int nf, i64 *err_out, int *res)
{
    i64 best = -1; int bf = 0, bsh = 0, b1 = 0, b2 = 0;
    for (int f = 0; f < nf; f++) for (int sh = 0; sh < 13; sh++) {
        int a1 = s1, a2 = s2, k; i64 err = 0;
        for (k = 0; k < 28; k++) {
            int p = (a1 * F0[f] + a2 * F1[f] + 32) >> 6;
            i64 q = (i64)(x[k] - p) * (1 << sh);
            int n = q >= 0 ? (int)((q + 2048) >> 12) : -(int)((-q + 2047) >> 12);
            if (n > 7) n = 7; if (n < -8) n = -8;
            int d = ((n * 4096) >> sh) + p;
            if (d > 32767) d = 32767; if (d < -32768) d = -32768;
            i64 e = x[k] - d; err += e * e;
            if (best >= 0 && err >= best) break;
            res[4 + k] = n; a2 = a1; a1 = d;
        }
        if (k == 28) { best = err; bf = f; bsh = sh; b1 = a1; b2 = a2;
                       for (int j = 0; j < 28; j++) res[32 + j] = res[4 + j]; }
    }
    *err_out = best; res[0] = bf; res[1] = bsh; res[2] = b1; res[3] = b2;
    return 0;
}
"""
_vag_lib = None

def vag_dll_name():
    """File name of the Windows build of _VAG_C that the bundle ships next to this file (the name carries the source's
    hash, so a DLL of another version of the search is never loaded)."""
    return 'vag_%s.dll' % hashlib.md5(_VAG_C.encode()).hexdigest()[:10]

def _vag_c():
    """ctypes handle of the C block search: on Windows the bundle's prebuilt DLL (vag_dll_name, next to this file),
    otherwise compiled once with the host compiler into ~/.cache/mm8tool (None if neither: the Python version is used;
    all give the same bytes, `verify` checks the compiled one, the Wine build the DLL)."""
    global _vag_lib
    if _vag_lib is None:
        _vag_lib = False
        try:
            import ctypes, subprocess, shutil
            cc = shutil.which('gcc') or shutil.which('cc')
            dll = os.path.join(os.path.dirname(os.path.abspath(__file__)), vag_dll_name())
            if os.name == 'nt' and os.path.exists(dll):
                lib = ctypes.CDLL(dll)
                lib.vag_block.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                          ctypes.POINTER(ctypes.c_longlong), ctypes.POINTER(ctypes.c_int)]
                _vag_lib = (lib, ctypes)
            elif cc:
                d = os.path.join(os.path.expanduser('~'), '.cache', 'mm8tool'); os.makedirs(d, exist_ok=True)
                so = os.path.join(d, 'vag_%s.so' % hashlib.md5(_VAG_C.encode()).hexdigest()[:10])
                if not os.path.exists(so):
                    c = so[:-3] + '.c'; open(c, 'w').write(_VAG_C)
                    subprocess.run([cc, '-O2', '-shared', '-fPIC', '-fwrapv', c, '-o', so], check=True, capture_output=True)
                lib = ctypes.CDLL(so)
                lib.vag_block.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                          ctypes.POINTER(ctypes.c_longlong), ctypes.POINTER(ctypes.c_int)]
                _vag_lib = (lib, ctypes)
        except Exception:
            _vag_lib = False
    return _vag_lib or None

_VAG_MEMO = {}

def _vag_block(x, s1, s2, filters=range(5)):
    """Best (err, filter, shift, nibbles, s1, s2) for one 28-sample block (the search vag_encode uses). Most blocks are
    searched more than once with the same input (a loop is encoded for several storage lengths, and re-encoded until
    its history is stable): results are cached by their exact input."""
    if filters != range(5) or len(x) != 28: return _vag_block_py(x, s1, s2, filters)
    key = struct.pack('<30i', *x, s1, s2); r = _VAG_MEMO.get(key)
    if r is None:
        c = _vag_c()
        if c is None: r = _vag_block_py(x, s1, s2)
        else:
            lib, ct = c
            xa = (ct.c_int * 28)(*x); err = ct.c_longlong(); res = (ct.c_int * 60)()
            lib.vag_block(xa, s1, s2, 5, ct.byref(err), res)
            r = (err.value, res[0], res[1], res[32:60], res[2], res[3])
        r = _memo_put(_VAG_MEMO, key, (r[0], r[1], r[2], tuple(r[3]), r[4], r[5]), 100000)
    return (r[0], r[1], r[2], list(r[3]), r[4], r[5])

LOOP_REPEATS = (1, 2, 3, 4, 6, 8)   # a short loop is stored this many times over when that encodes it more cleanly
LOOP_REPEAT_MAX = 1024              # ... up to this many samples of loop
SPU_MUSIC_BODY_MAX = 170240         # the stage music bank's VAB body below the reverb work area of the SPU's sound memory
SPU_MUSIC_BODY_MAX_LOW = 181216     # the same with the music bank loaded right after the common sound bank (patch_music_spu_low)

def _vag_dec(vb, start, s1, s2, out):
    """Decode the 16-byte ADPCM blocks of vb from byte `start` to its end onto the list out, from the predictor
    history (s1, s2); -> the history after the last block. Flags are ignored (no loop jumps)."""
    dqs = _VAG_DQS
    for i in range(start, len(vb) - 15, 16):
        h = vb[i]; dq = dqs[h & 15]; f = h >> 4
        f0, f1 = VAG_FILTERS[f] if f < 5 else (0, 0)
        for b in vb[i + 2:i + 16]:
            for n in (b & 15, b >> 4):
                v = dq[n] + ((s1 * f0 + s2 * f1 + 32) >> 6)
                if v > 32767: v = 32767
                elif v < -32768: v = -32768
                out.append(v); s2 = s1; s1 = v
    return s1, s2

_LOOP_SNR_MEMO = {}

def _loop_snr(vb, pcm, loop_start, passes=1):
    """Decoded quality (dB) of a looping VAG against its source over the attack, the first pass into the loop and
    further passes (the first pass decodes with the pre-loop history, the encoder assumes the loop end's). Cached by
    a SHA-256 of the inputs (the converter scores the same candidate more than once)."""
    import array
    key = (hashlib.sha256(bytes(vb)).digest(), hashlib.sha256(array.array('i', pcm).tobytes()).digest(), loop_start, passes)
    r = _LOOP_SNR_MEMO.get(key)
    if r is not None: return r
    import numpy as np
    out = []; s1, s2 = _vag_dec(vb, 16, 0, 0, out)
    for _ in range(passes):                         # further passes: the loop decoded again from the loop end's history
        s1, s2 = _vag_dec(vb, 16 + 16 * (loop_start // 28), s1, s2, out)
    ref = np.asarray(list(pcm) + list(pcm[loop_start:]) * passes, float); d = np.asarray(out[:len(ref)], float)
    return _memo_put(_LOOP_SNR_MEMO, key, float(10 * np.log10((ref ** 2).sum() / max(1e-9, ((d - ref[:len(d)]) ** 2).sum()))), 2000)

def _vag_block_dual(x, ha, hb, filters=range(5)):
    """One ADPCM block decoded from two predictor histories (the loop's first blocks: the first pass comes from the
    pre-loop samples, every repeat from the loop end): per (filter, shift) the nibbles are chosen sample by sample for
    the smallest summed squared error of both decodings. -> (err, f, sh, nib, ha', hb')."""
    import math
    best = None
    for f in filters:
        f0, f1 = VAG_FILTERS[f]
        for sh in range(13):
            a1, a2 = ha; b1, b2 = hb; err = 0; nib = []
            for v in x:
                pa = (a1 * f0 + a2 * f1 + 32) >> 6; pb = (b1 * f0 + b2 * f1 + 32) >> 6
                c0 = ((v - (pa + pb) / 2) * (1 << sh)) / 4096.0
                bn = None
                for n in {max(-8, min(7, int(math.floor(c0)) + d)) for d in (-1, 0, 1, 2)}:
                    da = max(-32768, min(32767, ((n << 12) >> sh) + pa)); db = max(-32768, min(32767, ((n << 12) >> sh) + pb))
                    e = (v - da) ** 2 + (v - db) ** 2
                    if bn is None or e < bn[0]: bn = (e, n, da, db)
                err += bn[0]; nib.append(bn[1]); a2, a1 = a1, bn[2]; b2, b1 = b1, bn[3]
                if best is not None and err >= best[0]: break
            else:
                if best is None or err < best[0]: best = (err, f, sh, nib, (a1, a2), (b1, b2))
    return best

def vag_encode_loop(pcm, loop_start, ret_err=False, dual=0):
    """Looping PSX ADPCM in Capcom's layout: zero block (flag 0), data blocks flagged 2, the loop-start block 6 (encoded
    with the predictor history of the loop's end, as on every repeat), the last block 3 (= jump to the loop start).
    len(pcm) and loop_start must be multiples of 28."""
    assert len(pcm) % 28 == 0 and loop_start % 28 == 0 and loop_start < len(pcm)
    nblk = len(pcm) // 28; lb = loop_start // 28
    # Calibration: forcing filter 0 on the loop-start block put audible noise into short loops (a 112-sample
    # sine loop measured 40 dB more energy above 4 kHz than the Saturn). Now the loop body is encoded with the predictor
    # history it really has on every repeat (the end of the loop; iterated until stable); only the first pass into the
    # loop (history = the pre-loop samples) can differ slightly.
    E = [0.0]
    def blocks(b0, b1, s1, s2):
        out = bytearray(); E[0] = 0.0
        for b in range(b0, b1):
            err, f, sh, nib, s1, s2 = _vag_block(pcm[28 * b:28 * b + 28], s1, s2); E[0] += err
            flag = 6 if b == lb else (3 if b == nblk - 1 else 2)
            if b == lb == nblk - 1: flag = 7
            out += bytes([(f << 4) | sh, flag]) + bytes(((nib[2 * k] & 15) | ((nib[2 * k + 1] & 15) << 4)) for k in range(14))
        return bytes(out), (s1, s2)
    pre, h_pre = blocks(0, lb, 0, 0); pre = bytes(16) + pre   # the blocks before the loop don't depend on the loop history
    def enc(h_loop):
        if not dual:
            body, h = blocks(lb, nblk, *h_loop)
            return pre + body, h
        # dual: the first `dual` loop blocks are chosen for both histories (pre-loop and loop end), then as usual
        out = bytearray(); ha, hb = h_loop, h_pre; e0 = 0.0; k = min(dual, nblk - lb)
        for b in range(lb, lb + k):
            err, f, sh, nib, ha, hb = _vag_block_dual(pcm[28 * b:28 * b + 28], ha, hb); e0 += err / 2
            flag = 6 if b == lb else (3 if b == nblk - 1 else 2)
            if b == lb == nblk - 1: flag = 7
            out += bytes([(f << 4) | sh, flag]) + bytes(((nib[2 * j] & 15) | ((nib[2 * j + 1] & 15) << 4)) for j in range(14))
        if lb + k < nblk:
            rest, h = blocks(lb + k, nblk, *ha); E[0] += e0; out += rest
        else: h = ha; E[0] = e0
        return pre + bytes(out), h
    h = (0, 0)
    for _ in range(6):
        out, h2 = enc(h)
        if h2 == h: break
        h = h2
    if ret_err:                                   # (bytes, squared error of the loop body, its energy)
        return out, E[0], float(sum(float(x) * x for x in pcm[loop_start:]))
    return out

def _center_shift(key_at_44k, grid=1):
    """VAB center note + fine shift (1/128 semitone, raises pitch) so that key `key_at_44k` (may be fractional) plays the
    sample at 44.1 kHz. libsnd's note -> pitch step uses (fine + shift) >> 3, i.e. 1/16-semitone steps, truncated: with
    grid=8 the shift is rounded to the nearest step libsnd plays (else a tone sounds up to 7/128 semitone flat)."""
    import math
    c = math.ceil(key_at_44k - 1e-9)
    sh = math.ceil((c - key_at_44k) * 128 / grid - 0.5 - 1e-9) * grid   # halfway: the lower step (as libsnd's truncation)
    if sh >= 128: c, sh = c - 1, sh - 128   # a full semitone of shift = the note below
    return c, sh

def _grid_err(key_at_44k, grid):
    """Pitch error (semitones) left by _center_shift on libsnd's 1/16-semitone grid (grid=8) or the old rounding."""
    c, sh = _center_shift(key_at_44k, grid)
    return abs((c - (sh // 8 * 8 if grid == 8 else sh) / 128) - key_at_44k)

def scsp_pan_db(dipan):
    """SCSP DIPAN -> (left dB, right dB). Measured in Mednafen (calibration): bits 0-3 = n x 3 dB on one side
    (15 = off); bit 4 = 0 attenuates the LEFT side (0xA2 = right louder by 6 dB), bit 4 = 1 the right side."""
    n = dipan & 15
    a = -200.0 if n == 15 else -3.0 * n
    return (a, 0.0) if not dipan & 0x10 else (0.0, a)

def scsp_pan(dipan):
    """SCSP DIPAN -> libsnd pan 0-127. libsnd (measured): pan p < 64 scales the right side by (p/64)^2,
    p > 64 the left side by ((127-p)/63)^2."""
    l, r = scsp_pan_db(dipan)
    if l == r == 0: return 64
    if l < 0: return min(127, 127 - round(63 * 10 ** (l / 40)))       # left quieter -> towards the right
    return max(0, round(64 * 10 ** (r / 40)))

# Saturn driver laws measured with the emulator calibration (Mednafen; general, not per bank): velocity -> dB
# (all voices, drums included; the curve has a step near 93) and CC 7 = -0.735 dB per step below 127. libsnd (PSX)
# scales velocity, CC 7, tone and program volume as amplitude^2 (40 log10, _libsnd_level).
SAT_VEL_DB = [(0, -90.0), (40, -48.6), (50, -41.2), (64, -24.1), (72, -18.0), (80, -12.0), (86, -7.2),
              (90, -4.3), (100, -6.0), (110, -1.9), (115, -0.6), (120, 0.0), (127, 0.0)]
SAT_CC7_DB_PER_STEP = 0.735
# Every converted Saturn song's tune (README items 1, 6 and 10): song -> its banks (banks with the same music share
# one tune), the tune (gain_db / decay_dbps per voice or (voice, key) for drum keys, storage factors, the converter's
# opt-in keys) and, for the calibrated sets, the calibration set key, rounds and score. 'shipped': WOOD2 / CUT2 / ST03A,
# built by their own steps (PBGM47 / PBGM49, the Tengu Man bank); sat_music_banks builds the others.
SAT_TUNES = {
    # The shipped Saturn banks: WOOD2 and ST03A keep the v1 calibration (loop_repeats 1 and pan_route False rebuild
    # the v1 bank exactly); CUT2 uses the calibration v2 settings with the v1 sample storage and pan routing, which
    # bring the whole song and its parts closer to the Saturn.
    'WOOD2.PAC': {'banks': ['WOOD2.PAC'], 'shipped': True, 'tune': {'keyoff_join': True,
                                                                    'pitch_grid': True,
                                                                    'loop_dual': 1,
                                                                    'cents': {3: 1.2},
                                                                    'up_wrap': True,
                                                                    'decay_dbps': {3: -9.2,
                                                                                   4: -2.93,
                                                                                   5: -2.93,
                                                                                   6: -8.19,
                                                                                   7: -8.19},
                                                                    'gain_db': {0: -0.8,
                                                                                1: -3.7,
                                                                                2: -2.7,
                                                                                3: 0.6,
                                                                                4: -0.9,
                                                                                5: -0.8,
                                                                                6: -0.61,
                                                                                7: -1.1,
                                                                                (8, 45): -1.3,
                                                                                (8, 51): -1.24,
                                                                                (8, 67): 0.76,
                                                                                (8, 75): 0.3,
                                                                                (8, 77): 0.04,
                                                                                (8, 78): 0.2},
                                                                    'gate_frames': 59.94,
                                                                    'key_split': {1: [(0, 52, {'upsample': 8}), (53, 127, {})],
                                                                                  3: [(0, 77, {}),
                                                                                      (78, 127, {'gain_db': -1.8})]},
                                                                    'level_db': 3.21,
                                                                    'loop_repeats': 1,
                                                                    'pan_route': False,
                                                                    'seq_res_scale': 10,
                                                                    'interp_comp': [1, 2, 3, 6, 7],
                                                                    'time_scale': 1.008,
                                                                    'upsample': {0: 2,
                                                                                 1: 4,
                                                                                 2: 4,
                                                                                 3: 4,
                                                                                 4: 0.5,
                                                                                 5: 0.5,
                                                                                 6: 2,
                                                                                 7: 2,
                                                                                 8: 2},
                                                                    'adsr': {(3, 0): (234, 53027), (3, 78): (235, 53027)},
                                                                    'release_rate': {1: 6, 2: 6, 8: 3},
                                                                    'gate_add': {0: -0.3, 1: -0.3}}},
    'CUT2.PAC': {'banks': ['CUT2.PAC'], 'shipped': True, 'tune': {'keyoff_join': True,
                                                                  'interp_comp': True,
                                                                  'up_wrap': True,
                                                                  'adsr': {(1, 55): (255, 57283),
                                                                           (2, 0): (230, 52899),
                                                                           (2, 74): (230, 52901),
                                                                           (2, 83): (231, 52872),
                                                                           (2, 91): (231, 52873),
                                                                           (2, 97): (228, 52963),
                                                                           (3, 0): (230, 52899),
                                                                           (3, 67): (230, 52899),
                                                                           (3, 72): (217, 52771),
                                                                           (3, 77): (215, 52835),
                                                                           (4, 0): (230, 52899),
                                                                           (4, 67): (230, 52873),
                                                                           (4, 72): (217, 52771),
                                                                           (4, 77): (215, 52835),
                                                                           (5, 0): (210, 52771),
                                                                           (5, 67): (209, 52899),
                                                                           (5, 74): (209, 52963),
                                                                           (5, 83): (208, 21091),
                                                                           (6, 0): (210, 52771),
                                                                           (6, 67): (209, 52899),
                                                                           (6, 74): (209, 52963),
                                                                           (6, 83): (209, 52963),
                                                                           (7, 0): (175, 52962),
                                                                           (7, 56): (235, 53027),
                                                                           (7, 63): (233, 53001),
                                                                           (7, 67): (252, 52936),
                                                                           (7, 73): (250, 52963),
                                                                           (8, 0): (175, 52964),
                                                                           (8, 55): (232, 53000),
                                                                           (8, 62): (175, 52963),
                                                                           (8, 67): (250, 52963),
                                                                           (8, 73): (249, 52963),
                                                                           (9, 0): (187, 52259),
                                                                           (9, 68): (182, 52259),
                                                                           (9, 72): (141, 52259),
                                                                           (9, 78): (141, 52259),
                                                                           (9, 83): (157, 52259),
                                                                           (10, 0): (187, 52259),
                                                                           (10, 68): (183, 52259),
                                                                           (10, 72): (157, 52259),
                                                                           (10, 78): (141, 52259),
                                                                           (10, 83): (157, 52259),
                                                                           (7, 62): (175, 52963)},
                                                                  'cents': {},
                                                                  'pitch_grid': True,
                                                                  'loop_dual': 1,
                                                                  'cc7_mid': {6: 'cut', 7: 'cut'},
                                                                  'decay_dbps': {},
                                                                  'gain_db': {0: -0.4,
                                                                              1: 0.86,
                                                                              2: -1.1,
                                                                              3: 3.69,
                                                                              4: 1.4,
                                                                              5: -1.49,
                                                                              6: -1.15,
                                                                              7: 3.7,
                                                                              8: 5.29,
                                                                              9: 2.12,
                                                                              10: 2.1,
                                                                              (11, 47): 0.25,
                                                                              (11, 51): 2.35,
                                                                              (11, 77): 7.9,
                                                                              (11, 78): 6.38},
                                                                  'gate_frames': 59.94,
                                                                  'key_split': {1: [(0, 48, {}), (49, 127, {'upsample': 2})],
                                                                                3: [(0, 71, {'decay_dbps': -11.6}),
                                                                                    (72, 127, {'decay_dbps': -17.4})],
                                                                                4: [(0, 71, {'decay_dbps': -14.8}),
                                                                                    (72, 127, {'decay_dbps': -23.0})],
                                                                                7: [(0, 61, {'upsample': 4}), (62, 127, {})],
                                                                                8: [(0, 61, {'upsample': 4}),
                                                                                    (62, 127, {})]},
                                                                  'level_db': 3.86,
                                                                  'loop_repeats': 1,
                                                                  'pan_route': True,
                                                                  'peg': {},
                                                                  'reverb': True,
                                                                  'seq_res_scale': 10,
                                                                  'time_scale': 1.002,
                                                                  'upsample': {0: 2,
                                                                               1: 4,
                                                                               2: 4,
                                                                               3: 0.5,
                                                                               4: 0.5,
                                                                               5: 2,
                                                                               6: 2,
                                                                               7: 2,
                                                                               8: 2,
                                                                               9: 4,
                                                                               10: 4,
                                                                               11: 4},
                                                                  'vel_db': {3: [(0, -90.0),
                                                                                 (40, -48.6),
                                                                                 (50, -41.2),
                                                                                 (64, -22.39),
                                                                                 (72, -16.69),
                                                                                 (80, -11.25),
                                                                                 (86, -6.66),
                                                                                 (90, -3.85),
                                                                                 (100, -5.67),
                                                                                 (110, -1.59),
                                                                                 (115, -0.35),
                                                                                 (120, 0.03),
                                                                                 (122, 0.02),
                                                                                 (127, 0.0)],
                                                                             8: [(0, -90.0),
                                                                                 (40, -48.6),
                                                                                 (50, -41.2),
                                                                                 (64, -22.5),
                                                                                 (72, -16.74),
                                                                                 (80, -11.32),
                                                                                 (86, -6.74),
                                                                                 (90, -3.82),
                                                                                 (100, -5.74),
                                                                                 (110, -1.61),
                                                                                 (115, -0.41),
                                                                                 (120, 0.01),
                                                                                 (122, 0.01),
                                                                                 (127, 0.0)],
                                                                             'drum': [(0, -90.0),
                                                                                      (40, -46.32),
                                                                                      (50, -39.52),
                                                                                      (64, -23.23),
                                                                                      (72, -17.39),
                                                                                      (80, -11.48),
                                                                                      (86, -7.08),
                                                                                      (90, -4.27),
                                                                                      (100, -5.6),
                                                                                      (110, -1.85),
                                                                                      (115, -0.34),
                                                                                      (120, 0.0),
                                                                                      (122, 0.0),
                                                                                      (127, 0.0)],
                                                                             'melodic': [(0, -90.0),
                                                                                         (40, -46.43),
                                                                                         (50, -40.04),
                                                                                         (64, -23.58),
                                                                                         (72, -17.4),
                                                                                         (80, -11.7),
                                                                                         (86, -7.2),
                                                                                         (90, -4.28),
                                                                                         (100, -5.5),
                                                                                         (110, -1.76),
                                                                                         (115, -0.37),
                                                                                         (120, 0.16),
                                                                                         (122, 0.06),
                                                                                         (127, 0.0)]},
                                                                  'gate_add': {12: 0.15}}},
    'ST03A.PAC': {'banks': ['ST03A.PAC'], 'shipped': True, 'tune': {'keyoff_join': True,
                                                                    'adsr': {(6, 0): (4601, 52484),
                                                                             (16, 79): (192, 20899),
                                                                             (8, 0): (219, 52771),
                                                                             (9, 0): (4586, 52844),
                                                                             (11, 70): (127, 53539),
                                                                             (13, 0): (182, 52132),
                                                                             (13, 77): (170, 52004),
                                                                             (14, 0): (182, 52132),
                                                                             (14, 77): (170, 52004),
                                                                             (15, 0): (182, 52132),
                                                                             (15, 77): (170, 52004)},
                                                                    'up_wrap': True,
                                                                    'pitch_grid': True,
                                                                    'loop_dual': 1,
                                                                    'cents': {2: -1.3, 3: -2.1},
                                                                    'decay_dbps': {2: -4.1,
                                                                                   3: -4.1,
                                                                                   4: -4.1,
                                                                                   5: -1.9,
                                                                                   6: -25.1,
                                                                                   7: -17.5,
                                                                                   8: -17.5,
                                                                                   9: -12.4,
                                                                                   10: -12.4,
                                                                                   11: -1.8,
                                                                                   12: -1.8,
                                                                                   13: -97.0,
                                                                                   14: -97.0,
                                                                                   15: -97.0},
                                                                    'gain_db': {1: 3.18,
                                                                                2: 6.48,
                                                                                3: 1.45,
                                                                                4: -0.4,
                                                                                5: -4.9,
                                                                                6: -3.18,
                                                                                (6, 0): -5.54,
                                                                                7: 0.2,
                                                                                8: 0.93,
                                                                                9: 1.2,
                                                                                10: 1.29,
                                                                                11: -0.67,
                                                                                12: 1.3,
                                                                                13: -3.89,
                                                                                14: -6.9,
                                                                                15: -6.6,
                                                                                (16, 45): -0.6,
                                                                                (16, 67): -2.4,
                                                                                (16, 77): -0.5,
                                                                                (16, 79): 1.1,
                                                                                (16, 86): -0.5,
                                                                                (16, 87): -0.7,
                                                                                (16, 88): -0.4},
                                                                    'gate_frames': 59.94,
                                                                    'key_split': {11: [(0, 69, {}),
                                                                                       (70, 127, {'gain_db': 1.4})],
                                                                                  13: [(0, 76, {'decay_rate': 47}),
                                                                                       (77, 127, {'decay_rate': 46})],
                                                                                  14: [(0, 76, {'decay_rate': 47}),
                                                                                       (77, 127, {'decay_rate': 46})],
                                                                                  15: [(0, 76, {'decay_rate': 47}),
                                                                                       (77, 127, {'decay_rate': 46})]},
                                                                    'level_db': 9.1,
                                                                    'loop_repeats': 1,
                                                                    'pan_route': False,
                                                                    'release_rate': {2: 6, 3: 7, 4: 7, 1: 6, 6: 4},
                                                                    'reverb': False,
                                                                    'seq_res_scale': 10,
                                                                    'interp_comp': True,
                                                                    'upsample': {1: 2,
                                                                                 2: 3,
                                                                                 3: 3,
                                                                                 4: 3,
                                                                                 5: 2,
                                                                                 6: 2,
                                                                                 11: 2,
                                                                                 12: 2,
                                                                                 16: 2},
                                                                    'vel_db': {'drum': [(0, -90.0),
                                                                                        (40, -48.6),
                                                                                        (50, -41.2),
                                                                                        (64, -23.4),
                                                                                        (72, -17.0),
                                                                                        (80, -11.3),
                                                                                        (86, -6.6),
                                                                                        (90, -3.4),
                                                                                        (100, -4.2),
                                                                                        (110, -0.7),
                                                                                        (115, -0.2),
                                                                                        (120, 0.0),
                                                                                        (127, 0.0)],
                                                                               'melodic': [(0, -90.0),
                                                                                           (40, -48.6),
                                                                                           (50, -41.2),
                                                                                           (64, -24.1),
                                                                                           (72, -18.0),
                                                                                           (80, -12.0),
                                                                                           (86, -7.2),
                                                                                           (90, -4.3),
                                                                                           (100, -6.0),
                                                                                           (110, -1.9),
                                                                                           (115, -0.6),
                                                                                           (120, 0.0),
                                                                                           (127, 0.0)]},
                                                                    'layer_gain_db': {(1, 1): 5.2},
                                                                    'gate_add': {1: -0.5, 6: -0.15}}},
    # The other converted Saturn songs (README item 10; calibrated against the Saturn in Mednafen, then by part and
    # whole song on the offline renderer): banks with the same music, the calibration set key, rounds and score, the tune.
    'ST06A.PAC': {'set': '2584cbcbf454', 'banks': ['ST06A.PAC'], 'rounds': 9, 'score': 0.77, 'treble': True, 'version': 1,
                  'tune': {'keyoff_join': True,
                           'reverb': False,
                           'seq_res_scale': 10,
                           'gate_frames': 59.94,
                           'level_db': 6.98,
                           'time_scale': 1.01096,
                           'gain_db': {1: 0.23,
                                       2: 0.11,
                                       3: -4.99,
                                       4: 0.89,
                                       5: -0.14,
                                       6: 1.7,
                                       7: 1.32,
                                       8: -4.81,
                                       (9, 47): -2.3,
                                       (9, 77): 1.55,
                                       (9, 75): -2.69,
                                       (9, 67): -0.26,
                                       (3, 60): -4.11},
                           'decay_dbps': {1: -2.31,
                                          2: -8.08,
                                          3: -32.38,
                                          4: -16.19,
                                          5: -16.09,
                                          6: -8.2,
                                          7: -8.19,
                                          8: -6.09},
                           'upsample': {1: 2, 2: 2, 3: 2, 4: 2, 5: 2, 6: 2, 7: 2, 8: 2, 9: 2},
                           'peg': {4: None, 5: None},
                           'adsr': {(3, 60): (208, 52935),
                                    (3, 0): (208, 20771),
                                    (4, 0): (218, 52771),
                                    (5, 0): (218, 52771),
                                    (8, 0): (6650, 53091),
                                    (9, 77): (144, 20008)},
                           'vel_db': {'melodic': [(0, -90.0),
                                                  (40, -46.34),
                                                  (50, -39.11),
                                                  (64, -23.08),
                                                  (72, -16.88),
                                                  (80, -11.35),
                                                  (86, -7.04),
                                                  (90, -3.83),
                                                  (100, -5.67),
                                                  (110, -1.72),
                                                  (115, -0.42),
                                                  (120, -0.06),
                                                  (122, 0.04),
                                                  (127, 0.0)],
                                      'drum': [(0, -90.0),
                                               (40, -46.77),
                                               (50, -39.54),
                                               (64, -23.33),
                                               (72, -17.53),
                                               (80, -11.56),
                                               (86, -7.03),
                                               (90, -4.25),
                                               (100, -5.76),
                                               (110, -1.85),
                                               (115, -0.39),
                                               (120, 0.0),
                                               (122, 0.0),
                                               (127, 0.0)]},
                           'key_split': {3: [(0, 59, {'layer_upsample': [[0, 8], [1, 4]]}),
                                             (60, 127, {'layer_upsample': [[0, 4], [1, 2]]})]},
                           'loop_repeats': 1,
                           'loop_dual': 1,
                           'interp_comp': [1, 2, 3, 6, 7, 8, 9],
                           'up_wrap': True,
                           'pan_route': True,
                           'layer_gain_db': {(3, 1): 10.1},
                           'release_rate': {1: 5, 3: 3, 4: 3, 5: 3, 7: 5, 9: 8},
                           'gate_add': {0: -0.3, 2: -0.15, 3: -0.15, 4: -0.15, 8: -0.15}}},
    'ST05A.PAC': {'set': '64b588c6479c', 'banks': ['ST05A.PAC', 'ST05B.PAC'], 'rounds': 12, 'score': 0.81, 'treble': True, 'version': 1,
                  'tune': {'keyoff_join': True,
                           'reverb': False,
                           'seq_res_scale': 10,
                           'gate_frames': 59.94,
                           'level_db': -1.6,
                           'time_scale': 1.00733,
                           'gain_db': {1: -1.28,
                                       2: -1.7,
                                       3: 1.17,
                                       4: 1.84,
                                       5: 2.01,
                                       6: 0.28,
                                       7: -1.84,
                                       8: 1.34,
                                       9: 2.23,
                                       (10, 47): -1.91,
                                       (10, 84): -1.71,
                                       (10, 51): -2.1,
                                       (10, 75): 5.36,
                                       (10, 76): 4.27,
                                       (10, 24): 1.22,
                                       (5, 0): 2.05},
                           'decay_dbps': {3: -14.46, 8: -14.46, 2: -0.78, 4: -70.14, 5: -70.14, 7: -0.78, 9: -70.14},
                           'upsample': {1: 2, 2: 2, 3: 2, 6: 2, 7: 2, 8: 2, 10: 2},
                           'peg': {},
                           'adsr': {(10, 75): (160, 52516),
                                    (10, 76): (112, 51172),
                                    (5, 0): (176, 20640),
                                    (4, 0): (176, 20643),
                                    (8, 0): (3327, 52707),
                                    (9, 0): (176, 20643)},
                           'decay_rate': {4: 46, 5: 46, 9: 46, 2: 72, 3: 56, 7: 72, 8: 56},
                           'vel_db': {'melodic': [(0, -90.0),
                                                  (40, -25.73),
                                                  (50, -18.12),
                                                  (64, -7.96),
                                                  (72, -1.81),
                                                  (80, -0.15),
                                                  (86, 0.01),
                                                  (90, -1.81),
                                                  (100, -1.57),
                                                  (110, -0.38),
                                                  (115, -0.02),
                                                  (120, -0.05),
                                                  (122, -0.07),
                                                  (127, 0.0)],
                                      'drum': [(0, -90.0),
                                               (40, -25.68),
                                               (50, -18.53),
                                               (64, -7.94),
                                               (72, -1.78),
                                               (80, -0.09),
                                               (86, -0.02),
                                               (90, -1.76),
                                               (100, -1.18),
                                               (110, -0.57),
                                               (115, -0.04),
                                               (120, 0.0),
                                               (122, -0.0),
                                               (127, 0.0)]},
                           'key_split': {2: [(0, 127, {'layer_upsample': [[0, 4]]})],
                                         7: [(0, 127, {'layer_upsample': [[0, 4]]})]},
                           'loop_repeats': 1,
                           'pitch_grid': True,
                           'loop_dual': 1,
                           'up_wrap': True,
                           'pan_route': True,
                           'cc10_map': {7: ([0, 0], [64, 64], [84, 100], [127, 127])}}},
    'ST02A.PAC': {'set': '85417314c4bb', 'banks': ['ST02A.PAC'], 'rounds': 14, 'score': 0.68, 'treble': True, 'version': 1,
                  'tune': {'keyoff_join': True,
                           'cc10_pan': True,
                           'spu_low': True,
                           'reverb': False,
                           'seq_res_scale': 10,
                           'gate_frames': 59.94,
                           'level_db': 15.33,
                           'chan_gain_db': {2: 2.25},
                           'time_scale': 1.00199,
                           'gain_db': {2: -7.4,
                                       3: 3.11,
                                       4: -1.14,
                                       5: -2.02,
                                       6: -1.83,
                                       7: -1.57,
                                       9: 1.64,
                                       (1, 47): -0.86,
                                       (1, 62): 0.38,
                                       (1, 36): 2.69},
                           'decay_dbps': {2: -3.16, 4: -46.76, 5: -31.5, 6: -41.6, 9: -1.01},
                           'upsample': {1: 2, 2: 2, 3: 2, 4: 2, 5: 2, 6: 2, 7: 2, 9: 2},
                           'peg': {},
                           'adsr': {(1, 47): (255, 52419),
                                    (2, 0): (4863, 53219),
                                    (5, 0): (255, 52451),
                                    (5, 60): (222, 52451),
                                    (5, 72): (255, 52451),
                                    (6, 0): (204, 52518),
                                    (7, 0): (255, 52451),
                                    (7, 60): (222, 52451),
                                    (7, 72): (255, 52451),
                                    (1, 36): (201, 52515)},
                           'decay_rate': {4: 48, 2: 64, 5: 54, 6: 52, 9: 71},
                           'vel_db': {'melodic': [(0, -90.0),
                                                  (40, -34.53),
                                                  (50, -26.67),
                                                  (64, -16.83),
                                                  (72, -10.69),
                                                  (80, -9.36),
                                                  (86, -8.62),
                                                  (90, -7.8),
                                                  (100, -5.6),
                                                  (110, -4.03),
                                                  (115, -2.59),
                                                  (120, -1.81),
                                                  (122, -1.99),
                                                  (127, 0.0)],
                                      'drum': [(0, -90.0),
                                               (40, -32.6),
                                               (50, -26.55),
                                               (64, -16.42),
                                               (72, -10.67),
                                               (80, -9.38),
                                               (86, -8.71),
                                               (90, -8.04),
                                               (100, -5.67),
                                               (110, -3.98),
                                               (115, -2.71),
                                               (120, -2.05),
                                               (122, -2.05),
                                               (127, 0.0)]},
                           'key_split': {5: [(0, 59, {'layer_upsample': [[0, 16], [1, 4]]}),
                                             (60, 71, {'layer_upsample': [[0, 8], [1, 4]]}),
                                             (72, 127, {'layer_upsample': [[0, 4], [1, 3]]})],
                                         7: [(0, 59, {'layer_upsample': [[0, 16]]}),
                                             (60, 71, {'layer_upsample': [[0, 8]]}),
                                             (72, 127, {'layer_upsample': [[0, 4]]})]},
                           'loop_repeats': 1,
                           'pitch_grid': True,
                           'loop_dual': 1,
                           'interp_comp': [2, 3, 4],
                           'detune_exact': True,
                           'keyoff_clamp': True,
                           'up_wrap': True,
                           'chan_prog': [8],
                           'pan_route': True,
                           'layer_gain_db': {(5, 1): 8.2},
                           'release_rate': {1: 3, 6: 6}}},
    'ST08A.PAC': {'set': 'e3b2276b1d7a', 'banks': ['ST08A.PAC'], 'rounds': 3, 'score': 0.57, 'version': 1,
                  'tune': {'keyoff_join': True,
                           'reverb': False,
                           'seq_res_scale': 10,
                           'gate_frames': 59.94,
                           'level_db': 10.17,
                           'time_scale': 1.00643,
                           'gain_db': {1: -5.4,
                                       2: -4.17,
                                       3: -4.77,
                                       4: 3.64,
                                       5: -2.87,
                                       6: 3.43,
                                       7: 3.65,
                                       8: 2.11,
                                       9: 2.29,
                                       10: -4.36,
                                       (11, 47): -7.75,
                                       (11, 67): -2.16,
                                       (11, 77): 3.6,
                                       (2, 0): -3.94,
                                       (3, 0): -3.81},
                           'decay_dbps': {2: -27.0, 3: -27.0, 4: -27.0, 5: -27.0},
                           'upsample': {1: 2, 2: 2, 3: 2, 10: 2, 11: 2},
                           'peg': {},
                           'adsr': {(11, 77): (4728, 51299),
                                    (2, 0): (208, 53000),
                                    (3, 0): (210, 20646),
                                    (1, 0): (221, 52774),
                                    (4, 0): (8157, 52451),
                                    (4, 103): (8191, 52323),
                                    (4, 115): (8140, 52195),
                                    (5, 0): (8157, 52451),
                                    (5, 103): (8191, 52323),
                                    (5, 115): (8140, 52195)},
                           'vel_db': {'melodic': [(0, -90.0),
                                                  (40, -33.76),
                                                  (50, -27.09),
                                                  (64, -17.84),
                                                  (72, -12.27),
                                                  (80, -6.9),
                                                  (86, -2.77),
                                                  (90, -0.0),
                                                  (100, 0.16),
                                                  (110, -1.16),
                                                  (115, -0.37),
                                                  (120, 0.04),
                                                  (122, 0.07),
                                                  (127, 0.0)],
                                      'drum': [(0, -90.0),
                                               (40, -34.95),
                                               (50, -27.79),
                                               (64, -18.62),
                                               (72, -12.96),
                                               (80, -7.08),
                                               (86, -2.53),
                                               (90, 0.03),
                                               (100, -0.01),
                                               (110, -1.45),
                                               (115, -0.61),
                                               (120, 0.0),
                                               (122, 0.0),
                                               (127, 0.0)]},
                           'decay_rate': {2: 55, 3: 55, 4: 55, 5: 55},
                           'loop_repeats': 1,
                           'pitch_grid': True,
                           'loop_dual': 1,
                           'interp_comp': True,
                           'up_wrap': True,
                           'pan_route': True,
                           'release_rate': {1: 6, 3: 6},
                           'gate_add': {1: -0.5, 3: -0.3}}},
    'CLR00.PAC': {'set': '3ac1febcb2c3', 'banks': ['CLR00.PAC', 'CLR01.PAC', 'CLR02.PAC', 'CLR03.PAC', 'CLR04.PAC', 'CLR05.PAC', 'CLR06.PAC', 'CLR07.PAC'], 'rounds': 2, 'score': 0.81, 'version': 1,
                  'tune': {'keyoff_join': True,
                           'reverb': False,
                           'seq_res_scale': 10,
                           'gate_frames': 59.94,
                           'level_db': -0.92,
                           'time_scale': 1.006,
                           'gain_db': {1: -0.37,
                                       2: 0.46,
                                       3: -0.2,
                                       4: 0.02,
                                       5: -0.12,
                                       6: 0.34,
                                       7: 0.18,
                                       8: 0.53,
                                       9: 1.29,
                                       10: 0.68,
                                       11: 0.81,
                                       12: -0.02,
                                       (13, 60): -0.04,
                                       (13, 61): -0.04,
                                       (13, 62): 1.1,
                                       (13, 63): -0.75,
                                       (12, 0): 1.07},
                           'decay_dbps': {},
                           'upsample': {1: 2, 2: 2, 3: 2, 4: 2, 5: 2, 6: 2, 7: 2, 8: 2, 9: 2, 12: 2, 13: 2},
                           'peg': {},
                           'adsr': {(12, 0): (232, 53006),
                                    (9, 0): (233, 53027),
                                    (13, 62): (139, 51427),
                                    (13, 63): (219, 52579)},
                           'vel_db': {'melodic': [(0, -90.0),
                                                  (40, -45.7),
                                                  (50, -38.45),
                                                  (64, -22.37),
                                                  (72, -16.68),
                                                  (80, -11.17),
                                                  (86, -6.99),
                                                  (90, -3.85),
                                                  (100, -5.66),
                                                  (110, -1.87),
                                                  (115, -0.44),
                                                  (120, -0.01),
                                                  (122, 0.0),
                                                  (127, 0.0)],
                                      'drum': [(0, -90.0),
                                               (40, -45.74),
                                               (50, -38.61),
                                               (64, -22.43),
                                               (72, -16.67),
                                               (80, -11.2),
                                               (86, -6.89),
                                               (90, -3.84),
                                               (100, -5.56),
                                               (110, -1.86),
                                               (115, -0.52),
                                               (120, 0.0),
                                               (122, 0.0),
                                               (127, 0.0)]},
                           'loop_repeats': 1,
                           'pitch_grid': True,
                           'loop_dual': 1,
                           'interp_comp': True,
                           'up_wrap': True,
                           'pan_route': True,
                           'release_rate': {1: 5, 2: 5, 3: 5, 6: 3, 10: 5, 11: 5, 13: 3},
                           'gate_add': {1: -0.15, 2: -0.15, 3: -0.15, 6: -0.15, 14: -0.5}}},
    'ST01A.PAC': {'set': '9f8b2b2e40a4', 'banks': ['ST01A.PAC'], 'rounds': 3, 'score': 0.72, 'version': 1,
                  'tune': {'keyoff_join': True,
                           'cc10_pan': True,
                           'spu_low': True,
                           'reverb': False,
                           'seq_res_scale': 10,
                           'gate_frames': 59.94,
                           'level_db': 3.1,
                           'time_scale': 1.00348,
                           'gain_db': {1: -2.61,
                                       2: -3.23,
                                       3: 2.78,
                                       4: 1.6,
                                       5: 2.38,
                                       6: -2.94,
                                       7: 2.27,
                                       8: 3.26,
                                       9: 2.59,
                                       (10, 47): 1.53,
                                       (10, 51): 1.1,
                                       (10, 76): 2.87,
                                       (10, 84): -0.56,
                                       (2, 0): -1.0},
                           'decay_dbps': {6: -12.6, 7: -9.05, 8: -9.05, 9: -9.05},
                           'upsample': {1: 2, 2: 2, 3: 3, 4: 3, 5: 3, 6: 2, 7: 2, 8: 2, 9: 2, 10: 2},
                           'peg': {},
                           'adsr': {(2, 0): (233, 53032), (3, 0): (3321, 53091), (6, 0): (234, 52835)},
                           'vel_db': {'melodic': [(0, -90.0),
                                                  (40, -30.62),
                                                  (50, -24.13),
                                                  (64, -13.92),
                                                  (72, -7.95),
                                                  (80, -11.5),
                                                  (86, -9.13),
                                                  (90, -7.23),
                                                  (100, -4.09),
                                                  (110, -0.4),
                                                  (115, 0.01),
                                                  (120, -0.13),
                                                  (122, -0.02),
                                                  (127, 0.0)],
                                      'drum': [(0, -90.0),
                                               (40, -30.99),
                                               (50, -24.06),
                                               (64, -13.88),
                                               (72, -8.03),
                                               (80, -11.17),
                                               (86, -8.75),
                                               (90, -7.42),
                                               (100, -3.82),
                                               (110, -0.49),
                                               (115, -0.04),
                                               (120, 0.0),
                                               (122, 0.0),
                                               (127, 0.0)]},
                           'decay_rate': {6: 57, 7: 59, 8: 59, 9: 59},
                           'loop_repeats': 1,
                           'pitch_grid': True,
                           'loop_dual': 1,
                           'cents': {8: -2.5, 9: -5.6},
                           'interp_comp': True,
                           'up_wrap': True,
                           'pan_route': True,
                           'release_rate': {6: 3, 7: 4},
                           'gate_add': {7: -0.15}}},
    'ST04A.PAC': {'set': 'edde2a7bf0c0', 'banks': ['ST04A.PAC'], 'rounds': 4, 'score': 0.99, 'version': 1,
                  'tune': {'keyoff_join': True,
                           'reverb': False,
                           'seq_res_scale': 10,
                           'gate_frames': 59.94,
                           'level_db': -0.46,
                           'time_scale': 1.00199,
                           'gain_db': {1: 1.35,
                                       2: -0.35,
                                       4: -0.59,
                                       5: -0.39,
                                       6: -0.4,
                                       7: -0.44,
                                       8: -0.31,
                                       9: 0.05,
                                       10: 0.82,
                                       11: 1.27,
                                       (12, 60): -1.03,
                                       (12, 61): -0.93,
                                       (12, 62): 7.28,
                                       (12, 63): 6.22,
                                       (12, 64): 0.02,
                                       (6, 0): 1.16,
                                       (7, 0): 0.89},
                           'decay_dbps': {2: -40.92, 4: -40.92, 5: -40.92, 8: -1.01, 9: -1.01, 10: -27.0, 11: -27.0},
                           'upsample': {1: 2, 2: 2, 4: 2, 5: 2, 6: 2, 7: 2, 8: 2, 9: 2, 10: 2, 11: 2, 12: 2},
                           'peg': {},
                           'adsr': {(12, 62): (123, 51171),
                                    (12, 63): (176, 52515),
                                    (6, 0): (7400, 52992),
                                    (7, 0): (7401, 52992),
                                    (2, 0): (202, 52323),
                                    (5, 0): (202, 52323),
                                    (4, 0): (202, 52323),
                                    (8, 0): (127, 53539),
                                    (9, 0): (127, 53539),
                                    (10, 0): (218, 52579),
                                    (11, 0): (218, 52579)},
                           'decay_rate': {2: 49, 4: 49, 5: 49, 8: 71, 9: 71, 10: 55, 11: 55},
                           'vel_db': {'melodic': [(0, -90.0),
                                                  (40, -38.77),
                                                  (50, -27.98),
                                                  (64, -16.58),
                                                  (72, -10.8),
                                                  (80, -5.37),
                                                  (86, -0.75),
                                                  (90, -6.37),
                                                  (100, -5.24),
                                                  (110, -2.95),
                                                  (115, -2.14),
                                                  (120, -1.4),
                                                  (122, -0.72),
                                                  (127, 0.0)],
                                      'drum': [(0, -90.0),
                                               (40, -38.95),
                                               (50, -28.42),
                                               (64, -16.92),
                                               (72, -11.11),
                                               (80, -5.26),
                                               (86, -0.94),
                                               (90, -6.92),
                                               (100, -5.2),
                                               (110, -3.09),
                                               (115, -2.5),
                                               (120, -1.87),
                                               (122, -0.93),
                                               (127, 0.0)]},
                           'loop_repeats': 1,
                           'pitch_grid': True,
                           'loop_dual': 1,
                           'interp_comp': [1, 2, 4, 5, 6, 7, 10, 11, 12],
                           'up_wrap': True,
                           'pan_route': True,
                           'gate_add': {12: -0.5}}},
    'ST07A.PAC': {'set': '388642f4b936', 'banks': ['ST07A.PAC'], 'rounds': 5, 'score': 0.86, 'treble': True, 'version': 1,
                  'tune': {'keyoff_join': True,
                           'reverb': False,
                           'seq_res_scale': 10,
                           'gate_frames': 59.94,
                           'level_db': 4.88,
                           'time_scale': 1.01419,
                           'gain_db': {1: 0.34,
                                       2: 1.83,
                                       3: 1.33,
                                       4: 1.32,
                                       5: 2.82,
                                       6: 1.8,
                                       7: -0.42,
                                       8: 3.9,
                                       9: 4.32,
                                       10: -0.13,
                                       11: 0.56,
                                       (12, 60): 4.21,
                                       (12, 65): 4.64,
                                       (12, 66): 6.51,
                                       (12, 67): 11.21,
                                       (4, 0): 2.27},
                           'decay_dbps': {2: -27.0, 3: -27.0, 4: -27.0, 5: -2.43, 6: -2.04, 7: -27.0},
                           'upsample': {1: 2, 2: 2, 3: 2, 4: 4, 5: 2, 6: 2, 7: 4, 8: 2, 9: 2, 12: 4},
                           'peg': {},
                           'adsr': {(4, 0): (210, 52739),
                                    (2, 0): (219, 52579),
                                    (3, 0): (219, 52579),
                                    (7, 0): (210, 52771),
                                    (12, 66): (145, 51558),
                                    (12, 67): (182, 52134)},
                           'vel_db': {'melodic': [(0, -90.0),
                                                  (40, -46.66),
                                                  (50, -39.59),
                                                  (64, -23.04),
                                                  (72, -17.27),
                                                  (80, -11.71),
                                                  (86, -7.09),
                                                  (90, -4.05),
                                                  (100, -5.71),
                                                  (110, -1.86),
                                                  (115, -0.3),
                                                  (120, 0.11),
                                                  (122, -0.14),
                                                  (127, 0.0)],
                                      'drum': [(0, -90.0),
                                               (40, -44.94),
                                               (50, -38.04),
                                               (64, -22.37),
                                               (72, -16.58),
                                               (80, -11.11),
                                               (86, -6.82),
                                               (90, -3.83),
                                               (100, -5.46),
                                               (110, -1.85),
                                               (115, -0.51),
                                               (120, 0.0),
                                               (122, -0.01),
                                               (127, 0.0)]},
                           'decay_rate': {2: 55, 3: 55, 4: 55, 5: 66, 6: 67, 7: 55},
                           'key_split': {1: [(0, 46, {'layer_upsample': [[0, 8]]}),
                                             (47, 127, {'layer_upsample': [[0, 4]]})]},
                           'loop_repeats': 1,
                           'pitch_grid': True,
                           'loop_dual': 1,
                           'interp_comp': True,
                           'up_wrap': True,
                           'pan_route': True,
                           'release_rate': {1: 5, 4: 3, 5: 5, 6: 5, 8: 5, 9: 5, 11: 5, 12: 6},
                           'gate_add': {1: -0.3, 8: -0.5, 9: -0.5, 11: -0.3}}},
    'BS01C.PAC': {'set': 'f53ee3dba3e4', 'banks': ['BS01C.PAC', 'BS02C.PAC', 'BS03C.PAC', 'BS04C.PAC', 'BS05C.PAC', 'BS07C.PAC', 'BS08C.PAC', 'BS09C.PAC', 'BS10C.PAC', 'BS11C.PAC'], 'rounds': 9, 'score': 0.42, 'version': 1,
                  'tune': {'keyoff_join': True,
                           'keyoff_clamp': True,
                           'reverb': False,
                           'seq_res_scale': 10,
                           'gate_frames': 59.94,
                           'level_db': -3.85,
                           'time_scale': 1.00694,
                           'gain_db': {1: -0.11,
                                       2: -0.17,
                                       3: -0.27,
                                       4: 1.6,
                                       5: 0.63,
                                       (7, 45): -1.35,
                                       (7, 51): -1.35,
                                       (7, 77): 1.13,
                                       (7, 81): -0.86,
                                       (7, 88): -0.95,
                                       (7, 87): -0.82,
                                       (7, 84): -0.9,
                                       (4, 0): 0.24},
                           'decay_dbps': {2: -9.05, 3: -9.05, 4: -31.5},
                           'upsample': {1: 2, 2: 2, 3: 2, 4: 2, 5: 3, 7: 2},
                           'peg': {},
                           'adsr': {(7, 77): (139, 51427), (4, 0): (111, 53444)},
                           'decay_rate': {2: 59, 3: 59, 4: 54},
                           'vel_db': {'melodic': [(0, -90.0),
                                                  (40, -39.75),
                                                  (50, -32.16),
                                                  (64, -22.14),
                                                  (72, -15.98),
                                                  (80, -10.37),
                                                  (86, -5.62),
                                                  (90, -7.15),
                                                  (100, -3.68),
                                                  (110, 0.03),
                                                  (115, -0.04),
                                                  (120, 0.02),
                                                  (122, -0.02),
                                                  (127, 0.0)],
                                      'drum': [(0, -90.0),
                                               (40, -39.94),
                                               (50, -32.1),
                                               (64, -22.35),
                                               (72, -16.21),
                                               (80, -10.59),
                                               (86, -5.71),
                                               (90, -7.06),
                                               (100, -3.75),
                                               (110, -0.02),
                                               (115, -0.04),
                                               (120, 0.0),
                                               (122, 0.0),
                                               (127, 0.0)]},
                           'loop_repeats': 1,
                           'pitch_grid': True,
                           'loop_dual': 1,
                           'interp_comp': True,
                           'up_wrap': True,
                           'pan_route': True,
                           'release_rate': {4: 4, 5: 6}}},
    'BS00A.PAC': {'set': '8b3b303f0a5d', 'banks': ['BS00A.PAC', 'BS02A.PAC', 'BS04A.PAC', 'BS05A.PAC', 'BS06A.PAC'], 'rounds': 2, 'score': 1.0, 'version': 1,
                  'tune': {'keyoff_join': True,
                           'keyoff_clamp': True,
                           'reverb': False,
                           'seq_res_scale': 10,
                           'gate_frames': 59.94,
                           'level_db': 9.76,
                           'time_scale': 1.00185,
                           'gain_db': {1: -3.09,
                                       2: -0.12,
                                       3: 0.04,
                                       4: -0.04,
                                       5: 0.12,
                                       6: 0.54,
                                       7: -0.12,
                                       8: 0.88,
                                       (9, 47): -1.78,
                                       (9, 54): -2.14,
                                       (9, 76): 1.42,
                                       (9, 75): 0.03,
                                       (9, 88): -7.3,
                                       (9, 87): -7.3,
                                       (9, 86): -7.29,
                                       (2, 0): 3.04},
                           'decay_dbps': {1: -2.23, 2: -23.72, 5: -49.5, 6: -49.49, 7: -4.43, 8: -4.37},
                           'upsample': {1: 2, 2: 2, 3: 2, 4: 2, 5: 2, 6: 2, 7: 2, 8: 2, 9: 2},
                           'peg': {},
                           'adsr': {(2, 0): (211, 52746), (5, 0): (202, 52325), (6, 0): (202, 52325)},
                           'decay_rate': {5: 49, 6: 49},
                           'vel_db': {'melodic': [(0, -90.0),
                                                  (40, -40.83),
                                                  (50, -30.08),
                                                  (64, -16.35),
                                                  (72, -10.03),
                                                  (80, -4.33),
                                                  (86, 0.05),
                                                  (90, -6.46),
                                                  (100, -4.96),
                                                  (110, -2.63),
                                                  (115, -1.82),
                                                  (120, -1.15),
                                                  (122, -0.52),
                                                  (127, 0.0)],
                                      'drum': [(0, -90.0),
                                               (40, -40.89),
                                               (50, -29.88),
                                               (64, -16.26),
                                               (72, -10.08),
                                               (80, -4.21),
                                               (86, -0.01),
                                               (90, -6.49),
                                               (100, -5.04),
                                               (110, -2.54),
                                               (115, -1.87),
                                               (120, -1.17),
                                               (122, -0.5),
                                               (127, 0.0)]},
                           'loop_repeats': 1,
                           'pitch_grid': True,
                           'loop_dual': 1,
                           'cc7_mid': {7: 'cut', 8: 'cut'},
                           'interp_comp': [1, 9],
                           'detune_exact': True,
                           'up_wrap': True,
                           'pan_route': True,
                           'cc10_map': {3: ([0, 0], [54, 45], [64, 64], [74, 83], [127, 127]),
                                        4: ([0, 0], [54, 45], [64, 64], [74, 83], [127, 127]),
                                        5: ([0, 0], [54, 45], [64, 64], [74, 83], [127, 127]),
                                        6: ([0, 0], [54, 45], [64, 64], [74, 83], [127, 127])},
                           'release_rate': {1: 4, 5: 5, 6: 5},
                           'gate_add': {0: -0.3, 1: -0.3, 5: -0.15, 6: -0.15, 10: -0.5}}},
    'BS01B.PAC': {'set': 'b62f8b3b494a', 'banks': ['BS01B.PAC', 'BS02B.PAC', 'BS03B.PAC', 'BS04B.PAC', 'BS05B.PAC', 'BS06B.PAC', 'BS07B.PAC', 'BS08B.PAC', 'BS09B.PAC', 'BS10B.PAC', 'BS11B.PAC', 'DUO00.PAC', 'FORTE1.PAC'], 'rounds': 3, 'score': 0.82, 'version': 1,
                  'tune': {'keyoff_join': True,
                           'reverb': False,
                           'seq_res_scale': 10,
                           'gate_frames': 59.94,
                           'level_db': -1.46,
                           'time_scale': 1.01197,
                           'gain_db': {1: 0.01, 2: 1.11, (3, 76): 3.54, (3, 77): 3.58},
                           'decay_dbps': {},
                           'upsample': {1: 2, 2: 2, 3: 2},
                           'peg': {},
                           'adsr': {},
                           'vel_db': {'melodic': [(0, -90.0),
                                                  (40, -48.9),
                                                  (50, -41.03),
                                                  (64, -24.22),
                                                  (72, -17.91),
                                                  (80, -12.12),
                                                  (86, -7.07),
                                                  (90, -6.47),
                                                  (100, -5.89),
                                                  (110, -1.85),
                                                  (115, -0.46),
                                                  (120, 0.01),
                                                  (122, 0.13),
                                                  (127, 0.0)],
                                      'drum': [(0, -90.0),
                                               (40, -46.13),
                                               (50, -38.81),
                                               (64, -22.29),
                                               (72, -16.89),
                                               (80, -11.02),
                                               (86, -7.26),
                                               (90, -3.91),
                                               (100, -5.54),
                                               (110, -1.99),
                                               (115, -0.44),
                                               (120, 0.0),
                                               (122, 0.0),
                                               (127, 0.0)]},
                           'loop_repeats': 1,
                           'loop_dual': 1,
                           'interp_comp': [1, 2, 3],
                           'up_wrap': True,
                           'pan_route': True,
                           'release_rate': {3: 5}}},
    'ST00A.PAC': {'set': '3a0fbf238deb', 'banks': ['ST00A.PAC', 'STCHU.PAC'], 'rounds': 2, 'score': 0.94, 'version': 1,
                  'tune': {'keyoff_join': True,
                           'reverb': False,
                           'seq_res_scale': 10,
                           'gate_frames': 59.94,
                           'level_db': 4.9,
                           'time_scale': 0.99452,
                           'gain_db': {1: -3.87,
                                       2: -3.89,
                                       3: 1.06,
                                       4: 5.11,
                                       5: -0.06,
                                       6: 4.55,
                                       7: -4.05,
                                       8: -4.09,
                                       9: 5.44,
                                       10: 4.71,
                                       (11, 47): -0.64,
                                       (11, 51): -0.64,
                                       (11, 60): -0.05,
                                       (11, 61): 0.18},
                           'decay_dbps': {4: -0.8, 6: -0.98},
                           'upsample': {3: 2, 4: 2, 5: 2, 6: 2, 9: 3, 10: 3, 11: 2},
                           'peg': {},
                           'adsr': {(11, 60): (128, 51491), (11, 61): (4248, 51747), (3, 0): (253, 52963)},
                           'vel_db': {'melodic': [(0, -90.0),
                                                  (40, -31.5),
                                                  (50, -24.18),
                                                  (64, -14.56),
                                                  (72, -8.4),
                                                  (80, -11.72),
                                                  (86, -9.26),
                                                  (90, -7.64),
                                                  (100, -4.07),
                                                  (110, -0.39),
                                                  (115, 0.02),
                                                  (120, 0.03),
                                                  (122, 0.02),
                                                  (127, 0.0)],
                                      'drum': [(0, -90.0),
                                               (40, -32.83),
                                               (50, -25.25),
                                               (64, -14.83),
                                               (72, -8.66),
                                               (80, -12.13),
                                               (86, -9.39),
                                               (90, -8.03),
                                               (100, -4.35),
                                               (110, -0.59),
                                               (115, -0.04),
                                               (120, 0.0),
                                               (122, -0.0),
                                               (127, 0.0)]},
                           'loop_repeats': 1,
                           'layer_gain_db': {(5, 1): 5.5},
                           'pitch_grid': True,
                           'loop_dual': 1,
                           'up_wrap': True,
                           'pan_route': True,
                           'release_rate': {3: 3},
                           'gate_add': {3: 0.15, 11: -0.5}}},
    'ST00B.PAC': {'set': '9aa04c4f750a', 'banks': ['ST00B.PAC'], 'rounds': 2, 'score': 0.32, 'version': 1,
                  'tune': {'keyoff_join': True,
                           'reverb': False,
                           'seq_res_scale': 10,
                           'gate_frames': 59.94,
                           'level_db': 2.73,
                           'time_scale': 1.01147,
                           'gain_db': {1: -0.19,
                                       2: 5.91,
                                       3: 7.11,
                                       4: 0.0,
                                       5: -0.23,
                                       (6, 12): 5.98,
                                       (6, 60): 4.87,
                                       (6, 61): 5.16,
                                       (6, 62): 5.78,
                                       (6, 63): 6.7,
                                       (6, 64): 6.28},
                           'decay_dbps': {1: -0.6, 2: -8.19, 3: -8.19, 4: -0.57, 5: -0.5},
                           'upsample': {1: 2, 2: 2, 3: 2, 4: 2, 5: 2, 6: 2},
                           'peg': {},
                           'adsr': {(6, 60): (208, 20902), (6, 61): (208, 20902)},
                           'loop_repeats': 1,
                           'pitch_grid': True,
                           'loop_dual': 1,
                           'interp_comp': [1, 2, 4, 5, 6],
                           'up_wrap': True,
                           'pan_route': True,
                           'release_rate': {6: 6},
                           'gate_add': {6: -0.15}}},
    'ST00C.PAC': {'set': '85958f37caed', 'banks': ['ST00C.PAC'], 'rounds': 6, 'score': 1.65, 'treble': True, 'version': 1,
                  'tune': {'keyoff_join': True, 'reverb': False, 'seq_res_scale': 10, 'gate_frames': 59.94, 'level_db': 0.51,
                           'time_scale': 1.0,
                           'gain_db': {1: 3.44, 2: 2.71, 3: 2.79, 4: 2.7, 5: 2.54, 6: -2.36, 8: 0.1, 9: 0.11,
                                       10: 3.66, (7, 60): 0.1, (7, 61): 1.16, (7, 62): 2.36},
                           'decay_dbps': {1: -2.04, 2: -9.05, 4: -9.05, 5: -9.05, 6: -0.37, 10: -3.16},
                           'upsample': {1: 2, 6: 2, 10: 2}, 'peg': {}, 'adsr': {},
                           'decay_rate': {1: 67, 2: 59, 4: 59, 5: 59, 6: 76, 10: 64},
                           'key_split': {6: [(0, 127, {'layer_upsample': [[0, 2]]})]},
                           'layer_upsample': {(7, 0): 2, (7, 1): 1, (7, 2): 2}, 'loop_repeats': 1,
                           'shelf_db': {(7, 60): (7000, 6.0), (7, 61): (8000, 8.0), (7, 62): (8000, 10.0)},
                           'loop_dual': 1, 'interp_comp': True, 'up_wrap': True, 'pan_route': True}},
    'TITLE_.PAC': {'set': 'd03ffb17202c', 'banks': ['TITLE_.PAC'], 'rounds': 3, 'score': 0.3, 'treble': True, 'version': 1,
                   'tune': {'keyoff_join': True,
                            'reverb': False,
                            'seq_res_scale': 10,
                            'gate_frames': 59.94,
                            'level_db': -3.34,
                            'time_scale': 1.00786,
                            'gain_db': {1: -0.38,
                                        2: 0.23,
                                        3: -0.1,
                                        4: 0.44,
                                        5: 0.7,
                                        6: -0.22,
                                        7: -0.34,
                                        8: -0.17,
                                        11: -0.03,
                                        12: 0.41,
                                        13: 0.0,
                                        (14, 60): 1.21,
                                        (14, 65): 0.52,
                                        (14, 66): 1.34},
                            'decay_dbps': {2: -12.6, 3: -12.6, 6: -3.16, 7: -2.78, 8: -2.78},
                            'upsample': {1: 2, 2: 2, 3: 2, 4: 2, 5: 2, 6: 2, 7: 2, 8: 2, 11: 2, 12: 2, 13: 2, 14: 2},
                            'peg': {},
                            'adsr': {(2, 0): (226, 20835),
                                     (3, 0): (226, 20835),
                                     (7, 0): (5375, 53283),
                                     (8, 0): (5375, 53283)},
                            'vel_db': {'melodic': [(0, -90.0),
                                                   (40, -46.06),
                                                   (50, -38.44),
                                                   (64, -21.64),
                                                   (72, -15.37),
                                                   (80, -9.43),
                                                   (86, -5.12),
                                                   (90, -1.82),
                                                   (100, -3.47),
                                                   (110, -0.03),
                                                   (115, 0.03),
                                                   (120, -0.11),
                                                   (122, -0.06),
                                                   (127, 0.0)],
                                       'drum': [(0, -90.0),
                                                (40, -46.28),
                                                (50, -38.8),
                                                (64, -21.88),
                                                (72, -15.91),
                                                (80, -10.02),
                                                (86, -5.8),
                                                (90, -2.31),
                                                (100, -3.92),
                                                (110, -0.45),
                                                (115, -0.04),
                                                (120, 0.0),
                                                (122, 0.0),
                                                (127, 0.0)]},
                            'decay_rate': {2: 57, 3: 57, 6: 64, 7: 65, 8: 65},
                            'key_split': {1: [(0, 47, {'layer_upsample': [[0, 8]]}),
                                              (48, 127, {'layer_upsample': [[0, 4]]})]},
                            'loop_repeats': 1,
                            'pitch_grid': True,
                            'loop_dual': 1,
                            'cc7_mid': {2: 'cut', 3: 'cut'},
                            'interp_comp': [1, 2, 3, 6, 7, 8, 11, 12, 13, 14],
                            'up_wrap': True,
                            'pan_route': True,
                            'release_rate': {1: 5, 6: 3},
                            'gate_add': {1: -0.15, 6: -0.3}}},
    'STSEL.PAC': {'set': '1bbff3842f1a', 'banks': ['STSEL.PAC'], 'rounds': 2, 'score': 0.44, 'treble': True, 'version': 1,
                  'tune': {'keyoff_join': True,
                           'reverb': False,
                           'seq_res_scale': 10,
                           'gate_frames': 59.94,
                           'level_db': -2.0,
                           'time_scale': 0.997,
                           'gain_db': {1: 0.53,
                                       2: 0.47,
                                       3: 0.57,
                                       4: 2.08,
                                       5: 2.12,
                                       6: 0.08,
                                       (7, 47): -0.14,
                                       (7, 60): -0.23,
                                       (7, 62): 0.74},
                           'decay_dbps': {1: -1.02, 2: -0.99, 3: -11.31},
                           'upsample': {3: 2, 6: 2, 7: 2},
                           'peg': {},
                           'adsr': {},
                           'vel_db': {'melodic': [(0, -90.0),
                                                  (40, -34.19),
                                                  (50, -26.95),
                                                  (64, -16.81),
                                                  (72, -11.05),
                                                  (80, -5.57),
                                                  (86, -1.33),
                                                  (90, 0.04),
                                                  (100, 0.0),
                                                  (110, -1.23),
                                                  (115, -0.5),
                                                  (120, -0.46),
                                                  (122, -0.0),
                                                  (127, 0.0)],
                                      'drum': [(0, -90.0),
                                               (40, -34.38),
                                               (50, -27.23),
                                               (64, -16.97),
                                               (72, -11.17),
                                               (80, -5.68),
                                               (86, -1.45),
                                               (90, 0.03),
                                               (100, -0.02),
                                               (110, -1.45),
                                               (115, -0.49),
                                               (120, -0.45),
                                               (122, 0.0),
                                               (127, 0.0)]},
                           'key_split': {3: [(0, 54, {'layer_upsample': [[0, 4], [1, 4]]}),
                                             (55, 127, {'layer_upsample': [[0, 2], [1, 2]]})]},
                           'loop_repeats': 1,
                           'loop_dual': 1,
                           'interp_comp': [1, 2, 4, 5, 6, 7],
                           'pitch_grid': True,
                           'detune_exact': True,
                           'up_wrap': True,
                           'pan_route': True}},
    'LABO_.PAC': {'set': '4cd9cba7d963', 'banks': ['LABO_.PAC'], 'rounds': 6, 'score': 0.99, 'version': 1,
                  'tune': {'keyoff_join': True,
                           'reverb': False,
                           'seq_res_scale': 10,
                           'gate_frames': 59.94,
                           'level_db': 0.77,
                           'time_scale': 0.9985,
                           'gain_db': {1: 0.21,
                                       2: 0.24,
                                       3: 0.09,
                                       4: -0.27,
                                       5: 0.03,
                                       (6, 47): -0.43,
                                       (6, 51): -0.2,
                                       (6, 74): 12.13,
                                       6: -0.65},
                           'decay_dbps': {4: -35.07},
                           'upsample': {1: 2, 2: 2, 3: 2, 4: 2, 5: 2, 6: 2},
                           'peg': {},
                           'adsr': {(6, 74): (133, 51497),
                                    (2, 0): (9980, 52963),
                                    (4, 0): (202, 52323),
                                    (5, 0): (223, 52451)},
                           'decay_rate': {4: 50},
                           'vel_db': {'melodic': [(0, -90.0),
                                                  (40, -47.12),
                                                  (50, -40.49),
                                                  (64, -23.22),
                                                  (72, -17.4),
                                                  (80, -11.63),
                                                  (86, -7.18),
                                                  (90, -4.19),
                                                  (100, -5.76),
                                                  (110, -2.15),
                                                  (115, -0.53),
                                                  (120, -0.17),
                                                  (122, 0.05),
                                                  (127, 0.0)],
                                      'drum': [(0, -90.0),
                                               (40, -45.98),
                                               (50, -39.35),
                                               (64, -23.46),
                                               (72, -17.4),
                                               (80, -11.54),
                                               (86, -7.22),
                                               (90, -4.36),
                                               (100, -5.74),
                                               (110, -2.1),
                                               (115, -0.38),
                                               (120, 0.0),
                                               (122, 0.0),
                                               (127, 0.0)]},
                           'loop_repeats': 1,
                           'pitch_grid': True,
                           'loop_dual': 1,
                           'interp_comp': [1, 2, 3, 4, 5, 6],
                           'up_wrap': True,
                           'pan_route': True,
                           'release_rate': {6: 9, 1: 5, 3: 5, 4: 3, 5: 3},
                           'gate_add': {0: -0.5, 1: -0.3, 3: -0.3, 4: -0.5, 5: -0.5}}},
    'DUO01.PAC': {'set': '83b087bfb110', 'banks': ['DUO01.PAC'], 'rounds': 3, 'score': 0.73, 'treble': True, 'version': 1,
                  'tune': {'keyoff_join': True,
                           'keyoff_clamp': True,
                           'reverb': False,
                           'seq_res_scale': 10,
                           'gate_frames': 59.94,
                           'level_db': 3.8,
                           'time_scale': 1.00588,
                           'gain_db': {1: -3.08,
                                       2: -0.64,
                                       3: 0.29,
                                       4: 0.88,
                                       5: -1.23,
                                       6: -1.59,
                                       7: 1.28,
                                       (8, 47): 2.84,
                                       (8, 75): 2.22,
                                       (8, 84): 1.87},
                           'decay_dbps': {1: -0.78, 2: -2.43, 3: -2.78, 4: -5.73, 6: -1.38, 7: -5.73},
                           'upsample': {1: 2, 2: 3, 3: 3, 4: 2, 5: 2, 6: 2, 7: 2},
                           'peg': {},
                           'adsr': {(8, 84): (234, 52835),
                                    (3, 0): (111, 53283),
                                    (4, 0): (255, 53219),
                                    (5, 0): (254, 52963)},
                           'vel_db': {'melodic': [(0, -90.0),
                                                  (40, -46.62),
                                                  (50, -39.45),
                                                  (64, -22.94),
                                                  (72, -17.23),
                                                  (80, -11.33),
                                                  (86, -7.44),
                                                  (90, -4.06),
                                                  (100, -5.65),
                                                  (110, -2.05),
                                                  (115, -0.56),
                                                  (120, -0.01),
                                                  (122, -0.01),
                                                  (127, 0.0)],
                                      'drum': [(0, -90.0),
                                               (40, -48.48),
                                               (50, -40.65),
                                               (64, -24.08),
                                               (72, -18.0),
                                               (80, -11.99),
                                               (86, -7.23),
                                               (90, -4.27),
                                               (100, -6.07),
                                               (110, -1.82),
                                               (115, -0.57),
                                               (120, -0.01),
                                               (122, -0.01),
                                               (127, 0.0)]},
                           'decay_rate': {1: 72, 2: 66, 3: 65, 4: 61, 6: 69, 7: 61},
                           'key_split': {1: [(0, 47, {'layer_upsample': [[0, 8]]}),
                                             (48, 127, {'layer_upsample': [[0, 4]]})]},
                           'loop_repeats': 1,
                           'pitch_grid': True,
                           'loop_dual': 1,
                           'cents': {2: 1.2},
                           'up_wrap': True,
                           'pan_route': True,
                           'layer_gain_db': {(2, 1): 12.0},
                           'release_rate': {8: 3}}},
    'ST09A.PAC': {'set': 'cf86e4d1a785', 'banks': ['ST09A.PAC'], 'rounds': 2, 'score': 0.9, 'version': 1,
                  'tune': {'keyoff_join': True,
                           'reverb': False,
                           'seq_res_scale': 10,
                           'gate_frames': 59.94,
                           'level_db': 8.7,
                           'time_scale': 1.00149,
                           'gain_db': {1: -1.81,
                                       2: 0.59,
                                       3: -0.42,
                                       4: -1.35,
                                       5: -1.08,
                                       6: 3.76,
                                       7: 3.09,
                                       8: 1.86,
                                       9: -1.12,
                                       (8, 0): 0.6,
                                       (1, 0): -1.29},
                           'decay_dbps': {4: -16.2, 8: -24.27},
                           'upsample': {1: 2, 2: 2, 3: 2, 4: 2, 5: 2, 9: 2},
                           'peg': {},
                           'adsr': {(8, 0): (208, 20867), (4, 0): (143, 52707)},
                           'loop_repeats': 1,
                           'pitch_grid': True,
                           'loop_dual': 1,
                           'interp_comp': True,
                           'up_wrap': True,
                           'pan_route': True,
                           'release_rate': {3: 5, 7: 4, 8: 3},
                           'gate_add': {3: -0.15}}},
    'ST10A.PAC': {'set': '510d67d1ed3b', 'banks': ['ST10A.PAC'], 'rounds': 5, 'score': 0.38, 'version': 1,
                  'tune': {'keyoff_join': True,
                           'reverb': False,
                           'seq_res_scale': 10,
                           'gate_frames': 59.94,
                           'level_db': 2.36,
                           'time_scale': 0.99915,
                           'gain_db': {1: -1.35,
                                       2: 0.12,
                                       3: 0.12,
                                       4: 1.92,
                                       5: -1.98,
                                       6: 1.18,
                                       7: 1.32,
                                       8: 0.27,
                                       9: 0.43,
                                       10: 0.27,
                                       11: 0.17,
                                       (12, 60): -1.73,
                                       (12, 61): 3.99,
                                       (12, 62): 4.64,
                                       (12, 63): -2.26,
                                       (5, 0): 0.61,
                                       (1, 0): -1.86},
                           'decay_dbps': {2: -1.21,
                                          3: -1.21,
                                          4: -32.4,
                                          5: -27.0,
                                          6: -0.64,
                                          7: -0.64,
                                          8: -12.6,
                                          9: -12.6,
                                          10: -4.16,
                                          11: -4.16},
                           'upsample': {1: 2, 4: 2, 5: 2, 6: 2, 7: 2, 8: 2, 9: 2, 10: 2, 11: 2, 12: 2},
                           'peg': {},
                           'adsr': {(5, 0): (209, 20803),
                                    (2, 91): (111, 53475),
                                    (3, 91): (111, 53475),
                                    (8, 0): (4582, 52899),
                                    (9, 0): (4582, 52899)},
                           'vel_db': {'melodic': [(0, -90.0),
                                                  (40, -48.6),
                                                  (50, -41.2),
                                                  (64, -24.1),
                                                  (72, -18.0),
                                                  (80, -12.0),
                                                  (86, -7.2),
                                                  (90, -4.3),
                                                  (100, -6.0),
                                                  (110, -1.9),
                                                  (115, -0.6),
                                                  (120, 0.0),
                                                  (127, 0.0)],
                                      'drum': [(0, -90.0),
                                               (40, -46.93),
                                               (50, -39.89),
                                               (64, -23.27),
                                               (72, -17.29),
                                               (80, -11.57),
                                               (86, -7.26),
                                               (90, -4.26),
                                               (100, -5.66),
                                               (110, -2.18),
                                               (115, -0.43),
                                               (120, 0.0),
                                               (122, 0.0),
                                               (127, 0.0)]},
                           'decay_rate': {2: 70, 3: 70, 4: 53, 5: 55, 6: 73, 7: 73, 8: 57, 9: 57, 10: 63, 11: 63},
                           'loop_repeats': 1,
                           'pitch_grid': True,
                           'loop_dual': 1,
                           'detune_exact': [10, 11],
                           'interp_comp': [1, 2, 3, 6, 7, 8, 9, 10, 11, 12],
                           'up_wrap': True,
                           'pan_route': True,
                           'release_rate': {5: 3, 12: 6},
                           'gate_add': {14: -0.5}}},
    'ST11A.PAC': {'set': '870ac684bbda', 'banks': ['ST11A.PAC'], 'rounds': 3, 'score': 0.69, 'treble': True, 'version': 1,
                  'tune': {'keyoff_join': True,
                           'reverb': False,
                           'seq_res_scale': 10,
                           'gate_frames': 59.94,
                           'level_db': 1.91,
                           'time_scale': 1.00648,
                           'gain_db': {1: 1.92,
                                       2: 3.64,
                                       3: 0.9,
                                       4: 1.05,
                                       5: 1.94,
                                       6: 1.92,
                                       (7, 60): 1.86,
                                       (7, 61): -0.05,
                                       (7, 62): 0.64,
                                       (7, 64): 8.84},
                           'decay_dbps': {1: -0.3},
                           'upsample': {1: 2, 2: 2, 3: 4, 4: 4, 5: 2, 6: 2, 7: 2},
                           'peg': {},
                           'adsr': {(2, 0): (6394, 53091),
                                    (2, 43): (6650, 53091),
                                    (3, 0): (218, 52771),
                                    (4, 0): (218, 52771)},
                           'decay_rate': {1: 127},
                           'key_split': {2: [(0, 42, {'layer_upsample': [[0, 4]]}),
                                             (43, 127, {'layer_upsample': [[0, 2]]})]},
                           'loop_repeats': 1,
                           'layer_gain_db': {(1, 1): 6.6, (1, 0): -2.0},
                           'loop_dual': 1,
                           'interp_comp': [1, 2, 3, 4, 5, 6, 7],
                           'up_wrap': True,
                           'pan_route': True,
                           'gate_add': {9: -0.15}}},
    'ST12A.PAC': {'set': '8802236a8568', 'banks': ['ST12A.PAC'], 'rounds': 2, 'score': 0.69, 'treble': True, 'version': 1,
                  'tune': {'keyoff_join': True,
                           'reverb': False,
                           'seq_res_scale': 10,
                           'gate_frames': 59.94,
                           'level_db': 8.48,
                           'time_scale': 1.01336,
                           'gain_db': {1: -0.09,
                                       2: -0.6,
                                       3: -0.5,
                                       4: 0.32,
                                       5: 0.22,
                                       6: -5.8,
                                       7: -5.22,
                                       (8, 47): 0.01,
                                       (8, 76): 0.43,
                                       (8, 77): -0.34},
                           'decay_dbps': {6: -16.14, 7: -16.07, 2: -41.6, 3: -41.6},
                           'upsample': {1: 2, 2: 2, 3: 2, 4: 2, 5: 2, 6: 2, 7: 2, 8: 2},
                           'peg': {},
                           'adsr': {(2, 0): (201, 52515),
                                    (2, 55): (222, 52451),
                                    (2, 67): (201, 52515),
                                    (3, 0): (201, 52515),
                                    (3, 55): (222, 52451),
                                    (3, 67): (201, 52515),
                                    (6, 0): (218, 52771),
                                    (7, 0): (218, 52771)},
                           'key_split': {2: [(0, 54, {'layer_upsample': [[0, 8]]}),
                                             (55, 66, {'layer_upsample': [[0, 4]]}),
                                             (67, 127, {'layer_upsample': [[0, 2]]})],
                                         3: [(0, 54, {'layer_upsample': [[0, 8]]}),
                                             (55, 66, {'layer_upsample': [[0, 4]]}),
                                             (67, 127, {'layer_upsample': [[0, 2]]})]},
                           'loop_repeats': 1,
                           'pitch_grid': True,
                           'loop_dual': 1,
                           'interp_comp': True,
                           'up_wrap': True,
                           'pan_route': True,
                           'decay_rate': {2: 52, 3: 52},
                           'release_rate': {1: 3, 4: 3, 5: 3}}},
    'STBOS.PAC': {'set': '317971628191', 'banks': ['STBOS.PAC'], 'rounds': 6, 'score': 1.23, 'treble': True, 'version': 1,
                  'tune': {'keyoff_join': True,
                           'reverb': False,
                           'seq_res_scale': 10,
                           'gate_frames': 59.94,
                           'level_db': 1.02,
                           'time_scale': 1.00199,
                           'gain_db': {1: -0.52,
                                       2: -0.32,
                                       3: -0.26,
                                       4: -0.27,
                                       5: 7.83,
                                       6: -2.03,
                                       7: -1.78,
                                       (8, 47): -0.31,
                                       (8, 60): -0.39,
                                       (8, 61): -1.15,
                                       (8, 62): -80.0},
                           'decay_dbps': {4: -0.32},
                           'upsample': {1: 2, 2: 2, 3: 2, 4: 2, 5: 2, 6: 2, 7: 2, 8: 2},
                           'peg': {},
                           'adsr': {(2, 0): (249, 53091),
                                    (3, 0): (249, 53091),
                                    (4, 0): (143, 53283),
                                    (4, 49): (175, 53283),
                                    (5, 0): (249, 53091),
                                    (7, 0): (143, 53219)},
                           'vel_db': {'melodic': [(0, -90.0),
                                                  (40, -36.21),
                                                  (50, -28.11),
                                                  (64, -18.1),
                                                  (72, -11.91),
                                                  (80, -5.99),
                                                  (86, -1.19),
                                                  (90, 0.03),
                                                  (100, -0.01),
                                                  (110, -1.24),
                                                  (115, -0.54),
                                                  (120, -0.49),
                                                  (122, -0.01),
                                                  (127, 0.0)],
                                      'drum': [(0, -90.0),
                                               (40, -36.37),
                                               (50, -28.45),
                                               (64, -18.19),
                                               (72, -11.99),
                                               (80, -6.11),
                                               (86, -1.24),
                                               (90, 0.02),
                                               (100, -0.03),
                                               (110, -1.23),
                                               (115, -0.66),
                                               (120, -0.59),
                                               (122, 0.0),
                                               (127, 0.0)]},
                           'decay_rate': {4: 77},
                           'key_split': {4: [(0, 48, {'layer_upsample': [[0, 4]]}),
                                             (49, 127, {'layer_upsample': [[0, 2]]})]},
                           'loop_repeats': 1,
                           'pitch_grid': True,
                           'loop_dual': 1,
                           'cc7_mid': {1: ('hold', [[10, -0.5], [35, -1.0], [65, -2.6], [100, -4.1], [120, -5.6]]),
                                       2: ('hold', [[10, 1.0], [35, -0.6], [65, -2.6], [95, -4.4], [120, -5.7]]),
                                       3: 'cut',
                                       4: ('hold', [[10, 4.6], [35, 3.8], [65, 3.5], [90, 3.4], [108, 3.2]]),
                                       5: 'cut',
                                       (4, 55): 'cut'},
                           'interp_comp': True,
                           'up_wrap': True,
                           'pan_route': True}},
    'FORTE2.PAC': {'set': '0945db1569a6', 'banks': ['FORTE2.PAC'], 'rounds': 4, 'score': 0.83, 'treble': True, 'version': 1,
                   'tune': {'keyoff_join': True,
                            'reverb': False,
                            'seq_res_scale': 10,
                            'gate_frames': 59.94,
                            'level_db': 6.92,
                            'time_scale': 1.00697,
                            'gain_db': {1: -3.92,
                                        2: 3.01,
                                        3: -0.96,
                                        4: 3.46,
                                        5: -0.33,
                                        6: -0.24,
                                        7: 1.48,
                                        8: -1.72,
                                        (9, 60): 1.72,
                                        (9, 61): 1.22,
                                        (9, 62): 1.56,
                                        (9, 63): 1.71,
                                        (1, 0): -5.08,
                                        (1, 66): -5.08,
                                        (2, 0): 1.43,
                                        (4, 0): 2.39,
                                        (7, 0): 2.71,
                                        (8, 0): -3.78},
                            'decay_dbps': {1: -10.84, 5: -4.16, 6: -4.16},
                            'upsample': {2: 2, 3: 2, 7: 2, 8: 2, 9: 2},
                            'peg': {},
                            'adsr': {(2, 0): (254, 52963), (4, 0): (234, 52835), (8, 0): (202, 52517)},
                            'vel_db': {'melodic': [(0, -90.0),
                                                   (40, -46.26),
                                                   (50, -39.94),
                                                   (64, -23.55),
                                                   (72, -17.4),
                                                   (80, -11.78),
                                                   (86, -7.39),
                                                   (90, -4.4),
                                                   (100, -5.82),
                                                   (110, -2.22),
                                                   (115, -0.49),
                                                   (120, 0.02),
                                                   (122, -0.01),
                                                   (127, 0.0)],
                                       'drum': [(0, -90.0),
                                                (40, -48.4),
                                                (50, -41.1),
                                                (64, -24.21),
                                                (72, -17.93),
                                                (80, -12.07),
                                                (86, -7.21),
                                                (90, -4.11),
                                                (100, -6.03),
                                                (110, -1.77),
                                                (115, -0.59),
                                                (120, -0.06),
                                                (122, -0.02),
                                                (127, 0.0)]},
                            'decay_rate': {1: 58, 5: 63, 6: 63},
                            'key_split': {1: [(0, 65, {'layer_upsample': [[0, 2], [1, 1], [2, 2], [3, 1]]}),
                                              (66, 127, {'layer_upsample': [[0, 1], [1, 1], [2, 1], [3, 1]]})],
                                          3: [(0, 47, {'layer_upsample': [[0, 8]]}),
                                              (48, 127, {'layer_upsample': [[0, 4]]})]},
                            'loop_repeats': 1,
                            'pitch_grid': True,
                            'loop_dual': 1,
                            'cents': {1: 4.4, 4: 1.3},
                            'interp_comp': True,
                            'up_wrap': True,
                            'pan_route': True,
                            'layer_gain_db': {(1, 1): 9.8, (1, 3): 9.8, (4, 1): 3.8},
                            'release_rate': {9: 3, 2: 3, 3: 4, 8: 5},
                            'gate_add': {8: -0.3}}},
    'WILY1.PAC': {'set': '9c36a13d4bd0', 'banks': ['WILY1.PAC', 'WILY2B.PAC'], 'rounds': 6, 'score': 1.62, 'version': 1,
                  'tune': {'keyoff_join': True,
                           'reverb': False,
                           'seq_res_scale': 10,
                           'gate_frames': 59.94,
                           'level_db': 0.67,
                           'time_scale': 1.00466,
                           'gain_db': {1: 3.36,
                                       2: 2.57,
                                       3: 2.77,
                                       4: 2.51,
                                       5: 2.42,
                                       6: -1.49,
                                       8: 0.07,
                                       9: 0.15,
                                       10: 3.55,
                                       (7, 60): -0.0,
                                       (7, 61): 0.76,
                                       (7, 62): 2.32},
                           'decay_dbps': {1: -2.04, 2: -9.05, 4: -9.05, 5: -9.05, 6: -0.37, 10: -3.16},
                           'upsample': {1: 2, 6: 2, 7: 2, 10: 2},
                           'peg': {},
                           'adsr': {(10, 0): (5631, 53475),
                                    (3, 0): (127, 52965),
                                    (4, 108): (143, 52709),
                                    (6, 0): (143, 53219),
                                    (7, 61): (217, 52771)},
                           'decay_rate': {1: 67, 2: 59, 4: 59, 5: 59, 6: 60, 10: 64},
                           'loop_repeats': 1,
                           'pitch_grid': True,
                           'loop_dual': 1,
                           'interp_comp': True,
                           'layer_upsample': {(7, 2): 4},
                           'spu_low': True,
                           'up_wrap': True,
                           'pan_route': True,
                           'release_rate': {2: 5, 3: 5, 4: 5, 7: 3}}},
    'WILY2C.PAC': {'set': '0038848621b1', 'banks': ['WILY2C.PAC'], 'rounds': 6, 'score': 1.45, 'treble': True, 'version': 1,
                   'tune': {'keyoff_join': True,
                            'reverb': False,
                            'seq_res_scale': 10,
                            'gate_frames': 59.94,
                            'level_db': 5.26,
                            'time_scale': 1.00149,
                            'gain_db': {1: -0.59,
                                        2: -1.82,
                                        3: -0.11,
                                        4: 1.42,
                                        5: -3.33,
                                        6: 1.42,
                                        7: 1.12,
                                        (8, 47): 0.62,
                                        (8, 81): 0.76,
                                        (8, 84): -0.33,
                                        (8, 74): -0.41,
                                        (8, 75): -0.22,
                                        (8, 86): -4.15,
                                        (8, 87): -4.13,
                                        (8, 88): -4.15,
                                        (4, 0): 3.04,
                                        (5, 0): -1.04},
                            'decay_dbps': {2: -15.09, 6: -0.96, 7: -12.11},
                            'upsample': {2: 2, 3: 2, 4: 2, 5: 2, 7: 2},
                            'peg': {},
                            'adsr': {(4, 0): (201, 53216),
                                     (5, 0): (224, 21152),
                                     (8, 81): (194, 52524),
                                     (2, 0): (234, 52835)},
                            'layer_upsample': {(8, 0): 1,
                                               (8, 1): 1,
                                               (8, 2): 2,
                                               (8, 3): 2,
                                               (8, 4): 2,
                                               (8, 5): 2,
                                               (8, 6): 2,
                                               (8, 7): 2},
                            'loop_repeats': 1,
                            'pitch_grid': True,
                            'loop_dual': 1,
                            'cents': {3: 1.6, 4: 1.1},
                            'interp_comp': True,
                            'spu_low': True,
                            'up_wrap': True,
                            'pan_route': True,
                            'layer_gain_db': {(3, 1): 1.9, (4, 1): 12.0},
                            'release_rate': {2: 3}}},
    'WILY3C.PAC': {'set': '53af15dd4505', 'banks': ['WILY3C.PAC'], 'rounds': 2, 'score': 0.95, 'version': 1,
                   'tune': {'keyoff_join': True,
                            'reverb': False,
                            'seq_res_scale': 10,
                            'gate_frames': 59.94,
                            'level_db': -1.41,
                            'time_scale': 1.00549,
                            'gain_db': {1: -1.43,
                                        2: -1.34,
                                        3: 1.56,
                                        4: 1.96,
                                        5: 2.04,
                                        6: -1.88,
                                        (7, 60): -1.84,
                                        (7, 61): 2.5,
                                        (7, 62): -2.17,
                                        (7, 63): -1.84},
                            'decay_dbps': {1: -0.79, 2: -24.16, 6: -24.17},
                            'upsample': {1: 2, 2: 2, 3: 2, 6: 2, 7: 2},
                            'peg': {},
                            'adsr': {(2, 0): (210, 52771), (6, 0): (210, 52775)},
                            'vel_db': {'melodic': [(0, -90.0),
                                                   (40, -47.4),
                                                   (50, -40.44),
                                                   (64, -23.79),
                                                   (72, -17.61),
                                                   (80, -11.89),
                                                   (86, -7.2),
                                                   (90, -4.33),
                                                   (100, -5.69),
                                                   (110, -2.09),
                                                   (115, -0.42),
                                                   (120, 0.01),
                                                   (122, 0.02),
                                                   (127, 0.0)],
                                       'drum': [(0, -90.0),
                                                (40, -47.58),
                                                (50, -40.2),
                                                (64, -23.53),
                                                (72, -17.61),
                                                (80, -11.74),
                                                (86, -7.11),
                                                (90, -3.96),
                                                (100, -5.86),
                                                (110, -1.75),
                                                (115, -0.56),
                                                (120, 0.0),
                                                (122, 0.0),
                                                (127, 0.0)]},
                            'loop_repeats': 1,
                            'pitch_grid': True,
                            'loop_dual': 1,
                            'interp_comp': [1, 2, 3, 4, 5, 6, 7],
                            'up_wrap': True,
                            'pan_route': True,
                            'release_rate': {6: 7},
                            'gate_add': {6: -0.5, 7: -0.15, 9: -0.15}}},
    'BS06C.PAC': {'set': '4c063f20cc11', 'banks': ['BS06C.PAC'], 'rounds': 5, 'score': 0.47, 'version': 1,
                  'tune': {'keyoff_join': True, 'keyoff_clamp': True, 'reverb': False, 'seq_res_scale': 10, 'gate_frames': 59.94,
                           'level_db': -3.89, 'time_scale': 1.0,
                           'gain_db': {1: -0.04, 2: -0.24, 3: -0.23, 4: 1.84, 5: 0.08, (7, 45): -1.18, (7, 51): -1.32,
                                       (7, 77): 1.47, (7, 81): 8.41, (7, 88): -0.88, (7, 87): -0.58, (7, 84): -0.74},
                           'decay_dbps': {2: -9.05, 3: -9.05, 4: -31.5}, 'upsample': {1: 2, 2: 2, 3: 2, 7: 2},
                           'peg': {}, 'adsr': {(7, 77): (139, 51427), (7, 81): (220, 52451)},
                           'vel_db': {'melodic': [(0, -90.0), (40, -39.85), (50, -32.16), (64, -22.17), (72, -16.01),
                                                  (80, -10.41), (86, -5.64), (90, -7.2), (100, -3.63), (110, 0.04),
                                                  (115, -0.0), (120, 0.02), (122, 0.02), (127, 0.0)],
                                      'drum': [(0, -90.0), (40, -39.69), (50, -32.1), (64, -22.26), (72, -16.19),
                                               (80, -10.58), (86, -5.71), (90, -7.06), (100, -3.75), (110, -0.02),
                                               (115, -0.04), (120, -0.0), (122, -0.0), (127, 0.0)]},
                           'decay_rate': {2: 59, 3: 59, 4: 54}, 'loop_repeats': 1,
                           'key_split': {4: [(0, 53, {'layer_upsample': [[0, 4]]}),
                                             (54, 56, {'layer_upsample': [[0, 4]]}),
                                             (57, 59, {'layer_upsample': [[0, 4]]}),
                                             (60, 63, {'layer_upsample': [[0, 2]]}),
                                             (64, 127, {'layer_upsample': [[0, 2]], 'gain_db': 0.53})],
                                         5: [(0, 61, {'layer_upsample': [[0, 8]]}),
                                             (62, 71, {'layer_upsample': [[0, 8]]}),
                                             (72, 82, {'layer_upsample': [[0, 4]]}),
                                             (83, 92, {'layer_upsample': [[0, 2]]}),
                                             (93, 127, {'layer_upsample': [[0, 3]]})]},
                           'pitch_grid': True, 'loop_dual': 1, 'interp_comp': True, 'up_wrap': True,
                           'pan_route': True}},
    'BSCLR.PAC': {'set': 'd943388f10c5', 'banks': ['BSCLR.PAC'], 'rounds': 2, 'score': 0.9, 'treble': True, 'version': 2,
                  'tune': {'keyoff_join': True,
                           'reverb': False,
                           'seq_res_scale': 10,
                           'gate_frames': 59.94,
                           'level_db': -3.18,
                           'time_scale': 1.00399,
                           'gain_db': {1: 0.17,
                                       2: -1.12,
                                       3: -0.92,
                                       4: -0.12,
                                       5: 1.17,
                                       6: 1.46,
                                       7: 1.2,
                                       (8, 60): -0.26,
                                       (8, 61): -0.56,
                                       (8, 64): -0.4,
                                       (8, 62): -0.34,
                                       (8, 63): -0.41,
                                       (2, 0): -0.14,
                                       (3, 0): 1.47},
                           'decay_dbps': {},
                           'upsample': {1: 2, 2: 2, 3: 2, 4: 2, 5: 2, 6: 2, 7: 2, 8: 2},
                           'peg': {},
                           'adsr': {(1, 0): (219, 52771),
                                    (1, 55): (218, 52771),
                                    (2, 0): (209, 52899),
                                    (2, 56): (210, 20643),
                                    (2, 60): (210, 52771),
                                    (2, 65): (209, 52899),
                                    (2, 69): (209, 52899),
                                    (3, 0): (208, 21157),
                                    (3, 56): (209, 52899),
                                    (3, 60): (209, 52899),
                                    (3, 64): (209, 52899),
                                    (3, 68): (209, 52899),
                                    (4, 0): (208, 21093),
                                    (4, 46): (209, 20771)},
                           'key_split': {1: [(0, 127, {'layer_upsample': [[0, 8]]})],
                                         4: [(0, 127, {'layer_upsample': [[0, 4], [1, 4]]})]},
                           'cents': {1: 4.3,
                                     2: 4.3,
                                     3: 4.3,
                                     4: 4.3,
                                     5: 4.3,
                                     6: 4.3,
                                     7: 4.3,
                                     (1, 55): 3.0,
                                     (3, 60): 0.7,
                                     (3, 64): 0.8,
                                     (3, 68): 4.9,
                                     (2, 0): 1.5,
                                     (2, 60): 1.6,
                                     (2, 69): 1.9,
                                     (4, 0): 2.7},
                           'cc10_map': {6: [(0, 0), (32, 19), (64, 64), (96, 111), (127, 127)],
                                        7: [(0, 0), (32, 19), (64, 64), (96, 111), (127, 127)]},
                           'vel_db': {'melodic': [(0, -90.0),
                                                  (40, -48.19),
                                                  (50, -41.55),
                                                  (64, -24.03),
                                                  (72, -18.21),
                                                  (80, -11.94),
                                                  (86, -7.22),
                                                  (90, -4.72),
                                                  (100, -6.33),
                                                  (110, -1.87),
                                                  (115, -0.7),
                                                  (120, -0.28),
                                                  (122, 0.19),
                                                  (127, 0.0)],
                                      3: [(0, -90.0),
                                          (40, -49.43),
                                          (50, -41.46),
                                          (64, -24.37),
                                          (72, -18.69),
                                          (80, -12.79),
                                          (86, -8.49),
                                          (90, -5.28),
                                          (100, -7.05),
                                          (110, -3.05),
                                          (115, -0.91),
                                          (120, -0.82),
                                          (122, -0.71),
                                          (127, 0.0)],
                                      'drum': [(0, -90.0),
                                               (40, -47.04),
                                               (50, -41.22),
                                               (64, -23.79),
                                               (72, -17.74),
                                               (80, -12.09),
                                               (86, -7.06),
                                               (90, -3.78),
                                               (100, -5.61),
                                               (110, -1.75),
                                               (115, -0.41),
                                               (120, 0.29),
                                               (122, 0.0),
                                               (127, 0.0)]},
                           'loop_repeats': 1,
                           'loop_dual': 1,
                           'interp_comp': True,
                           'up_wrap': True,
                           'pan_route': True,
                           'release_rate': {8: 5, 3: 5, 4: 5},
                           'gate_add': {0: -0.3, 4: -0.3}}},
    'WILY3B.PAC': {'set': '8d078bf42a6f', 'banks': ['WILY3B.PAC'], 'rounds': 3, 'score': 0.77, 'version': 2,
                   'tune': {'keyoff_join': True,
                            'reverb': False,
                            'seq_res_scale': 10,
                            'gate_frames': 59.94,
                            'level_db': -0.48,
                            'time_scale': 1.0215,
                            'gain_db': {1: -0.04, 2: 0.03, 3: 0.06, 4: 0.17, 5: 0.8, 6: 0.0},
                            'decay_dbps': {},
                            'upsample': {1: 2, 2: 2, 3: 2, 4: 4, 5: 4, 6: 2},
                            'peg': {},
                            'adsr': {(1, 0): (255, 53219),
                                     (1, 47): (233, 20771),
                                     (2, 0): (255, 52963),
                                     (2, 72): (230, 53091),
                                     (2, 77): (230, 53091),
                                     (3, 0): (255, 52963),
                                     (3, 72): (230, 53091),
                                     (3, 77): (230, 53091),
                                     (6, 0): (255, 53219),
                                     (6, 47): (252, 20707)},
                            'vel_db': {'melodic': [(0, -90.0),
                                                   (40, -46.97),
                                                   (50, -40.19),
                                                   (64, -23.5),
                                                   (72, -17.25),
                                                   (80, -11.73),
                                                   (86, -7.33),
                                                   (90, -4.27),
                                                   (100, -5.56),
                                                   (110, -2.19),
                                                   (115, -0.42),
                                                   (120, 0.01),
                                                   (122, 0.03),
                                                   (127, 0.0)]},
                            'cents': {2: -1.1, 3: -1.0},
                            'loop_repeats': 1,
                            'pitch_grid': True,
                            'loop_dual': 1,
                            'interp_comp': [1, 4, 5, 6],
                            'spu_low': True,
                            'up_wrap': True,
                            'pan_route': True}},
    'WILYMAP.PAC': {'set': 'cd360fe138af', 'banks': ['WILYMAP.PAC'], 'rounds': 6, 'score': 1.3, 'version': 1,
                    'tune': {'keyoff_join': True, 'reverb': False, 'seq_res_scale': 10, 'gate_frames': 59.94, 'level_db': 7.52,
                             'time_scale': 1.005,
                             'gain_db': {1: 1.29, 2: 0.49, 3: 0.48, 4: 0.51, 5: -5.4, (3, 0): -0.46},
                             'decay_dbps': {1: -4.94, 2: -4.16, 3: -9.05, 4: -9.05, 5: -14.46},
                             'upsample': {1: 2, 2: 2, 3: 2, 4: 2, 5: 2}, 'peg': {}, 'adsr': {},
                             'vel_db': {'melodic': [(0, -90.0), (40, -47.25), (50, -40.59), (64, -24.01),
                                                    (72, -17.97), (80, -11.99), (86, -7.36), (90, -4.04),
                                                    (100, -6.15), (110, -1.91), (115, -0.56), (120, -0.1),
                                                    (122, -0.16), (127, 0.0)]},
                             'decay_rate': {1: 62, 2: 63, 3: 59, 4: 59, 5: 56}, 'loop_repeats': 1, 'pitch_grid': True,
                             'loop_dual': 1, 'cents': {2: -2.0}, 'detune_exact': True, 'pan_route': True}},
}
# Every bank's tune (banks of one set share their set's dict); a bank without an entry gets the general laws above.
MUSIC_TUNE = {b: v['tune'] for v in SAT_TUNES.values() for b in v['banks']}

def _interp_db(curve, v):
    """Linearly interpolate a decibel value from a piecewise curve of (x, dB) points."""
    xs, ys = zip(*curve)
    if v >= xs[-1]: return ys[-1]
    for (x0, y0), (x1, y1) in zip(curve, curve[1:]):
        if x0 <= v <= x1: return y0 + (y1 - y0) * (v - x0) / (x1 - x0)
    return ys[0]

def _upsample_linear(pcm, up):
    """x up with linear interpolation (keeps the images the SCSP's linear interpolation makes; see build_music_bank)."""
    n = len(pcm)
    if not isinstance(up, int) or n == 0:
        return [round(pcm[i // up] + (pcm[min(i // up + 1, n - 1)] - pcm[i // up]) * (i % up) / up) for i in range(n * up)]
    import numpy as np                  # same float64 operations in the same order, round half to even like round()
    a = np.asarray(pcm, np.int64); b = np.append(a[1:], a[-1])
    r = np.arange(up, dtype=np.int64)
    v = a[:, None] + ((b - a)[:, None] * r[None, :]) / up
    return np.rint(v).astype(np.int64).ravel().tolist()

def _libsnd_level(db):
    """dB (<= 0) -> libsnd 0-127 value with that attenuation (libsnd: amplitude ~ (value/127)^2)."""
    return max(1, min(127, round(127 * 10 ** (db / 40))))

# SCSP noise source (TON layer SSCTL = 1): the slot plays the sound chip's LFSR instead of sound RAM, at the output rate
# whatever the pitch (Mednafen: the 17-bit LFSR is clocked once per slot, 32 times per 44.1-kHz sample, and its low byte is
# the slot's 8-bit sample; envelope, TL, DISDL and pan apply as for any slot). PSX imitation: one looped noise sample per
# bank, played by a tone whose center is the layer's lowest key (44.1 kHz there). At pitch 1.0 the SPU's Gaussian
# interpolation is a fixed 3-tap filter (table entries 0x0FF / 0x1FF / 0x100 = 0x12C7 / 0x59B3 / 0x1307, -7.8 dB at 22 kHz),
# so the loop gets its exact inverse (circular, the loop stays seamless).
SCSP_NOISE_LOOP = 28 * 292                      # 8176 samples (0.185 s), one VAG of 4.7 KB
SPU_GAUSS_P1 = (0x12C7 / 32768, 0x59B3 / 32768, 0x1307 / 32768)
# Frequency response of the SPU's 4-tap Gaussian interpolation as a continuous kernel (its 256 phases), a cosine
# series in the sample's own frequency f (cycles per sample, 0-0.5): sum c_d cos(pi d f) (fitted within 1e-6 dB;
# computed from the interpolation table). The SCSP interpolates linearly: sinc(f)^2.
SPU_GAUSS_FT = (0.350395, 0.485312, 0.147669, 0.012832, -0.000129)

def _interp_comp(pcm, L, up=1):
    """Layer sample -> (sample filtered by sinc(f)^2 / Gaussian(f) in its stored rate, zero phase, loops kept
    seamless; dB the tone must add when the filtered peak had to be scaled under full scale). The same filter holds
    after x-up linear storage: the upsampler's response cancels against the linear kernel's (sinc(u f)^2 / its own)."""
    import math, numpy as np
    def filt(a):
        a = np.asarray(a, float); n = len(a)
        if n < 4: return a
        f = np.fft.rfftfreq(n)
        g = sum(cd * np.cos(np.pi * d * f) for d, cd in enumerate(SPU_GAUSS_FT))
        return np.fft.irfft(np.fft.rfft(a) * np.sinc(f) ** 2 / g, n)
    if L['lpctl'] == 0: y = filt(pcm)
    else:                                        # filter attack + 4 loop passes, keep a steady pass
        n0, n1 = L['lsa'], L['lea']; lp = list(pcm[n0:n1]); e = filt(list(pcm[:n0]) + lp * 4)
        y = np.concatenate([e[:n0], e[n0 + 2 * len(lp):n0 + 3 * len(lp)]])
    pk = float(np.max(np.abs(y))) if len(y) else 0.0; db = 0.0
    if pk > 32767: db = 20 * math.log10(pk / 32767); y = y * (32767 / pk)
    return _pcm16(y), db

@_memo
def scsp_noise_loop(emph=True, n=SCSP_NOISE_LOOP):
    """(16-bit noise loop of n samples, dB the tone must add so the level after the SPU equals the SCSP noise's)."""
    import math, numpy as np
    x = np.empty(n); r = 1
    for _ in range(32 * 64): r = (r >> 1) | (((r >> 5) ^ r) & 1) << 16      # warm-up
    for i in range(n):                           # one value per 32 clocks (one sample of a slot)
        for _ in range(32): r = (r >> 1) | (((r >> 5) ^ r) & 1) << 16
        b = r & 0xFF; x[i] = (b - 256 if b > 127 else b) * 256
    ref = float(np.sqrt(np.mean(x ** 2)))
    a, b, c = SPU_GAUSS_P1
    w = 2 * np.pi * np.fft.rfftfreq(n)
    H = lambda X: X * (b + a * np.exp(-1j * w) + c * np.exp(1j * w))    # what the SPU does at pitch 1.0 (circular)
    y = np.fft.irfft(np.fft.rfft(x) / (b + a * np.exp(-1j * w) + c * np.exp(1j * w)), n) if emph else x
    y = y * (32000 / max(1.0, float(np.max(np.abs(y)))))
    out = np.fft.irfft(H(np.fft.rfft(y)), n)
    return [int(round(v)) for v in y], 20 * math.log10(ref / float(np.sqrt(np.mean(out ** 2))))

def _decimate(pcm, d):
    """One-shot sample stored at 1/d rate (d = 2 or 4): windowed-sinc low-pass at the new Nyquist (127 taps, Blackman),
    then every d-th sample. Used where a note would ask the SPU for more than 4x 44.1 kHz; what it removes would sound
    above the output's 22 kHz at that pitch."""
    import numpy as np
    n = np.arange(-63, 64); h = np.sinc(n / d) / d * np.blackman(127)
    y = np.convolve(np.asarray(pcm, float), h)[63:63 + len(pcm)][::d]
    return _pcm16(y)

SPU_PITCH_CAP = 3.97              # highest SPU pitch the converter lets a note ask for (the SPU clips at 4.0; margin)

@_memo
def build_music_bank(sat_name, tpl_n=0x2A, sfx_tpl_n=0x29, seq_song=None, tune=None, cal_keys=False, psx_sfx=False, sfx_pac=None, jp_lines=None, jp_native=False):
    """New PSX music bank (PBGM47 from WOOD2, later PBGM49 from CUT2) converted from a whole Saturn sound bank:
      - SEQ: song 0 -> Sony SEQ (sega_to_sony_seq; channels and program numbers unchanged).
      - VAB: Saturn voice v (music, 1..15) -> program v, one tone per TON layer (key range, base note + fine -> center +
        shift, pitch-bend range from the voice header, TL + DISDL -> volume normalized to 127 for the loudest layer,
        DIPAN -> pan, EG -> ADSR (scsp_to_spu_adsr at the voice's median key), loops resampled so their length is a
        multiple of 28 (vag_encode_loop)); program 0 = Capcom's dummy; voice 0 (one-shot sounds) -> program 16 like
        build_boss_intro_bank (tone k -> key 60 + k, muted level-0 layers left out except the notes in jp_lines).
      jp_lines: {note: sample or None} (jp_sat_lines): the JAPANESE voice lines; jp_native: keep them at the Saturn's
      rate (not x2).
      - sound-ID table: the PSX entry rule (reference §Sound).
      psx_sfx: keep the PSX's own stage sounds instead (a bank that replaces an existing PSX song, ST03A for PBGM05):
        program 16 = that PBGM's program 16 (tones and ADPCM copied) and its sound-ID table as it is; a music voice 16
        then goes to program 17. Stage sounds the PBGM keeps on other programs (17, or a music program such as LABO's 6)
        are copied to programs after the music's, and their ID entries point there. sfx_pac ({chunk type: bytes}): that
        bank instead of the disc's PBGM (music 0x46 / 0x48, which have no PSX file).
    Program/tone attribute filler bytes are copied from Capcom's PBGM2A (tpl_n). Returns (pac bytes, info)."""
    import math, statistics
    bank = sat_sound_bank(sat_name)['bank']
    t, voices = ton_voices_raw(sat_name)
    tpl = psx_pbgm(tpl_n); tv = vab_split(tpl[4], tpl[0x201])
    stpl = psx_pbgm(sfx_tpl_n); sv = vab_split(stpl[4], stpl[0x201])
    assert tv['progs'][0][1] == 0x5A and tv['progs'][16][1] == 0x7F and tv['progs'][6][:2] == b'\x01\x00'
    song = sat_bank_song(sat_name, 0)
    A = sega_seq_decode(song)
    keys_of = collections.defaultdict(list); prog_of = {}
    for e in A['ev']:
        if e[1] == 'prog': prog_of[e[2]] = e[3]
        elif e[1] == 'note' and e[2] in prog_of: keys_of[prog_of[e[2]]].append(e[3])
    tune = MUSIC_TUNE.get(sat_name, {}) if tune is None else tune
    empty_tone = bytes(tv['tones'][6][0])
    NP = 18 if 16 in keys_of else 17                   # a music voice 16 (ST03A's drum kit) -> program 17
    pv_of = lambda v: 17 if v == 16 else v
    progs = [bytearray(tv['progs'][6]) for _ in range(NP)]
    tones = [[bytearray(empty_tone) for _ in range(16)] for _ in range(NP)]
    for p in range(NP):
        for k in range(16): tones[p][k][20:22] = struct.pack('<h', p)
    vags, vag_of = [], {}
    info = dict(bank=bank, layers=[], muted=[], sfx=[])
    # ---- music voices
    att = lambda L: (7 - L['disdl']) * 6.0 + L['tl'] * 0.375
    music = [(v, hdr, [ton_layer(r) for r in raws]) for v, (hdr, raws) in enumerate(voices) if v > 0]
    used = [L for v, hdr, ls in music if v in keys_of for L in ls if L['disdl']]
    a_ref = min(att(L) for L in used)
    # level_db (tune): raise the whole bank by that many dB (Capcom's PSX banks are louder than a straight conversion):
    # program volume 127 instead of the template's, the rest as sample gain per sample (S, within its peak headroom),
    # so the tone volumes stay <= 127 and the calibrated balance between voices is kept
    LV = tune.get('level_db'); S_of = {}; pv_up = 0.0
    if LV is not None:
        pv_up = 40 * math.log10(127 / tv['progs'][0][1])
        for v, hdr, ls in music:
            if v not in keys_of: continue
            up_ = tune.get('upsample', {}).get(v, 1)
            for L in ls:
                if L['disdl'] == 0 or L['ssctl'] == 1: continue     # noise: no sample gain, all in the tone volume
                g = tune.get('gain_db', {}); g = g.get((v, L['lo']), g.get(v, 0.0))
                T = -2 * (att(L) - a_ref) + g + LV            # output dB re tone 127 (libsnd: 40 log10 of the tone value)
                key = (L['sa'], L['lsa'], L['lea'], L['lpctl'], L['pcm8'], up_)
                peak = max(1, max(abs(x) for x in ton_pcm(t, L)))
                head = 20 * math.log10(32767 / peak) - 0.5
                S_of[key] = max(0.0, min(head, max(S_of.get(key, 0.0), T - pv_up)))
    want = {}; lfo = {}
    pp = {}; bent = set(); bend_up = collections.defaultdict(int)     # highest bend value above center per voice
    for e in A['ev']:
        if e[1] == 'prog': pp[e[2]] = e[3]
        elif e[1] == 'bend' and e[2] in pp: bent.add(pp[e[2]]); bend_up[pp[e[2]]] = max(bend_up[pp[e[2]]], e[3] - 64)
    for v, hdr, ls in music:
        if v not in keys_of: continue                     # voice not played by the song
        assert v < 17 and len(ls) <= 16
        mk = statistics.median_low(keys_of[v])
        n_t = 0
        lw = {L['mod'][4:6] for L in ls if L['disdl']}
        assert len(lw) <= 1, (v, 'layers with different LFOs')
        if lw and any(next(iter(lw))):
            pb_v = 1 if v not in bent else hdr[0]   # never bent by the song: 1 semitone, finer steps for the LFO
            lfo[v] = scsp_lfo(struct.unpack('>H', next(iter(lw)))[0], pb_v)
            lfo[v].update(tune.get('lfo', {}).get(v, {}))      # measured rate / depths (hz, cents, db)
            info.setdefault('lfo', {})[v] = dict(lfo[v])
        segs = []           # key_split (tune): {voice: [(lo, hi, overrides)]} -> one tone per layer and key range, with
        for li_, L in enumerate(ls):   # its own gain_db / decay_dbps / decay_rate / upsample (the Saturn's level, decay
            L = dict(L, layer=li_)     # and top end change with pitch; one PSX tone can't follow that)
            sp = tune.get('key_split', {}).get(v)
            # pitch cap (automatic where the tune sets neither key_split nor upsample for the voice): keys whose note
            # (+ the song's highest bend) would ask for more than SPU_PITCH_CAP get their own tone over a copy stored
            # at 1/2 or 1/4 rate (ST00C / WILY1 / WILY2B voices 4 / 5 up to 8x, ST08A, ST10A)
            if not sp and v not in tune.get('upsample', {}) and (v, li_) not in tune.get('layer_upsample', {}) and L['ssctl'] == 0 and L['disdl']:
                k44 = L['base'] - L['fine'] / 256.0; bu = bend_up[v] / 64 * hdr[0]
                ks = [k for k in keys_of[v] if L['lo'] <= k <= L['hi']]
                need = lambda k: max(0, math.ceil(math.log2(2 ** ((k + bu - k44) / 12) / SPU_PITCH_CAP)))
                if ks and need(max(ks)):
                    if L['lo'] == L['hi']: segs.append((L, {'upsample': 2.0 ** -need(L['lo'])})); continue
                    sp = []; a_ = L['lo']
                    for j in range(need(max(ks)) + 1):
                        b_ = L['hi'] if j == need(max(ks)) else max(a_ - 1, max([k for k in range(L['lo'], L['hi'] + 1) if need(k) <= j]))
                        if b_ >= a_: sp.append((a_, b_, {'upsample': 2.0 ** -j} if j else {}))
                        a_ = b_ + 1
            if not sp or L['lo'] == L['hi']: segs.append((L, {})); continue
            for a_, b_, ov in sp:
                lo_, hi_ = max(L['lo'], a_), min(L['hi'], b_)
                if lo_ <= hi_: segs.append((dict(L, lo=lo_, hi=hi_), ov))
        for L, ov in segs:
            # modulation bytes: only the LFO word (0x14-0x15) and the DSP send IMXL (0x17 bits 0-2, ISEL 0) handled
            # layer byte 0x1E (extra[3]) = the pitch-envelope (PEG) table number: accepted only where the tune says
            # how it is imitated (tune 'peg'), any other extra byte stops the conversion
            noise = L['ssctl'] == 1                        # SCSP noise source (scsp_noise_loop); SA / loop unused
            assert (L['ssctl'] == 0 and L['lpctl'] in (0, 1) or noise) and not any(L['mod'][:4]) and L['mod'][6] == 0 \
                and not L['mod'][7] & 0xF8 and not any(L['extra'][:3]) and not L['extra'][4] \
                and (not L['extra'][3] or v in tune.get('peg', {})), (v, L)
            if L['disdl'] == 0: info['muted'].append((v, L['lo'])); continue
            key44 = L['base'] - L['fine'] / 256.0          # key at which the sample plays at 44.1 kHz
            ct_ = tune.get('cents', {}); key44 -= ct_.get((v, L['lo']), ct_.get(v, 0.0)) / 100   # measured pitch correction
            key_eg = key44                                 # the slot's real pitch (octave for the envelope's key scaling)
            if noise:
                emph = tune.get('noise_emph', True)
                pcm, n_db = scsp_noise_loop(emph)
                L = dict(L, lpctl=1, lsa=0, lea=len(pcm), sa=('noise', emph), pcm8=False)
                key44 = L['lo']                            # the noise ignores pitch: 44.1 kHz at the layer's lowest key
            else: pcm = ton_pcm(t, L); n_db = 0.0
            # layer_upsample: per layer ((layer, factor) pairs in a key_split range, or tune {(voice, layer): factor}); a voice's
            # layers can need different factors (ST02A voice 5: an 8-bit attack layer 2 octaves above the tone layer)
            lu_ = dict(ov.get('layer_upsample', ())).get(L['layer'], None if 'upsample' in ov else tune.get('layer_upsample', {}).get((v, L['layer'])))
            up = 1 if noise else lu_ if lu_ is not None else ov.get('upsample', tune.get('upsample', {}).get(v, 1))
            sh_ = tune.get('shelf_db', {}); sh_ = None if noise else sh_.get((v, L['lo']), sh_.get(v))   # (Hz, dB): treble lift above Hz at the played pitch (per drum key or voice; None = none)
            if sh_:
                import numpy as np
                kk = L['lo'] if L['lo'] == L['hi'] else mk                    # drum key, or the voice's median key
                fs = 44100 * 2 ** ((kk - L['base'] + L['fine'] / 256) / 12)    # output rate of this sample there
                def lift(a):
                    X = np.fft.rfft(np.asarray(a, float)); f = np.fft.rfftfreq(len(a), 1 / fs)
                    return np.fft.irfft(X * (1 + (10 ** (sh_[1] / 20) - 1) * f ** 2 / (f ** 2 + sh_[0] ** 2)), len(a))
                if L['lpctl'] == 0: y = lift(pcm)
                else:                    # loop kept seamless: filter attack + 4 loop passes, keep a steady pass
                    n0, n1 = L['lsa'], L['lea']; lp = list(pcm[n0:n1]); e = lift(list(pcm[:n0]) + lp * 4)
                    y = np.concatenate([e[:n0], e[n0 + 2 * len(lp):n0 + 3 * len(lp)]])
                pcm = _pcm16(y)
            S = 0.0 if noise else S_of.get((L['sa'], L['lsa'], L['lea'], L['lpctl'], L['pcm8'], up if lu_ is None else tune.get('upsample', {}).get(v, 1)), 0.0)
            if S: pcm = _pcm16([x * 10 ** (S / 20) for x in pcm])
            down = 1.0
            if up < 1:
                # stored at a lower rate (looped voices through the loop resampler, one-shots by _decimate): the SPU's pitch is capped at
                # 4x 44.1 kHz (0x4000), so a voice played higher than that sounds flat (calibration: CUT2 voices 3/4 up
                # to 6x, -200 cents); key44 is corrected through the loop ratio below
                down, up = up, 1                              # one-shots: _decimate
            if up > 1:
                # x up with LINEAR interpolation: keeps the images the SCSP's linear interpolation produces above the
                # sample's Nyquist, which the SPU's Gaussian interpolation would otherwise remove (calibration: the
                # Saturn's drums/leads had 6-11 dB more above 10 kHz)
                if tune.get('up_wrap') and L['lpctl'] == 1 and len(pcm) == L['lea'] and L['lea'] > L['lsa']:
                    # up_wrap (tune): the loop's last sample interpolates toward the loop start, as the looping player
                    # does, instead of toward itself (a step at the seam once per loop pass: a buzz at f0 / the loop's
                    # cycle count on loops of several cycles)
                    pcm = _upsample_linear(list(pcm) + [pcm[L['lsa']]], up)[:len(pcm) * up]
                else: pcm = _upsample_linear(pcm, up)
                L = dict(L, lsa=L['lsa'] * up, lea=L['lea'] * up)
                key44 -= 12 * math.log2(up)   # more samples per period: same pitch needs a higher rate
            ic_db = 0.0
            ic_ = tune.get('interp_comp')                  # True = every voice, or a collection of voices
            if ic_ and (ic_ is True or v in ic_) and not noise and down == 1:
                # interp_comp (tune): the SPU's Gaussian interpolation loses more treble than the SCSP's linear one (as a
                # function of the stored sample's own frequency, whatever the pitch: -0.9 / -2.1 / -3.8 / -6.0 dB at 0.2 /
                # 0.3 / 0.4 / 0.5 of its rate); the stored sample gets the inverse of that difference
                pcm, ic_db = _interp_comp(pcm, L, up)
            vk = (L['sa'], L['lsa'], L['lea'], L['lpctl'], L['pcm8'], up, down, bool(ic_ and (ic_ is True or v in ic_)))   # (a shared sample: lifted at its first key's pitch)
            dx_ = tune.get('detune_exact')                 # True = every voice, or a collection of voices
            if dx_ and tune.get('pitch_grid') and not noise and (dx_ is True or v in dx_):
                # detune_exact (tune): layers of one sample whose pitches differ by less than libsnd's 1/16-semitone step
                # (a chorus: one layer a few cents sharp of the other) get a copy each, stored for its own pitch, so that
                # pitch_grid lands both on their exact pitch (one shared copy carries only one of them; the other's
                # shift is truncated to the grid: unison, or a whole step apart)
                vk = vk + (round((key44 * 16) % 1.0, 2) % 1.0,)
            if vk not in vag_of:
                if noise: vags.append(vag_encode_loop(pcm, 0)); ratio = 1.0
                elif L['lpctl'] == 1:
                    # the loop stored m times over (m from LOOP_REPEATS, loop at most LOOP_REPEAT_MAX samples): the
                    # ADPCM error of a short loop depends on where its blocks fall; the version with the smallest error
                    # is kept (a 112-sample tone: 46.5 dB once, 58.9 dB twice); tune loop_repeats=1 turns this off
                    ln = L['lea'] - L['lsa']; best = None
                    for m in (LOOP_REPEATS if tune.get('loop_repeats', 0) != 1 else (1,)):
                        if m > 1 and ln * m * down > LOOP_REPEAT_MAX: break
                        nl = max(28, 28 * round(ln * m * down / 28))
                        src = list(pcm[:L['lea']]) + list(pcm[L['lsa']:L['lea']]) * (m - 1)
                        def store(nl_):
                            rs, nls = resample_loop(src, L['lsa'], L['lsa'] + m * ln, nl_)
                            pad = 28 - nls % 28 if nls % 28 else 0
                            vb_, e1, en1 = vag_encode_loop([0] * pad + rs, pad + nls, ret_err=True)
                            if tune.get('loop_dual'):
                                # the loop's first block(s) also fitted to the first pass's history; kept where the
                                # attack, the first pass and three repeats decode cleaner than the plain encoding and the
                                # steady loop loses at most 0.5 dB (held notes repeat a short loop hundreds of times)
                                vd = vag_encode_loop([0] * pad + rs, pad + nls, ret_err=True, dual=int(tune['loop_dual']))
                                if _loop_snr(vd[0], [0] * pad + rs, pad + nls, 3) > _loop_snr(vb_, [0] * pad + rs, pad + nls, 3) + 0.1 \
                                        and vd[1] <= e1 * 10 ** 0.05:        # and the repeating loop no noisier (0.5 dB)
                                    vb_, e1, en1 = vd
                            return vb_, e1, en1, [0] * pad + rs, pad + nls
                        vb, e_, en_, _, _ = st0 = store(nl)
                        if tune.get('pitch_grid'):
                            # of the block-multiple loop lengths within 3 % of the ideal one, those whose pitch lands
                            # within 1 cent of libsnd's 1/16-semitone grid (the resampler compensates the storage rate);
                            # taken only if its decoded sample (first pass into the loop included: short notes mostly
                            # play it) is no noisier than the plain length's
                            ideal = ln * m * down; ge = lambda x: _grid_err(key44 - 12 * math.log2(x / (m * ln)), 8) * 100
                            cand = {28 * j for j in range(max(1, math.ceil(ideal * 0.97 / 28)), math.floor(ideal * 1.03 / 28) + 1)}
                            if ge(nl) > 1.0:
                                q0 = _loop_snr(st0[0], st0[3], st0[4]); pick = None
                                for x in sorted((x for x in cand if ge(x) <= 1.0), key=lambda x: (ge(x), abs(math.log(x / ideal))))[:6]:
                                    sx = store(x); qx = _loop_snr(sx[0], sx[3], sx[4])
                                    if qx >= q0 - 0.2 and (pick is None or qx > pick[0] + 0.5): pick = (qx, x, sx)
                                if pick: nl = pick[1]; vb, e_, en_ = pick[2][:3]
                        snr = 10 * math.log10(en_ / e_) if e_ > 0 else 200.0
                        if best is None or snr > best[0] + 0.5: best = (snr, vb, nl / (m * ln), m)
                    vags.append(best[1]); ratio = best[2]; info.setdefault('loop_repeats', {})[(v, L['lo'])] = (best[3], round(best[0], 1))
                    info.setdefault('vag_repeats', {})[len(vags)] = best[3]          # VAG number -> m (music_bank_report)
                elif down < 1:
                    vags.append(vag_encode(_decimate(pcm, round(1 / down)))); ratio = down
                elif tune.get('pitch_grid'):
                    # one-shot: resampled by the small ratio that puts the tone exactly on libsnd's pitch grid
                    c_, sh_ = _center_shift(key44, 8); ratio = 2 ** ((key44 - (c_ - sh_ / 128)) / 12)
                    vags.append(vag_encode(resample_oneshot(pcm, ratio) if abs(ratio - 1) > 1e-6 else pcm))
                else:
                    vags.append(vag_encode(pcm)); ratio = 1.0
                vag_of[vk] = (len(vags), ratio)
            vi, ratio = vag_of[vk]
            c, sh = _center_shift(key44 - 12 * math.log2(ratio), 8 if tune.get('pitch_grid') else 1)  # resampled by `ratio`: same pitch at a lower key
            rate_at_mk = 44100 * 2 ** ((mk - (key_eg if noise else key44)) / 12)
            octave = math.floor(math.log2(rate_at_mk / 44100))
            eg_ = tune.get('eg_fix'); a1, a2 = scsp_to_spu_adsr(L, octave, eg_ is True or bool(eg_) and v in eg_)   # True = every voice
            dd = ov.get('decay_dbps', tune.get('decay_dbps', {}).get(v))
            if dd is not None or 'decay_rate' in ov:               # measured: one exponential slope from key-on
                sr = ov.get('decay_rate', tune.get('decay_rate', {}).get(v) if 'decay_dbps' not in ov else None)
                if sr is None: sr = _best(SPU_SR_BEST, dd / 44100)  # or an SPU rate chosen by test
                a1 = (a1 & 0x7F00) | 0x00FF; a2 = 0xC000 | (sr << 6) | 0x20 | (a2 & 0x1F)   # keeps the attack
            if v in tune.get('release_rate', {}): a2 = (a2 & ~0x1F) | tune['release_rate'][v]   # measured note-end fade
            # adsr {(voice, lo key): (adsr1, adsr2)}: a whole envelope for one layer / drum key, fitted by simulating the
            # SPU envelope against the Saturn's recorded one (the archived lab's cal_fit_envelopes, mm8lab.py; the fast decays of the noise
            # hi-hats end 2-10 dB off and too early with the rate model)
            if (v, L['lo']) in tune.get('adsr', {}): a1, a2 = tune['adsr'][(v, L['lo'])]
            tn = bytearray(empty_tone)
            tn[0] = 0; tn[1] = 4 if L['mod'][7] & 7 and tune.get('reverb', True) else 0   # DSP send -> libsnd reverb (the game's Room reverb)
            g = tune.get('gain_db', {}); g = g.get((v, L['lo']), g.get(v, 0.0)) + ov.get('gain_db', 0.0)
            # layer_gain_db {(voice, layer): dB}: balance between a voice's layers (libsnd's amplitude-squared tone volume
            # doubles the Saturn's level difference between layers; ST06A voice 3's bright upper layer came out 10 dB low)
            g += tune.get('layer_gain_db', {}).get((v, L['layer']), 0.0) + n_db + ic_db
            want[(v, n_t)] = 127 * 10 ** (-(att(L) - a_ref) / 20) * 10 ** (g / 40)
            if LV is not None: want[(v, n_t)] *= 10 ** ((LV - pv_up - S) / 40)    # the rest of level_db after S
            tn[2] = max(1, min(127, round(want[(v, n_t)])))
            tn[3] = tune.get('pan', {}).get(v, scsp_pan(L['dipan']))      # pan: the measured setting, else the law
            tn[4] = c; tn[5] = sh; tn[6] = L['lo']; tn[7] = L['hi']
            tn[8:12] = bytes(4); tn[12] = tn[13] = lfo[v]['pb'] if v in lfo else hdr[0]
            tn[16:24] = struct.pack('<2H2h', a1, a2, pv_of(v), vi)
            tones[pv_of(v)][n_t] = tn; n_t += 1
            info['layers'].append(dict(voice=v, keys=(L['lo'], L['hi']), vag=vi, loop=L['lpctl'], noise=noise, vol=tn[2], pan=tn[3],
                                       center=c, shift=sh, adsr=(a1, a2), pb=hdr[0], median_key=mk))
        progs[pv_of(v)] = bytearray(tv['progs'][0]); progs[pv_of(v)][0] = n_t
    mx = max(want.values())
    if LV is not None:
        for vv in {vv for vv, n in want}: progs[pv_of(vv)][1] = 127
        info['level'] = dict(level_db=LV, prog=pv_up, sample_db=sorted(S_of.values()), short_db=max(0.0, 40 * math.log10(mx / 127)))
        for (vv, n), w in want.items(): tones[pv_of(vv)][n][2] = max(1, min(127, round(w)))
    elif mx > 127:                          # tuned volumes above 127: scale the music tones down, program volume up
        mvol = min(127, round(tv['progs'][0][1] * mx / 127))
        for (vv, n), w in want.items(): tones[pv_of(vv)][n][2] = max(1, min(127, round(w * 127 / mx)))
        for vv in {vv for vv, n in want}: progs[pv_of(vv)][1] = mvol
        info['mvol'] = mvol
    # ---- voice 0: one-shot sounds -> program 16 (as build_boss_intro_bank), or the PSX bank's own
    _, raws0 = voices[0]
    tone_of = {}
    if psx_sfx:
        own = sfx_pac if sfx_pac is not None else psx_pbgm(bank - 1); ov = vab_split(own[4], own[0x201]); new_vi = {}
        for k in range(ov['progs'][16][0]):
            tn = bytearray(ov['tones'][16][k]); vi = struct.unpack('<h', tn[22:24])[0]
            if vi not in new_vi: vags.append(ov['vags'][vi - 1]); new_vi[vi] = len(vags)
            tn[22:24] = struct.pack('<h', new_vi[vi]); tones[16][k] = tn
        progs[16] = bytearray(ov['progs'][16])
        info['sfx'] = [('psx', bank - 1, k) for k in range(ov['progs'][16][0])]
        ids_own = bytearray(own[5]); sfx_map = {}
        for k in range(0x51, len(ids_own) // 4):         # the bank's own entries on programs other than 16
            e = ids_own[4 * k:4 * k + 4]
            if e[0] == 0x80 | bank and e[1] & 0x7F != 16: sfx_map.setdefault(e[1] & 0x7F, None)
        for p in sorted(sfx_map):
            q = sfx_map[p] = len(progs); progs.append(bytearray(ov['progs'][p]))
            tones.append([bytearray(empty_tone) for _ in range(16)])
            for k in range(16): tones[q][k][20:22] = struct.pack('<h', q)
            for k in range(ov['progs'][p][0]):
                tn = bytearray(ov['tones'][p][k]); vi = struct.unpack('<h', tn[22:24])[0]
                if vi not in new_vi: vags.append(ov['vags'][vi - 1]); new_vi[vi] = len(vags)
                tn[20:24] = struct.pack('<2h', q, new_vi[vi]); tones[q][k] = tn
            info['sfx'] += [('psx', bank - 1, p, k) for k in range(ov['progs'][p][0])]
        for k in range(0x51, len(ids_own) // 4):
            e = ids_own[4 * k:4 * k + 4]
            if e[0] == 0x80 | bank and e[1] & 0x7F in sfx_map: ids_own[4 * k + 1] = e[1] & 0x80 | sfx_map[e[1] & 0x7F]
        info['sfx_progs'] = sfx_map; NP = len(progs)
        if sfx_map:                                      # the game reads a sound's tone at header slot = program number
            for p in range(NP):                          # (0x800FCEB4), so no program below them may be left out
                if progs[p][0] == 0: progs[p][0] = 1     # of the header: one empty tone, as the spare programs
        info['sfx_extra'] = sum(len(ov['vags'][vi - 1]) for p in sfx_map for k in range(ov['progs'][p][0])
                                for vi in [struct.unpack('<h', ov['tones'][p][k][22:24])[0]] if new_vi[vi] > 0) if sfx_map else 0
    for r in ([] if psx_sfx else raws0):
        L = ton_layer(r); k = L['lo']
        assert L['lo'] == L['hi'] and L['lpctl'] == 0 and L['pcm8']
        jl = (jp_lines or {}).get(k, False)          # JAPANESE: a muted note that plays (None) or plays this sample
        if L['disdl'] == 0 and jl is False: info['muted'].append((0, k)); continue
        assert len(tone_of) < 15
        tone_of[k] = len(tone_of); key = 60 + tone_of[k]
        vk = (L['sa'], L['lsa'], L['lea'], 0, True) if not jl else ('jp', k)
        up = 1 if jp_native and jl is not False else tune.get('upsample', {}).get(0, 1)   # JAPANESE lines at the Saturn's rate
        if vk not in vag_of:
            pcm = ton_pcm(t, L) if not jl else [x << 8 for x in jl]
            if up > 1: pcm = _upsample_linear(pcm, up)
            vags.append(vag_encode(pcm)); vag_of[vk] = (len(vags), 1.0)
        c, sh = _center_shift(key + L['base'] - k - L['fine'] / 256.0 - 12 * math.log2(up))
        tn = bytearray(sv['tones'][16][0]); tn[3] = scsp_pan(L['dipan']); tn[4] = c; tn[5] = sh
        tn[2] = _libsnd_level(tune.get('gain_db', {}).get(0, 0.0))     # calibration: one-shots 0.8 dB loud at 127
        tn[6] = tn[7] = key; tn[20:24] = struct.pack('<2h', 16, vag_of[vk][0])
        tones[16][tone_of[k]] = tn
        info['sfx'].append((k, key, c, sh, len(ton_pcm(t, L)) if not jl else len(jl)))
    if not psx_sfx: progs[16] = bytearray(tv['progs'][16]); progs[16][0] = len(tone_of)
    drums = {vv for vv, hdr, ls in music if vv in keys_of and not all(L['lo'] == 0 for L in ls)}
    # ---- tone pans that libsnd would lose (sega_to_sony_seq pan_route): voices with a panned tone whose channel gets
    # CC 7 or pitch bends while notes sound (the song's own or the LFO imitation) are panned through CC 10; tones with
    # another pan move to a free program played on a free channel
    Bs = sega_seq_decode(song); sega_seq_fold_channels(Bs)     # decided by the real song (also for calibration songs)
    moving = set(); pc = {}
    by_ch = collections.defaultdict(list)
    for e in Bs['ev']:
        if e[1] == 'prog': pc[e[2]] = e[3]
        elif e[1] == 'note' and e[2] in pc: by_ch[e[2]].append((e[0], e[0] + e[5], pc[e[2]]))
    for e in Bs['ev']:
        if e[1] == 'bend' or e[1] == 'cc' and e[3] == 7:
            moving |= {p_ for a_, b_, p_ in by_ch.get(e[2], []) if a_ < e[0] < b_}
    moving |= set(lfo)
    if not tune.get('pan_route', True): moving = set()  # tune pan_route=False keeps the tone pans as they are
    # a channel the song pans itself (CC 10) already pans every voice on it by that pan (libsnd: the channel pan wins)
    moving -= {p_ for e in Bs['ev'] if e[1] == 'cc' and e[3] == 10 for a_, b_, p_ in by_ch.get(e[2], [])}
    pan_route = {}; alias = {}
    spare = [q for q in range(1, 16) if q not in {pv_of(x) for x in keys_of}]     # dummy programs (one empty tone)
    for v in sorted(moving):
        if v not in keys_of or v == 0: continue
        p = pv_of(v); ts = [tones[p][n] for n in range(progs[p][0])]
        if all(tn[3] == 64 for tn in ts): continue
        grp = collections.OrderedDict()
        for tn in ts: grp.setdefault(tn[3], []).append(tn)
        order = sorted(grp, key=lambda pn: (-len(grp[pn]), pn != 64))
        extra = []
        for gi, pn in enumerate(order):
            if gi == 0: q = p
            else:
                assert spare, ('no free program for a panned layer', v); q = spare.pop(0); alias[q] = v
                progs[q] = bytearray(progs[p]); extra.append((q, pn))
                if v in lfo: lfo[q] = lfo[v]
            new_t = [bytearray(tn) for tn in grp[pn]]
            for tn in new_t: tn[3] = 64; tn[20:22] = struct.pack('<h', q)
            fill = [bytearray(empty_tone) for _ in range(16 - len(new_t))]
            for tn in fill: tn[20:22] = struct.pack('<h', q)
            tones[q] = new_t + fill; progs[q][0] = len(new_t)
        pan_route[p] = (order[0], extra)
    info['pan_route'] = pan_route
    # ---- a channel's program on a copy (tune chan_prog = [channel, ...]): libsnd's key-off ends every voice of the
    # note's program and key, whatever channel keyed it, so a channel whose notes overlap another channel's notes of the
    # same program and key gets its own copy of the program (same tones and samples; no sound memory)
    chan_prog = {}
    for c in tune.get('chan_prog', ()):
        for v in sorted({e[3] for e in Bs['ev'] if e[1] == 'prog' and e[2] == c}):
            if v not in keys_of or v == 0: continue
            p = pv_of(v); assert p not in pan_route, ('chan_prog on a pan-routed program', c, v)
            assert spare, ('no free program for chan_prog', c, v); q = spare.pop(0)
            progs[q] = bytearray(progs[p]); tones[q] = [bytearray(tn) for tn in tones[p]]
            for tn in tones[q]: tn[20:22] = struct.pack('<h', q)
            chan_prog[(c, v)] = q
    info['chan_prog'] = chan_prog
    # ---- cc10_pan (tune): the Saturn driver's CC 10 replaces the voice's own pan, while libsnd combines a tone's pan
    # with the channel's CC 10; the tones of every program a CC 10 channel plays are centered, so the channel pan alone
    # places them (a program also played on a channel without CC 10 needs that channel's copy first: chan_prog)
    if tune.get('cc10_pan'):
        c10 = {e[2] for e in Bs['ev'] if e[1] == 'cc' and e[3] == 10}
        use = collections.defaultdict(set)
        for ch, ns in by_ch.items():
            for a_, b_, v in ns:
                if v in keys_of and v != 0: use[chan_prog.get((ch, v), pv_of(v))].add(ch in c10)
        centered = []
        for q, hc in sorted(use.items()):
            if True not in hc: continue
            assert hc == {True}, ('cc10_pan: program also on a channel without CC 10', q)
            assert q not in pan_route, ('cc10_pan on a pan-routed program', q)
            if any(tones[q][n][3] != 64 for n in range(progs[q][0])):
                for n in range(progs[q][0]): tones[q][n][3] = 64
                centered.append(q)
        info['cc10_pan'] = centered
    vel_db = tune.get('vel_db', {'melodic': SAT_VEL_DB}); k7 = tune.get('cc7_db_per_step', SAT_CC7_DB_PER_STEP)
    vel_map = lambda p, vel: _libsnd_level(_interp_db(vel_db.get(alias.get(p, p)) or vel_db.get('drum' if alias.get(p, p) in drums else 'melodic', vel_db.get('melodic', SAT_VEL_DB)), vel))   # a voice's own curve first
    cc7_map = lambda c, db=0.0: _libsnd_level(-k7 * (127 - c) + db)
    pm = {**({0: 16} if cal_keys else {}), **({16: 17} if 16 in keys_of else {})}
    seq, sinfo = sega_to_sony_seq(seq_song or song, cc7_map=cc7_map, vel_map=vel_map, tempo_scale=tune.get('tempo_factor', 1.0),
                                  prog_map=pm or None, lfo=lfo or None, res_scale=tune.get('seq_res_scale', 1),
                                  gate_frames=tune.get('gate_frames'), time_scale=tune.get('time_scale', 1.0), gate_add=tune.get('gate_add', 0.0),
                                  keyoff_clamp=tune.get('keyoff_clamp', False), cc7_mid=tune.get('cc7_mid'), chan_prog=chan_prog or None,
                                  keyoff_join=tune.get('keyoff_join', False), chan_db=tune.get('chan_gain_db'),
                                  lfo_level=lambda c, db: _libsnd_level(-k7 * (127 - c) + db), pan_route=pan_route or None,
                                  cc10_map=(lambda p, c: max(0, min(127, round(_interp_db(tune['cc10_map'][alias.get(p, p)], c))))
                                            if alias.get(p, p) in tune['cc10_map'] else c) if tune.get('cc10_map') else None,
                                  key_map=(lambda p, k: 60 + tone_of.get(k, 0) if p == 0 else k) if cal_keys else None)
    info['seq'] = sinfo
    head = bytearray(tv['head'])
    allp = [bytearray(16) for _ in range(128)]
    for p in range(NP): allp[p] = progs[p]
    for p in range(NP, 128): allp[p] = bytearray(tv['progs'][p])
    head[0x14:0x16] = struct.pack('<H', sum(pr[0] for pr in progs))
    v = dict(head=head, progs=allp, tones=tones, vags=vags)
    vhdr, body = vab_join(v)
    ids = bytes(ids_own) if psx_sfx else sound_id_table(sat_name, len(tpl[5]), tone_of)
    if psx_sfx:                                          # every program the bank's own IDs use sits in its own slot
        used = {e[1] & 0x7F for e in (ids[k:k + 4] for k in range(0x51 * 4, len(ids), 4)) if e[0] == 0x80 | bank}
        assert all(all(progs[q][0] for q in range(p + 1)) for p in used), ('sound ID program not in its header slot', sat_name)
    pac = pac_build([(5, ids), (4, vhdr), (0x201, body), (1, seq)])
    info.update(hdr=len(vhdr), body=len(body), seq_size=len(seq), size=len(pac), vags=len(vags), lfo=lfo, tones=dict(
        (p, progs[p][0]) for p in range(NP) if progs[p][0] and progs[p][1]))
    room = SPU_MUSIC_BODY_MAX_LOW if tune.get('spu_low') else SPU_MUSIC_BODY_MAX   # spu_low: the bank needs patch_music_spu_low
    if len(body) > room and tune.get('loop_repeats', 0) != 1:     # repeated loops don't fit: store them once
        return build_music_bank(sat_name, tpl_n, sfx_tpl_n, seq_song, dict(tune, loop_repeats=1), cal_keys, psx_sfx, sfx_pac)
    return pac, info


# Sound play 0x800FCEB4(id, pan, voice): an ID >= 0x51 whose table entry's bank differs from the loaded bank
# (0x8015E9C4) branches (0x800FCF14) into the key-on path with the caller's a2 as the SPU voice; 0x8010544C (play at
# object) passes the sound ID as a2, so it stores the ID at 0x801D2860 + 2 * id and a priority at 0x801D28FC + id
# (id 0x5E -> camera Y 0x801D291C = 0x5E for the rest of the frame -> on-screen objects despawn). Never reached in the
# original game (IDs always match their bank); reached by Wood Man's fight sounds while music 0x47 is a placeholder
# bank. Guard: a mismatched ID returns (epilogue 0x800FD0CC). Found by emulating frames from a tester's save state.
PSX_SND_MISMATCH = 0x800FCF14
PSX_SND_MISMATCH_ORIG_FP = '32dce18ae906'       # fingerprint of: bne s6, v1, 0x800FCFE0
PSX_SND_MISMATCH_TO = 0x800FD0CC                 # new branch target (the epilogue)

def patch_sound_guard(disc):
    """Patch the executable's sound-bank mismatch check to branch to its alternate target."""
    old = disc.exe_words(PSX_SND_MISMATCH, 1)[0]
    assert fp(old) == PSX_SND_MISMATCH_ORIG_FP
    disc.exe_write_words(PSX_SND_MISMATCH, [old & 0xFFFF0000 | (PSX_SND_MISMATCH_TO - PSX_SND_MISMATCH - 4) >> 2 & 0xFFFF])

# The SPU's noise-enable bits (NON, 0x1F801D94 / 0x1F801D96) can stay set after a song is cut off: libsnd sets NON for
# a noise tone's voice at its key-on and clears it only at that note's own key-off, so when the song is replaced while
# the noise note sounds (the PSX stage-clear jingle, music 0x19, is the game's only noise tone; the sound test lets any
# song be cut at any moment) the voice can keep NON set. Every later note on that voice then plays white noise instead
# of its sample: a hiss in all music, on every screen, until power-off. Fix: play_bgm's "release the stage sounds"
# step 0x800FD240 (called by both play_bgm entries, and by the bonus overlay's bank loader, right after the sequence is
# closed) is rewritten in the same space with the same behavior plus a final NON = 0. Its constants (voice range,
# table addresses, ID threshold, the wait call) are read from the original words.
PSX_SE_RELEASE = 0x800FD240
PSX_SE_RELEASE_WORDS = 33                        # the function through its return's delay slot
PSX_SE_RELEASE_FP = '62cd8d1db91a'               # fingerprint of those words on the user's disc
SPU_NON = 0x1F801D94                             # SPU noise-enable, voices 0-15 (+2: voices 16-23)

def patch_music_noise_off(disc):
    """Patch the sound-effect voice release code so music voices are not left with noise enabled."""
    w = disc.exe_words(PSX_SE_RELEASE, PSX_SE_RELEASE_WORDS)
    assert fp(w) == PSX_SE_RELEASE_FP, ('unexpected 0x800FD240', fp(w))
    sx = lambda x: x - 0x10000 if x & 0x8000 else x
    first, last = w[2] & 0xFFFF, w[23] & 0xFFFF                   # ori s0, zero, first ... slti v0, s0, last
    tab = ((w[4] & 0xFFFF) << 16) + sx(w[5] & 0xFFFF) - 2 * first  # u16 per voice, indexed by voice number
    pri = ((w[13] & 0xFFFF) << 16) + sx(w[15] & 0xFFFF)            # u8 per voice, indexed by voice number
    lim, jal_wait = w[10] & 0xFFFF, w[17]
    assert w[17] >> 26 == 3 and 0 < first < last <= 24
    V0, V1, A0, AT, S0, SP, RA = 2, 3, 4, 1, 16, 29, 31
    th, tl = hi_lo(tab); ph, pl = hi_lo(pri); nh, nl = hi_lo(SPU_NON)
    br = lambda at, to: (to - at - 1) & 0xFFFF                     # branch offset in words (word indices)
    c = [m_i(0x09, SP, SP, -24),                                   #  0 addiu sp, sp, -24
         m_i(0x2B, SP, RA, 20),                                    #  1 sw ra, 20(sp)
         m_i(0x2B, SP, S0, 16),                                    #  2 sw s0, 16(sp)
         m_i(0x0D, 0, S0, first),                                  #  3 ori s0, zero, first
         m_r(0, S0, V0, 1, 0),                                     #  4 L: sll v0, s0, 1
         m_i(0x0F, 0, AT, th),                                     #  5 lui at, tab
         m_r(AT, V0, AT, 0, 0x21),                                 #  6 addu at, at, v0
         m_i(0x25, AT, V0, tl),                                    #  7 lhu v0, tab(at)
         0,                                                        #  8 (load delay)
         m_i(0x0B, V0, V0, lim),                                   #  9 sltiu v0, v0, lim
         m_i(0x05, V0, 0, br(10, 20)),                             # 10 bnez v0, N
         0,                                                        # 11
         m_i(0x0F, 0, AT, ph),                                     # 12 lui at, pri
         m_r(AT, S0, AT, 0, 0x21),                                 # 13 addu at, at, s0
         m_i(0x28, AT, 0, pl),                                     # 14 sb zero, pri(at)
         jal_wait,                                                 # 15 W: jal (wait for the voice)
         m_r(S0, 0, A0, 0, 0x25),                                  # 16 or a0, s0, zero
         m_r(0, V0, V0, 16, 0),                                    # 17 sll v0, v0, 16
         m_i(0x05, V0, 0, br(18, 15)),                             # 18 bnez v0, W
         0,                                                        # 19
         m_i(0x09, S0, S0, 1),                                     # 20 N: addiu s0, s0, 1
         m_i(0x0A, S0, V0, last),                                  # 21 slti v0, s0, last
         m_i(0x05, V0, 0, br(22, 4)),                              # 22 bnez v0, L
         0,                                                        # 23
         m_i(0x0F, 0, V1, nh),                                     # 24 lui v1, SPU
         m_i(0x29, V1, 0, nl),                                     # 25 sh zero, NON(v1)     voices 0-15
         m_i(0x29, V1, 0, nl + 2),                                 # 26 sh zero, NON+2(v1)   voices 16-23
         m_i(0x23, SP, RA, 20),                                    # 27 lw ra, 20(sp)
         m_i(0x23, SP, S0, 16),                                    # 28 lw s0, 16(sp)
         m_r(RA, 0, 0, 0, 0x08),                                   # 29 jr ra
         m_i(0x09, SP, SP, 24)]                                    # 30 addiu sp, sp, 24
    c += [0] * (PSX_SE_RELEASE_WORDS - len(c))
    disc.exe_write_words(PSX_SE_RELEASE, c)
    return dict(noise_off=PSX_SE_RELEASE)

def patch_music_hook(disc, vf0):
    """play_bgm for music n >= 0x46: file number = vf0 + n (a 'virtual' file-table entry 0x80136F7C + 12 * (vf0 + n) that
    lives in the stage overlay, see build_image), and always loop like the other boss songs (the loop-flag table
    0x801376D4 has only 0x40 entries; n >= 0x46 would read file-number bytes). n < 0x46 behaves exactly as before."""
    rd = lambda a: disc.exe_words(a, 1)[0]
    wr = disc.exe_write_words
    V0, A0, A1, A2, AT, S0 = 2, 4, 5, 6, 1, 16
    assert 0 <= vf0 <= 0xFFFF
    for a in PSX_BGM_FILE_SITES:
        old = [rd(a + 4 * i) for i in range(10)]
        assert fp(old) == '6a4e099b02f6', hex(a)
        wr(a, [m_i(0x0B, S0, V0, PSX_BGM_FIRST_NEW),          # sltiu v0, s0, 0x46
               m_i(0x05, V0, 0, 3),                            # bnez  v0, +3 (to lui v0)
               m_i(0x09, S0, A0, 0x17),                        # addiu a0, s0, 0x17   (original table value)
               m_i(0x0D, 0, A0, vf0),                          # ori   a0, zero, vf0
               m_r(A0, S0, A0, 0, 0x21),                       # addu  a0, a0, s0
               old[4], old[5], old[6],                         # (moved) lui v0; addiu v0, 0x78BC; lui at, 0x8017
               old[8], old[7]])                                # (moved) jal 0x800FB9C0; sw v0, -0x2D6C(at) (delay slot)
    for a, x in PSX_BGM_LOOP_SITES:
        old = [rd(a + 4 * i) for i in range(14)]
        assert fp([old[0], old[2], old[13]]) == '0bb56b1f4e77' and old[1] == m_r(AT, x, AT, 0, 0x21), hex(a)
        wr(a, [m_i(0x0B, x, A2, PSX_BGM_FIRST_NEW),            # sltiu a2, x, 0x46
               old[0], old[1], old[2],                         # (kept) lui at; addu at, at, x; lbu v0, 0x76D4(at)
               m_i(0x0E, A2, A2, 1),                           # xori a2, a2, 1    (1 if n >= 0x46)
               m_r(V0, A2, V0, 0, 0x25),                       # or   v0, v0, a2
               m_r(0, A0, A0, 16, 0), m_r(0, A0, A0, 16, 3),   # sll a0, a0, 16; sra a0, a0, 16
               m_i(0x0B, V0, A2, 1),                           # sltiu a2, v0, 1   (loop count: 0 = forever)
               m_i(0x0D, 0, A1, 1), 0, 0, 0])                  # ori a1, zero, 1; nops; (jal 0x800C6474 kept)

# ----------------------------------------------------------------- M8t3: Saturn Tengu Man stage music (README item 6)
# Both versions of Tengu Man's stage song are on the disc: the PSX's PBGM05 (file-table entry 0x17 + 5) and the Saturn's
# ST03A converted to a PSX bank with the PSX stage sounds kept (build_music_bank psx_sfx). The switch is the file-table
# entry itself: the table in the EXE is read-only to the game (only 0x800FC238 reads it, copying LBA / size / type into a
# load request) and the EXE is loaded once at boot, so an entry rewritten at run time stays until power-off or reset, and
# play_bgm keeps music number 5 (the stage's sound IDs need bank byte = music + 1). Default after boot: the PSX's song.
PSX_TENGU_MUSIC = 5                   # music number of Tengu Man's stage (PBGM05)
PSX_TENGU_FILE = 0x17 + PSX_TENGU_MUSIC   # its file-table entry (play_bgm: file = music + 0x17)

def m8t_tengu_bank():
    """The Saturn Tengu Man stage bank (ST03A converted, PSX stage sounds kept): (bytes, info)."""
    return build_music_bank('ST03A.PAC', psx_sfx=True)

PSX_BGM_LOAD_RECS = 0x801378D4     # play_bgm's two VAB load records (16 bytes: VAB id, id word, header buffer, SPU address)
SPU_DMA_BLOCK = 64                  # the SPU's DMA moves whole blocks of this many bytes (a body's last block spills past its end)

def patch_music_spu_low(disc):
    """Load the music bank right after the common sound bank (PCOMMON, load record 0) instead of at record 1's own SPU
    address: the sound memory between them is never used (no other bank or transfer writes it), so every music bank
    gets SPU_MUSIC_BODY_MAX_LOW bytes below the reverb work area. The new address = record 0's address + PCOMMON's VAB
    body rounded up to SPU_DMA_BLOCK; everything is read from the disc. On in the release build (with the Saturn songs)."""
    r0, r1 = disc.exe_words(PSX_BGM_LOAD_RECS, 4), disc.exe_words(PSX_BGM_LOAD_RECS + 16, 4)
    assert r0[0] == 0 and r1[0] == 1 and r0[2] < r1[2] and r0[3] < r1[3], 'unexpected music load records'
    _, _, ext, size = disc.iso_record('SOUND/PCOMMON.PAC')
    ch = {t: b for t, o, b in unpac_bytes(disc.read(ext, size))}
    body = len(ch[0x200]); hdr = ch[4 - 1]
    assert hdr[:4] == b'pBAV' and struct.unpack_from('<I', hdr, 12)[0] == len(hdr) + body, 'unexpected PCOMMON bank'
    new = r0[3] + -(-body // SPU_DMA_BLOCK) * SPU_DMA_BLOCK
    room = r1[3] + SPU_MUSIC_BODY_MAX - new
    assert new < r1[3] and new % 8 == 0 and room == SPU_MUSIC_BODY_MAX_LOW, ('unexpected sound memory layout', new, room)
    disc.exe_write_words(PSX_BGM_LOAD_RECS + 16 + 12, [new])
    return dict(music_spu=new, music_spu_old=r1[3], music_body_room=room)

PSX_SEQ_BUF = 0x801B29AC            # play_bgm's SEQ buffer (chunk 1 of the music dest table); PCOMMON's VAB header follows it
PSX_BGM_DEST = 0x801378BC            # play_bgm's dest table (chunk type -> RAM; chunk 3 = PCOMMON's VAB header buffer)
PSX_PCOMMON_HDR_SITES = (0x800FCFD0, 0x80135908)   # lui / addiu pairs: sound play's tone pointer into PCOMMON's header

def patch_music_seq_room(disc):
    """Move PCOMMON's VAB header (load record 0's header buffer, right after the 32-KB SEQ buffer) up to the end of
    its 16-KB slot, so a music SEQ may run past 32 KB (a converted Saturn song needs up to about 35 KB). Changed: the
    dest table's chunk-3 word, record 0's header-buffer word and the two lui / addiu pairs that address the header's
    tone table (the only references: EXE and every overlay scanned). Everything read from the disc; returns the room."""
    r0, r1 = disc.exe_words(PSX_BGM_LOAD_RECS, 4), disc.exe_words(PSX_BGM_LOAD_RECS + 16, 4)
    dest = disc.exe_words(PSX_BGM_DEST, 5)
    old, top = r0[2], r1[2]
    assert dest[1] == PSX_SEQ_BUF and dest[3] == old and dest[4] == top and old < top, 'unexpected music dest table'
    _, _, ext, size = disc.iso_record('SOUND/PCOMMON.PAC')
    hdr = {t: b for t, o, b in unpac_bytes(disc.read(ext, size))}[3]
    assert hdr[:4] == b'pBAV', 'unexpected PCOMMON header'
    new = (top - len(hdr)) & ~15
    assert old + len(hdr) <= new and new + len(hdr) <= top
    for a in PSX_PCOMMON_HDR_SITES:
        lui, addiu = disc.exe_words(a, 2)
        assert lui >> 26 == 0x0F and addiu >> 26 == 0x09 and (lui >> 16 & 31) == (addiu >> 21 & 31)
        assert ((lui & 0xFFFF) << 16) + (addiu & 0xFFFF) - ((addiu & 0x8000) << 1) == old, hex(a)
        hi = (new + 0x8000) >> 16 & 0xFFFF
        disc.exe_write_words(a, [lui & 0xFFFF0000 | hi, addiu & 0xFFFF0000 | new & 0xFFFF])
    disc.exe_write_words(PSX_BGM_DEST + 12, [new])
    disc.exe_write_words(PSX_BGM_LOAD_RECS + 8, [new])
    return dict(pcommon_hdr=new, pcommon_hdr_old=old, seq_room=new - PSX_SEQ_BUF)

def patch_m8_tengu_bank(disc, lba):
    """Write the converted Saturn Tengu Man bank into the free sectors at `lba` (no file-table entry of its own: item 11's
    mus_apply rewrites entry PSX_TENGU_FILE at run time, as it does every music entry)."""
    bank, binfo = m8t_tengu_bank()
    return dict(tengu_lba=lba, tengu_size=len(bank), tengu_sectors=place_file(disc, lba, bank),
                **{'tengu_bank_' + k: v for k, v in binfo.items() if k not in ('layers', 'sfx')})

def find_m8_tengu_bank(disc, bank=None):
    """(LBA, size) of the Saturn Tengu Man bank in the track-1 extension of a built image (None if absent)."""
    bank = bank if bank is not None else m8t_tengu_bank()[0]
    for lba in range(PSX_FREE_LBA[0], PSX_FREE_LBA[1] + PSX_EXTEND_SECTORS):
        if disc.read(lba, 2048) == bank[:2048] and disc.read(lba, len(bank)) == bank:
            return lba, len(bank)
    return None

# 5x7 glyphs (8x8 cells), ASCII 0x20-0x5F, drawn for this tool (rows separated by |).
TEXT_FONT = {
 ' ': '.....|.....|.....|.....|.....|.....|.....', '!': '..#..|..#..|..#..|..#..|..#..|.....|..#..',
 '(': '...#.|..#..|.#...|.#...|.#...|..#..|...#.', ')': '.#...|..#..|...#.|...#.|...#.|..#..|.#...',
 '+': '.....|..#..|..#..|#####|..#..|..#..|.....', ',': '.....|.....|.....|.....|.....|..#..|.#...',
 '-': '.....|.....|.....|#####|.....|.....|.....', '.': '.....|.....|.....|.....|.....|.....|..#..',
 '/': '....#|...#.|...#.|..#..|.#...|.#...|#....', ':': '.....|..#..|.....|.....|.....|..#..|.....',
 '<': '...#.|..#..|.#...|#....|.#...|..#..|...#.', '>': '.#...|..#..|...#.|....#|...#.|..#..|.#...',
 '=': '.....|.....|#####|.....|#####|.....|.....', '?': '.###.|#...#|....#|...#.|..#..|.....|..#..',
 '0': '.###.|#...#|#..##|#.#.#|##..#|#...#|.###.', '1': '..#..|.##..|..#..|..#..|..#..|..#..|.###.',
 '2': '.###.|#...#|....#|...#.|..#..|.#...|#####', '3': '#####|...#.|..#..|...#.|....#|#...#|.###.',
 '4': '...#.|..##.|.#.#.|#..#.|#####|...#.|...#.', '5': '#####|#....|####.|....#|....#|#...#|.###.',
 '6': '..##.|.#...|#....|####.|#...#|#...#|.###.', '7': '#####|....#|...#.|..#..|.#...|.#...|.#...',
 '8': '.###.|#...#|#...#|.###.|#...#|#...#|.###.', '9': '.###.|#...#|#...#|.####|....#|...#.|.##..',
 'A': '.###.|#...#|#...#|#####|#...#|#...#|#...#', 'B': '####.|#...#|#...#|####.|#...#|#...#|####.',
 'C': '.###.|#...#|#....|#....|#....|#...#|.###.', 'D': '###..|#..#.|#...#|#...#|#...#|#..#.|###..',
 'E': '#####|#....|#....|####.|#....|#....|#####', 'F': '#####|#....|#....|####.|#....|#....|#....',
 'G': '.###.|#...#|#....|#.###|#...#|#...#|.####', 'H': '#...#|#...#|#...#|#####|#...#|#...#|#...#',
 'I': '.###.|..#..|..#..|..#..|..#..|..#..|.###.', 'J': '..###|...#.|...#.|...#.|...#.|#..#.|.##..',
 'K': '#...#|#..#.|#.#..|##...|#.#..|#..#.|#...#', 'L': '#....|#....|#....|#....|#....|#....|#####',
 'M': '#...#|##.##|#.#.#|#.#.#|#...#|#...#|#...#', 'N': '#...#|#...#|##..#|#.#.#|#..##|#...#|#...#',
 'O': '.###.|#...#|#...#|#...#|#...#|#...#|.###.', 'P': '####.|#...#|#...#|####.|#....|#....|#....',
 'Q': '.###.|#...#|#...#|#...#|#.#.#|#..#.|.##.#', 'R': '####.|#...#|#...#|####.|#.#..|#..#.|#...#',
 'S': '.####|#....|#....|.###.|....#|....#|####.', 'T': '#####|..#..|..#..|..#..|..#..|..#..|..#..',
 'U': '#...#|#...#|#...#|#...#|#...#|#...#|.###.', 'V': '#...#|#...#|#...#|#...#|#...#|.#.#.|..#..',
 'W': '#...#|#...#|#...#|#.#.#|#.#.#|#.#.#|.#.#.', 'X': '#...#|#...#|.#.#.|..#..|.#.#.|#...#|#...#',
 'Y': '#...#|#...#|.#.#.|..#..|..#..|..#..|..#..', 'Z': '#####|....#|...#.|..#..|.#...|#....|#####',
 '[': '.###.|.#...|.#...|.#...|.#...|.#...|.###.', ']': '.###.|...#.|...#.|...#.|...#.|...#.|.###.',
 '^': '..#..|.#.#.|#...#|.....|.....|.....|.....', '_': '.....|.....|.....|.....|.....|.....|#####',
}

# ----------------------------------------------------------------- README item 11: the boot screen's pictures
# Design: 03 §Open plans item 11 "Boot screen design"; the game sources: 02e §Boot screen design. Everything is read
# from the user's discs and packed into one file in the free sectors (the boot data), which the boot screen reads once
# per power-on (through a virtual file entry in DEMO.BIN's tail) to BOOT_BUF and uploads to VRAM. Pictures:
#  - the stage select's ray layer: SELECT.PAC screens 2 and 3 side by side (palette 0x40), its floor and the platform's
#    corner replaced by the point reflection through (159, 120) of the rays; its palette cycle = SELECT.PAC chunk 0xB
#    (14 frames of palette 0x40, one every 3 frames);
#  - OPTION MODE's fonts: LABO.PAC chunk 0x102's font page (both fonts in one 4-bpp page, picked by the CLUT:
#    palette 48 white, palette 50 the highlighted orange), drawn with the game's 16 x 16 cells and spacing;
#  - the arrows (5 x 9, drawn for this tool) in the font's orange.
BOOT_BUF = 0x80078000                  # RAM the boot data is read to: zero and unused until the intro movie (02e)
BOOT_BUF_END = 0x800C0000
BOOT_PRIMS = BOOT_BUF - 0x2000          # the boot screen's primitives: 2 x 0x400 words right below it (02e: RAM
                                       # 0x80063800-0x800BFFFF is zero at the boot screen)
BOOT_VRAM = dict(rays=(640, 256), box=(960, 280), font=(960, 256), clut=640, clut_y=496,
                 title=(768, 256), pv=((768, 272), (832, 256)),   # the title and the window
                 pic=((768, 398), (868, 256)),   # the window's picture of the highlighted row (one at a time): ENEMY
                                       # LAYOUT's, VERSION's and SUBTITLES' as left and right halves (15 bpp), MUSIC's
                                       # CD in the left (8 bpp)
                 cd_clut=(640, 508),   # the CD's CLUTs (top half, bottom half), rewritten every step (below every picture)
                 help_text=((896, 458), (934, 366)), help=((896, 366), (896, 412)), help_split=152, help_clut=(832, 500), help_text_clut=(848, 500))   # the help texts (2 x 21 rows), the help
                                       # box's picture and CLUT (BOOT_FRAME), the help text's CLUT
BOOT_AT = dict(box=(11, 39), rows=(60, 88, 116, 144), caption=9, center=88, gap=4,
               press=(85, 222), pv=(167, 41), help=(12, 172, 295, 44), help_text=(21, 182))   # screen positions (03, the CUSTOMIZE MODE layout): each row = a
                                       # small-font caption (its top `caption` px above the value's) over the value;
                                       # captions and values centered on x `center` (the box's middle); the frame 5 px from
                                       # PLAYSTATION's arrows on both sides; 12 px between a value and the next caption;
                                       # the box's and the window's outer edges 10 px from the screen's sides and from each
                                       # other, both 126 px tall and centered on y 120 (the box image has one empty column
                                       # and two empty rows on each side)
BOOT_BOX = (154, 130, 32, 5, 10, 66)   # size; the frame's ends (32 px), middle pieces (5 x 16 + one of 10), middle side 66
BOOT_PV_CORNERS = dict(pal=('PLAYER', 2, 0), index=11, map={7: 1.25, 11: 1.0, 12: 0.6})   # the window's corner
                                       # blocks (its three blue shades, only there): Mega Man's helmet red (PLAYER.PAC
                                       # chunk 2 palette 0, its one red entry) as the middle shade, the light and dark
                                       # shades that red scaled per 5-bit channel
BOOT_BOX_DRAW_H = 130                  # the selection box as drawn: its ends and its middle band (period 16) repeated from
                                       # the stored image (any height from 64); visible y 41-166, as tall as the window
                                       # beside it (10 px under the title), the rows centered in it; the help box under
                                       # both, as wide as the two together (x 12-306, y 172-215, 5 px under them, three
                                       # lines tall)
BOOT_HELP = dict(margin=2, w=277, line=8, rows=3, pal=('STAGE00', 9, 13), side=2,
                 text=(('CHOOSE THE ENGLISH OR JAPANESE', 'VERSIONS OF THE LOGOS, NAMES, AND', 'AUDIO. TEXT IS ALWAYS ENGLISH.'),
                       ('ADDS SUBTITLES TO THE MOVIES.',),
                       ('GLOBAL SETTING FOR MUSIC.', 'CAN BE OVERRIDDEN PER STAGE.'),
                       ('CHOOSE BETWEEN CONSOLE-SPECIFIC', 'ENEMY COUNT AND PLACEMENTS.', 'CUT + WOOD MAN ARE PRESENT IN BOTH.')))
                                       # each row's help text in the game's dialogue font (COMNCHAR.PAC chunk 0x101 page 2,
                                       # 8 x 8 cells, 32 a row: BOOT_HELP_CELLS), drawn as the dialogue draws it: an 8-px
                                       # step, lines `line` px apart, the font's own shading, no shadow; `rows` lines centered
                                       # by their ink in w px, a text of fewer lines centered in the box's `rows` (inside the help box, `margin` px off its edges; at most 34
                                       # characters a line, 35 with narrow ones), each line at least `side` px from the black opening's left and
                                       # right edges (the picture is stored and drawn as 256 px + the rest: one texture
                                       # page holds 256 px); palette `pal`: a gray ramp, light where the dialogue's own (palette 12, dark
                                       # on its white bubble) is dark, for light text on black
BOOT_HELP_CELLS = ('ABCDEFGHIJKLMNOPQRSTUVWXYZ\0\0\0?!,abcdefghijklmnopqrstuvwxyz\0+- .\0'
                   "01234'" + '\0' * 26)       # the font's first three rows (symbols not used here: NUL placeholders)
BOOT_HELP_DERIVED = {':': ('.', -4, 1)}  # cells the font lacks, made from one of its cells: the cell with a copy of
                                       # itself moved (dy, dx) on top (a colon = the period's dot, a second dot 4 rows up
                                       # and 1 px right, leaning with the italic capitals)
BOOT_FRAME = dict(sprite=('SELECT', 11, 30, 12), cols=(18, 20, 18), rows=(16, 20, 16), at=(11, 171), size=(297, 46),
                  fill=(8, 8))         # both boxes' frame: the stage select's blue portrait frame (SELECT.PAC sprite set 11
                                       # frame 30, palette add 12), its corners and end clamps kept (cols / rows: kept
                                       # first, the one repeated, kept last), black inside; the help box's picture `size`
                                       # at `at` (the frame's 1-px margin outside the visible box), its opening from `fill`
BOOT_ARROW = ('....#', '...##', '..###', '.####', '#####', '.####', '..###', '...##', '....#')
BOOT_FONT_PAGE, BOOT_FONT_ROWS = 2, (160, 256)    # chunk 0x102 page with the fonts; rows holding both fonts
BOOT_FONT_PAL = (48, 50)               # LABO.PAC palettes: white, highlighted
BOOT_BIG = dict(**{c: (16 * k, 160) for k, c in enumerate('ABCDEFGH')}, **{c: (16 * k, 176) for k, c in enumerate('QRSTUVWX')},
                **{c: (128 + 16 * k, 192) for k, c in enumerate('IJKLMNOP')}, Y=(128, 208), Z=(144, 208))
BOOT_SMALL = dict(**{c: (64 + 16 * k, 208) for k, c in enumerate('ABCD')}, **{c: (16 * k, 224) for k, c in enumerate('EFGHIJKLMNOPQRST')},
                  **{c: (16 * k, 240) for k, c in enumerate('UVWXYZ')})
BOOT_TEXT = ('MUSIC', 'PLAYSTATION', 'SATURN', 'PRESS START TO EXIT', 'ENEMY LAYOUT', 'VERSION', 'SUBTITLES', 'ENGLISH',
             'JAPANESE', 'OFF', 'ON')
BOOT_TITLE = dict(text='CUSTOMIZE MODE', page=3, pal=49, gap=2, word=12, y=16)   # OPTION MODE's heading font (LABO.PAC
                                       # chunk 0x102 page 3, A-Z in 16 x 16 cells, rows 0-1) in its red palette; letters
                                       # placed by their ink, `gap` px apart and `word` px between the words (as the
                                       # Bonus Mode titles: BONUS MODE 2 / 12, SOUND TEST and VOICE TEST 1.8 / 11-12);
                                       # centered on the screen, cell top at y
BOOT_PV = dict(set=0, frame=7, tile=448, pal=48, size=(142, 126), ends=24, side=16, strip=8, gap_col=24, hole=(27, 8),
               rep_row=30, keep=25)    # the stage select's window: SELECT.PAC sprite set 0 frame 7 (its tiles 448 on in
                                       # chunk 0x102, palettes 48 + the piece's add: 50 frame, 51 sprocket strips; matched to
                                       # the stage select's frame buffer), stretched to `size`: the ends of the sprocket
                                       # strips and the side pieces kept, the strips refilled with the game's 8-px holes
                                       # and gaps (centered), row rep_row of the sides repeated; inside opaque black.
                                       # Its 2-px dark outline on the left and right lies outside the visible frame
                                       # (x 172-309 on screen, the outline 170-311)
BOOT_RAY_SCREENS, BOOT_RAY_PAL = (2, 3), 0x40
BOOT_VER = dict(right=304, top=224, u=32)   # the version stamp: its right end and top row on screen (level with PRESS
                                            # START's last row, 16 px in), its u on the font's texture page
BOOT_VER_FONT = {'0': '###|#.#|#.#|#.#|###', '1': '.#.|##.|.#.|.#.|###', '2': '###|..#|###|#..|###',
                 '3': '###|..#|.##|..#|###', '4': '#.#|#.#|###|..#|..#', '5': '###|#..|###|..#|###',
                 '6': '###|#..|###|#.#|###', '7': '###|..#|..#|.#.|.#.', '8': '###|#.#|###|#.#|###',
                 '9': '###|#.#|###|..#|###', 'v': '...|...|#.#|#.#|.#.', '.': '.|.|.|.|#'}   # drawn for this tool (5 rows)

def _boot_frame(ch, s, f):
    """Pieces (tile, flags, x, y) of sprite set s frame f of a front-end PAC (chunks 5-7) and the set's palette."""
    ft = struct.unpack_from('<I', ch[6], 4 * s)[0]; base = struct.unpack_from('<H', ch[7], 2 * s)[0]
    n, off = struct.unpack_from('<2H', ch[5], ft + 4 * f)
    return [((ch[5][o] | (ch[5][o + 1] & 3) << 8) + base, ch[5][o + 1], struct.unpack_from('b', ch[5], o + 2)[0],
             struct.unpack_from('b', ch[5], o + 3)[0]) for o in (ft + off + 4 * k for k in range(n))], ch[8][s]

def _boot_tile(ch, t):
    """16 x 16 index array of sprite tile t (VRAM pages 5-7 = chunk 0x100, 8-12 = 0x102, 21-23 = 0x101)."""
    import numpy as np
    for c_, p_ in ((0x100, 5), (0x102, 8), (0x101, 21)):
        if c_ in ch and p_ * 256 <= t < p_ * 256 + len(ch[c_]) // 128:
            px = np.frombuffer(psx_tile(ch[c_], t - p_ * 256), np.uint8)
            i = np.empty(256, np.uint8); i[0::2] = px & 15; i[1::2] = px >> 4; return i.reshape(16, 16)
    raise KeyError(t)

class RawTrack(RawDisc):
    """A raw MODE2/2352 track read from its file on demand (the JP disc: only a few files are needed)."""
    def __init__(self, path): self.f = open(path, 'rb'); self.touched = set()
    def read(self, lba, n, off=0):
        """n bytes of user data from sector lba (+ off bytes)."""
        lba += off // 2048; off %= 2048; out = bytearray()
        for k in range((off + n + 2047) // 2048):
            self.f.seek((lba + k) * 2352 + self.UD); out += self.f.read(2048)
        return bytes(out[off:off + n])
    def file(self, path):
        """A file's bytes, through its ISO record."""
        rl, ro, ext, size = self.iso_record(path); return self.read(ext, size)

BOOT_SETS = dict(logo=0x6F)
BOOT_LOGO_H = 40                       # VERSION's pictures: rows (both discs' logos are 272 x 100, 40 rows at 110 px wide)
BOOT_LOGO_RECS = (0x801527C4, 0x80151C28)   # title records (US, JP EXE); 8 bytes: set, palette add, step, order, x, y

def boot_jp_parts(jp_path):
    """(LABO.PAC chunks, EXE reader) of the JP PSX disc's Track 1 (`jp_path`), or None."""
    if not jp_path: return None
    d = RawTrack(jp_path)
    exe = d.file('SLPS_006.30'); t0 = struct.unpack_from('<I', exe, 0x18)[0]
    return {t: b for t, o, b in unpac_bytes(d.file('STDATA/LABO.PAC'))}, (lambda a, n: exe[0x800 + a - t0:0x800 + a - t0 + n])

def _boot_draw(ch, pieces, pal, out, x, y, index=False):
    """Draw sprite pieces at (x, y) into `out` (15-bit colors, or palette indices with index=True)."""
    import numpy as np
    p9 = np.frombuffer(ch[9], '<u2').reshape(-1, 16)
    for t, fl, px, py in reversed(pieces):
        i = _boot_tile(ch, t)
        if fl & 0x40: i = i[:, ::-1]
        if fl & 0x80: i = i[::-1]
        c = p9[(pal + (fl >> 3 & 7)) & 0x7F]
        m = (i != 0) & (c[i] != 0); X, Y = x + px, y + py
        out[Y:Y + 16, X:X + 16][m] = (i if index else c[i])[m]

def boot_logo(ch, rd, rec):
    """The title logo (15-bit colors, 0 = transparent), cropped: (array, its top-left on the title)."""
    import numpy as np
    img = np.zeros((240, 320), np.uint16); recs = []
    for k in range(5):
        s, pa, st, order = rd(rec + 8 * k, 4); x, y = struct.unpack('<2h', rd(rec + 8 * k + 4, 4))
        assert s == BOOT_SETS['logo'], 'unexpected title record'
        recs.append((order, k, st, pa, x, y))
    for order, k, st, pa, x, y in sorted(recs, reverse=True):
        if k == 4: st, pa = 4, 4
        ps, pal = _boot_frame(ch, BOOT_SETS['logo'], st)
        if len(ps) > 1: _boot_draw(ch, ps, pal + pa, img, x, y)
    ys, xs = np.nonzero(img)
    return img[ys.min():ys.max() + 1, xs.min():xs.max() + 1], (int(xs.min()), int(ys.min()))

@_memo
def boot_version_pics(jp=None):
    """VERSION's pictures: the title logo of each version (boot_logo, read from the user's discs: the US disc, and the JP
    disc when given, as the JP title file draws it) shrunk to the window's width with the integer Lanczos-3 filter, on black, padded to BOOT_LOGO_H rows
    (the same for both, whichever discs are given): [(BOOT_LOGO_H, size) 15-bit colors (bit 15 clear)]."""
    import numpy as np
    exe = open(os.path.join(PSX_FILES, 'SLUS_004.53'), 'rb').read()
    srcs = [(pac_chunks('psx', 'LABO'), lambda a, n: exe[0x800 + a - Psx.EXE_BASE:0x800 + a - Psx.EXE_BASE + n], BOOT_LOGO_RECS[0])]
    jpp = boot_jp_parts(jp)
    if jpp: srcs.append(({t: b for t, o, b in unpac_bytes(jp_labo_pac(jp)[0])}, jpp[1], BOOT_LOGO_RECS[1]))   # the JP title file's logo
    out = []
    for ch, rd, rec in srcs:
        lg, _ = boot_logo(ch, rd, rec); lg = lg.astype(np.int64)
        h, w = lg.shape; n = ENE_PIC['size']; nh = (h * n + w // 2) // w
        img = np.stack([lg & 31, lg >> 5 & 31, lg >> 10 & 31], -1) * 255 // 31     # transparent (0) = black
        Wx, Wy = _lanczos(w, n), _lanczos(h, nh); one = 1 << 14
        t = np.einsum('pj,ojc->opc', Wx, np.einsum('oi,ijc->ojc', Wy, img))
        v = np.clip((t + one * one // 2) // (one * one), 0, 255)
        c5 = (v * 31 + 127) // 255
        out.append((c5[..., 0] | c5[..., 1] << 5 | c5[..., 2] << 10).astype(np.int64))
    H = BOOT_LOGO_H; assert max(o.shape[0] for o in out) <= H, 'logo height'
    pad = []
    for o in out:
        a = np.zeros((H, o.shape[1]), np.int64); t_ = (H - o.shape[0]) // 2; a[t_:t_ + o.shape[0]] = o; pad.append(a)
    return pad

def _front_sets(ch):
    """{set: (frame-table offset in chunk 5, tile base, palette, [[tile, ...] per frame], [piece palette offsets])} of a
    front-end PAC's sprite sets (chunks 5-8), and the sorted frame-table offsets (with chunk 5's end)."""
    n = len(ch[6]) // 4; offs = sorted({struct.unpack_from('<I', ch[6], 4 * s_)[0] for s_ in range(n)} | {len(ch[5])})
    out = {}
    for s_ in range(n):
        ft = struct.unpack_from('<I', ch[6], 4 * s_)[0]; base = struct.unpack_from('<H', ch[7], 2 * s_)[0]
        if ft >= len(ch[5]): continue
        nf = struct.unpack_from('<2H', ch[5], ft)[1] // 4; fr, po = [], set()
        for f in range(nf):
            n_, off = struct.unpack_from('<2H', ch[5], ft + 4 * f)
            os_ = [ft + off + 4 * k for k in range(n_)]
            if os_ and os_[-1] + 4 > len(ch[5]): break
            fr.append([(ch[5][o] | (ch[5][o + 1] & 3) << 8) + base for o in os_]); po |= {ch[5][o + 1] >> 3 & 7 for o in os_}
        out[s_] = (ft, base, ch[8][s_], fr, po)
    return out, offs

@_memo
def jp_labo_pac(jp):
    """The title file for the Japanese version (README item 15): the US LABO.PAC with the JP disc's title logo, i.e. the
    JP sprite set BOOT_SETS['logo'] (its frame table and pieces appended to chunk 5, chunk 6 repointed; frame 0, the
    subtitle, in English: jp_sub_block), the JP logo's
    tiles in chunk 0x102 and the logo palettes that differ (chunk 9; record 4's first frame on the JP palettes moved
    up by one, see below) and the JP small logo of jp_logo_chunks (chunks 0x101, 0x14); everything else (menus, fonts, the
    lab) the US disc's. Checked: no other US sprite set uses a replaced tile or palette. Returns (PAC bytes, info)."""
    import numpy as np
    us = pac_chunks('psx', 'LABO'); jc, rdj = boot_jp_parts(jp)
    exe = open(os.path.join(PSX_FILES, 'SLUS_004.53'), 'rb').read()
    rdu = lambda a, n: exe[0x800 + a - Psx.EXE_BASE:0x800 + a - Psx.EXE_BASE + n]
    ru = [rdu(BOOT_LOGO_RECS[0] + 8 * k, 8) for k in range(5)]; rj = [rdj(BOOT_LOGO_RECS[1] + 8 * k, 8) for k in range(5)]
    assert ru[:4] == rj[:4] and ru[4][0] == rj[4][0] and ru[4][2:] == rj[4][2:], 'title records differ beyond record 4\'s palette add'
    S = BOOT_SETS['logo']; U, _ = _front_sets(us); J, joffs = _front_sets(jc)
    ft, base, pal, fr, po = J[S]
    assert (base, pal) == U[S][1:3] and len(fr) == len(U[S][3]), 'logo set'
    blk = jc[5][ft:min(o for o in joffs if o > ft)]
    c5 = us[5] + bytes(-len(us[5]) % 4); c6 = bytearray(us[6]); struct.pack_into('<I', c6, 4 * S, len(c5))
    tiles = sorted({t for f in fr for t in f}); P = 0x102; t0 = 8 * 256      # chunk 0x102 = VRAM pages 8-12
    others = {t for s_, v in U.items() if s_ != S for f in v[3] for t in f}
    assert all(t0 <= t < t0 + len(us[P]) // 128 for t in tiles) and not set(tiles) & others, 'logo tiles'
    c102 = bytearray(us[P])
    for t in tiles: c102[128 * (t - t0):128 * (t - t0) + 128] = jc[P][128 * (t - t0):128 * (t - t0) + 128]
    sub, nsub = jp_sub_block(blk, base, c102, jp_sub_slots(us, jc, others, fr), np.frombuffer(jc[9], '<u2').reshape(-1, 16)[pal])
    c5 += sub                                                            # frame 0 = the English subtitle
    # Record 4: the US title code lowers its palette add by one when the logo is complete (0x80134C08 / 0x80134C98:
    # 5 -> 4, the stripe); the JP code has no such step (its add stays 4). The record stays the US one, so the stripe
    # ends on the JP palette; record 4's first frame (the step in the record) is drawn with the US add and gets the JP
    # disc's palettes moved up by the difference.
    adds = (ru[4][1], rj[4][1]); assert adds[0] - 1 == adds[1], 'title record 4 palette add'
    p9u = np.frombuffer(us[9], '<u2').reshape(-1, 16); p9j = np.frombuffer(jc[9], '<u2').reshape(-1, 16)
    def offs(f): n_, off = struct.unpack_from('<2H', jc[5], ft + 4 * f); return {jc[5][ft + off + 4 * k + 1] >> 3 & 7 for k in range(n_)}
    want = {pal + o: pal + o for o in po}                                  # records 0-3 (add 0)
    want.update({pal + adds[1] + o: pal + adds[1] + o for o in offs(4)})   # record 4 after the step (as drawn on the JP disc)
    for o in offs(ru[4][2]): assert want.setdefault(pal + adds[0] + o, pal + adds[1] + o) == pal + adds[1] + o, 'logo palette clash'
    chg = sorted(d_ for d_, s_ in want.items() if (p9u[d_] != p9j[s_]).any())
    used = {v[2] + o for s_, v in U.items() if s_ != S for o in range(8)}
    assert not set(chg) & used, 'logo palettes'
    c9 = bytearray(us[9])
    for d_ in chg: c9[32 * d_:32 * d_ + 32] = jc[9][32 * want[d_]:32 * want[d_] + 32]
    # chunk 0x101 = COMNCHAR.PAC's on both discs; the title uploads it, so it carries the JP small logo too (the
    # attract demos draw it from there, jp_logo_chunks)
    assert jc[0x101] == {t: b for t, o, b in unpac_bytes(RawTrack(jp).file('STDATA/COMNCHAR.PAC'))}[0x101], 'LABO / COMNCHAR chunk 0x101'
    lg = jp_logo_chunks(jp)[0]
    new = {5: c5, 6: bytes(c6), P: bytes(c102), 9: bytes(c9), 0x101: lg[0x101], 0x14: lg[0x14], 0x12: jpn_text(us[0x12], 'LABO'),
           0x103: jpn_sign(us[0x103])}
    ents = [(t, new.get(t, b)) for t, b in pac_entries(os.path.join(PSX_FILES, 'STDATA', 'LABO.PAC'))]
    return pac_build(ents), dict(us_add=adds[0], jp_add=adds[1], tiles=len(tiles), pals=chg, set_bytes=len(sub), sub_tiles=nsub)

# The JP title logo's subtitle in English: with JAPANESE the title shows ROCKMAN 8 with METAL HEROES under it in place of
# the katakana line (title record 3 = frame 0 of the logo set). JP_SUB_PIC is our own artwork for this tool, stored as
# pixels: the letters set in DejaVu Sans Condensed Bold Oblique (the bundle's licenses folder has the DejaVu license),
# 17 px tall, squeezed to 0.63 of their width, leaning exactly 1 px per 5 rows, word space 3.2 px, edges shaded from the
# outlines by coverage, then outlined and shadowed in the subtitle's own palette (palette indices, checked against its
# colors at build time): white fill, three grays at the edges, an outline, one shadow block 2 px down-right (dark in
# the upper rows, light below). Letters 113 x 17 px at screen (85, 86): as far below
# ROCKMAN as the katakana (7 px at the closest point) and clear of the 8.
JP_SUB = dict(x=-76, y=13)              # the picture's top-left relative to the title record (screen x 84, y 85)
JP_SUB_INK = dict(fill=1, bottom=2, left=3, edge=5, outline=10, shadow1=7, shadow2=6)   # palette indices of the logo
                                        # palette: white, three grays from light to dark (the edges by coverage),
                                        # outline, shadow (shadow1: its upper rows, shadow2: the rows below)
JP_SUB_KEY = {'.': None, '1': 'fill', '2': 'bottom', '3': 'left', '5': 'edge', '#': 'outline', '7': 'shadow1', '6': 'shadow2'}
JP_SUB_PIC = (                          # one string per row; characters as JP_SUB_KEY ('.' = transparent)
    '...#####..#########################.######..#####.......####..#####################.....#######..#########.########..',
    '...#211##.#5112##2111112#111111112#7#3115#7.#212#7.....##11#7.#115##1111115##11112##..###21115#7.#1111112###211115#7.',
    '...#1115###1113##1111113#111111113###1115#77#113#77....#511#7##11##5111111##5111111##.#5111111##7#1111113##2111113#77',
    '..##1115##51115##11111155111111115##51115#77#115#77....#311#7#511##3111111##31111115###11111113###1111115#51111115#77',
    '..#51115##2111##5115555##55311555###21113#7##11##77....#212#7#312##2125555##212#5115##3115##111##5115555##212###2##77',
    '..#31115##1111##311########311######11113#7#511#777....#113#7#213##113######113##115##113###211##312######11##7###777',
    '..#21213#21212##212####777#212#777#312213#7#312#777....#115###115##115######115##11##511##7#311##213####7#11###777777',
    '..#11513#12213##112333#777#113#77##115213#7#213#77....##11333311###113333##511##511##212#77#311##112333#7#1113##.777.',
    '.##11#13315115##111111#77##115#77#511#213#7#115#77....#511111111##5111111##31153113##113#77#311##111111#7#11111##....',
    '.#511#1211#11##5111111#77#511##77#213#213###11##77....#311111111##3111112##2111112###115#77#212#5111111#7#211111#7...',
    '.#312#1115#11##3112222#77#311#77##11##313##511#777....#211222112##2112225##111111###511##77#113#3112223#7##21111##7..',
    '.#213#111#511##212#####66#212#66#311##213##312#666....#115###113##115######1123113##511#66##115#213#####66###2115#6..',
    '.#115#213#312##113#666666#113#6##11111113##213#66....##11##6#115##11##666##11##212##311#66#311##115#66666666##11##66.',
    '##11##21##213##115#666666#115#6#511111112##115#66....#511#6##11##511#6666#511##312##511####113##11##666####6##11#666.',
    '#511##33##115##115#####.##11##6#211111112##113#####..#312#6#511##311######312##311##5113##211##5115#####32###211#666.',
    '#312######11##51111115#6#511#6##115###312#51111115#6.#212#6#312##2111111##213##511###11111113##3111111##21121113#66..',
    '#213#666#511##3111111##6#312#6#311##6#312#3111111##66#115#6#213##1111112##115##511#6#3111112###2111111##1111112##66..',
    '#115#666#312##2111111#66#213#6#113#66#312#2111111#666#11##6#115##1111113##11####11#6##21112##6#1111112##511112##666..',
    '#####66.##############66#####6#####66#############666####66##################66####66#######66#################6666..',
    '.666666..666666666666666.666666666666.66666666666666..6666666666666666666666666666666.6666666666666666666666666666...',
    '..66666...66666666666666..66666.66666..6666666666666...6666..666666666666666666..6666..6666666..66666666666666666....',
)

def jp_sub_picture():
    """The English subtitle as palette indices (numpy array, 0 = transparent), from JP_SUB_PIC."""
    import numpy as np
    assert len({len(r) for r in JP_SUB_PIC}) == 1, 'subtitle rows'
    ix = {c: (JP_SUB_INK[k] if k else 0) for c, k in JP_SUB_KEY.items()}
    return np.array([[ix[c] for c in r] for r in JP_SUB_PIC], np.uint8)

def jp_sub_slots(us, jc, others, logo):
    """Tile numbers for the English subtitle: the katakana subtitle's own tiles (frame 0 of the logo set, used by no
    other frame), then the last tiles of their VRAM page that are blank on both discs and used by no sprite set. Not the
    page's last column or row of tiles: the game draws a sprite tile there without its last pixel column (row)."""
    old = sorted(set(logo[0])); P, t0 = 0x102, 8 * 256
    assert not set(old) & {t for f in logo[1:] for t in f} and len({t // 256 for t in old}) == 1, 'subtitle tiles'
    used = set(others) | {t for f in logo for t in f}; pg = old[0] // 256
    free = [t for t in range(pg * 256 + 255, pg * 256 - 1, -1) if t not in used
            and not any(psx_tile(us[P], t - t0)) and not any(psx_tile(jc[P], t - t0))]
    return [t for t in old + free if t & 15 != 15 and t >> 4 & 15 != 15]

def jp_sub_block(blk, base, c102, slots, pal):
    """The logo set's frame block (`blk`: its frame table, then the pieces) with frame 0 = the English subtitle: its
    pieces first (right after the table, as the frame count is read from frame 0's offset), the other frames' pieces
    after them unchanged; the subtitle's tiles are written into chunk 0x102 (`c102`, a bytearray) at `slots`.
    `pal` = the logo palette's 16 colors (15-bit), checked against JP_SUB_INK."""
    import numpy as np
    I = JP_SUB_INK; lum = lambda v: (v & 31) * 3 + (v >> 5 & 31) * 6 + (v >> 10 & 31)
    ink = [int(pal[i]) for i in range(16)]
    assert all(ink[i] for i in I.values()) and lum(ink[I['fill']]) == max(lum(v) for v in ink), 'subtitle fill color'
    assert lum(ink[I['outline']]) < min(lum(ink[I['shadow1']]), lum(ink[I['shadow2']]), lum(ink[I['left']]), lum(ink[I['bottom']]), lum(ink[I['edge']])), 'subtitle outline color'
    assert lum(ink[I['fill']]) > lum(ink[I['bottom']]) > lum(ink[I['left']]) > lum(ink[I['edge']]), 'subtitle grays'
    pic = jp_sub_picture(); h, w = pic.shape; pieces = []; k = 0
    for r in range(0, h, 16):
        for c in range(0, w, 16):
            cell = np.zeros((16, 16), np.uint8); part = pic[r:r + 16, c:c + 16]; cell[:part.shape[0], :part.shape[1]] = part
            if not cell.any(): continue
            t = slots[k]; k += 1; tl = t - base; x, y = JP_SUB['x'] + c, JP_SUB['y'] + r
            assert 0 <= tl < 1024 and -128 <= x < 128 and -128 <= y < 128, 'subtitle piece'
            px = [int(v) for v in cell.ravel()]
            psx_put_tile(c102, t - 8 * 256, bytes(px[i] | px[i + 1] << 4 for i in range(0, 256, 2)))
            pieces.append(struct.pack('<2Bbb', tl & 0xFF, tl >> 8, x, y))
    nf = struct.unpack_from('<2H', blk, 0)[1] // 4
    ents = [struct.unpack_from('<2H', blk, 4 * f) for f in range(nf)]
    data = bytearray(b''.join(pieces)); tab = [(len(pieces), 4 * nf)]
    for n_, off in ents[1:]: tab.append((n_, 4 * nf + len(data))); data += blk[off:off + 4 * n_]
    return b''.join(struct.pack('<2H', *e) for e in tab) + bytes(data), k

JP_LOGO_PACS = ('PDEMO00', 'PDEMO01', 'PDEMO02', 'PDEMO03', 'PDEMO04', 'GETDEMO')   # + every STAGE*.PAC: the small logo
JP_LOGO_FILES = ('LABO', 'COMNCHAR', 'GETDEMO')   # carry the common set's frames (0x13) and palettes (0x14); switched

# ---- README items 14-16, step 2: the Japanese voices. With JAPANESE every music file-table entry, the common sound
# bank and the music bank's sound-memory address follow the JP disc: a second, complete set of the 70 PSX music files
# (the JP disc's where it differs, else the build's US file) and of the converted Saturn banks (rebuilt with the JP
# stage sounds where their PSX bank differs), each back to back as item 11's tables need, then the JP PCOMMON. The boot
# screen copies the JP set's tables over item 11's (boot_jmus), switches PCOMMON's entry (the last boot_labo row),
# moves the music bank up (boot_jspu: PCOMMON's JP body is larger) and reloads PCOMMON, as the sound init loads it.
# ---- README items 14-16, step 3: the movies. With JAPANESE the opening film is the JP disc's own (a different film,
# ROCK8_0) and the four story movies (ROCK8_1-4) are the JP copies (method D: the same video, the JP voices), each
# placed whole from the user's JP disc as raw sectors (the video's Form-1 and the audio's Form-2 sectors byte for byte,
# only the header address new). Five more boot_labo rows switch their file-table entries; a last row switches the
# movie table's first two rows (the opening's stop frame is the JP film's).
PSX_MOVIE_FIRST, PSX_MOVIE_N = 3, 5             # file-table entries of ROCK8_0-4 (= the movie table's rows)
JP_MOVIE_TABLE = 0x80137904                     # JP EXE: the movie table (ROCKBC.STR's row after ROCK8_3's)
# ---- README items 14-16, step 4: the ending. With JAPANESE the ending song is the JP disc's: its two CD-audio tracks
# BNW.DA and STAFROLL.DA (the JP code plays them as one piece: from file #139 to the end of #140) follow END1.DA as
# tracks 3 and 4 (the release copies them from the user's JP disc); a boot_labo row points END1.DA's entry 138 at
# track 3 with a size reaching the end of track 4 (the US code's end position = LBA + size / 2352 - 75). The credits
# follow the JP disc: ENDING.PAC's voice-cast pages (a JP copy of the file, switched by its file-table entry) and the
# page timing of the credits' page state (the JP disc's page constants in a copy of the US state function inside
# DEMO.BIN, the credits' overlay; a row switches the state table's entry). The text follows the JP Saturn disc: its
# corrected lines (every frame of the set that differs from the JP PSX's, the same pieces after a 32-bit swap) and
# its page grouping and line positions (2NDREAD.PRG holds the same tables, without the JP PSX's padding).
JP_FILETAB = 0x80136F84                         # JP EXE: the file table (ROCKBC.STR inserted as #8)
JP_BNW_FILE = 139                               # JP file table: BNW.DA (CD track 2); #140 = STAFROLL.DA (track 3)
PSX_CRED_STATES, JP_CRED_STATES = 0x8015090C, 0x8014FD7C   # the credits' state tables (dispatcher US 0x80121CD4)
PSX_CRED_PAGES = 3                              # the state of the page sequence (US 0x801221B8, then state 4)
PSX_CRED_FN, PSX_CRED_END = 0x801221B8, 0x8012236C   # its code (checked against the table at build time)
JP_CRED_FW = (PSX_CRED_END - PSX_CRED_FN) // 4
PSX_CDRAW_FN, PSX_CDRAW_END = 0x801DB88C, 0x801DBA60   # DEMO.BIN: the page drawer the page state calls (its page and
                                                # line-position tables differ on the JP disc: one more page, the
                                                # theme-song page, and four names on each voice-cast page)
JP_CDRAW_W = (PSX_CDRAW_END - PSX_CDRAW_FN) // 4
JP_CTAB_W = 45                                  # the JP drawer's tables (pages, then each frame's line position)
JP_CRED_W = JP_CRED_FW + JP_CDRAW_W + JP_CTAB_W  # jp_cred: the page state, the drawer, its tables
JP_CTAB_FP = 'd38c730eb72e'
JP_CDRAW_FP = 'c4231dedccc1'                    # the JP drawer's constants (position, word)
JP_CRED_FP = 'bfcea1c6aceb'                     # the JP disc's page constants (position, word) in that function
JP_CAST_FRAMES = range(0x3E, 0x47)              # ENDING.PAC chunk 5 (sets 0xA3-0xA6): the voice cast's pages
JP_CAST_FP = '5c1ffe9173d4'
JP_SAT_CRED_FP = 'fbfa0e724ff8'                         # the JP Saturn's credit lines that differ from the JP PSX's
JP_SAT_CTAB_FP = '6d7fa143ebea'                         # the JP Saturn's page and line-position bytes that differ
JP_END_ROWS = 3                                 # boot_labo rows: ENDING.PAC, END1.DA's entry, the page state
# Step 5: the pause menu's weapon names. Every stage PAC's name sprites (sets 0x0D-0x11) hold ROCK BUSTER and ROCK BALL
# (the frames the JP disc shows) as well as the US disc's MEGA BUSTER / MEGA BALL; four animation steps of the EXE pick
# the US ones (normal and highlighted). With JAPANESE the boot screen's rows point them at the ROCK frames, the JP EXE's.
JPN_PAUSE_STEPS = (0x80141D68, 0x80141D70, 0x80141D7C, 0x80141D84)   # US EXE: the MEGA BUSTER / MEGA BALL steps
JPN_PAUSE_JP = (0x80141940, 0x80141948, 0x801419A4, 0x801419AC)       # JP EXE: the same steps (ROCK BUSTER / ROCK BALL)
JPN_PAUSE_SET = 0x10                                                   # the name sprites' set (0x0D-0x11 share the frames)
JP_NAME_ROWS = len(JPN_PAUSE_STEPS)
JP_SWITCH_N = len(JP_LOGO_FILES) + 1 + PSX_MOVIE_N + 1 + JP_END_ROWS + JP_NAME_ROWS   # boot_labo rows: the JP-logo files, PCOMMON.PAC, the movies, the movie table, the ending, the pause names
JP_MUS_N = MUS_SATSEC + MUS_N - MUS_PSXBASE     # bytes of item 11's tables a JP set replaces: first LBAs, sectors
assert JP_MUS_N % 4 == 0
PSX_STREAM, PSX_VAB_CLOSE, PSX_STREAM_DEST = 0x800FB9C0, 0x800C699C, 0x8016D294   # stream a PAC; SsVabClose; its dest table
PSX_SND_INIT_PCOMMON = 0x800FD170               # sound init: jal PSX_STREAM; ori a0, zero, <PCOMMON's file number>
M8K_TITLE_VOICE = 0x800FEF6C   # US title: ori v0, zero, <count>; bne v1, v0, +3; nop; jal sound_centered; ori a0, zero, <sound>
JP_TITLE_VOICE2 = 0x800FEFBC   # JP EXE: the same five words for its second line (after the first, on the same counter)

def _title_voice_pair(w, snd):
    """(count, sound) of a title-voice block (M8K_TITLE_VOICE's five words; snd = the sound call's target)."""
    assert w[0] >> 16 == 0x3402 and w[1] >> 16 == 0x1462 and w[1] & 0xFFFF == 3 and w[2] == 0, 'title voice block'
    assert w[3] == 3 << 26 | (snd >> 2) & 0x3FFFFFF and w[4] >> 16 == 0x3404, 'title voice call'
    return w[0] & 0xFFFF, w[4] & 0xFFFF

def title_voice_words(disc, jp=None):
    """title_voice_w: the US title's (count, sound) and, with the JP disc, its title's second line's (from its EXE)."""
    out = list(_title_voice_pair(disc.exe_words(M8K_TITLE_VOICE, 5), 0x800FD100))
    if jp:
        d = RawTrack(jp); exe = d.file('SLPS_006.30'); t0 = struct.unpack_from('<I', exe, 0x18)[0]
        w = struct.unpack_from('<5I', exe, 0x800 + JP_TITLE_VOICE2 - t0)
        w0 = struct.unpack_from('<5I', exe, 0x800 + JP_TITLE_VOICE2 - 0x1C - t0)   # its first line: the US one
        snd = (w[3] & 0x3FFFFFF) << 2 | t0 & 0xF0000000
        assert _title_voice_pair(w0, snd) == tuple(out), 'JP title: first line'
        out += list(_title_voice_pair(w, snd))
    else: out += [0, 0]
    return out

JP_FIT_STEP = 192                               # voice resampling steps per octave (1/16 semitone = 8 tone shift units)

def _psx_exe_reader():
    exe = open(os.path.join(PSX_FILES, 'SLUS_004.53'), 'rb').read()
    return lambda a, n: exe[0x800 + a - Psx.EXE_BASE:0x800 + a - Psx.EXE_BASE + n]

def psx_rec0_id():
    """Load record 0's VAB-id word (where the common bank's VAB id is kept), read from the US EXE."""
    r = struct.unpack('<8I', _psx_exe_reader()(PSX_BGM_LOAD_RECS, 32))
    assert r[0] == 0 and r[4] == 1, 'unexpected music load records'
    return r[1]

def psx_pcommon_file():
    """PCOMMON.PAC's file-table number (the one file the sound init streams before the first music file)."""
    rd = _psx_exe_reader(); size = os.path.getsize(os.path.join(PSX_FILES, 'SOUND', 'PCOMMON.PAC'))
    li = [i for i in range(PSX_FILE_COUNT) if struct.unpack('<3I', rd(PSX_FILETAB + 12 * i, 12))[1] == size]
    assert len(li) == 1, 'PCOMMON file entry'
    jal, ori = struct.unpack('<2I', rd(PSX_SND_INIT_PCOMMON, 8))
    assert jal == 3 << 26 | (PSX_STREAM >> 2) & 0x3FFFFFF and ori == 0x0D << 26 | 4 << 16 | li[0], 'sound init'
    return li[0]

@_memo
def jp_sound(jp):
    """The JP PSX disc's sound files: ([PBGM00 .. PBGM45 PAC bytes], PCOMMON PAC bytes). Same SEQs and sound-ID
    tables as the US files (asserted); only the VAB headers and bodies differ."""
    d = RawTrack(jp); out = []
    for n in range(MUS_N):
        b = d.file(f'SOUND/PBGM{n:02X}.PAC'); u = open(os.path.join(PSX_FILES, 'SOUND', f'PBGM{n:02X}.PAC'), 'rb').read()
        cj, cu = ({t: c for t, o, c in unpac_bytes(x)} for x in (b, u))
        assert sorted(cj) == sorted(cu) and all(cj[t] == cu[t] for t in cu if t not in (4, 0x201)), f'JP PBGM{n:02X}'
        assert len(b) % 2048 == 0 and len(b) // 2048 < 256
        out.append(b)
    pc = d.file('SOUND/PCOMMON.PAC')
    cj = {t: c for t, o, c in unpac_bytes(pc)}; cu = {t: c for t, o, c in unpac_bytes(open(os.path.join(PSX_FILES, 'SOUND', 'PCOMMON.PAC'), 'rb').read())}
    assert sorted(cj) == sorted(cu) and len(cj[3]) == len(cu[3]) and all(cj[t] == cu[t] for t in cu if t not in (3, 0x200)), 'JP PCOMMON'
    return out, pc

def jp_sat_music_banks(jp, saturn_music):
    """{music: bank} of the JP set's Saturn banks: every bank of saturn_music and music 5 (the Tengu Man bank), built
    with the JP disc's stage sounds where its PSX bank PBGMnn differs from the US one (the same bank otherwise)."""
    jf, _ = jp_sound(jp); names = sat_music_numbers(); out = {}
    for m in sorted(set(saturn_music) | {PSX_TENGU_MUSIC}):
        us = m8t_tengu_bank()[0] if m == PSX_TENGU_MUSIC else saturn_music[m]
        if jf[m] == open(os.path.join(PSX_FILES, 'SOUND', f'PBGM{m:02X}.PAC'), 'rb').read(): out[m] = us; continue
        name = 'ST03A.PAC' if m == PSX_TENGU_MUSIC else names[m]
        out[m] = jp_fit_bank(jp, name, {t: c for t, o, c in unpac_bytes(jf[m])}, psx_pbgm(m))
    return out

def _vag_oneshot_pcm(vb):
    """16-bit samples of a one-shot VAG in Capcom's layout (a zero block, data blocks up to the one flagged end, then
    the silent block): the data blocks only."""
    ends = [i for i in range(16, len(vb) - 15, 16) if vb[i + 1] & 1]
    assert ends and not any(vb[i + 1] & 2 for i in range(16, ends[0] + 1, 16)), 'not a one-shot VAG'
    out = []; _vag_dec(vb[:ends[0] + 16], 16, 0, 0, out)
    return out

def _resample_down(pcm, f):
    """pcm at f times its rate (f < 1): windowed-sinc low-pass at the new Nyquist (Kaiser window, 32 taps per side)."""
    import numpy as np
    x = np.asarray(pcm, float); W = 32; m = int(len(x) * f)
    t = np.arange(m) / f; k0 = np.floor(t).astype(int)
    k = k0[:, None] + np.arange(-W + 1, W + 1)[None, :]; d = t[:, None] - k
    h = f * np.sinc(f * d) * np.kaiser(2 * W + 1, 8.0)[np.clip(np.round(d + W).astype(int), 0, 2 * W)]
    y = (np.where((k >= 0) & (k < len(x)), x[np.clip(k, 0, len(x) - 1)], 0.0) * h).sum(axis=1)
    return [int(v) for v in np.clip(np.round(y), -32768, 32767)]

def jp_fit_bank(jp, name, sfx, us):
    """A JP Saturn bank (build_music_bank with the JP stage sounds `sfx`, us = the US PSX bank's chunks) that fits the
    music sound memory left after the JP common bank: if it does not, the JP voice samples (the VAGs that differ from
    the US bank's) are resampled to a lower rate, j / JP_FIT_STEP octave at a time, the smallest j that fits, and their
    tones keep their pitch (center / shift raised by the same amount). The music is unchanged."""
    import math
    room = jp_music_spu(jp)[1]
    body = lambda b: len({t: c for t, o, c in unpac_bytes(b)}[0x201])
    b = build_music_bank(name, psx_sfx=True, sfx_pac=sfx)[0]
    if body(b) <= room: return b
    vj, vu = vab_split(sfx[4], sfx[0x201]), vab_split(us[4], us[0x201])
    assert len(vj['vags']) == len(vu['vags'])
    diff = [i for i in range(len(vj['vags'])) if vj['vags'][i] != vu['vags'][i]]
    pcm = {i: _vag_oneshot_pcm(vj['vags'][i]) for i in diff}
    j = max(1, math.ceil(-JP_FIT_STEP * math.log2(1 - (body(b) - room) / sum(len(vj['vags'][i]) for i in diff))))
    while True:
        assert j <= JP_FIT_STEP // 4, (name, 'JP voices would lose more than a quarter octave')
        f = 2 ** (-j / JP_FIT_STEP); v = vab_split(sfx[4], sfx[0x201])
        for i in diff: v['vags'][i] = vag_encode(_resample_down(pcm[i], f))
        for p in range(len(v['tones'])):
            for tn in v['tones'][p]:
                if any(tn) and struct.unpack('<h', tn[22:24])[0] - 1 in diff:
                    tn[4], tn[5] = _center_shift(tn[4] - tn[5] / 128 + j * 12 / JP_FIT_STEP)   # whole 1/128 steps: exact
        hdr, bd = vab_join(v)
        b = build_music_bank(name, psx_sfx=True, sfx_pac={**sfx, 4: hdr, 0x201: bd})[0]
        if body(b) <= room: return b
        j += 1

class RawSatTrack(RawTrack):
    """A raw MODE1/2352 Saturn track read from its file on demand (the JP Saturn disc)."""
    UD = 16

JP_SAT_LINE_BANKS = ('WOOD1.PAC', 'WOOD2.PAC', 'CUT1.PAC', 'CUT2.PAC')   # Saturn banks with voice lines of their own

def _ton_voice0(t):
    """Raw voice-0 layers (0x20 bytes each) of a Saturn TON chunk."""
    v = struct.unpack('>H', t[8:10])[0]
    return [t[v + 4 + 0x20 * l:v + 4 + 0x20 * (l + 1)] for l in range(t[v + 2] + 1)]

@_memo
def jp_sat_lines(jp_sat):
    """{bank: {note: signed 8-bit sample tuple, or None}} of Wood Man's / Cut Man's voice lines with JAPANESE: every
    note the US Saturn mutes (its Japanese line, None = the US sample) and every note whose sample differs on the JP
    Saturn disc (`jp_sat` = its Track 1; the US Saturn's English recordings: the JP disc's Japanese ones). Asserted:
    the JP layers differ from the US ones only in sample address, length and level."""
    assert jp_sat, 'the JP Saturn disc'
    d = RawSatTrack(jp_sat); out = {}
    for name in JP_SAT_LINE_BANKS:
        tu = sat_bank_chunks(name)[1]; lu = _ton_voice0(tu); lines = {}
        tj = {t: c for t, o, c in unpac_bytes(d.file(name))}[0x203]
        lj = _ton_voice0(tj)
        assert len(lj) == len(lu), name
        for a, b in zip(lu, lj):
            La, Lb = ton_layer(a), ton_layer(b); k = La['lo']
            assert a[:2] == b[:2] and a[10:24] == b[10:24] and a[25:] == b[25:] and a[24] & 31 == b[24] & 31 and La['pcm8'], (name, k)
            sa, sb = tu[La['sa']:La['sa'] + La['lea']], tj[Lb['sa']:Lb['sa'] + Lb['lea']]
            if sb != sa: assert Lb['disdl'], (name, k); lines[k] = tuple(x - 256 if x > 127 else x for x in sb)
            elif La['disdl'] == 0: lines[k] = None
        out[name] = lines
    return out

def jp_cw_banks(jp, jp_sat):
    """Music 0x46-0x49 with JAPANESE (as build_image builds the US ones; jp_sat_lines): {'p46', 's46', 'p48', 's48'
    (the appear jingles, PSX / Saturn music), 'p47', 'p49' (the boss themes): bank bytes}. A theme over the music
    sound memory left after the JP common bank keeps its Japanese lines at the Saturn's rate instead of the tune's x2."""
    jl = jp_sat_lines(jp_sat); out = {}; room = jp_music_spu(jp)[1]
    for w, a, b in (('WOOD', '46', '47'), ('CUT', '48', '49')):
        assert all(v is None for v in jl[w + '1.PAC'].values()), 'appear jingle: the same samples on both discs'
        out['p' + a] = build_boss_intro_bank(w + '1.PAC', unmute=tuple(sorted(jl[w + '1.PAC'])))[0]
        out['s' + a] = build_appear_bank(w + '1.PAC', out['p' + a])[0]
        out['p' + b] = build_music_bank(w + '2.PAC', jp_lines=jl[w + '2.PAC'])[0]
        if len({t: c for t, o, c in unpac_bytes(out['p' + b])}[0x201]) > room:   # over: the Japanese lines at the Saturn's
            out['p' + b] = build_music_bank(w + '2.PAC', jp_lines=jl[w + '2.PAC'], jp_native=True)[0]   # own rate (not x2)
    return out
JP_CW_ORDER = ('p46', 's46', 'p48', 's48', 'p47', 'p49')   # the overlays' entries after the US pairs (bgm_sel)
JP_CW_BONUS = ('p46', 'p47', 'p48', 'p49')                # Bonus Mode's entries for music 0x46-0x49 with JAPANESE (bonus_main)

def jp_music_spu(jp):
    """(SPU address, room) of the music bank after the JP common bank (patch_music_spu_low's rule)."""
    rd = _psx_exe_reader(); r0 = struct.unpack('<4I', rd(PSX_BGM_LOAD_RECS, 16))
    body = len({t: c for t, o, c in unpac_bytes(jp_sound(jp)[1])}[0x200])
    cu = {t: c for t, o, c in unpac_bytes(open(os.path.join(PSX_FILES, 'SOUND', 'PCOMMON.PAC'), 'rb').read())}
    top = r0[3] + -(-len(cu[0x200]) // SPU_DMA_BLOCK) * SPU_DMA_BLOCK + SPU_MUSIC_BODY_MAX_LOW
    new = r0[3] + -(-body // SPU_DMA_BLOCK) * SPU_DMA_BLOCK
    return new, top - new

def jp_sound_sectors(jp, sat_jp):
    """Sectors the JP sound set takes on the disc."""
    jf, pc = jp_sound(jp)
    return sum(sectors(len(b)) for b in jf) + sectors(len(pc)) + sum(sectors(len(b)) for b in sat_jp.values())

def patch_jp_sound(disc, lba, jp, sat_jp, m8k, us_banks, cw):
    """Place the JP sound set at `lba` (the 70 music files back to back, PCOMMON, the Saturn banks back to back: Tengu
    Man's first, then by music number) and write the boot screen's JP data into DEMO.BIN (m8k = patch_m8_ticker's
    info): PCOMMON's switch row, the JP tables, the JP music-bank SPU address. us_banks: every US music bank the game
    can still load with JAPANESE (the sound test's), checked against the smaller room too. cw = jp_cw_banks, placed
    last (the stage overlays' JP entries point at them: build_image)."""
    jf, pc = jp_sound(jp); spu, room = jp_music_spu(jp)
    files = []
    for n in range(MUS_N):
        e = disc.file_entry(0x17 + n)
        us = open(os.path.join(PSX_FILES, 'SOUND', f'PBGM{n:02X}.PAC'), 'rb').read()
        files.append(jf[n] if jf[n] != us else disc.read(e[0], e[1]))    # identical on both discs: the build's file
    big = [(hex(m), len(c)) for m, b in list(enumerate(files)) + list(sat_jp.items()) + list(enumerate(us_banks)) + list(cw.items())
           for c in [{t: x for t, o, x in unpac_bytes(b)}[0x201]] if len(c) > room]
    assert not big, ('music banks over the JP sound memory', room, big)
    out = dict(jp_snd_lba=lba, jp_spu=spu, jp_room=room); l_ = lba
    for b in files: l_ += place_file(disc, l_, b)
    pcl = l_; l_ += place_file(disc, l_, pc)
    satl = l_
    for m in [PSX_TENGU_MUSIC] + sorted(m for m in sat_jp if m != PSX_TENGU_MUSIC): l_ += place_file(disc, l_, sat_jp[m])
    out['jp_cw'] = {}
    for k in JP_CW_ORDER: out['jp_cw'][k] = (l_, len(cw[k])); l_ += place_file(disc, l_, cw[k])
    tab = bytearray(JP_MUS_N)
    struct.pack_into('<2I', tab, 0, lba, satl)
    for n, b in enumerate(files): tab[MUS_PSXSEC - MUS_PSXBASE + n] = sectors(len(b))
    for m, b in sat_jp.items(): tab[MUS_SATSEC - MUS_PSXBASE + m] = sectors(len(b))
    assert satl > lba                                    # bgm_sel: a Saturn bank's LBA >= the first Saturn LBA > any PSX file's
    ent = PSX_FILETAB + 12 * psx_pcommon_file(); e = disc.exe_words(ent, 2)
    assert tuple(e) == disc.iso_record('SOUND/PCOMMON.PAC')[2:]
    d0 = disc.file_entry(PSX_DEMO_FILE)[0]
    disc.write(d0, m8k['jsw_row'], struct.pack('<5I', ent, e[0], e[1], pcl, len(pc)))
    disc.write(d0, m8k['jmus_at'], bytes(tab)); disc.write(d0, m8k['jspu_at'], struct.pack('<I', spu))
    out.update(jp_pcommon=(pcl, len(pc)), jp_sat_lba=satl, jp_snd_sectors=l_ - lba, jp_mus=bytes(tab))
    return out

def jp_movie_list(jp):
    """[(file-table entry, JP extent, sectors)] of the JP disc's ROCK8_0-4 (`jp` = its Track 1)."""
    d = RawTrack(jp); out = []
    for n in range(PSX_MOVIE_N):
        rl, ro, ext, size = d.iso_record(f'MOVIE/ROCK8_{n}.STR'); assert size % 2048 == 0
        out.append((PSX_MOVIE_FIRST + n, ext, size // 2048))
    return out

def jp_movie_sectors(jp):
    """Sectors the JP movies take on the disc."""
    return sum(n for _, _, n in jp_movie_list(jp))

def jp_movie_raw(jp, ext, n):
    """n raw 2352-byte sectors of the JP Track 1 from `ext`."""
    with open(jp, 'rb') as f: f.seek(ext * 2352); b = f.read(n * 2352)
    assert len(b) == n * 2352; return b

def place_raw(disc, lba, raw):
    """Copy raw sectors (Form 1 or Form 2) into the empty free sectors at `lba`: bytes 16-2351 (subheader, data,
    EDC / ECC) as they are, the header keeps the new address (Mode 2 EDC / ECC do not cover it). Not marked touched
    (finish() would recompute them as Form 1). Returns the sector count."""
    n = len(raw) // 2352; assert len(raw) == n * 2352 and disc.free[0] <= lba and lba + n <= disc.free[1]
    assert not any(lba <= t < lba + n for t in disc.touched) and disc.read(lba, n * 2048) == bytes(n * 2048), 'free area not empty'
    for k in range(n):
        o = (lba + k) * 2352
        assert disc.d[o + 12:o + 16] == m2_header(lba + k)
        disc.d[o + 16:o + 2352] = raw[k * 2352 + 16:(k + 1) * 2352]
    return n

def jp_movie_rows(disc, jp, lbas):
    """The boot_labo rows after PCOMMON's: each movie's file-table entry (US, JP at `lbas`), then the movie table's
    first two rows (US, and with the JP film's stop frame for the opening; the other rows are the same on both discs).
    The file table's sizes count 2336-byte units (the Form-2 payload), as the US entries show."""
    jt = tuple(_jp_exe_words(jp)(JP_MOVIE_TABLE, PSX_MOVIE_N + 1))
    ut = disc.exe_words(PSX_MOVIE_TABLE, PSX_MOVIE_N)
    assert jt[1:4] == tuple(ut[1:4]) and jt[5] == ut[4] and jt[0] & 0xFFFF == ut[0] & 0xFFFF, 'JP movie table'
    words = []
    for (e, ext, n), l_ in zip(jp_movie_list(jp), lbas):
        ent = PSX_FILETAB + 12 * e; us = disc.exe_words(ent, 2)
        unit = us[1] // (disc.iso_record(f'MOVIE/ROCK8_{e - PSX_MOVIE_FIRST}.STR')[3] // 2048)
        assert us[1] == unit * (disc.iso_record(f'MOVIE/ROCK8_{e - PSX_MOVIE_FIRST}.STR')[3] // 2048), 'movie entry size'
        words += [ent, us[0], us[1], l_, unit * n]
    words += [PSX_MOVIE_TABLE, ut[0], ut[1], jt[0], ut[1]]
    return words

def patch_jp_movies(disc, lba, jp, m8k):
    """Place the JP disc's ROCK8_0-4 at `lba` (raw sectors, place_raw) and write their switch rows into DEMO.BIN
    (after PCOMMON's row, m8k = patch_m8_ticker's info)."""
    l_, lbas = lba, []
    for e, ext, n in jp_movie_list(jp):
        lbas.append(l_); l_ += place_raw(disc, l_, jp_movie_raw(jp, ext, n))
    words = jp_movie_rows(disc, jp, lbas)
    disc.write(disc.file_entry(PSX_DEMO_FILE)[0], m8k['jsw_row'] + 20, struct.pack(f'<{len(words)}I', *words))
    gx, gn = jp_gi_extent(jp); gl = l_; l_ += place_raw(disc, l_, jp_movie_raw(jp, gx, gn))   # item 14: the advert after them
    return dict(jp_movies=list(zip(lbas, [n for _, _, n in jp_movie_list(jp)])), jp_gi=(gl, gn), jp_movie_sectors=l_ - lba)

def _jp_exe_words(jp):
    """A reader of the JP disc's EXE: (address, n) -> n words."""
    exe = RawTrack(jp).file('SLPS_006.30'); t0 = struct.unpack_from('<I', exe, 0x18)[0]
    return lambda a, n: list(struct.unpack_from(f'<{n}I', exe, 0x800 + a - t0))

def jp_cred_words(disc, jp, at, jp_sat):
    """Step 4: the credits' page state with the JP disc's page timing, for RAM address `at` (inside DEMO.BIN): the US
    function's words with the JP function's page constants (its `ori rt, zero, n` / `sltiu` words that differ, the
    first page's time, the portrait pages, the last pages); every other differing word is an address of the JP
    build (kept US). Jumps inside the function are moved to the copy. Returns the words (with the page drawer's;
    `jp_sat` = the JP Saturn disc's Track 1, for its page tables)."""
    jw = _jp_exe_words(jp)
    ut = disc.exe_words(PSX_CRED_STATES, PSX_CRED_PAGES + 2); jt = jw(JP_CRED_STATES, PSX_CRED_PAGES + 2)
    a, b = ut[PSX_CRED_PAGES:PSX_CRED_PAGES + 2]; ja, jb = jt[PSX_CRED_PAGES:PSX_CRED_PAGES + 2]
    assert (a, b) == (PSX_CRED_FN, PSX_CRED_END) and jb - ja == b - a, 'credits page state'
    u, j = disc.exe_words(a, JP_CRED_FW), jw(ja, JP_CRED_FW)
    out, took = [], []
    for k, (x, y) in enumerate(zip(u, j)):
        if x != y:
            assert x >> 26 == y >> 26 and (x >> 26 in (2, 3) or x >> 16 == y >> 16), f'credits page state word {k}'
            if x >> 26 == 0x0B or x >> 26 == 0x0D and x >> 21 & 31 == 0: x = y; took.append((k, y))   # sltiu / ori rt, zero
        if x >> 26 == 2 and a <= (x & 0x3FFFFFF) << 2 | 0x80000000 < b:
            x = 2 << 26 | (at + ((x & 0x3FFFFFF) << 2 | 0x80000000) - a) >> 2 & 0x3FFFFFF
        out.append(x)
    assert fp(tuple(took)) == JP_CRED_FP, 'JP credits page constants'
    tgt = lambda w: (w & 0x3FFFFFF) << 2 | 0x80000000
    jal = [k for k, x in enumerate(u) if x >> 26 == 3 and tgt(x) == PSX_CDRAW_FN]
    assert len(jal) == 2 and all(j[k] >> 26 == 3 for k in jal), 'credits page drawer calls'
    jfn = tgt(j[jal[0]]); dw = at + 4 * JP_CRED_FW
    for k in jal: out[k] = 3 << 26 | dw >> 2 & 0x3FFFFFF
    return out + jp_cdraw_words(disc, jp, jfn, dw, dw + 4 * JP_CDRAW_W, jp_sat)

def jp_cdraw_words(disc, jp, jfn, at, tab_at, jp_sat):
    """Step 4: the credits' page drawer (DEMO.BIN, US PSX_CDRAW_FN; the JP disc's at `jfn`) for RAM address `at`,
    reading the JP disc's page and line-position tables, copied to `tab_at`; then those tables' words. The page state
    asks only for its text modes (3, 4), so the copy jumps straight to their code; its other modes are not reached.
    The JP drawer is the US one with the JP table addresses (checked), so the JP pages draw as on the JP disc; the
    tables then take the JP Saturn's page grouping and line positions (jp_sat_ctab)."""
    ud = disc.read(disc.file_entry(PSX_DEMO_FILE)[0], 4 * JP_CDRAW_W, PSX_CDRAW_FN - Psx.OVL_BASE)
    jd = RawTrack(jp).file('OVL/DEMO.BIN')
    u = list(struct.unpack('<%dI' % JP_CDRAW_W, ud)); j = list(struct.unpack_from('<%dI' % JP_CDRAW_W, jd, jfn - Psx.OVL_BASE))
    sx = lambda w: (w & 0xFFFF) - ((w & 0x8000) << 1)
    lb = [k for k, x in enumerate(u) if x >> 26 == 0x24 and x >> 21 & 31 == 1]
    assert len(lb) == 3 and all(j[k] >> 16 == u[k] >> 16 for k in lb) and sx(u[lb[0]]) == sx(u[lb[1]]), 'credits drawer tables'
    for k, (x, y) in enumerate(zip(u, j)):
        assert x == y or x >> 16 == y >> 16 or x >> 26 in (2, 3) and y >> 26 == x >> 26, f'credits drawer word {k}'
    jp_pages = 0x801E0000 + sx(j[lb[0]]); jp_y0 = 0x801E0000 + sx(j[lb[2]]) - 0x7C   # line y of frame f = jp_y0 + f
    last = max(jd[jp_pages - Psx.OVL_BASE:jp_pages - Psx.OVL_BASE + 2 * 24])   # the last frame a page shows
    tab = jd[jp_pages - Psx.OVL_BASE:jp_y0 + last + 1 - Psx.OVL_BASE]
    assert len(tab) == jp_y0 + last + 1 - jp_pages <= 4 * JP_CTAB_W and fp(tab) == JP_CTAB_FP, 'JP credits tables'
    tab = jp_sat_ctab(tab, jp_y0 - jp_pages, last, jp_sat)
    tab = tab + bytes(4 * JP_CTAB_W - len(tab))
    jr = [k for k, x in enumerate(u) if x == m_r(2, 0, 0, 0, 8)]
    assert len(jr) == 1 and u[jr[0] - 5] == m_r(0, 3, 2, 2, 0), 'credits drawer dispatch'
    jt = 0x801E0000 + sx(u[jr[0] - 2]); case = disc.read(disc.file_entry(PSX_DEMO_FILE)[0], 20, jt - Psx.OVL_BASE)
    c3, c4 = struct.unpack_from('<2I', case, 12)
    assert c3 == c4 and PSX_CDRAW_FN < c3 < PSX_CDRAW_END, 'credits drawer modes 3 / 4'
    out, took = [], []
    for k, (x, y) in enumerate(zip(u, j)):
        if x != y and x >> 26 == 0x0D and x >> 21 & 31 == 0: x = y; took.append((k, y))   # ori rt, zero, n: the JP
                                                # constants (the team-staff title's frame: ROCKMAN, not MEGAMAN)
        if x >> 26 == 2 and PSX_CDRAW_FN <= (x & 0x3FFFFFF) << 2 | 0x80000000 < PSX_CDRAW_END:
            x = 2 << 26 | (at + ((x & 0x3FFFFFF) << 2 | 0x80000000) - PSX_CDRAW_FN) >> 2 & 0x3FFFFFF
        if k in lb:
            o = (tab_at if k != lb[2] else tab_at + jp_y0 - jp_pages + 0x7C) - 0x801E0000
            assert -0x8000 <= o < 0x8000; x = x & 0xFFFF0000 | o & 0xFFFF
        out.append(x)
    assert fp(tuple(took)) == JP_CDRAW_FP, 'JP credits drawer constants'
    out[jr[0] - 5] = 2 << 26 | (at + c3 - PSX_CDRAW_FN) >> 2 & 0x3FFFFFF; out[jr[0] - 4] = 0
    return out + list(struct.unpack('<%dI' % JP_CTAB_W, tab))

def jp_sat_ctab(tab, y_at, last, jp_sat):
    """Step 4: the JP PSX credits' tables `tab` (page pairs: first / last frame; padding; then frame f's line
    position at y_at + f) with the JP Saturn's page pairs and line positions. 2NDREAD.PRG holds the same pairs with
    the line positions right after them (no padding), for the same frames; the differing bytes are checked."""
    np_ = next(k for k in range(0, len(tab), 2) if tab[k] == tab[k + 1] == last) + 2   # the pairs end with (last, last)
    f1 = next(f for f in range(last + 1) if y_at + f >= np_ and tab[y_at + f])   # the first frame with a line position
    sd = RawSatTrack(jp_sat).file('2NDREAD.PRG')
    s0 = sd.find(tab[:16]); assert s0 > 0 and sd.find(tab[:16], s0 + 1) < 0, 'JP Saturn credits tables'
    sp = sd[s0:s0 + np_]; sy = sd[s0 + np_:s0 + np_ + last + 1 - f1]
    assert sp[-2:] == tab[np_ - 2:np_] and len(sy) == last + 1 - f1, 'JP Saturn credits tables'
    out = bytearray(tab); out[:np_] = sp; out[y_at + f1:y_at + last + 1] = sy
    took = tuple((k, out[k]) for k in range(len(tab)) if out[k] != tab[k])
    assert fp(took) == JP_SAT_CTAB_FP, 'JP Saturn credits tables'
    return bytes(out)

def jp_ending_pac(pac, jp, jp_sat):
    """Step 4: the JP copy of ENDING.PAC: the build's file (`pac`, with the credits hint) with the JP disc's voice-cast
    pages (JP_CAST_FRAMES of chunk 5; their pieces appended, the frame entries repointed), then every frame the JP
    Saturn disc (`jp_sat`) has differently (its corrected lines: Saturn pieces = the PSX's after a 32-bit swap; only
    the frames the JP PSX has). Every other chunk is the same on both PSX discs."""
    ent = [(t, b) for t, o, b in unpac_bytes(pac)]; d = dict(ent)
    jd = {t: b for t, o, b in unpac_bytes(RawTrack(jp).file('STDATA/ENDING.PAC'))}
    od = {t: b for t, o, b in unpac_bytes(_file(os.path.join(PSX_FILES, 'STDATA', 'ENDING.PAC')))}
    assert set(jd) == set(od) and all(jd[t] == od[t] for t in od if t != 5), 'JP ENDING.PAC'
    fo = struct.unpack_from('<I', d[6], 4 * M8C_SET)[0]
    def raw(c, f):
        cnt, po = struct.unpack_from('<HH', c, fo + 4 * f); return bytes(c[fo + po:fo + po + 4 * cnt])
    jf = [raw(jd[5], f) for f in JP_CAST_FRAMES]
    assert fp(tuple(jf)) == JP_CAST_FP, 'JP voice-cast pages'
    sd = {t: b for t, o, b in unpac_bytes(RawSatTrack(jp_sat).file('ENDING.PAC'))}
    so = struct.unpack_from('>I', sd[6], 4 * M8C_SET)[0]
    def sraw(f):
        po, cnt = struct.unpack_from('>HH', sd[5], so + 4 * f); r = sd[5][so + po:so + po + 4 * cnt]
        return b''.join(r[i:i + 4][::-1] for i in range(0, len(r), 4))
    nj = struct.unpack_from('<HH', jd[5], struct.unpack_from('<I', jd[6], 4 * M8C_SET)[0])[1] // 4
    fr = dict(zip(JP_CAST_FRAMES, jf)); sat = []
    for f in range(nj):
        r = sraw(f); j = fr[f] if f in fr else raw(jd[5], f)
        if r != j: fr[f] = r; sat.append((f, r))
    assert fp(tuple(sat)) == JP_SAT_CRED_FP, 'JP Saturn credit lines'
    c5 = bytearray(d[5])
    while len(c5) % 4: c5.append(0)
    for f, r in sorted(fr.items()):
        if r == raw(c5, f): continue
        at = len(c5); c5 += r; assert at - fo < 0x10000
        struct.pack_into('<HH', c5, fo + 4 * f, len(r) // 4, at - fo)
    return pac_build([(t, bytes(c5) if t == 5 else b) for t, b in ent])

def jp_end_tracks(jp):
    """Step 4: the JP disc's ending files from its file table: [(LBA, size)] of BNW.DA and STAFROLL.DA (sizes in
    2352-byte units, not always whole sectors; each file's sectors = its ISO record's), and their sector counts. The
    pregap between the tracks is 150 sectors, as on every Redump track."""
    jw = _jp_exe_words(jp); d = RawTrack(jp)
    out, secs = [], []
    for k, name in enumerate(('BNW.DA', 'STAFROLL.DA')):
        lba, size, _ = jw(JP_FILETAB + 12 * (JP_BNW_FILE + k), 3)
        rl, ro, ext, isz = d.iso_record(name)
        assert ext == lba and isz % 2048 == 0 and -(-size // 2352) == isz // 2048, name
        out.append((lba, size)); secs.append(isz // 2048)
    assert out[1][0] == out[0][0] + secs[0] + 150, 'JP ending tracks'
    return out, secs

def jp_end_rows(disc, jp, pac_at, pac_len, cred_at):
    """Step 4's boot_labo rows: ENDING.PAC's entry (US, the JP copy at pac_at), END1.DA's entry (US, the JP song:
    track 3 after track 2 and its pregap, its size reaching the JP end position in track 4), the credits state
    table's page entry (US, the copy at cred_at; the next entry unchanged)."""
    rl, ro, ext, sz = disc.iso_record('STDATA/ENDING.PAC')
    li = [i for i in range(PSX_FILE_COUNT) if disc.file_entry(i)[:2] == (ext, sz)]; assert len(li) == 1, 'ENDING.PAC entry'
    e1 = disc.file_entry(PSX_END1_FILE); i1 = disc.iso_record('END1.DA')
    assert i1[2] == e1[0] and i1[3] % 2048 == 0
    ((bl, bs), (sl, ss)), _ = jp_end_tracks(jp)
    ut = disc.exe_words(PSX_CRED_STATES, PSX_CRED_PAGES + 2)
    return [PSX_FILETAB + 12 * li[0], ext, sz, pac_at, pac_len,
            PSX_FILETAB + 12 * PSX_END1_FILE, e1[0], e1[1], e1[0] + i1[3] // 2048 + 150, (sl - bl) * 2352 + ss,
            PSX_CRED_STATES + 4 * PSX_CRED_PAGES, ut[PSX_CRED_PAGES], ut[PSX_CRED_PAGES + 1], cred_at, ut[PSX_CRED_PAGES + 1]]

# ----------------------------------------------------------------- movie subtitles (README items 15-16)
# English subtitles for the Japanese audio of the story movies ROCK8_1-4 (with the JP discs; drawn with
# JAPANESE and CUSTOMIZE MODE's SUBTITLES ON). Hooks in the movie player (EXE): the movie id at its setup call, the
# frame number (STR header) at the frame's first DecDCTout, and each decoded 24-bit strip just before LoadImage gets the
# card's pixels. The code and its data (cards, glyphs) sit past the EXE image (SUB_BASE); the EXE grows to cover them
# and moves to the free sectors (its ISO record repointed). The cards are our own English; the letters are DejaVu Sans
# Bold (free license, licenses\DejaVu-fonts.txt in the bundle) drawn at 4 x and averaged down, with a round outline,
# stored as coverage bytes (SUB_GLYPHS; packed for the console by sub_pack).
SUB_C = r'''/* Movie subtitles: a proportional font with smooth edges and an outline, blended into each decoded 24-bit
   strip before it is uploaded. */
typedef unsigned char u8; typedef signed char s8; typedef unsigned short u16; typedef unsigned int u32;

struct sub_card { u16 movie, start, end, text; };
struct sub_glyph { u8 w, h; s8 xo, yo; u8 adv4, pad; u16 data; };   /* the outline box (the letter + 2 px around): data =
    a 4-bit code a pixel, high nibble first: 0-14 = sub_gval[code] (0 = empty), 15 = the pixel's byte follows; a pixel's
    byte: high nibble letter cover, low nibble total cover (letter + outline) */
extern const struct sub_card sub_cards[];
extern const u16 sub_ncards;
extern const u8 sub_text[];          /* glyph numbers; 0xFE = next line, 0xFF = end */
extern const struct sub_glyph sub_glyphs[];
extern const u8 sub_gdat[], sub_gval[];
extern u8 sub_buf[];                 /* SUB_ROWS x SUB_W bytes: high nibble = white, low nibble = total cover */

int  movie_setup(int, int);          /* the player's table lookup and setup */
int  dec_dct_out(void *, int);       /* DecDCTout */
int  load_image(void *, void *);     /* LoadImage */

#define HDR_PTR  (*(volatile u32 *)SUB_HDR)     /* the current frame's STR header */
#define MODE24   (*(volatile u8 *)SUB_MODE24)   /* 1 = 24-bit decode */
#define SUB_OK   (*(volatile u8 *)SUB_VER_ADDR == 1 && *(volatile u8 *)SUB_ON_ADDR == 1)   /* JAPANESE, SUBTITLES ON */

int sub_movie = -1, sub_card = -1, sub_on = 0, sub_x0 = 0, sub_x1 = 0;

int sub_movie_hook(int id, int a1)
{
    sub_movie = id; sub_card = -1; sub_on = 0;
    return movie_setup(id, a1);
}

static void render(int k)
{
    const u8 *t = sub_text + sub_cards[k].text;
    int nl = 1, n, i, line, x0 = SUB_W, x1 = 0;
    u32 *w = (u32 *)sub_buf;
    for (i = 0; i < SUB_ROWS * SUB_W / 4; i++) w[i] = 0;
    for (i = 0; t[i] != 0xFF; i++) if (t[i] == 0xFE) nl++;
    line = nl == 1 ? 1 : 0;
    while (1) {                                   /* each letter's two covers merged by their maximum, nibble by nibble */
        int x4 = 0, top = SUB_TOP + line * SUB_LH;
        for (n = 0; t[n] < 0xFE; n++) x4 += sub_glyphs[t[n]].adv4;
        x4 = SUB_W * 2 - (x4 >> 1);
        for (i = 0; i < n; i++) {
            const struct sub_glyph *g = &sub_glyphs[t[i]];
            const u8 *src = sub_gdat + g->data;
            int gx = ((x4 + 2) >> 2) + g->xo, gy = top + g->yo, r, c, half = 0;
            if (g->w) {
                if (gx < x0) x0 = gx;
                if (gx + g->w > x1) x1 = gx + g->w;
                for (r = 0; r < g->h; r++) {
                    u8 *d = sub_buf + (gy + r) * SUB_W + gx;
                    for (c = 0; c < g->w; c++) {
                        int v = half ? *src++ & 15 : *src >> 4, o;
                        half ^= 1;
                        if (!v) continue;
                        if (v < 15) v = sub_gval[v];
                        else if (half) { v = (src[0] & 15) << 4 | src[1] >> 4; src++; }
                        else v = *src++;
                        o = d[c];
                        if (o == 0) { d[c] = v; continue; }
                        if ((v & 0xF0) < (o & 0xF0)) v = (v & 15) | (o & 0xF0);
                        if ((v & 15) < (o & 15)) v = (v & 0xF0) | (o & 15);
                        d[c] = v;
                    }
                }
            }
            x4 += g->adv4;
        }
        t += n;
        if (*t == 0xFF) break;
        t++; line++;
    }
    sub_x0 = SUB_X0 + x0; sub_x1 = SUB_X0 + x1;
}

int sub_frame_hook(void *buf, int size)
{
    u32 f = *(u32 *)(HDR_PTR + 8);
    int k, want = -1;
    if (MODE24 == 1 && SUB_OK)
        for (k = 0; k < sub_ncards; k++)
            if (sub_cards[k].movie == sub_movie && f >= sub_cards[k].start && f <= sub_cards[k].end) want = k;
    if (want != sub_card) {
        sub_card = want;
        if (want >= 0) render(want);
    }
    sub_on = want >= 0;
    return dec_dct_out(buf, size);
}

int sub_strip_hook(short *rect, u8 *pix)
{
    if (sub_on && MODE24 == 1 && rect[3] >= SUB_Y0 + SUB_ROWS) {
        int px0 = rect[0] / 24 * 16, r, c;
        if (px0 + 16 > sub_x0 && px0 < sub_x1 && px0 >= SUB_X0 && px0 + 16 <= SUB_X0 + SUB_W) {
            for (r = 0; r < SUB_ROWS; r++) {
                const u8 *s = sub_buf + r * SUB_W + (px0 - SUB_X0);
                u8 *d8 = pix + (SUB_Y0 + r) * 48;
                for (c = 0; c < 16; c++, d8 += 3) {
                    int b = s[c], a, wv;
                    if (!b) continue;
                    if ((b & 15) == 15) { d8[0] = d8[1] = d8[2] = (b >> 4) * 17; continue; }   /* fully covered */
                    a = 15 - (b & 15); wv = (b >> 4) * 255;
                    d8[0] = (d8[0] * a + wv) * 4369 >> 16;
                    d8[1] = (d8[1] * a + wv) * 4369 >> 16;
                    d8[2] = (d8[2] * a + wv) * 4369 >> 16;
                }
            }
        }
    }
    return load_image(rect, pix);
}
'''

SUB_BASE = 0x801D3000            # past the EXE image (0x800C0000 + its size); the EXE grows to cover it
SUB_MOVIE_SETUP, SUB_DEC_DCT_OUT, SUB_LOAD_IMAGE = 0x800FD5B8, 0x800D7AE4, 0x800D3E84   # the hooked calls' targets
SUB_CALLS = {0x800FD4A0: ('sub_movie_hook', SUB_MOVIE_SETUP), 0x800FDAA8: ('sub_frame_hook', SUB_DEC_DCT_OUT),
             0x800FDD2C: ('sub_strip_hook', SUB_LOAD_IMAGE), 0x800FDD84: ('sub_strip_hook', SUB_LOAD_IMAGE),
             0x800FDB6C: ('sub_strip_hook', SUB_LOAD_IMAGE)}   # call site: (hook, the call it replaces)
SUB_HDR, SUB_MODE24 = 0x801555EC, 0x80155608   # the player's current STR header pointer, its 24-bit flag
SUB_LH = 16                      # line pitch
SUB_PAD = 2                      # columns kept free for the outline
SUB_TOP = -1                     # the upper line box's top row in the sheet (no letter reaches a box's first row)
SUB_ROWS = 2 * SUB_LH            # 32: the sheet's rows
SUB_W = 288                      # the sheet's width (a multiple of the 16-px strips; 16 px from each picture edge)
SUB_X0 = (320 - SUB_W) // 2      # 16: its left edge on the picture
SUB_Y0 = 194                     # its top row on the 240-line picture (the lower line's descenders end at row 225)
SUB_BUF = 0x801D8000 - SUB_ROWS * SUB_W   # 0x801D5C00: the sheet, at the top of the free block below the overlays
SUB_LIMIT = SUB_BUF              # code + data end below it
SUB_MOVIE_ID = {'ROCK8_0': 3, 'ROCK8_1': 4, 'ROCK8_2': 5, 'ROCK8_3': 6, 'ROCK8_4': 7}   # the player's movie ids

SUB_CARDS = (                    # (movie, first frame, last frame, English; " | " = the line break)
    ('ROCK8_1', 1464, 1494, "Rockman! Today I'll settle | this for good!"),
    ('ROCK8_1', 1503, 1531, "Let's stop fighting like this, Forte!"),
    ('ROCK8_1', 1534, 1561, 'I have no reason to fight you!'),
    ('ROCK8_1', 1564, 1579, 'Shut up!'),
    ('ROCK8_1', 1659, 1671, 'Rockman!'),
    ('ROCK8_1', 1674, 1687, 'Roll!'),
    ('ROCK8_1', 1693, 1714, 'Rockman, hurry, get in!'),
    ('ROCK8_1', 1717, 1742, "I won't let that happen!"),
    ('ROCK8_1', 1773, 1786, 'Rush Jet!'),
    ('ROCK8_1', 1801, 1835, 'Forte, our fight will have to wait!'),
    ('ROCK8_1', 1978, 2009, "I'll pay you back for this."),
    ('ROCK8_1', 2012, 2036, "This isn't over!"),
    ('ROCK8_1', 2070, 2110, 'Doctor, what in the world happened?'),
    ('ROCK8_1', 2125, 2169, 'A little while ago, | a meteorite fell to Earth.'),
    ('ROCK8_1', 2182, 2207, "Here's the footage of that moment."),
    ('ROCK8_1', 2210, 2267, 'There are intense energy readings | coming from it.'),
    ('ROCK8_1', 2270, 2308, 'Something about this | gives me a bad feeling.'),
    ('ROCK8_1', 2318, 2358, "Understood. I'll hurry over | and investigate."),
    ('ROCK8_1', 2361, 2407, 'Right. If possible, | bring that meteorite back.'),
    ('ROCK8_1', 2410, 2422, 'Okay!'),
    ('ROCK8_2', 11, 41, 'Doctor, how are the repairs going?'),
    ('ROCK8_2', 44, 85, "That part's already finished."),
    ('ROCK8_2', 88, 137, 'And the battery should be charged | in ten more minutes.'),
    ('ROCK8_2', 140, 177, 'Doctor… what do you think this is?'),
    ('ROCK8_2', 191, 221, 'Hmm… this… ah, I see!'),
    ('ROCK8_2', 224, 281, "So this is the true source | of the meteorite's energy readings!"),
    ('ROCK8_2', 306, 342, "Still, I've never seen | anything like this before."),
    ('ROCK8_2', 368, 435, "It's unclear what mechanism could | produce energy this intense, but…"),
    ('ROCK8_2', 444, 513, "In any case, if Wily has something | like this… it's dangerous."),
    ('ROCK8_2', 516, 535, 'We must retrieve it quickly!'),
    ('ROCK8_2', 542, 583, 'But where could Wily possibly be?'),
    ('ROCK8_2', 586, 665, "Hmm… perhaps there's still | another energy reading out there."),
    ('ROCK8_2', 668, 700, "Let's retrace it in the radar room."),
    ('ROCK8_2', 703, 744, "There's a chance | Wily still has an energy source."),
    ('ROCK8_2', 1567, 1608, "Still… it's still alive!"),
    ('ROCK8_2', 1773, 1785, 'What the…?!'),
    ('ROCK8_2', 1786, 1806, 'Rockman! Hurry after it!'),
    ('ROCK8_2', 1809, 1865, 'Until we know what that robot is, | leaving it alone is dangerous!'),
    ('ROCK8_2', 1868, 1886, "Right! Let's go, Rush!"),
    ('ROCK8_3', 93, 116, 'There it is!'),
    ('ROCK8_3', 197, 213, 'I can see it!'),
    ('ROCK8_3', 390, 404, 'Rush!'),
    ('ROCK8_3', 539, 554, 'Rush!'),
    ('ROCK8_3', 643, 658, 'Rush!'),
    ('ROCK8_3', 687, 723, 'Well done making it this far, | Rockman.'),
    ('ROCK8_3', 735, 796, 'But sadly, it seems this is goodbye.'),
    ('ROCK8_3', 799, 870, 'Oh well, celebrate my conquest | of Earth from the afterlife.'),
    ('ROCK8_3', 873, 894, 'Farewell!'),
    ('ROCK8_3', 1248, 1264, 'Rush!'),
    ('ROCK8_3', 1277, 1291, 'Rush…'),
    ('ROCK8_3', 1334, 1350, 'Are you all right?'),
    ('ROCK8_3', 1363, 1378, "You're…!"),
    ('ROCK8_3', 1389, 1411, 'My name is Duo.'),
    ('ROCK8_3', 1426, 1498, 'I was born to eradicate | evil energy from this universe.'),
    ('ROCK8_3', 1638, 1650, 'Here it comes.'),
    ('ROCK8_3', 2152, 2195, "Duo! That's the same | thing I saw before…"),
    ('ROCK8_3', 2198, 2263, 'Yes. In the words of this planet, | it\'s called "evil energy."'),
    ('ROCK8_3', 2281, 2304, "What I've discovered so far"),
    ('ROCK8_3', 2307, 2371, 'is that whoever took the core | of this energy has a truly evil heart.'),
    ('ROCK8_3', 2392, 2437, 'It feeds on evil hearts | and creates copies of itself.'),
    ('ROCK8_3', 2449, 2491, "Now that it's this powerful | and has multiplied this much…"),
    ('ROCK8_3', 2505, 2569, "If we don't stop it quickly, this planet | will end up covered in evil energy."),
    ('ROCK8_3', 2633, 2694, "I sense the energy's presence | in that tower. However…"),
    ('ROCK8_3', 2751, 2784, 'To get there, | we have to get past the barrier.'),
    ('ROCK8_3', 2787, 2841, "I'll go on ahead and hunt down | the energy left on the surface."),
    ('ROCK8_3', 2844, 2896, 'Meanwhile, destroy the source | of the energy supply on the surface.'),
    ('ROCK8_3', 2899, 2950, "Got it. Let's go, Rush!"),
    ('ROCK8_4', 469, 521, 'This is bad. | Evil energy is consuming him.'),
    ('ROCK8_4', 524, 557, 'At this rate, Rockman will die.'),
    ('ROCK8_4', 825, 891, "If your heart hasn't been stolen | by evil yet, this should save you."),
    ('ROCK8_4', 1029, 1044, 'Rockman…'),
    ('ROCK8_4', 1062, 1099, "I can see what's in your heart."),
    ('ROCK8_4', 1763, 1826, "You've been working that hard | for justice all this time?"),
    ('ROCK8_4', 1914, 1962, 'With you here, this planet is safe.'),
    ('ROCK8_4', 2113, 2134, 'What happened, Rockman?!'),
    ('ROCK8_4', 2137, 2155, "He's all right."),
    ('ROCK8_4', 2158, 2184, 'He should regain | consciousness soon.'),
    ('ROCK8_4', 2195, 2224, 'My job is done.'),
    ('ROCK8_4', 2227, 2261, "We probably won't meet again."),
    ('ROCK8_4', 2264, 2294, "I'm leaving Rockman to you."),
    ('ROCK8_4', 2382, 2403, '…I forgot one thing.'),
    ('ROCK8_4', 2413, 2425, 'Hm?'),
    ('ROCK8_4', 2442, 2488, "I'm sorry, but I have a request."),
    ('ROCK8_4', 2522, 2538, 'Rockman!'),
    ('ROCK8_4', 2547, 2575, 'Wake up, Rockman!'),
    ('ROCK8_4', 2627, 2648, 'Roll…'),
    ('ROCK8_4', 2670, 2697, 'Rockman!'),
    ('ROCK8_4', 2710, 2727, 'All right!'),
    ('ROCK8_4', 2730, 2745, 'Yay!'),
    ('ROCK8_4', 2772, 2789, "I'm alive…"),
    ('ROCK8_4', 2799, 2862, "That's right. Duo saved you."),
    ('ROCK8_4', 2886, 2901, 'Duo…'),
    ('ROCK8_4', 2979, 3017, "Duo? He's already gone."),
    ('ROCK8_4', 3034, 3052, 'Blues!'),
    ('ROCK8_4', 3055, 3112, 'Rockman, he asked me | to give you a message.'),
    ('ROCK8_4', 3122, 3156, 'From Duo? What is it?'),
    ('ROCK8_4', 3199, 3230, 'He said, "Thank you."'),
    ('ROCK8_4', 3258, 3277, 'Duo…'),
    ('ROCK8_4', 3347, 3361, 'Me too…'),
    ('ROCK8_4', 3450, 3483, 'Thank you… Duo…'),
)
SUB_GLYPHS = {                   # char: (w, h, xo, yo, advance in quarter px, coverage bytes as hex)
    ' ': (0, 0, 0, 0, 18, ''),
    '!': (6, 13, 0, 2, 24, '010a0b0b0901061f8f8f1f05063fffff2f05063fffff2f05063fffff2f05062fffff1f05040fffef0f03020faf9f0f01051f4f4f0f04063fffff2f05063fffff2f05040f0f0f0f03000204040200'),
    '"': (7, 7, 0, 2, 27, '060b0b0a0b0b040f6f6f0f7f4f0b0fbfbf0fff8f0c0fbfbf0fff8f0c0fbfbf0fff8f0c0d0f0f0f0f0f0901040402040300'),
    "'": (4, 7, 0, 2, 16, '060b0b060f6f6f0f0fbfbf0f0fbfbf0f0fbfbf0f0d0f0f0c01040401'),
    ',': (6, 7, -1, 9, 20, '00050b0b0b05000d5f8f5f0d000eafff9f0d000fbfff7f0c040fefdf1f06082fbf3f0b00040e0f0d0200'),
    '.': (5, 6, 0, 9, 20, '050b0b0b050d5f8f5f0d0eafff9f0d0eafff9f0d0b0f0f0f0a0104040401'),
    '?': (9, 13, -1, 2, 30, '0002070a0b0a070100030f3f6f7f6f2f0d02052fffffffffff4f0a052fbf5f4fdfffaf0e030f0f0e0fbfff9f0d0002070f9fffef2f0900000d7fffef3f0c0100000f9fbf6f0d010000000f3f4f2f0b000000010fcfff8f0b000000010fcfff8f0b000000000d0f0f0f090000000001040403000000'),
    'A': (14, 13, -2, 2, 40, '00000000030b0b0b0b0400000000000000000b4f8f8f4f0c00000000000000020fcfffffdf0f03000000000000072fffffffff3f080000000000000d8fffcfafff9f0e0000000000040fdfff6f5fffef0f0400000000094fffff1c1befff5f0a000000010eafffef8e8edfffbf0f010000051fefffffffffffffff1f0600000b6fffff4f4f4f4fefff7f0c00010fbfffaf0e08080e9fffcf0f02010e0f0f0f090000080f0f0f0e020002040403000000000304040200'),
    'B': (12, 13, -1, 2, 40, '00070b0b0b0b0b0906010000010f6f8f8f8f7f5f1f0d0100010fcfffffffffffef3f0900010fcfffbf4f5fefff8f0c00010fcfffaf0f1fefff8f0c00010fcfffffffffffcf1f0800010fcfffefbfcfffff6f0d00010fcfffaf0f0f9fffef0f03010fcfffaf0f0f9fffef0f03010fcfffefbfcfffffaf0f01010fcfffffffffdf9f1f0800000d0f0f0f0f0f0f0e080000000104040404040200000000'),
    'D': (13, 13, -1, 2, 43, '00070b0b0b0b0a090500000000010f6f8f7f7f6f4f1f0d030000010fcfffffffffffef6f0e0300010fcfffbf4f6fcfffff5f0c00010fcfffaf0e0a0fcfffcf0f02010fcfffaf0d000c7fffff1f05010fcfffaf0d000a6fffff1f05010fcfffaf0d030e9fffef0f04010fcfffaf0f0f5fffff9f0e01010fcfffefbfdfffffcf1f0700010fcfffffffefcf7f1f0a0000000d0f0f0f0f0f0f0c0600000000010404040403010000000000'),
    'E': (11, 13, -1, 2, 36, '00070b0b0b0b0b0b0b0700010f6f8f8f8f8f8f6f0f00010fcfffffffffffcf0f01010fcfffbf4f4f4f3f0e00010fcfffaf0f0f0f0f0900010fcfffefbfbfbf6f0c00010fcfffffffffff8f0c00010fcfffaf0f0f0f0f0900010fcfffaf0f0f0f0f0c00010fcfffefbfbfbfaf0f03010fcfffffffffffef0f03000d0f0f0f0f0f0f0f0e010001040404040404040100'),
    'F': (11, 13, -1, 2, 36, '00070b0b0b0b0b0b0b0700010f6f8f8f8f8f8f6f0f00010fcfffffffffffcf0f01010fcfffbf4f4f4f3f0e00010fcfffaf0f0f0f0f0900010fcfffefbfbfbf6f0c00010fcfffffffffff8f0c00010fcfffaf0f0f0f0f0900010fcfffaf0e0404030000010fcfffaf0d0000000000010fcfffaf0d0000000000000d0f0f0f0b00000000000001040404010000000000'),
    'G': (12, 13, -1, 2, 43, '000000040a0d0f0f0d0a05000000080f5f9fbfbf9f5f1f0700071fbfffffffffffff5f09010fafffff7f1f0f3f8f5f09062fffff8f0e0b0c0e0f0f08085fffff4f0c0f4f4f4f3f0d095fffff3f0c1fffffffbf0e073fffff5f0e1f8fcfffbf0e040fdfffcf1f0f0f9fffbf0e000c5fffffdf8f8fdfffbf0e00030e4fdfffffffffcf6f0e0000020b0f2f4f3f1f0f0c04000000000206070705020000'),
    'H': (12, 13, -1, 2, 44, '00070b0b0b0500060b0b0b06010f6f8f5f0d000f6f8f5f0e010fcfffaf0d000fbfffaf0e010fcfffaf0d000fbfffaf0e010fcfffaf0f0f0fbfffaf0e010fcfffefbfbfbfefffaf0e010fcfffffffffffffffaf0e010fcfffaf0f0f0fbfffaf0e010fcfffaf0e040fbfffaf0e010fcfffaf0d000fbfffaf0e010fcfffaf0d000fbfffaf0e000d0f0f0f0b000d0f0f0f0c000104040401000104040401'),
    'I': (6, 13, -1, 2, 19, '00070b0b0b05010f6f8f5f0d010fcfffaf0d010fcfffaf0d010fcfffaf0d010fcfffaf0d010fcfffaf0d010fcfffaf0d010fcfffaf0d010fcfffaf0d010fcfffaf0d000d0f0f0f0b000104040401'),
    'J': (7, 15, -2, 2, 19, '0000070b0b0b0500010f6f8f5f0d00010fcfffaf0d00010fcfffaf0d00010fcfffaf0d00010fcfffaf0d00010fcfffaf0d00010fcfffaf0d00010fcfffaf0d00010fcfffaf0d03080fdfff9f0d0e3f7fffff6f0b0fbfffffbf0f050e5f7f4f0f0800060b0b08030000'),
    'L': (11, 13, -1, 2, 33, '00070b0b0b050000000000010f6f8f5f0d0000000000010fcfffaf0d0000000000010fcfffaf0d0000000000010fcfffaf0d0000000000010fcfffaf0d0000000000010fcfffaf0d0000000000010fcfffaf0d0000000000010fcfffaf0f0f0f0f0c00010fcfffefbfbfbfaf0f03010fcfffffffffffef0f03000d0f0f0f0f0f0f0f0e010001040404040404040100'),
    'M': (14, 13, -1, 2, 52, '00070b0b0b0a0200030b0b0b0b06010f6f8f8f3f0a000b4f8f8f6f0e010fcfffffbf0f040fcfffffbf0f010fcfffffff2f0e3fffffffbf0f010fcfffcfff8f0fafffcfffbf0f010fcfff8fdfef2fffcf9fffbf0f010fcfff8f7fffcfff6f9fffbf0f010fcfff8f1fffffef1f9fffbf0f010fcfff8f0f9fff8f0f9fffbf0f010fcfff8f0f1f4f1f0f9fffbf0f010fcfff8f0c0708060d9fffbf0f000d0f0f0f090000000a0f0f0f0c0001040403000000000003040401'),
    'N': (12, 13, -1, 2, 44, '00070b0b0b0800050b0b0b06010f6f8f7f0f050d5f8f5f0e010fcfffff7f0d0d9fffaf0e010fcfffffef1f0f9fffaf0e010fcfffefff8f0f9fffaf0e010fcfff8fefef1f9fffaf0e010fcfff8f6fff9f9fffaf0e010fcfff8f0fdfffbfffaf0e010fcfff8f0f5fffffffaf0e010fcfff8f0e0fcfffffaf0e010fcfff8f0b0b5fffffaf0e000d0f0f0f09030f0f0f0f0c000104040300000204040401'),
    'O': (13, 13, -1, 2, 44, '000000050b0e0f0e0b0500000000000a1f6fafbfaf6f1f0b010000092fdfffffffffffdf2f0900020fbfffef4f0f4fefffbf0f02062fffff7f0d040c6fffff2f07085fffff3f0700073fffff5f09095fffff3f0700062fffff6f0a084fffff5f0900094fffff4f08040fefffbf0f0c0fafffef1f05000d6fffffbf8fbfffff7f0d0000030e6fdfffffffef6f0f04000000030c0f2f4f3f0f0d04000000000000030607070400000000'),
    'R': (12, 13, -1, 2, 40, '00070b0b0b0b0b0905000000010f6f8f8f8f7f5f1f0b0100010fcfffffffffffdf1f0700010fcfffbf4f7fffff7f0b00010fcfffaf0f0fefff8f0b00010fcfffbf4f7fffff3f0900010fcfffffffffff5f0f0200010fcfffcf8fdfffdf1f0500010fcfffaf0f2fffff7f0d00010fcfffaf0e0e9fffef1f06010fcfffaf0d082fffff7f0d000d0f0f0f0b010e0f0f0f0d000104040401000104040401'),
    'S': (11, 13, -1, 2, 37, '0000040b0e0f0e0c0a040000050f5fafbfaf8f4f0e00010e8fffffffffffcf0f01040fefff6f0f1f4f7f0f01041fffff6f0f0f0f0f0b00020fcfffffefbf7f1f0b00000a2fafffffffffdf1f0500090f0f1f4f9fffff5f09030f4f0f0f0f0fffff6f0a040fffdf9f8fbfffff2f07030fbfffffffffef6f0e02000a0f0f3f4f3f0f0d04000000010406070704000000'),
    'T': (13, 13, -2, 2, 35, '00080b0b0b0b0b0b0b0b0b0700020f7f8f8f8f8f8f8f8f6f0f00030fefffffffffffffffcf0f01020f4f4f4fdfffbf4f4f3f0e00000507080fcfffaf0e08070400000000010fcfffaf0e00000000000000010fcfffaf0e00000000000000010fcfffaf0e00000000000000010fcfffaf0e00000000000000010fcfffaf0e00000000000000010fcfffaf0e00000000000000000d0f0f0f0b0000000000000000010404040100000000'),
    'U': (12, 13, -1, 2, 42, '00070b0b0b0501090b0b0b02010f6f8f5f0d051f8f8f3f09010fcfffaf0d051fffff5f09010fcfffaf0d051fffff5f09010fcfffaf0d051fffff5f09010fcfffaf0d051fffff5f09010fcfffaf0d051fffff5f09010fcfffaf0e051fffff5f09000eafffcf0f0d4fffff4f08000b5fffffaf8fdfffdf0f0400030f7fefffffffcf3f0b000000050e1f3f4f2f0f0b0100000000010407070603000000'),
    'W': (17, 13, -1, 2, 57, '050b0b0b0600090b0b0b02030b0b0b08000c4f8f6f0f051f8f8f3f090a3f8f7f0f020a6fffef0f0c4fffff9f0d0e9fffaf0e00062fffff3f0f7fffffcf0f0fdfff7f0b00030fefff7f0fbfefafff1f2fffff3f0800000eafffaf0fefbf6fff4f5fffff0f0400000b6fffef3fff8f3fff8f9fffbf0f010000073fffff9fff4f0fefbfcfff8f0c000000040fefffefff1f0fbfffffff4f09000000000fbfffffcf0f0d7fffffff1f05000000000b7fffff9f0d084fffffcf0f0200000000070f0f0f0f08030f0f0f0f0c0000000000000304040300000204040401000000'),
    'Y': (13, 13, -2, 2, 38, '010a0b0b0b0400010a0b0b0b04050f7f8f5f0e01092f8f8f3f0b010e7fffff3f0c0fcfffdf1f0600050fcfffcf0f6fffff4f0b0000000a3fffff8fefff9f0e02000000010e7fffffffdf1f060000000000050fcfffff4f0b000000000000000c8fffef0f03000000000000000b8fffef0f03000000000000000b8fffef0f03000000000000000b8fffef0f0300000000000000090f0f0f0e0100000000000000000304040100000000'),
    'a': (10, 11, -1, 4, 35, '00010406070706020000000d1f2f3f4f2f0f0900010fcfffffffffbf1f07010f7f5f4f5fdfff8f0c000e1f5f7f7fcfffbf0f061fdfffdfbfdfffbf0f0a6fffef0f0f9fffbf0f0a5fffff5f6fffffbf0f051fbfffffdfafffbf0f00090f3f3f0f0f0f0f0c00000307070403040401'),
    'b': (11, 14, -1, 1, 37, '0001040403000000000000010e0f0f0f070000000000020fefff5f090000000000020fefff5f0c0706020000020fefff5f1f3f2f0e0500020fefff9fefffff8f0f03020fefffff9fafffff4f0a020fefff8f0e0fcfff9f0d020fefff6f090dafffbf0e020fefff8f0e0fcfff9f0d020fefffff9fafffff4f0a020fefff9fefffff8f0f03010e0f0f0f1f3f2f0e05000001040403050706020000'),
    'c': (10, 11, -1, 4, 31, '0000000206070603000000010a0f2f3f2f0f0b00000c3fcfffffffbf0f01051fdfffef8f8faf0f01095fffff2f0d0d0f0e000a6fffef0f0300090500095fffff2f0d0d1f0f01051fdfffef8f9fbf0f01000c3fcfffffff9f0f0100010a0f2f3f2f0f080000000002060706020000'),
    'd': (11, 14, -1, 1, 37, '00000000000002040403000000000000030f0f0f0f040000000000051fffff3f070000000507091fffff3f0700020d1f3f2f1fffff3f07000d4fefffff8fffff3f07051fefffcf8fdfffff3f07095fffff2f0e4fffff3f070a6fffef0f081fffff3f07095fffff2f0e4fffff3f07051fefffcf8fdfffff3f07000d4fefffff8fffff3f0700020d1f4f2f0f0f0f0f040000010507060304040300'),
    'e': (11, 11, -1, 4, 35, '000000030607060200000000010b0f2f3f2f0f090000000c3fcfffffffbf1f0900051fefff9f4fafffbf0f02095fffff8f8f9fffff1f060a6fffffffffffffff3f07095fffef1f0f0f0f0f0f04051fefffaf4f5f7faf0f02000c3fcfffffffffbf0f0100010b0f2f4f3f1f0f0b000000000306070705020000'),
    'f': (8, 14, -1, 1, 23, '00000001030404010000080f0f0f0f0d00061fafefffcf0f010c7fffef8f6f0f0d0f9fffaf0f0f0c0fbfffffffff9f0d0f8fefffefbf7f0d0a0f9fffaf0f0f08000d9fffaf0d0000000d9fffaf0d0000000d9fffaf0d0000000d9fffaf0d0000000b0f0f0f0b00000001040404010000'),
    'g': (11, 13, -1, 4, 37, '000001050706030404030000020d1f3f2f0f0f0f0f04000d5fefffff8fffff3f07051fefffcf8fdfffff3f07095fffff1f0e3fffff3f070a6fffef0f081fffff3f07084fffff3f0f5fffff3f07040fdfffefcfefffff3f07000b2fbfffdf5fffff3f07000c3f1f0f0f6fffff1f05000c8fefcfdfffff7f0e01000b3f9fbfbf9f3f0e04000002090d0f0f0d09020000'),
    'h': (11, 14, -1, 1, 37, '0001040403000000000000010e0f0f0f070000000000020fefff5f090000000000020fefff5f0c0706020000020fefff5f1f3f2f0f0500020fefff9fefffff8f0e01020fefffff9fbfffff1f05020fefff8f0f2fffff3f07020fefff6f0e1fffff4f07020fefff5f0e1fffff4f07020fefff5f0e1fffff4f07020fefff5f0e1fffff4f07010e0f0f0f090f0f0f0f050001040403000204040300'),
    'i': (6, 14, -1, 1, 18, '000104040300010e0f0f0f07020fefff5f09020fefff5f09020f3f4f1f09020fefff5f09020fefff5f09020fefff5f09020fefff5f09020fefff5f09020fefff5f09020fefff5f09010e0f0f0f07000104040300'),
    'j': (7, 16, -2, 1, 18, '0000010404030000010e0f0f0f0700020fefff5f0900020fefff5f0900020f3f4f1f0900020fefff5f0900020fefff5f0900020fefff5f0900020fefff5f0900020fefff5f0900020fefff5f0900020fefff5f09050e0fefff5f080a5fdfffef1f050a5fbfaf3f0c00050f0f0e090100'),
    'k': (12, 14, -1, 1, 35, '000104040300000000000000010e0f0f0f07000000000000020fefff5f09000000000000020fefff5f09020404040100020fefff5f0d0f0f0f0f0b00020fefff5f0f8fffef3f0b00020fefff5f8fffdf2f0c0100020fefffdfffcf1f0b010000020fefffffff7f0f04000000020fefff9fffff6f0e030000020fefff5f5fffff6f0e0300020fefff5f0f5fffff6f0e01010e0f0f0f090e0f0f0f0e01000104040300010404040100'),
    'l': (6, 14, -1, 1, 18, '000104040300010e0f0f0f07020fefff5f09020fefff5f09020fefff5f09020fefff5f09020fefff5f09020fefff5f09020fefff5f09020fefff5f09020fefff5f09020fefff5f09010e0f0f0f07000104040300'),
    'm': (15, 11, -1, 4, 54, '000104040305070501030707030000010e0f0f0f1f3f1f0e0f3f3f0f0900030fefff9fefffef4fbfffffcf0f05030fefffef8fcfffffcf8fffff5f0a030fefff8f0f6fffff2f0fcfff8f0b030fefff6f0f5fffef0f0fbfff8f0c030fefff5f0f5fffef0f0fbfff8f0c030fefff5f0f5fffef0f0fbfff8f0c030fefff5f0f5fffef0f0fbfff8f0c010e0f0f0f0c0f0f0f0e0d0f0f0f09000104040300030404020104040300'),
    'n': (11, 11, -1, 4, 37, '0001040403040706020000010e0f0f0f1f3f2f0f0500020fefff9fefffff8f0e01020fefffff9fbfffff1f05020fefff8f0f2fffff3f07020fefff6f0e1fffff4f07020fefff5f0e1fffff4f07020fefff5f0e1fffff4f07020fefff5f0e1fffff4f07010e0f0f0f090f0f0f0f050001040403000204040300'),
    'o': (11, 11, -1, 4, 36, '000000030607060300000000010b0f2f3f2f0f0a0100000c3fdfffffffcf2f0b00051fefffcf8fdfffdf0f04095fffff2f0e3fffff4f080a6fffef0f070fffff5f09095fffff2f0e3fffff4f08051fefffcf8fdfffdf0f04000c3fdfffffffcf2f0b0000010b0f2f3f2f0f0a01000000000306070603000000'),
    'p': (11, 13, -1, 4, 37, '0001040403050706020000010e0f0f0f1f3f2f0e0500020fefff9fefffff8f0f03020fefffff9fafffff4f0a020fefff8f0e0fcfff9f0d020fefff6f090dafffbf0e020fefff8f0e0fcfff9f0d020fefffff9fafffff4f0a020fefff9fefffff8f0f03020fefff5f1f3f2f0e0500020fefff5f0c0706020000020fafbf4f090000000000000c0f0f0e040000000000'),
    'q': (11, 13, -1, 4, 37, '000001050706030404030000020d1f3f2f0f0f0f0f04000d4fefffff8fffff3f07051fefffcf8fdfffff3f07095fffff2f0e4fffff3f070a6fffef0f081fffff3f07095fffff2f0e4fffff3f07051fefffcf8fdfffff3f07000d4fefffff8fffff3f0700020d1f4f2f1fffff3f070000010507091fffff3f070000000000051fbfbf2f070000000000010d0f0f0e03'),
    'r': (9, 11, -1, 4, 26, '000104040305070601010e0f0f0f1f3f1f08020fefff9fefff6f09020fefffffaf8f4f09020fefff9f0e0c0e05020fefff6f0a000000020fefff5f09000000020fefff5f09000000020fefff5f09000000010e0f0f0f07000000000104040300000000'),
    's': (10, 11, -1, 4, 31, '0000020607070604010000080f2f4f3f2f0f0b00040fafffffffffaf0d00084fffdf4f4f7f6f0d00084fffef9f7f3f0f0b00030f9fffffffffaf0f02050f0f0f3f7fffff1f05073faf6f4f7fffff1f05073fefffffffef6f0e01030e0f2f4f3f1f0e040000000306070705010000'),
    't': (10, 13, -2, 2, 25, '0000030708070200000000000d3f4f2f0b00000000010ebfff9f0d040100000d0fbfff9f0f0f0e01010fcfffffffffef0f03010f9fefffdfbfaf0f02000b0fbfff9f0f0f0c0000000ebfff9f0c00000000000eafff9f0f0f090000000d9fffefbf8f0e000000082fcfffffbf0f000000010a0f0f0f0f0c0000000000020304040100'),
    'u': (11, 11, -1, 4, 37, '0002040403000204040200020e0f0f0f090f0f0f0f04040fffff5f0e2fffff2f06040fffff4f0e2fffff2f06040fffff4f0e2fffff2f06040fffff4f0e2fffff2f06030fffff5f0f5fffff2f06020fcfffdf8fefffff2f06000c5fffffff8fffff2f0600030d1f3f1f0f0f0f0f040000010607060304040200'),
    'v': (11, 11, -1, 4, 34, '01040403000002040403000d0f0f0f09020f0f0f0f050e9fffaf0e083fffff2f06083fffef1f0f8fffaf0e01020fcfff6f0fdfff4f0900000b6fffbf4fffdf0f030000051fefffbfff7f0c000000000e9fffffff2f0600000000083fffffaf0e0100000000020f0f0f0f090000000000000204040300000000'),
    'w': (14, 11, -1, 4, 48, '0004040401020404020104040400090f0f0f0c0e0f0f0e0c0f0f0f0a0a6fffcf0f1fffff1f0fcfff6f0b072fffff1f5fffff5f1fffff2f07030fdfff4f8fefef9f4fffdf0f03000d9fff8fcfafafdf8fff9f0e00000a5fffdfff6f6fffdfff5f0a0000061fffffff3f3fffffff1f060000020fcfffef0f0fefffcf0f020000000c0f0f0f0d0d0f0f0f0c00000000010404040101040404010000'),
    'y': (11, 13, -1, 4, 34, '01040403000002040403000d0f0f0f08020f0f0f0f050e9fff9f0e083fffff1f06083fffef1f0f8fffaf0e01020fbfff7f0fdfff4f0900000a5fffdf3fffdf0f030000040fdfffcfff7f0c000000000c7fffffff1f0600000000051fefffaf0e01000000090f0fcfff4f0a000000000e8fcfffcf0f03000000000e8fbf9f2f0a0000000000090f0f0e080000000000'),
    '…': (15, 6, -1, 9, 52, '00090b0b0a070b0b0b070a0b0b0800030f7f8f2f0f5f8f5f0f2f8f7f0f03030fffff5f0fafffaf0f5fffff0f03030fffff5f0fafffaf0f5fffff0f03010e0f0f0f0e0f0f0f0e0f0f0f0e01000204040301040404010304040200'),
}

def sub_jal(t):
    """jal word to t."""
    return 3 << 26 | (t >> 2) & 0x3FFFFFF

def sub_line_w4(line):
    """A line's width in quarter pixels (the console's sum of advances)."""
    return sum(SUB_GLYPHS[c][4] for c in line)

def sub_wrap(s):
    """One line, or two lines: at the card's ' | ' marker, else balanced at a space; each must fit the sheet."""
    lim = (SUB_W - 2 * SUB_PAD - 8) * 4
    if '|' in s:
        ls = [' '.join(p.split()) for p in s.split('|')]
        assert len(ls) == 2 and all(ls) and max(map(sub_line_w4, ls)) <= lim, ('bad line break', s)
        return ls
    s = ' '.join(s.split())
    if sub_line_w4(s) <= lim: return [s]
    words = s.split(' '); best = None
    for k in range(1, len(words)):
        a, b = ' '.join(words[:k]), ' '.join(words[k:])
        m = max(sub_line_w4(a), sub_line_w4(b))
        if m <= lim and (best is None or m < best[0]): best = (m, [a, b])
    assert best, ('card too long for two lines', s)
    return best[1]

def sub_glyph_table(cards):
    """{char: glyph number} and the glyphs (w, h, xo, yo, adv4, bytes) of every character the cards use."""
    used = sorted({c for cd in cards for ln in sub_wrap(cd[3]) for c in ln})
    missing = [c for c in used if c not in SUB_GLYPHS]
    assert not missing, ('characters without a glyph', missing)
    return {c: i for i, c in enumerate(used)}, [SUB_GLYPHS[c][:5] + (bytes.fromhex(SUB_GLYPHS[c][5]),) for c in used]

def sub_render(text, gl, glyphs):
    """The console's render() in Python: (letter cover, total cover) as SUB_ROWS lists of SUB_W values 0-15;
    asserts every glyph lies inside the sheet."""
    hi = [[0] * SUB_W for _ in range(SUB_ROWS)]; o = [[0] * SUB_W for _ in range(SUB_ROWS)]
    lines = sub_wrap(text)
    for li, ln in enumerate(lines):
        top = SUB_TOP + (li + (1 if len(lines) == 1 else 0)) * SUB_LH
        gs = [glyphs[gl[c]] for c in ln]
        x4 = SUB_W * 2 - (sum(g[4] for g in gs) >> 1)
        for w, h, xo, yo, adv4, box in gs:
            gx, gy = ((x4 + 2) >> 2) + xo, top + yo
            if w:
                assert 0 <= gx and gx + w <= SUB_W and 0 <= gy and gy + h <= SUB_ROWS, (text, gx, gy)
                for r in range(h):
                    for c in range(w):
                        b = box[r * w + c]
                        hi[gy + r][gx + c] = max(hi[gy + r][gx + c], b >> 4); o[gy + r][gx + c] = max(o[gy + r][gx + c], b & 15)
            x4 += adv4
    return hi, o

def sub_pack(boxes):
    """The letters' coverage bytes packed for the console: ([packed bytes per box], the 15 values of codes 0-14).
    One 4-bit code a pixel, high nibble first; code 0 = 0, 1-14 = the most frequent other values, 15 = the byte
    follows as two more nibbles; every box starts on a byte."""
    import collections
    n = collections.Counter(b for box in boxes for b in box if b)
    val = [0] + [v for v, _ in sorted(n.items(), key=lambda t: (-t[1], t[0]))[:14]]; val += [0] * (15 - len(val))
    code = {v: i for i, v in reversed(list(enumerate(val)))}; out = []
    for box in boxes:
        nb = [x for b in box for x in ((code[b],) if b in code else (15, b >> 4, b & 15))]
        nb += [0] * (len(nb) & 1); out.append(bytes(a << 4 | b for a, b in zip(nb[::2], nb[1::2])))
    return out, val

def sub_data_c(cards):
    """C source of the subtitle data: cards, glyph-number text, the packed glyphs."""
    gl, glyphs = sub_glyph_table(cards); packed, val = sub_pack([g[5] for g in glyphs])
    gdat = bytearray(); recs_g = []
    for (w, h, xo, yo, adv4, _), box in zip(glyphs, packed):
        recs_g.append((w, h, xo, yo, adv4, len(gdat))); gdat += box
    assert len(gdat) < 0x10000
    text = bytearray(); recs = []
    for mv, start, end, en in cards:
        lines = sub_wrap(en); sub_render(en, gl, glyphs)                # bounds asserted
        assert 0 <= start <= end < 0x10000, (mv, start, end)
        recs.append((SUB_MOVIE_ID[mv], start, end, len(text)))
        for i, ln in enumerate(lines):
            if i: text.append(0xFE)
            text += bytes(gl[c] for c in ln)
        text.append(0xFF)
    L = ['typedef unsigned char u8; typedef signed char s8; typedef unsigned short u16;',
         'struct sub_card { u16 movie, start, end, text; };',
         'struct sub_glyph { u8 w, h; s8 xo, yo; u8 adv4, pad; u16 data; };',
         'const struct sub_card sub_cards[] = {%s};' % ','.join('{%d,%d,%d,%d}' % r for r in recs),
         'const u16 sub_ncards = %d;' % len(recs),
         'const u8 sub_text[] = {%s};' % ','.join(map(str, text)),
         'const struct sub_glyph sub_glyphs[] = {%s};' % ','.join('{%d,%d,%d,%d,%d,0,%d}' % r for r in recs_g),
         'const u8 sub_gval[15] = {%s};' % ','.join(map(str, val)),
         'const u8 sub_gdat[] = {%s};' % ','.join(map(str, gdat))]
    return '\n'.join(L) + '\n', dict(glyphs=len(glyphs), glyph_bytes=len(gdat), text=len(text), cards=len(recs))

@_memo
def sub_blob(cards=SUB_CARDS, workdir=None):
    """(code + data linked at SUB_BASE, info); the sheet sub_buf at SUB_BUF."""
    import tempfile
    wd = workdir or tempfile.mkdtemp(prefix='mm8sub_'); os.makedirs(wd, exist_ok=True)
    src, info = sub_data_c(cards)
    p1 = os.path.join(wd, 'mm8_subs_data.c'); open(p1, 'w').write(src)
    p2 = os.path.join(wd, 'mm8_subs.c')
    defs = dict(SUB_VER_ADDR=f'{MUS_DATA + MUS_V:#x}', SUB_ON_ADDR=f'{MUS_DATA + MUS_S:#x}', SUB_HDR=f'{SUB_HDR:#x}',
                SUB_MODE24=f'{SUB_MODE24:#x}', SUB_W=SUB_W, SUB_ROWS=SUB_ROWS, SUB_TOP=SUB_TOP, SUB_LH=SUB_LH,
                SUB_X0=SUB_X0, SUB_Y0=SUB_Y0)
    open(p2, 'w').write(''.join(f'#define {k} {v}\n' for k, v in defs.items()) + SUB_C)
    syms = dict(movie_setup=SUB_MOVIE_SETUP, dec_dct_out=SUB_DEC_DCT_OUT, load_image=SUB_LOAD_IMAGE, sub_buf=SUB_BUF)
    old = CFLAGS[:]; CFLAGS[:] = old + ['-fno-zero-initialized-in-bss', '-fno-common']
    try: data, sy = compile_c([p2, p1], SUB_BASE, syms, workdir=wd)
    finally: CFLAGS[:] = old
    end = SUB_BASE + len(data)
    past = [k for k, v in sy.items() if end <= v < 0x801D8000 and k not in syms]
    assert not past, ('.bss symbols', past)
    assert end <= SUB_LIMIT and SUB_BUF + SUB_ROWS * SUB_W <= 0x801D8000, (hex(end), hex(SUB_BUF))
    info.update(code=SUB_BASE, end=end, buf=SUB_BUF, syms=sy)
    return data, info

def sub_exe(hdr, body, cards=SUB_CARDS):
    """The grown EXE: the patched image (header + body read from LBA 23) with the hooks and the subtitle code."""
    data, info = sub_blob(cards)
    hdr, body = bytearray(hdr), bytearray(body); tsz = struct.unpack_from('<I', hdr, 0x1C)[0]
    assert struct.unpack_from('<I', hdr, 0x18)[0] == 0x800C0000 and 0x800C0000 + tsz == SUB_BASE == 0x800C0000 + len(body)
    for a, (name, orig) in SUB_CALLS.items():
        o = a - 0x800C0000; assert struct.unpack_from('<I', body, o)[0] == sub_jal(orig), hex(a)
        struct.pack_into('<I', body, o, sub_jal(info['syms'][name]))
    grow = (len(data) + 0x7FF) & ~0x7FF
    body += data + bytes(grow - len(data)); struct.pack_into('<I', hdr, 0x1C, tsz + grow)
    return bytes(hdr + body), info

def _exe_parts(disc):
    """(header, body) of the EXE as written at LBA 23."""
    hdr = disc.read(PSX_EXE_LBA, 0x800); tsz = struct.unpack_from('<I', hdr, 0x1C)[0]
    return hdr, disc.read(PSX_EXE_LBA, tsz, 0x800)

def patch_movie_subs(disc, nxt, cards=SUB_CARDS):
    """With the JP discs, applied last (after every other EXE change): the hooks and the subtitle code in a grown copy
    of the EXE placed at nxt; the ISO record SLUS_004.53 points at it (the copy at LBA 23 stays, unused)."""
    exe, info = sub_exe(*_exe_parts(disc), cards)
    n = place_file(disc, nxt, exe)
    rl, ro, ext, sz = disc.iso_record('SLUS_004.53')
    assert ext == PSX_EXE_LBA
    disc.write(rl, ro + 2, struct.pack('<I', nxt) + struct.pack('>I', nxt) + struct.pack('<I', len(exe)) + struct.pack('>I', len(exe)))
    return n, dict(subs_exe_lba=nxt, subs_exe_size=len(exe), subs_exe_sectors=n, subs_cards=info['cards'],
                   subs_glyphs=info['glyphs'], subs_end=info['end'])

def _check_subs(disc):
    """check_build, with the JP discs: the ISO record of the EXE names the grown copy = the LBA-23 EXE with the hooks
    and a fresh subtitle build."""
    rl, ro, ext, sz = disc.iso_record('SLUS_004.53')
    assert ext != PSX_EXE_LBA, 'subtitle EXE not placed'
    want = sub_exe(*_exe_parts(disc), SUB_CARDS)[0]
    assert sz == len(want) and disc.read(ext, sz) == want, 'subtitle EXE'
    return dict(subs_exe=(ext, sz))

def patch_jp_ending(disc, lba, jp, m8k, jp_sat):
    """Step 4: the JP copy of ENDING.PAC at `lba`, the credits' page state copy in DEMO.BIN and the three switch rows
    (after the movie rows)."""
    rl, ro, ext, sz = disc.iso_record('STDATA/ENDING.PAC')
    pac = jp_ending_pac(disc.read(ext, sz), jp, jp_sat)
    n = place_file(disc, lba, pac)
    d0 = disc.file_entry(PSX_DEMO_FILE)[0]
    disc.write(d0, m8k['jcred_at'], struct.pack(f'<{JP_CRED_W}I', *jp_cred_words(disc, jp, m8k['jp_cred'], jp_sat)))
    words = jp_end_rows(disc, jp, lba, len(pac), m8k['jp_cred'])
    disc.write(d0, m8k['jsw_row'] + 20 * (2 + PSX_MOVIE_N), struct.pack(f'<{len(words)}I', *words))
    return dict(jp_ending=(lba, len(pac)), jp_end_sectors=n, jp_end_song=tuple(words[8:10]))

# ---- README items 14-16, step 5: the Japanese names in the dialogue. With JAPANESE the text of the user's US disc
# says the characters' Japanese names (JPN_NAMES; Treble's is Gospel). Where the JP line says ロック, not ロックマン,
# the US line's "Megaman" becomes "Rock" (JPN_ROCK: Roll's welcome and her power-up line in the lab, Dr. Light's
# "Be careful" in the intro stage); every other "Megaman" becomes "Rockman", Wood Man's and Cut Man's Saturn lines
# included. The lab's text is in the JP title file (jp_labo_pac, loaded only with JAPANESE): there the names are
# simply swapped. A stage PAC is loaded in both versions, so its text chunk (0x12) keeps the US text byte for byte
# and carries the change for the run-time routine jpn_apply (item 13's code, after the stage loader): one more table
# entry (every offset + 2) pointing at the records at the end; a swap of the same length (Mega -> Rock, Light -> Right,
# Treble -> Gospel) is a record that writes the new letters in place, an entry whose length changes is appended whole
# and a record repoints its table entry. Everything fits in each chunk's sector padding (same PAC layout and LBA);
# the chunk grows by at most ~1 KB in RAM after the text (nothing else lives there). jpn_unpac gives back the US PAC.
JPN_NAMES = (('Megaman', 'Rockman'), ('Mega Buster', 'Rock Buster'), ('Mega Ball', 'Rock Ball'), ('Dr.Light', 'Dr.Right'),
             ('Protoman', 'Blues'), ('Bass', 'Forte'), ('Treble', 'Gospel'))
JPN_ROCK = {('LABO', 0): (0,), ('LABO', 6): (0,), ('STAGE00', 17): (1,)}     # (file, entry): the "Megaman"s that become "Rock"
JPN_ROCK_FP = {('LABO', 0): 'df2a9aabc1bf', ('LABO', 6): '48ea5153e0e3', ('STAGE00', 17): '68a6a71deef7'}
JPN_MAGIC = 0x4E4A

def _jpn_txt(s):
    """A string in the US text encoding (space = 0x7E, period = 0x7F)."""
    return s.replace(' ', '~').replace('.', '\x7f').encode('latin-1')

def _text_entries(c):
    """(n, offsets, entries) of a text chunk (u16 offset table, the entries back to back)."""
    n = struct.unpack_from('<H', c)[0] // 2; o = list(struct.unpack_from(f'<{n}H', c))
    assert o[0] == 2 * n and o == sorted(o) and o[-1] <= len(c), 'text chunk'
    return n, o, [c[a:b] for a, b in zip(o, o[1:] + [len(c)])]

def jpn_entry(e, key):
    """A text entry with the Japanese names; key = (file, entry number)."""
    rock = JPN_ROCK.get(key, ()); k = [0]
    if rock: assert fp(e) == JPN_ROCK_FP[key], key
    def mega(m):
        k[0] += 1; return b'Rock' if k[0] - 1 in rock else _jpn_txt('Rockman')
    for a, b in JPN_NAMES:
        e = re.sub(rb'(?<![A-Za-z])' + re.escape(_jpn_txt(a)) + rb'(?![a-rt-z])', mega if a == 'Megaman' else _jpn_txt(b), e)
    assert not rock or k[0] > max(rock), key
    return e

def jpn_text(c, name):
    """A text chunk with every entry's names swapped (the JP title file's)."""
    n, o, E = _text_entries(c); E2 = [jpn_entry(e, (name, i)) for i, e in enumerate(E)]
    offs = [2 * n + sum(map(len, E2[:i])) for i in range(n)]
    return struct.pack(f'<{n}H', *offs) + b''.join(E2)

def jpn_chunk(c, name):
    """A stage text chunk carrying the Japanese names for jpn_apply (see above); the US text unchanged."""
    n, o, E = _text_entries(c); end = len(c) + 2; app = b''; rec = []
    assert jpn_unchunk(c) == c, name
    for i, e in enumerate(E):
        e2 = jpn_entry(e, (name, i))
        if e2 == e: continue
        if len(e2) != len(e):
            rec.append((2 * i, struct.pack('<H', end + len(app)))); app += e2; continue
        j = 0
        while j < len(e):
            if e[j] == e2[j]: j += 1; continue
            k = j
            while k < len(e) and e[k] != e2[k]: k += 1
            rec.append((o[i] + 2 + j, e2[j:k])); j = k
    if not rec: return c
    t = end + len(app); t += t & 1
    tr = struct.pack('<2H', JPN_MAGIC, len(c)) + b''.join(struct.pack('<2H', a, len(b)) + b + bytes(len(b) & 1) for a, b in rec) + bytes(4)
    out = struct.pack(f'<{n + 1}H', *[x + 2 for x in o], t) + c[2 * n:] + app + bytes(t - end - len(app)) + tr
    assert len(out) < 0x10000 and jpn_unchunk(out) == c, name
    return out

def jpn_unchunk(c):
    """The US text of a jpn_chunk; any other text chunk unchanged."""
    m = struct.unpack_from('<H', c)[0] // 2; t = struct.unpack_from('<H', c, 2 * m - 2)[0]
    if t + 4 > len(c) or struct.unpack_from('<H', c, t)[0] != JPN_MAGIC: return c
    size = struct.unpack_from('<H', c, t + 2)[0]; n = m - 1
    return struct.pack(f'<{n}H', *[x - 2 for x in struct.unpack_from(f'<{n}H', c)]) + c[2 * m:2 * m + size - 2 * n]

def _pac_text(pac):
    """(header offset of the text chunk's size word, the chunk's offset, size, padded size) in a PSX PAC."""
    n = struct.unpack_from('<I', pac)[0]; off = 0x800
    for i in range(n):
        t, sz = struct.unpack_from('<2I', pac, 8 + 8 * i)
        if t == 0x12: return 12 + 8 * i, off, sz, (sz + 0x7FF) & ~0x7FF
        off += (sz + 0x7FF) & ~0x7FF
    raise KeyError('no text chunk')

def jpn_pac(pac, name):
    """A stage PAC whose text chunk carries the Japanese names (same size and layout)."""
    h, off, sz, pad = _pac_text(pac); c = jpn_chunk(pac[off:off + sz], name)
    assert len(c) <= pad and not any(pac[off + sz:off + pad]), name
    out = bytearray(pac); out[off:off + pad] = c + bytes(pad - len(c)); struct.pack_into('<I', out, h, len(c))
    return bytes(out)

def jpn_unpac(pac):
    """The US PAC of a jpn_pac; any other PAC unchanged."""
    h, off, sz, pad = _pac_text(pac); c = jpn_unchunk(pac[off:off + sz])
    if len(c) == sz: return pac
    out = bytearray(pac); out[off:off + pad] = c + bytes(pad - len(c)); struct.pack_into('<I', out, h, len(c))
    return bytes(out)

def patch_jp_names(disc, jp, m8k):
    """Step 5: every stage PAC's text chunk with the Japanese names' records (in place) and the pause names' switch
    rows (after the ending's). Returns info."""
    words = jp_name_rows(disc, jp)
    disc.write(disc.file_entry(PSX_DEMO_FILE)[0], m8k['jsw_row'] + 20 * (2 + PSX_MOVIE_N + JP_END_ROWS), struct.pack(f'<{len(words)}I', *words))
    rec = 0; top = 0
    for st in m8p_stages():
        ext, sz, ch = pac_locate(disc, f'STDATA/{st}.PAC'); pac = disc.read(ext, sz)
        new = jpn_pac(pac, st); h, off, csz, pad = _pac_text(new)
        assert len(new) == len(pac) and new[:off] == pac[:h] + new[h:h + 4] + pac[h + 4:off] and new[off + pad:] == pac[off + pad:], st
        disc.write(ext, 0, new[:0x800]); disc.write(ext, off, new[off:off + pad])
        rec += new != pac; top = max(top, csz)
    return dict(jpn_pacs=rec, jpn_text_max=top)

def jp_name_rows(disc, jp):
    """Step 5's boot_labo rows: each pause-name animation step (US: the MEGA frame, JP: the JP EXE's ROCK frame),
    with the next word unchanged. Checked: the JP steps sit in the same place in their animations (the step before is
    the same word on both discs) and each ROCK frame's pieces are the same in the user's US PAC as on the JP disc."""
    jr = _jp_exe_words(jp); jw = lambda a: jr(a, 1)[0]
    us5, us6 = (pac_chunks('psx', 'STAGE00')[t] for t in (5, 6))
    jc = {t: b for t, o, b in unpac_bytes(RawTrack(jp).file('STDATA/STAGE00.PAC'))}
    def frame(c5, c6, f):
        ft = struct.unpack_from('<I', c6, 4 * JPN_PAUSE_SET)[0]; n, off = struct.unpack_from('<2H', c5, ft + 4 * f)
        return c5[ft + off:ft + off + 4 * n]
    rows = []
    for a, j in zip(JPN_PAUSE_STEPS, JPN_PAUSE_JP):
        u0, u1 = disc.exe_words(a, 2); pu = disc.exe_words(a - 4, 1)[0]
        j0, j1, pj = jw(j), jw(j + 4), jw(j - 4)
        assert (pu, u1, u0 & ~0x7FFF) == (pj, j1, j0 & ~0x7FFF), 'pause name step'
        assert frame(us5, us6, j0 & 0x7FFF) == frame(jc[5], jc[6], j0 & 0x7FFF), 'pause name frame'
        rows += [a, u0, u1, j0, u1]
    return rows

# Step 5: the lab's sign (LABO.PAC chunk 0x103, drawn as 16 x 16 cells): DR. LIGHT'S LAB -> DR. RIGHT'S LAB in the JP
# title file. The sign's R (sign x 79-90) is copied over the L of LIGHT (x 108-119), rows 23-35, both on the sign's
# plain background; JPN_SIGN_CELLS = the sign cells (sign x, y) of those boxes -> their tile's (u, v) in the chunk.
JPN_SIGN_CELLS = {(64, 16): (192, 80), (80, 16): (208, 80), (96, 16): (224, 80), (112, 16): (240, 80),
                  (64, 32): (160, 96), (80, 32): (176, 96), (96, 32): (192, 96), (112, 32): (208, 96)}
JPN_SIGN_BOX = (79, 108, 23, 12, 13)                   # source x, destination x, y, width, height (sign pixels)
JPN_SIGN_FP = ('58f203486828', 'e9dc874a9957')         # the two boxes on the US disc (R, L)

def jpn_sign(c):
    """LABO.PAC chunk 0x103 with the sign's L of LIGHT replaced by its R (4 bpp, the chunk's first page)."""
    c = bytearray(c); xs, xd, y0, w, h = JPN_SIGN_BOX
    def at(x, y):
        u, v = JPN_SIGN_CELLS[(x // 16 * 16, y // 16 * 16)]; X, Y = u + x % 16, v + y % 16
        return Y * 128 + X // 2, 4 * (X & 1)
    def get(x, y): o, sh = at(x, y); return c[o] >> sh & 15
    def box(x0): return [get(x0 + i, y0 + j) for j in range(h) for i in range(w)]
    assert (fp(box(xs)), fp(box(xd))) == JPN_SIGN_FP, 'lab sign'
    for j in range(h):
        for i in range(w):
            o, sh = at(xd + i, y0 + j); c[o] = c[o] & ~(15 << sh) | get(xs + i, y0 + j) << sh
    return bytes(c)

def drop_znull(disc):
    """The new disc layout (README items 14-16, step 3): the silent last track ZNULL.DAT (CD track 3, read by
    nothing, 02a) is left off: its ISO record (the root directory's last) is cleared and the PVD volume size ends with
    END1.DA (track 2). The release writes Track 1, Track 2, with the JP discs the JP ending as Tracks 3-4, and a short
    silent last track (release_build)."""
    rl, ro, ext, sz = disc.iso_record('ZNULL.DAT'); L = disc.read(rl, 2048)[ro]
    sec = disc.read(rl, 2048); assert not any(sec[ro + L:]), 'ZNULL.DAT is not the last record'
    disc.write(rl, ro, bytes(L))
    e1 = disc.iso_record('END1.DA'); end = e1[2] + -(-e1[3] // 2048)
    assert end + 150 == ext, 'track 3 follows track 2'
    disc.write(16, 80, struct.pack('<I', end) + struct.pack('>I', end))
    return dict(volume_sectors=end)

@_memo
def jp_logo_chunks(jp):
    """README item 15: the JP disc's small game logo (the loading screens and the attract demos) in US data: one frame
    of the common sprite set (its frames = chunk 0x13, its five palettes = chunk 0x14 of COMNCHAR.PAC, LABO.PAC and
    GETDEMO.PAC, identical copies; the same frame in every stage, demo and GETDEMO file's chunk 5), drawn from chunk
    0x101 (identical in COMNCHAR / LABO). The frame is the one whose tiles are the logo cells the JP disc changes. The
    JP disc moves three of its pieces: their cells get the JP pixels moved by the same amount, so the US piece lists
    draw the JP logo unchanged. The JP disc also changes the palettes the logo uses: a palette other frames use is a
    reordering of the US colors, so the logo cells' indices are mapped to the US slots; a palette only the logo uses
    takes the JP colors. The other changed cells (fonts, unused cells) stay US.
    Returns ({0x101: chunk, 0x14: chunk}, info)."""
    import numpy as np
    d = RawTrack(jp); jcom = {t: b for t, o, b in unpac_bytes(d.file('STDATA/COMNCHAR.PAC'))}
    jst = {t: b for t, o, b in unpac_bytes(d.file('STDATA/STAGE00.PAC'))}
    us = pac_chunks('psx', 'COMNCHAR'); C = 0x101; P0 = 21
    for n_ in JP_LOGO_FILES:
        assert all(pac_chunks('psx', n_)[c_] == us[c_] for c_ in (0x13, 0x14) + ((C,) if n_ == 'LABO' else ())), n_
    assert len(us[C]) == len(jcom[C]) and len(us[0x14]) == len(jcom[0x14]) == 5 * 32, 'COMNCHAR chunks'
    diff = {P0 * 256 + t for t in range(len(us[C]) // 128) if psx_tile(us[C], t) != psx_tile(jcom[C], t)}
    def frame_pieces(blob, ft, k):
        n_, off = struct.unpack_from('<2H', blob, ft + 4 * k)
        return [struct.unpack_from('<BBbb', blob, ft + off + 4 * i) for i in range(n_)]
    U, _ = _front_sets(pac_chunks('psx', 'STAGE00')); J, _ = _front_sets(jst)
    hits = {(v[0], k, s_) for s_, v in U.items() for k, fl in enumerate(v[3]) if set(fl) & diff and min(fl) >= P0 * 256 and max(fl) < (P0 + 1) * 256}
    assert len({(ft, k) for ft, k, s_ in hits}) == 1, f'small logo frame: {hits}'
    ft, k, s_ = min(hits); base = U[s_][1]
    pu = frame_pieces(pac_chunks('psx', 'STAGE00')[5], ft, k); pj = frame_pieces(jst[5], J[s_][0], k)
    assert J[s_][1] == base and [p_[:2] for p_ in pu] == [p_[:2] for p_ in pj] and not any(p_[1] & 0xC3 for p_ in pu), 'small logo pieces'
    assert len({p_[0] for p_ in pu}) == len(pu), 'small logo: a tile used twice'
    nf = struct.unpack_from('<2H', us[0x13], 0)[1] // 4           # chunk 0x13 = the set's frame table
    assert nf == len(U[s_][3]) and frame_pieces(us[0x13], 0, k) == pu, 'common frame table (chunk 0x13)'
    names = JP_LOGO_PACS + tuple(sorted(f[:-4] for f in os.listdir(os.path.join(PSX_FILES, 'STDATA')) if f.startswith('STAGE')))
    for n_ in names:                                   # the same frame (pieces) in every file that has the set
        Sx, _ = _front_sets(pac_chunks('psx', n_)); assert Sx[s_][1] == base and frame_pieces(pac_chunks('psx', n_)[5], Sx[s_][0], k) == pu, n_
    tiles = {p_[0] + base for p_ in pu}
    allp = [f[:-4] for f in sorted(os.listdir(os.path.join(PSX_FILES, 'STDATA')))]
    allp = [n_ for n_ in allp if all(c_ in pac_chunks('psx', n_) for c_ in (5, 6, 7, 8))]
    others = [(n_, s2, k2) for n_ in allp for s2, v in _front_sets(pac_chunks('psx', n_))[0].items() for k2, f in enumerate(v[3])
              if set(f) & tiles and not (s2 == s_ and k2 == k)]
    assert not others, f'small logo cells used elsewhere: {others[:4]}'
    def cell_of(blob, t):
        c_ = np.frombuffer(psx_tile(blob, t), np.uint8); i = np.empty(256, np.uint8); i[0::2] = c_ & 15; i[1::2] = c_ >> 4
        return i.reshape(16, 16)
    pal_u = np.frombuffer(us[0x14], '<u2').reshape(5, 16); pal_j = np.frombuffer(jcom[0x14], '<u2').reshape(5, 16)
    offs = {p_[1] >> 3 & 7 for p_ in pu}
    shared = {o for k2 in range(nf) if k2 != k for p_ in frame_pieces(us[0x13], 0, k2) for o in [p_[1] >> 3 & 7]}
    new14 = bytearray(us[0x14]); remap = {}
    for o in sorted(offs):
        if o in shared:                                # other frames draw with it: the logo's slots move to the US colors
            used = set()
            for p_ in pu:
                if p_[1] >> 3 & 7 == o: used |= set(cell_of(jcom[C], p_[0] + base - P0 * 256).ravel().tolist())
            m = {0: 0}
            for v in sorted(used - {0}):
                at = [w for w in range(1, 16) if pal_u[o][w] == pal_j[o][v]]; assert at, f'small logo palette {o}: color missing'
                m[v] = v if v in at else at[0]
            remap[o] = m
        else:                                          # only the logo: the JP colors
            new14[32 * o:32 * o + 32] = jcom[0x14][32 * o:32 * o + 32]; remap[o] = None
    out = bytearray(us[C]); moved = 0
    for a_, b_ in zip(pu, pj):
        t = a_[0] + base - P0 * 256; cell = cell_of(jcom[C], t); o = a_[1] >> 3 & 7
        if remap[o]: lut = np.array([remap[o].get(v, v) for v in range(16)], np.uint8); cell = lut[cell]
        dx, dy = a_[2] - b_[2], a_[3] - b_[3]
        if dx or dy:                                   # draw at the US position what the JP piece draws at its own
            ys, xs = np.nonzero(cell)
            assert 0 <= ys.min() - dy and ys.max() - dy <= 15 and 0 <= xs.min() - dx and xs.max() - dx <= 15, 'small logo: moved piece'
            new = np.zeros_like(cell); new[ys - dy, xs - dx] = cell[ys, xs]; cell = new; moved += 1
        f_ = cell.reshape(-1); psx_put_tile(out, t, bytes((f_[0::2] | f_[1::2] << 4).astype(np.uint8)))
    return {C: bytes(out), 0x14: bytes(new14)}, dict(set=s_, frame=k, cells=len(pu), moved=moved,
                                                      remapped=sorted(o for o in remap if remap[o]), jp_palettes=sorted(o for o in remap if not remap[o]))

def jp_logo_files(jp):
    """[(disc path, (PAC bytes, info))] of the files the version switches, in disc order: the title file, then the
    other JP_LOGO_FILES."""
    return [('STDATA/LABO.PAC', jp_labo_pac(jp))] + [(f'STDATA/{n_}.PAC', jp_logo_pac(jp, n_)) for n_ in JP_LOGO_FILES if n_ != 'LABO']

@_memo
def jp_logo_pac(jp, name):
    """The JP-logo copy of LABO / COMNCHAR / GETDEMO (JP_LOGO_FILES; the title file has more, jp_labo_pac): the US file
    with jp_logo_chunks' chunks 0x101 (where the file has it) and 0x14. Returns (PAC bytes, info)."""
    new, info = jp_logo_chunks(jp); path = os.path.join(PSX_FILES, 'STDATA', name + '.PAC'); have = pac_chunks('psx', name)
    ents = [(t, new[t] if t in new and t in have else b) for t, b in pac_entries(path)]
    return pac_build(ents), info

def _boot_slice(src, w, h, cols, rows):
    """Stretch src: cols / rows = (kept first, the one repeated, kept last)."""
    import numpy as np
    def idx(n, total, spec):
        a, r, b = spec; assert n - a - b >= 0, (n, spec)
        return list(range(a)) + [r] * (n - a - b) + list(range(total - b, total))
    return src[np.ix_(idx(h, src.shape[0], rows), idx(w, src.shape[1], cols))]

def _boot_sprite_src(pac, st, fr, add):
    """A front-end sprite frame as 4-bpp indices drawn the way the game's quads draw it (first piece on top; an unflipped
    axis covers min(16, 255 - u / v) texels, a flipped one all 16), and its one palette (16 colors)."""
    import numpy as np
    ch = pac_chunks('psx', pac); ps, pal = _boot_frame(ch, st, fr)
    bx, by = min(p[2] for p in ps), min(p[3] for p in ps)
    src = np.zeros((max(p[3] for p in ps) + 16 - by, max(p[2] for p in ps) + 16 - bx), np.uint8); pals = set()
    for t, fl, px, py in reversed(ps):
        g = _boot_tile(ch, t); u, v = (t & 15) * 16, (t >> 4 & 15) * 16
        g = g[:, ::-1] if fl & 0x40 else g[:, :min(16, 255 - u)]
        g = g[::-1] if fl & 0x80 else g[:min(16, 255 - v)]
        m = g != 0; src[py - by:py - by + g.shape[0], px - bx:px - bx + g.shape[1]][m] = g[m]; pals.add(pal + add + (fl >> 3 & 7))
    assert len(pals) == 1
    return src, [int(c) for c in np.frombuffer(ch[9], '<u2').reshape(-1, 16)[pals.pop()]]

def boot_help_box():
    """The help box in BOOT_FRAME: (4-bpp indices, 16 colors, screen x, y); index 0 transparent, the opening black."""
    S = BOOT_FRAME; src, cl = _boot_sprite_src(*S['sprite'])
    W, H = S['size']; out = _boot_slice(src, W, H, S['cols'], S['rows'])
    free = [i for i in range(1, 16) if i not in set(out.flatten())]; cl[free[0]] = 0x8000   # the opening: opaque black
    f = S['fill']; o = out[f[1]:H - f[1], f[0]:W - f[0]]; o[o == 0] = free[0]
    return out, cl, S['at'][0], S['at'][1]

def _boot_help_c():
    """b_draw's lines for the help box (after the help text's sprite): its picture, then the page of both."""
    V = BOOT_VRAM; tp = f"  b_mode(TP({V['help_text'][0][0]}, {V['help_text'][0][1]}, 0, 0));\n"
    hb, _, sx, sy = boot_help_box(); cx, cy = V['help_clut']; k = V['help_split']; out = ''
    for (hx, hy), x0, w in zip(V['help'], (0, k), (k, hb.shape[1] - k)):      # its two halves, one sprite each
        assert all(hx // 64 == tx_ // 64 and hy // 256 == ty_ // 256 for tx_, ty_ in V['help_text'])   # one texture page for all
        out += f"  b_sprt({sx + x0}, {sy}, {(hx & 63) * 4}, {hy & 255}, {w}, {hb.shape[0]}, CLUT({cx}, {cy}));\n"
    return out + tp

def boot_rays():
    """The stage select's ray layer (palette indices, 320 x 240) and its palette frames (14 x 16 colors)."""
    import numpy as np
    ch = pac_chunks('psx', 'SELECT'); out = np.zeros((256, 512), np.uint8)
    for k, sn in enumerate(BOOT_RAY_SCREENS):
        for e, ent in enumerate(struct.unpack_from('<256H', ch[3], sn * 512)):
            b = ent & 0xFFF; by, bx = divmod(e, 16); t = struct.unpack_from('<H', ch[4], b * 4)[0]
            assert ch[4][b * 4 + 2] & 0x3F == BOOT_RAY_PAL - 0x40
            px = np.frombuffer(psx_tile(ch[0x103], t), np.uint8); i = np.empty(256, np.uint8); i[0::2] = px & 15; i[1::2] = px >> 4
            out[by * 16:by * 16 + 16, k * 256 + bx * 16:k * 256 + bx * 16 + 16] = i.reshape(16, 16)
    img = out[:240, :320].copy(); ys, xs = np.mgrid[0:240, 0:320]
    m = (ys >= 176) | ((xs >= 256) & (ys >= 145))           # the floor grid and the platform's corner
    img[m] = img[240 - ys[m], 318 - xs[m]]
    fr = np.frombuffer(ch[0xB], '<u2').reshape(-1, 16)
    assert fr.shape == (14, 16) and (fr[0][1:] == np.frombuffer(ch[9], '<u2').reshape(-1, 16)[BOOT_RAY_PAL][1:]).sum() >= 14
    return img, fr

def boot_layout(text, big=True):
    """[(dx, u, v)] of the font's 16 x 16 cells for `text`, the game's spacing (OPTION MODE: 9 px, an I 2 px closer to
    the letter before and the next letter 1 px closer; a space 8; the small font 8 px)."""
    out, x, prev = [], 0, None
    for c in text:
        if c == ' ': x += 8; prev = None; continue
        if big and c == 'I' and prev is not None: x -= 2
        if big and prev == 'I': x -= 1
        u, v = (BOOT_BIG if big else BOOT_SMALL)[c]; out.append((x, u, v)); x += 9 if big else 8; prev = c
    return out

def _boot_ink(ch, cells, big=True):
    """(first column, last column + 1, first row, last row + 1) of the text's visible pixels (cell coordinates)."""
    import numpy as np
    pg = _boot_page(ch); c = np.frombuffer(ch[9], '<u2').reshape(-1, 16)[BOOT_FONT_PAL[0]]
    W = max(dx for dx, u, v in cells) + 16; img = np.zeros((16, W), bool)
    for dx, u, v in cells:
        t = pg[v:v + 16, u:u + 16]; img[:, dx:dx + 16] |= (t != 0) & (c[t] != 0)
    ys, xs = np.nonzero(img); return int(xs.min()), int(xs.max()) + 1, int(ys.min()), int(ys.max()) + 1

def _boot_page(ch):
    """Unpack the boot font page of a graphics chunk into a 256x256 array of 4-bit pixels."""
    import numpy as np
    a = np.frombuffer(ch[0x102][BOOT_FONT_PAGE * 32768:(BOOT_FONT_PAGE + 1) * 32768], np.uint8).reshape(256, 128)
    i = np.empty((256, 256), np.uint8); i[:, 0::2] = a & 15; i[:, 1::2] = a >> 4; return i

@_memo
def boot_title():
    """CUSTOMIZE MODE in OPTION MODE's heading font: (16 x width palette indices, width), cropped to its ink."""
    import numpy as np
    B = BOOT_TITLE; ch = pac_chunks('psx', 'LABO')
    a = np.frombuffer(ch[0x102][B['page'] * 32768:(B['page'] + 1) * 32768], np.uint8).reshape(256, 128)
    pg = np.empty((256, 256), np.uint8); pg[:, 0::2] = a & 15; pg[:, 1::2] = a >> 4
    out = np.zeros((16, 16 * len(B['text']) + 16), np.uint8); x = 16; gap = B['gap']   # x: the next ink column (cropped below)
    for c in B['text']:
        if c == ' ': x += B['word'] - B['gap']; continue
        r, k = divmod(ord(c) - 65, 16); g = pg[16 * r:16 * r + 16, 16 * k:16 * k + 16]; m = g != 0
        xs = np.nonzero(m.any(0))[0]; l_, r_ = int(xs.min()), int(xs.max())
        out[:, x - l_:x - l_ + 16][m] = g[m]; x += r_ - l_ + 1 + gap
    xs = np.nonzero(out.any(0))[0]; out = out[:, xs.min():xs.max() + 1]
    return out, out.shape[1]

@_memo
def boot_pv():
    """The stage select's window stretched to BOOT_PV['size']: (palette-50 indices, palette-51 indices, inner rect
    (x, y, w, h) to fill black)."""
    import numpy as np
    P = BOOT_PV; ch = pac_chunks('psx', 'SELECT')
    def tile(t):
        px = np.frombuffer(psx_tile(ch[0x102], t + P['tile']), np.uint8)
        i = np.empty(256, np.uint8); i[0::2] = px & 15; i[1::2] = px >> 4; return i.reshape(16, 16)
    ps, _ = _boot_frame(ch, P['set'], P['frame'])
    x0, y0 = min(p[2] for p in ps), min(p[3] for p in ps)
    w, h = max(p[2] for p in ps) + 16 - x0, max(p[3] for p in ps) + 16 - y0
    src = np.zeros((h, w), np.uint8)                            # code = palette add * 16 + index
    for t, fl, px, py in ps:                                    # later pieces on top (the corners over the strips)
        g = tile(t)
        if fl & 0x40: g = g[:, ::-1]
        if fl & 0x80: g = g[::-1]
        m = g != 0; src[py - y0:py - y0 + 16, px - x0:px - x0 + 16][m] = ((fl >> 3 & 7) * 16 + g)[m]
    ys, xs = np.nonzero(src); src = src[ys.min():ys.max() + 1, xs.min():xs.max() + 1]; h0, w0 = src.shape
    PW, PH = P['size']; E, S, T_, K = P['ends'], P['side'], P['strip'], P['keep']
    mid = PW - 2 * E; n = (mid + 8) // 16; e = (mid - (16 * n - 8)) // 2
    def hmap(x):
        if x < E: return x
        if x >= PW - E: return x - (PW - w0)
        k = x - E - e
        if k < 0 or k >= 16 * n - 8 or k % 16 >= 8: return P['gap_col']
        return P['hole'][0] + k % 16
    def vmap(y):
        if y < K: return y
        if y >= PH - K: return y - (PH - h0)
        return P['rep_row']
    out = np.zeros((PH, PW), np.uint8)
    for y in range(PH):
        for x in range(PW):
            if y < T_: out[y, x] = src[y, hmap(x)]
            elif y >= PH - T_: out[y, x] = src[y - (PH - h0), hmap(x)]
            elif x < S: out[y, x] = src[vmap(y), x]
            elif x >= PW - S: out[y, x] = src[vmap(y), x - (PW - w0)]
    add = out >> 4; idx = out & 15
    pa = np.where(add == 2, idx, 0).astype(np.uint8); pb = np.where(add == 3, idx, 0).astype(np.uint8)
    assert set(add.ravel().tolist()) <= {0, 2, 3}, 'window palettes'   # no np.unique: it imports numpy.ma, not in the bundle
    return pa, pb, (S, T_, PW - 2 * S, PH - 2 * T_)

def _boot_4bpp(idx, hw):
    """Rows of palette indices -> u16 list of a 4-bpp VRAM image `hw` halfwords wide."""
    out = []
    for row in idx:
        r = [int(v) for v in row] + [0] * (4 * hw - len(row))
        out += [r[k] | r[k + 1] << 4 | r[k + 2] << 8 | r[k + 3] << 12 for k in range(0, 4 * hw, 4)]
    return out

# ----------------------------------------------------------------- README item 13: the ENEMY LAYOUT window's pictures
ENE_PIC = dict(stage=5, file='STAGE05B', cam=(0xC98, 0x1400), crop=(11, 13, 166), size=110,
               pal_section=3, pal_steps=(1, 7, 4, 4), pal_left=(2, 0, 1),
               sprites={(2, 0x32, None): (98, 12), (2, 0x22, 0): (39, 12), (3, 0x1A, None): (145, 5)},
               bats=((39, 2, 35, 123), (39, 2, 78, 118), (39, 1, 125, 100)), bat=(2, 0x22, 1),
               player=(28, 160, 137, 0))     # Mega Man: set-0 frame (his idle), screen position, PLAYER.PAC palette
# The scene (03 §Open plans "13 – ENEMIES row"): STAGE05B (Sword Man, second half) with the camera at `cam`, the room
# past the Flash Bomb block and two ladders up; layers 1 then 0 from the stage's chunks (screens past the B file's own
# are the A file's, left in the screen buffer by the first half), layer-0 entries with flag 2 added to what is behind
# them where the color's STP bit is set (the lamps' glow), the palette animation of script section `pal_section` at
# the given steps with `pal_left` (section, channel, step) left over from the first half; the objects of the disc's
# placement list inside the view drawn at their records with `sprites` (pool, type, variant) -> (set, frame), the
# flying bats (`bat` records) at the screen spots `bats` (set, frame, x, y); then the square `crop` (x, y, side) of
# Mega Man (`player`: set 0's frame, as the game draws him: the frame's cel, read through the EXE's cel tables from
# PLAYER.PAC's cel pool, put on the tiles from set 0's base tile on in strips of up to 16 tiles, 16 lines each), in
# front; then the square `crop` (x, y, side) of the 320 x 240 frame shrunk to `size` with a Lanczos-3 filter in integer
# arithmetic (the same bytes on every system).
ENE_PLAYER_PAL = 0x7F                  # a palette slot the scene does not use, for Mega Man's colors
ENE_CELS, ENE_FRAME_CELS = 0x8013A3F4, 0x8013A428   # u32 per cel table -> cel words (tiles << 24 | pool offset) / cel per frame

def _pal5(raw):
    """Decode raw 16-bit palette words into per-color 5-5-5-1 components, 16 colors per row."""
    import numpy as np
    v = np.frombuffer(raw, '<u2').astype(np.int64)
    return np.stack([v & 31, v >> 5 & 31, v >> 10 & 31, v >> 15 & 1], -1).reshape(-1, 16, 4)


ENE_PAL_TAB = 0x8013DFE8                # u32 per stage -> per section -> 4 palette-animation script pointers

def _palette_scripts(stage):
    """{section: [script entries (dest, frame, palettes, hold) per channel]} of a stage (the EXE's table)."""
    ex = Psx().exe; u32 = ex.u32; tab = ENE_PAL_TAB
    tabs = [u32(tab + 4 * s) for s in range(14)]
    t = tabs[stage]; nxt = min([x for x in tabs if x > t] or [t + 4]); out = {}
    for sec in range((nxt - t) // 4):
        chans = []
        for k in range(4):
            a = u32(u32(t + 4 * sec) + 4 * k); ents = []
            while True:
                e = bytes(ex.d[a - ex.b:a - ex.b + 4]); a += 4
                if e[0] == 0xFF: break
                ents.append(tuple(e))
            chans.append(ents)
        out[sec] = chans
    return out

def _layer(ch, g, X0, Y0, W, H):
    """(palette, index, flags) per pixel of layer g's grid over the rectangle."""
    import numpy as np
    grid, scr, blk, til = ch[g], ch[3], ch[4], ch[0x103]
    pal = np.zeros((H, W), np.int64); idx = np.zeros((H, W), np.int64); fl = np.zeros((H, W), np.int64)
    for py in range(Y0 // 16 * 16, Y0 + H, 16):
        for px in range(X0 // 16 * 16, X0 + W, 16):
            sn = grid[(py >> 8) * 32 + (px >> 8)]
            if not sn: continue
            k = ((py & 255) >> 4) * 16 + ((px & 255) >> 4)
            ent = struct.unpack_from('<H', scr, sn * 512 + k * 2)[0]; b = ent & 0xFFF
            p = np.frombuffer(psx_tile(til, struct.unpack_from('<H', blk, b * 4)[0]), np.uint8)
            t = np.empty(256, np.int64); t[0::2] = p & 15; t[1::2] = p >> 4; t = t.reshape(16, 16)
            y0, x0 = py - Y0, px - X0; ys = slice(max(0, y0), min(H, y0 + 16)); xs = slice(max(0, x0), min(W, x0 + 16))
            idx[ys, xs] = t[ys.start - y0:ys.stop - y0, xs.start - x0:xs.stop - x0]
            pal[ys, xs] = (blk[b * 4 + 2] & 0x3F) + 0x40; fl[ys, xs] = ent >> 12
    return pal, idx, fl

def _ene_tile(ch, t):
    """16 x 16 index array of sprite tile t (VRAM pages 8-15 = a stage's chunk 0x102)."""
    import numpy as np
    assert 8 * 256 <= t < 8 * 256 + len(ch[0x102]) // 128, 'sprite tile outside the stage chunk'
    px = np.frombuffer(psx_tile(ch[0x102], t - 8 * 256), np.uint8)
    i = np.empty(256, np.int64); i[0::2] = px & 15; i[1::2] = px >> 4; return i.reshape(16, 16)

def ene_scene(sat):
    """The 320 x 240 frame (5-bit RGB, int array (240, 320, 3)) with the Saturn's (sat) or the PSX's enemies."""
    import numpy as np
    E = ENE_PIC; X0, Y0 = E['cam']
    ch = dict(pac_chunks('psx', E['file'])); a = pac_chunks('psx', E['file'][:-1])
    ch[3] = ch[3] + a[3][len(ch[3]):]                          # the first half's screens left in the buffer
    P = _pal5(ch[9]); fr = _pal5(ch[0xB]).reshape(-1, 4); sc = _palette_scripts(E['stage'])
    def put(sec, k, j):
        d, f, n, _ = sc[sec][k][j]; P[d:d + n] = fr[f * 16:(f + n) * 16].reshape(n, 16, 4)
    put(*E['pal_left'])
    for k, j in enumerate(E['pal_steps']):
        if sc[E['pal_section']][k]: put(E['pal_section'], k, j)
    out = np.zeros((240, 320, 3), np.int64)
    p1, i1, _ = _layer(ch, 1, X0, Y0, 320, 240); o = i1 > 0; out[o] = P[p1[o], i1[o], :3]
    p0, i0, f0 = _layer(ch, 0, X0, Y0, 320, 240); c = P[p0, i0]
    semi = (i0 > 0) & (f0 == 2) & (c[..., 3] == 1); solid = (i0 > 0) & ~semi
    out[solid] = c[solid][:, :3]; out[semi] = np.minimum(out[semi] + c[semi][:, :3], 31)
    # objects
    S, _, _, F = ene_plan(E['file']); objs = []; bats = False   # the records the game loads in that mode
    for r in (S if sat else F):
        st, ty, va, po = r[:4]; x, y = struct.unpack('<2H', r[4:]); pool = 2 if po < 2 else po + 1      # pool byte 0/1 = P2, 2 = P3 ...
        if not (X0 - 0x40 <= x < X0 + 320 + 0x40 and Y0 - 0x40 <= y < Y0 + 240 + 0x40): continue
        if (pool, ty, va) == E['bat']: bats = True; continue
        sp = E['sprites'].get((pool, ty, va)) or E['sprites'].get((pool, ty, None))
        if sp: objs.append(sp + (x - X0, y - Y0))
    objs = objs[::-1] + ([b for b in E['bats']] if bats else [])
    def tile(t):
        if t in cels: return cels[t]
        return _ene_tile(ch, t)
    cels = {}
    fr_, px_, py_, ppal = E['player']; ex = Psx().exe; pl = pac_chunks('psx', 'PLAYER')
    cel = ex.d[ex.u32(ENE_FRAME_CELS) - ex.b + fr_]; w = ex.u32(ex.u32(ENE_CELS) + 4 * cel)
    base = struct.unpack_from('<H', ch[7], 0)[0]; src, n, row = w & 0xFFFFFF, w >> 24, 0
    while n:                                                    # the cel's upload: strips of up to 16 tiles
        c_ = min(n, 16); n -= c_
        b_ = np.frombuffer(pl[1][src:src + c_ * 8 * 16], np.uint8).reshape(16, c_ * 8)
        pix = np.empty((16, c_ * 16), np.int64); pix[:, 0::2] = b_ & 15; pix[:, 1::2] = b_ >> 4
        for j in range(c_): cels[base + row * 16 + j] = pix[:, 16 * j:16 * j + 16]
        src += 0x800; row += 1
    P = P.copy(); P[ENE_PLAYER_PAL] = _pal5(pl[2])[ppal]
    objs.append((0, fr_, px_, py_))
    for s_, f, x, y in objs:
        ps, pl_ = _boot_frame(ch, s_, f)
        for t, fl, px, py in reversed(ps):
            i = tile(t)
            if fl & 0x40: i = i[:, ::-1]
            if fl & 0x80: i = i[::-1]
            cc = P[ENE_PLAYER_PAL] if s_ == 0 else P[(pl_ + (fl >> 3 & 7)) & 0x7F]
            for yy in range(16):
                for xx in range(16):
                    X, Y = x + px + xx, y + py + yy
                    if i[yy, xx] and 0 <= X < 320 and 0 <= Y < 240: out[Y, X] = cc[i[yy, xx], :3]
    return out

def _lanczos(n_in, n_out, a=3, one=1 << 14):
    """Integer weights (each row sums to `one`) of a Lanczos-a resample n_in -> n_out, widened for shrinking."""
    import math, numpy as np
    sc = n_in / n_out; sup = a * sc; W = np.zeros((n_out, n_in), np.int64)
    def L(x):
        if x == 0: return 1.0
        if abs(x) >= a: return 0.0
        px = math.pi * x; return a * math.sin(px) * math.sin(px / a) / (px * px)
    for o in range(n_out):
        c = (o + 0.5) * sc - 0.5; ws = [(i, L((i - c) / sc)) for i in range(int(math.floor(c - sup)) + 1, int(math.floor(c + sup)) + 1)]
        tot = sum(w for _, w in ws); iw = {}
        for i, w in ws: j = min(max(i, 0), n_in - 1); iw[j] = iw.get(j, 0) + w / tot
        ints = {j: int(round(w * one)) for j, w in iw.items()}
        k = max(ints, key=lambda j: iw[j]); ints[k] += one - sum(ints.values())
        for j, w in ints.items(): W[o, j] = w
    return W

def ene_picture(sat):
    """The window's picture: (size, size) 15-bit colors (bit 15 clear; 0 = black, drawn over the black inside)."""
    import numpy as np
    E = ENE_PIC; x, y, n = E['crop']; img = ene_scene(sat)[y:y + n, x:x + n] * 255 // 31
    W = _lanczos(n, E['size']); one = 1 << 14
    t = np.einsum('pj,ojc->opc', W, np.einsum('oi,ijc->ojc', W, img))
    v = np.clip((t + one * one // 2) // (one * one), 0, 255)
    c5 = (v * 31 + 127) // 255
    return (c5[..., 0] | c5[..., 1] << 5 | c5[..., 2] << 10).astype(np.int64)

# ----------------------------------------------------------------- item 13: the CUSTOMIZE MODE window's MUSIC picture
# An original drawing (no game data): a CD on mid blue, PSX = black with a faint light streak, Saturn = warm silver
# with two gold / green / pink bands, a fixed beamed note bottom right (the approved design script, cd_design.py, is archived;
# this is the same drawing in integer arithmetic, so every system builds the same bytes). 110 x 110, 4 x 4 subsamples, 15-bit;
# spins one turn in 32 steps (one every 3 frames: 1.6 s). On the console: one 8-bpp image per version whose two halves
# (rows 0-54, 55-109) each have their own 256-color CLUT, one CLUT pair stored per step (the colors that do not turn
# keep their entries; the turning ones are fitted per step).
CD_PIC = dict(size=110, ss=4, steps=32, bg=(48, 88, 160), light=3,   # light from the top left: 3/8 of a turn
              r8=dict(out=424, rim=408, data=184, stack=152, hole=60),  # radii 53, 51, 23, 19, 7.5 in 1/8 px
              outline=4,                       # the note's outline: 1 px (4 subsamples)
              psx=dict(base=(10, 10, 10), rim=(56, 56, 58), hub=(34, 34, 34), stack=(18, 18, 18), grad=8, streak=10,
                       note=(190, 190, 184), outline=(42, 42, 46)),
              sat=dict(base=(172, 168, 160), rim=(118, 120, 134), hub=(150, 152, 164), stack=(196, 198, 208), grad=36,
                       sheen=8, sheen_pow=11, full=2, curve=12, tint=(200, 196, 188),
                       stops=((242, 168, 56), (188, 226, 84), (236, 116, 168), (112, 212, 128)),
                       note=(42, 42, 46), outline=(190, 190, 184)))
_TURN = 1 << 32                        # angles in 1/2^32 turn

@_memo
def _cd_atans():
    """atan(2^-i) for i = 0..33 in 1/2^32 turn, from integer series (pi by Machin's formula)."""
    P = 1 << 128
    def acot(n):
        s, t, k, n2 = 0, P // n, 0, n * n
        while t: s += t // (2 * k + 1) if k % 2 == 0 else -(t // (2 * k + 1)); t //= n2; k += 1
        return s
    pi = 16 * acot(5) - 4 * acot(239); out = [_TURN // 8]
    for i in range(1, 34):
        s, k = 0, 0
        while i * (2 * k + 1) < 128:
            t = (P >> (i * (2 * k + 1))) // (2 * k + 1); s += -t if k % 2 else t; k += 1
        out.append((s * _TURN + pi) // (2 * pi))
    return out

def _cd_cossin(a, q=30):
    """(cos, sin) of an angle in 1/2^32 turn, scaled by 2^q (integer CORDIC, normalized by an integer square root)."""
    import math
    a %= _TURN; sx = 1
    if _TURN // 4 < a <= 3 * _TURN // 4: a -= _TURN // 2; sx = -1   # rotate into [-1/4, 1/4] of a turn
    elif a > 3 * _TURN // 4: a -= _TURN
    x, y, z = 1 << 100, 0, a
    for i, t in enumerate(_cd_atans()):
        if z >= 0: x, y, z = x - (y >> i), y + (x >> i), z - t
        else: x, y, z = x + (y >> i), y - (x >> i), z + t
    m = math.isqrt(x * x + y * y)
    return sx * ((x << q) + m // 2) // m, sx * ((y << q) + m // 2) // m

def _cd_atan2(y, x):
    """Angle of (x, y) (numpy int64 arrays, not both 0) in 1/2^32 turn, 0 .. 2^32 - 1 (integer CORDIC)."""
    import numpy as np
    x = x.astype(np.int64) << 24; y = y.astype(np.int64) << 24
    neg = x < 0; z = np.where(neg, _TURN // 2, 0).astype(np.int64)
    x = np.where(neg, -x, x); y = np.where(neg, -y, y)
    for i, t in enumerate(_cd_atans()[:31]):
        d = y > 0
        x, y, z = np.where(d, x + (y >> i), x - (y >> i)), np.where(d, y - (x >> i), y + (x >> i)), np.where(d, z + t, z - t)
    return z % _TURN

def _cd_isqrt(v):
    """Integer square roots of a numpy int64 array (values below 2^52)."""
    import numpy as np
    s = np.floor(np.sqrt(v.astype(np.float64))).astype(np.int64)
    s -= s * s > v; s += (s + 1) * (s + 1) <= v
    return s

def _cd_note(x8, y8):
    """The beamed pair of eighth notes (twice the base size), subsample mask; note space in 1/80 of its units."""
    import numpy as np
    X = 5 * x8 - 1296; Y = 5 * y8 - 1680        # ((x - 32.4) / 2, (y - 42.0) / 2) in 1/80 (x = x8 / 8)
    c, s = _cd_cossin(-(22 * _TURN + 180) // 360, 14)
    m = np.zeros(x8.shape, bool); tops = []
    for hx, hy in ((-440, -3520), (480, -3320)):          # heads (-5.5, -44.0), (6.0, -41.5)
        dx, dy = X - hx, Y - hy
        u = ((dx * c + dy * s) * 1024) // (80 << 14); v = ((-dx * s + dy * c) * 1024) // (80 << 14)   # in 1/1024
        m |= (290 * u) ** 2 + (420 * v) ** 2 <= (1218 * 1024) ** 2          # (u / 4.2)^2 + (v / 2.9)^2 <= 1
        sx, top = hx + 272, hy + 1360                                        # stem at hx + 3.4, 17 high
        m |= (X >= sx - 64) & (X <= sx + 64) & (Y >= hy) & (Y <= top); tops.append((sx, top))
    (x0, y0), (x1, y1) = tops; dxs = x1 - x0
    lin = dxs * y0 + (y1 - y0) * (X - x0)                                    # dxs * yb
    m |= (X >= x0 - 64) & (X <= x1 + 64) & (dxs * Y <= lin + dxs * 24) & (dxs * Y >= lin - dxs * 288)
    return m

@_memo
def cd_frames(kind):
    """The CD's 32 steps: (32, size, size) 15-bit colors (bit 15 clear), as the archived design script cd_design.py draws them."""
    import numpy as np
    P = CD_PIC; S = P[kind]; N, SS = P['size'], P['ss']; n = N * SS; R = P['r8']; Q = 1 << 16
    iy, ix = np.mgrid[0:n, 0:n].astype(np.int64)
    x8 = 2 * ix + 1 - n; y8 = n - 2 * iy - 1                                 # subsample centers in 1/8 px, y up
    r2 = x8 * x8 + y8 * y8; rq = _cd_isqrt(r2 << 26)                          # radius in 1/2^16 px
    col = lambda c: np.array(c, np.int64) * Q
    img = np.zeros((n, n, 3), np.int64); alpha = np.zeros((n, n), bool)
    data = (r2 >= R['data'] ** 2) & (r2 < R['rim'] ** 2)
    img[(r2 >= R['rim'] ** 2) & (r2 < R['out'] ** 2)] = col(S['rim'])
    img[(r2 >= R['stack'] ** 2) & (r2 < R['data'] ** 2)] = col(S['stack'])
    img[(r2 >= R['hole'] ** 2) & (r2 < R['stack'] ** 2)] = col(S['hub'])
    ring = np.zeros((n, n), bool)
    for rr in (R['rim'], R['data'], R['stack']): ring |= ((rr - 4) ** 2 < r2) & (r2 < (rr + 4) ** 2)
    img[ring] = img[ring] * 3 // 5
    alpha[(r2 >= R['hole'] ** 2) & (r2 < R['out'] ** 2)] = True
    nm = _cd_note(x8, y8); d = nm.copy(); o = P['outline']
    for dy in range(-o, o + 1):
        for dx in range(-o, o + 1):
            if dx * dx + dy * dy <= o * o: d |= np.roll(np.roll(nm, dy, 0), dx, 1)
    img[d] = col(S['outline']); img[nm] = col(S['note']); alpha |= d
    face_at = data & ~d; fx, fy, fr = x8[face_at], y8[face_at], rq[face_at]; fring = ring[face_at]
    phi = _cd_atan2(fy, fx); cnt = alpha.reshape(N, SS, N, SS).sum((1, 3))
    bg = np.array(P['bg'], np.int64) * Q * 16 * (16 - cnt)[..., None]
    out = np.zeros((P['steps'], N, N), np.int64)
    def powq(a, e):
        p = a
        for _ in range(e - 1): p = (p * a + Q // 2) >> 16
        return p
    for k in range(P['steps']):
        rot = k * _TURN // P['steps']; c, s = _cd_cossin(rot + P['light'] * _TURN // 8)
        cq = (fx * c + fy * s) // (2 * fr); ac = np.abs(cq)                   # cos(th - light) in 1/2^16
        face = col(S['base'])[None] + (S['grad'] * cq * fr // (53 * Q))[:, None]
        if 'stops' in S:
            th = (phi - rot) % _TURN; st = np.array(S['stops'], np.int64); ns = len(st)
            t = (((th * 2 * S['full']) >> 16) + fr * S['curve'] // 1000) & 0xFFFF
            kk = t * ns; i0 = (kk >> 16) % ns; f = kk & 0xFFFF; f = ((f * f) >> 16) * (3 * Q - 2 * f) >> 16
            sh = st[i0] * (Q - f)[:, None] + st[(i0 + 1) % ns] * f[:, None]
            sh = (3 * sh + col(S['tint'])[None]) // 4
            w = powq(ac, S['sheen_pow']) * S['sheen'] // 10
            face = (face * (Q - w)[:, None] + sh * w[:, None]) >> 16
        if S.get('streak'): face = face + (powq(ac, 40) * 255 * S['streak'] // 100)[:, None]
        face = np.where(fring[:, None], face * 3 // 5, face)
        im = img.copy(); im[face_at] = face
        v = (im.reshape(N, SS, N, SS, 3).sum((1, 3)) * cnt[..., None] + bg) // (256 * Q)
        v = np.clip(v, 0, 255) >> 3
        out[k] = v[..., 0] | v[..., 1] << 5 | v[..., 2] << 10
    return out

def _cd_kmeans(X, w, K, rounds=30):
    """Deterministic weighted k-means of integer rows X (exact integer arithmetic): (assignment, integer centers)."""
    import numpy as np
    order = np.lexsort(tuple(X.T[::-1]) + (X.sum(1),))
    C = X[order[(np.arange(K) * (len(X) - 1)) // max(K - 1, 1)]].copy(); a = None
    xx = (X * X).sum(1)[:, None]
    for _ in range(rounds):
        D = xx + (C * C).sum(1)[None] - 2 * (X @ C.T)
        b = D.argmin(1)
        if a is not None and (a == b).all(): break
        a = b; sm = np.zeros(C.shape, np.int64); np.add.at(sm, a, X * w[:, None]); W = np.zeros(K, np.int64); np.add.at(W, a, w)
        nz = W > 0; C[nz] = (2 * sm[nz] + W[nz, None]) // (2 * W[nz, None])
    return a, C

@_memo
def cd_picture(kind):
    """The MUSIC picture of one version: (size, size) 8-bpp indices, (steps, 2, 256) CLUTs (top / bottom half)."""
    import numpy as np
    fr = cd_frames(kind); T, N = fr.shape[0], fr.shape[1]; h = N // 2
    idx = np.zeros((N, N), np.int64); cl = np.zeros((T, 2, 256), np.int64)
    for half, (y0, y1) in enumerate(((0, h), (h, N))):
        seq = fr[:, y0:y1].reshape(T, -1).T                                   # pixels x steps (15-bit colors)
        X = np.concatenate([seq & 31, seq >> 5 & 31, seq >> 10 & 31], 1)
        still = (seq == seq[:, :1]).all(1)
        us, ui = np.unique(seq[still, 0], return_inverse=True)
        uv, vi, cnt = np.unique(X[~still], axis=0, return_inverse=True, return_counts=True)
        K = min(256 - len(us), len(uv)); a, C = _cd_kmeans(uv, cnt.astype(np.int64), K)
        pix = np.zeros(len(seq), np.int64); pix[still] = ui; pix[~still] = len(us) + a[vi.ravel()]
        idx[y0:y1] = pix.reshape(y1 - y0, N)
        cl[:, half, :len(us)] = us[None]
        cl[:, half, len(us):len(us) + K] = (C[:, :T] | C[:, T:2 * T] << 5 | C[:, 2 * T:] << 10).T
    cl[cl == 0] = 0x8000                                                     # black stays opaque
    return idx, cl

# ----------------------------------------------------------------- the CUSTOMIZE MODE window's SUBTITLES picture
# One frame of a story movie, decoded from the user's US disc (the STR's MDEC bitstream, version 2), its left square
# shrunk to the window (the integer Lanczos-3 filter); with SUBTITLES ON the same with that frame's subtitle, drawn with
# the movie subtitles' own letters at the movie's size before the shrinking, so it keeps the movie's proportions.
SUB_PIC = dict(movie='ROCK8_1', frame=1547, crop=(0, 0, 240), dy=6)   # crop: left, top, side; the subtitle is centered in it,
                                       # dy rows below its place in the movie
# MPEG-1's DCT coefficient codes (ISO/IEC 11172-2 table B.5c): (bits, first code, (run, level) of the codes from there
# on); a sign bit follows each; 10 = end of block, 000001 = escape (6-bit run, 10-bit level)
MDEC_AC = (
    (2, 3, ((0, 1),)), (3, 3, ((1, 1),)), (4, 4, ((0, 2), (2, 1))), (5, 5, ((0, 3), (4, 1), (3, 1))),
    (6, 4, ((7, 1), (6, 1), (1, 2), (5, 1))), (7, 4, ((2, 2), (9, 1), (0, 4), (8, 1))),
    (8, 32, ((13, 1), (0, 6), (12, 1), (11, 1), (3, 2), (1, 3), (0, 5), (10, 1))),
    (10, 8, ((16, 1), (5, 2), (0, 7), (2, 3), (1, 4), (15, 1), (14, 1), (4, 2))),
    (12, 16, ((0, 11), (8, 2), (4, 3), (0, 10), (2, 4), (7, 2), (21, 1), (20, 1), (0, 9), (19, 1), (18, 1), (1, 5),
              (3, 3), (0, 8), (6, 2), (17, 1))),
    (13, 16, ((10, 2), (9, 2), (5, 3), (3, 4), (2, 5), (1, 7), (1, 6), (0, 15), (0, 14), (0, 13), (0, 12), (26, 1),
              (25, 1), (24, 1), (23, 1), (22, 1))),
    (14, 16, tuple((0, k) for k in range(31, 15, -1))),
    (15, 16, tuple((0, k) for k in range(40, 31, -1)) + tuple((1, k) for k in range(14, 7, -1))),
    (16, 16, ((1, 18), (1, 17), (1, 16), (1, 15), (6, 3), (16, 2), (15, 2), (14, 2), (13, 2), (12, 2), (11, 2), (31, 1),
              (30, 1), (29, 1), (28, 1), (27, 1))))
MDEC_Q = (2, 16, 19, 22, 26, 27, 29, 34, 16, 16, 22, 24, 27, 29, 34, 37, 19, 22, 26, 27, 29, 34, 34, 38,
          22, 22, 26, 27, 29, 34, 37, 40, 22, 26, 27, 29, 32, 35, 40, 48, 26, 27, 29, 32, 35, 40, 48, 58,
          26, 27, 29, 34, 38, 46, 56, 69, 27, 29, 35, 38, 46, 56, 69, 83)   # MPEG-1's intra matrix (rows), its DC 2

def str_frame(path, frame):
    """(width, height, bitstream) of one frame of an extracted STR (2048 bytes a sector; a video sector starts with the
    32-byte header: magic 0x0160, type 0x8001, chunk, chunks, u32 frame, u32 bytes, width, height)."""
    n = os.path.getsize(path) // 2048; got = {}; size = None
    with open(path, 'rb') as f:
        for s in range(max(0, (frame - 1) * 10 - 40), min(n, frame * 10 + 40)):   # ten sectors a frame, sound included
            f.seek(s * 2048); b = f.read(2048); magic, typ, k, cnt, fr, ln, w, h = struct.unpack_from('<4H2I2H', b)
            if (magic, typ, fr) == (0x0160, 0x8001, frame): got[k] = b[32:2048]; size = (cnt, ln, w, h)
    assert size and sorted(got) == list(range(size[0])), ('movie frame', path, frame)
    return size[2], size[3], b''.join(got[k] for k in range(size[0]))[:size[1]]

def mdec_decode(w, h, data):
    """A version-2 MDEC frame as (h, w, 3) 8-bit RGB, in integer arithmetic (every system gives the same picture)."""
    import math, numpy as np
    _, magic, qs, ver = struct.unpack_from('<4H', data)
    assert magic == 0x3800 and ver == 2 and w % 16 == 0 and h % 16 == 0, ('movie frame format', hex(magic), ver)
    tab = {(n, c0 + i): rl for n, c0, rls in MDEC_AC for i, rl in enumerate(rls)}
    body = data[8:]; body += bytes(len(body) & 1); ws = struct.unpack(f'<{len(body) // 2}H', body)
    bits = ''.join(f'{x:016b}' for x in ws); p = 0
    zz = sorted(range(64), key=lambda i: (i // 8 + i % 8, i // 8 if (i // 8 + i % 8) & 1 else i % 8))
    co = np.zeros((w * h // 256 * 6, 64), np.int64)
    for blk in range(len(co)):
        dc = int(bits[p:p + 10], 2); p += 10; co[blk, 0] = (dc - 1024 if dc & 512 else dc) * MDEC_Q[0]; k = 0
        while True:
            if bits[p:p + 2] == '10': p += 2; break
            if bits[p:p + 6] == '000001':
                run = int(bits[p + 6:p + 12], 2); lv = int(bits[p + 12:p + 22], 2); lv -= (lv & 512) << 1; p += 22
            else:
                n = 2
                while (n, int(bits[p:p + n], 2)) not in tab:
                    n += 1; assert n <= 16, 'movie frame code'
                run, lv = tab[n, int(bits[p:p + n], 2)]; p += n
                if bits[p] == '1': lv = -lv
                p += 1
            k += run + 1; assert k < 64, 'movie frame run'
            co[blk, zz[k]] = (lv * MDEC_Q[zz[k]] * qs + 4) >> 3
    C = np.array([[int(round((math.sqrt(0.125) if u == 0 else 0.5) * math.cos((2 * x + 1) * u * math.pi / 16) * 8192))
                   for u in range(8)] for x in range(8)], np.int64)
    px = np.einsum('xu,nuv,yv->nxy', C, co.reshape(-1, 8, 8), C); px = (px + (1 << 25)) >> 26
    mb = px.reshape(-1, 6, 8, 8); out = np.zeros((h, w, 3), np.int64)       # macroblocks: down each column; Cr, Cb, 4 Y
    for m, (cr, cb, y0, y1, y2, y3) in enumerate(mb):
        Y = np.block([[y0, y1], [y2, y3]]) + 128; R, B = (c.repeat(2, 0).repeat(2, 1) for c in (cr, cb))
        x_, y_ = m // (h // 16) * 16, m % (h // 16) * 16
        out[y_:y_ + 16, x_:x_ + 16] = np.stack([Y + ((22970 * R + 8192) >> 14), Y - ((5638 * B + 11700 * R + 8192) >> 14),
                                                Y + ((29032 * B + 8192) >> 14)], -1)
    return np.clip(out, 0, 255)

@_memo
def boot_sub_pics():
    """SUBTITLES' pictures: (OFF, ON) = (size, size) 15-bit colors (bit 15 clear), and the rows (first, last + 1) in which
    they differ."""
    import numpy as np
    S = SUB_PIC; x0, y0, n = S['crop']; size = ENE_PIC['size']
    img = mdec_decode(*str_frame(os.path.join(PSX_FILES, 'MOVIE', S['movie'] + '.STR'), S['frame']))
    text = [c[3] for c in SUB_CARDS if c[0] == S['movie'] and c[1] <= S['frame'] <= c[2]]; assert len(text) == 1, 'subtitle'
    hi, cov = (np.array(a, np.int64)[..., None] for a in sub_render(text[0], *sub_glyph_table(SUB_CARDS)))
    cols = np.nonzero(cov.any((0, 2)))[0]; a, b = int(cols[0]), int(cols[-1]) + 1; assert b - a <= n - 4, 'subtitle too wide'
    on = img.copy(); xs = x0 + (n - (b - a)) // 2; ys = SUB_Y0 + S['dy']; hi, cov = hi[:, a:b], cov[:, a:b]
    r = on[ys:ys + SUB_ROWS, xs:xs + b - a]; r[:] = (r * (15 - cov) + 255 * hi + 7) // 15   # as the console draws it
    W = _lanczos(n, size); one = 1 << 14; out = []
    for im in (img, on):
        t = np.einsum('pj,ojc->opc', W, np.einsum('oi,ijc->ojc', W, im[y0:y0 + n, x0:x0 + n]))
        c5 = (np.clip((t + one * one // 2) // (one * one), 0, 255) * 31 + 127) // 255
        out.append((c5[..., 0] | c5[..., 1] << 5 | c5[..., 2] << 10).astype(np.int64))
    d = np.nonzero((out[0] != out[1]).any(1))[0]
    return out[0], out[1], (int(d[0]), int(d[-1]) + 1)

@_memo
def boot_data(jp=None):
    """The boot data file (bytes) and its summary (the stamp reads v + RELEASE_VERSION); jp = the JP PSX Track 1 or None
    (without it VERSION shows ENGLISH and is locked, and only the US logo is in the data).
    Layout (little-endian): header u16 nload, nitem, npic, 0; u32 frames, load, item, piece, cd (offsets); then
    nload x (s16 x, y, w, h; u32 offset): images uploaded to VRAM (the last npic = the window's pictures, uploaded one at
    a time: ENEMY LAYOUT's PSX then Saturn, left and right halves; MUSIC's CD, PSX then Saturn; VERSION's logos;
    SUBTITLES' picture and, with the JP disc, the rows of it with the subtitle); nitem x (u16 first
    piece, count; s16 left arrow x, right arrow x, arrow y, 0): texts (MUSIC, PLAYSTATION, SATURN, PRESS START TO EXIT),
    then the version stamp (0, 0, x, y, width, 0; its picture at BOOT_VER's u, 6 rows), then item 13's ENEMY LAYOUT,
    PLAYSTATION, SATURN, then VERSION, ENGLISH, JAPANESE (JAPANESE without pieces when no JP disc), SUBTITLES, OFF, ON
    (ON without pieces when no JP disc) (rows: 0 VERSION, 1 SUBTITLES, 2 MUSIC, 3 ENEMY LAYOUT); the header's fourth u16 =
    1 when the JP disc was given;
    the window's pictures are followed by M8K_BOOT_NHELP loads: each row's help text (its two parts), one row at a time;
    pieces x (s16 x, y; u8 u, v; u16 0): the font cells; the ray palette frames (14 x 16 colors); the CD's CLUTs
    (PSX then Saturn, 32 steps x (top half, bottom half) x 256 colors)."""
    import numpy as np
    ch = pac_chunks('psx', 'LABO')
    rays, frames = boot_rays()
    p9 = np.frombuffer(ch[9], '<u2').reshape(-1, 16)
    V = BOOT_VRAM; blobs = []                                   # (x, y, w halfwords, h, u16 list)
    blobs.append(V['rays'] + (80, 240, _boot_4bpp(rays, 80)))
    from collections import deque
    def inside_of(bx):                                          # black inside: an unused index set to opaque black
        H, W = bx.shape; inside = np.zeros((H, W), bool)
        q = deque([(H // 2, W // 2)]); inside[H // 2, W // 2] = True
        while q:
            y, x = q.popleft()
            for yy, xx in ((y + 1, x), (y - 1, x), (y, x + 1), (y, x - 1)):
                if 0 <= yy < H and 0 <= xx < W and not inside[yy, xx] and bx[yy, xx] == 0: inside[yy, xx] = True; q.append((yy, xx))
        assert not inside[0].any() and not inside[-1].any() and not inside[:, 0].any() and not inside[:, -1].any(), 'box not closed'
        return inside
    S_ = BOOT_FRAME; src, bpal = _boot_sprite_src(*S_['sprite'])   # the selection box in BOOT_FRAME: the frame's 1-px
    W_, H_ = BOOT_BOX[:2]; box = np.zeros((H_, W_), np.uint8)       # margin plus one empty row top and bottom
    box[1:H_ - 1] = _boot_slice(src, W_, H_ - 2, S_['cols'], S_['rows'])
    assert (box[32:H_ - 32] == box[32]).all()                       # the drawn middle band repeats (b_draw's 64-row pieces)
    free = [i for i in range(1, 16) if i not in set(box.flatten())]
    bpal[free[0]] = 0x8000; box = box.copy(); box[inside_of(box)] = free[0]; H, W = box.shape
    blobs.append(V['box'] + ((W + 3) // 4, H, _boot_4bpp(box, (W + 3) // 4)))
    hb, hcl, _, _ = boot_help_box()                             # the help box: two 4-bpp halves, its own CLUT
    hk = V['help_split']; assert hk % 4 == 0
    hbs = [hb[:, :hk], hb[:, hk:]]
    for pos, h_ in zip(V['help'], hbs):
        blobs.append(pos + ((h_.shape[1] + 3) // 4, h_.shape[0], _boot_4bpp(h_, (h_.shape[1] + 3) // 4)))
    blobs.append(V['help_clut'] + (16, 1, hcl))
    hx, hy, hw_, hh_ = BOOT_AT['help']; b_ = BOOT_HELP['margin']; tx, ty = BOOT_AT['help_text']
    assert hx + b_ <= tx and tx + BOOT_HELP['w'] <= hx + hw_ - b_ and hy + b_ <= ty \
        and ty + BOOT_HELP['line'] * BOOT_HELP['rows'] - 1 <= hy + hh_ - b_, 'help text area'
    tx = BOOT_AT['help_text'][0]
    assert 2 * len(BOOT_HELP['text']) == M8K_BOOT_NHELP and len(BOOT_HELP['text']) == len(BOOT_AT['rows'])
    hl = BOOT_HELP['line']; hpic = np.zeros((hl * BOOT_HELP['rows'] * len(BOOT_HELP['text']), (BOOT_HELP['w'] + 7) // 4 * 4), np.uint8)
    tb = np.frombuffer(pac_chunks('psx', 'COMNCHAR')[0x101], np.uint8)[2 * 32768:2 * 32768 + 24 * 128].reshape(24, 128)
    tf = np.empty((24, 256), np.uint8); tf[:, 0::2] = tb & 15; tf[:, 1::2] = tb >> 4   # the dialogue font's first three rows
    for r_, lines in enumerate(BOOT_HELP['text']):              # each row's help: `rows` lines, centered by their ink
        assert len(lines) <= BOOT_HELP['rows']
        dy = (BOOT_HELP['rows'] - len(lines)) * hl // 2         # fewer lines: centered in the box
        for l_, line in enumerate(lines):
            ln = np.zeros((hl, 8 * len(line)), np.uint8)
            for k, c in enumerate(line):
                b_c, ddy, ddx = BOOT_HELP_DERIVED.get(c, (c, 0, 0))
                n = BOOT_HELP_CELLS.index(b_c); hcell = tf[8 * (n // 32):8 * (n // 32) + 8, 8 * (n % 32):8 * (n % 32) + 8].copy()
                if ddy or ddx:
                    hsh = np.zeros_like(hcell)
                    hsh[max(0, ddy):8 + min(0, ddy), max(0, ddx):8 + min(0, ddx)] = hcell[max(0, -ddy):8 - max(0, ddy), max(0, -ddx):8 - max(0, ddx)]
                    assert not (hcell.astype(bool) & hsh.astype(bool)).any(), ('derived cell overlaps', c)
                    hcell = hcell | hsh
                ln[:, 8 * k:8 * k + 8] = hcell
            cols = np.nonzero(ln.any(0))[0]; ln = ln[:, cols.min():cols.max() + 1]; lw = ln.shape[1]
            assert lw + 1 <= BOOT_HELP['w'], ('help line too long', line)
            x = (BOOT_HELP['w'] - lw) // 2; y = (r_ * BOOT_HELP['rows'] + l_) * hl + dy
            ox0 = BOOT_FRAME['at'][0] + BOOT_FRAME['fill'][0]; ox1 = BOOT_FRAME['at'][0] + BOOT_FRAME['size'][0] - BOOT_FRAME['fill'][0] - 1
            assert tx + x - ox0 >= BOOT_HELP['side'] and ox1 - (tx + x + lw - 1) >= BOOT_HELP['side'], ('help line too wide', line)
            hpic[y:y + hl, x:x + lw] = ln                       # the font's own shading, no shadow (as the dialogue)
    hts = [hpic[:, :256], hpic[:, 256:]]                        # 256 px + the rest (one texture page each)
    assert hts[1].shape[1] > 0 and hpic.shape[1] % 4 == 0
    RH = hl * BOOT_HELP['rows']; hblobs = []                    # one row's help at a time (uploaded with the row)
    for r_ in range(len(BOOT_HELP['text'])):
        for pos, h_ in zip(V['help_text'], hts):
            h_ = h_[r_ * RH:(r_ + 1) * RH]; hblobs.append(pos + (h_.shape[1] // 4, RH, _boot_4bpp(h_, h_.shape[1] // 4)))
    from collections import Counter
    f_, c_, n_ = BOOT_HELP['pal']
    blobs.append(V['help_text_clut'] + (16, 1, [0] + [int(c) for c in np.frombuffer(pac_chunks('psx', f_)[c_], '<u2').reshape(-1, 16)[n_][1:]]))
    news = [V['help_text'][0] + (64, RH), V['help_text'][1] + (hts[1].shape[1] // 4, RH),
            V['help_text_clut'] + (16, 1),
            V['help'][0] + ((hk + 3) // 4, hb.shape[0]), V['help'][1] + ((hb.shape[1] - hk + 3) // 4, hb.shape[0]),
            V['help_clut'] + (16, 1)]
    for x, y, w, h_ in news:
        assert x // 64 == (x + w - 1) // 64 and y // 256 == (y + h_ - 1) // 256, 'help image crosses a texture page'
        assert sum(1 for bx_, by_, bw_, bh_, _ in blobs + hblobs[:2] if bx_ < x + w and x < bx_ + bw_ and by_ < y + h_ and y < by_ + bh_) == 1, 'help VRAM overlap'
    assert BOOT_BOX_DRAW_H >= 64 and BOOT_BOX[1] - 64 >= 64, 'box band chunks'
    f0, f1 = BOOT_FONT_ROWS; pg = _boot_page(ch)
    blobs.append((V['font'][0], V['font'][1] + f0, 64, f1 - f0, _boot_4bpp(pg[f0:f1], 64)))
    arrows = np.zeros((9, 16), np.uint8)
    for y, r in enumerate(BOOT_ARROW):
        for x, c in enumerate(r):
            if c == '#': arrows[y, x] = 7; arrows[y, 12 - x] = 7      # the font's main color (white / orange)
    blobs.append(V['font'] + (4, 9, _boot_4bpp(arrows, 4)))
    # the version stamp: v + the version in BOOT_VER_FONT, the main color of the small font's PRESS START letters (as the
    # game draws them), the stage-select hint's shadow one pixel down and right
    ink = Counter(int(i) for c in BOOT_TEXT[3] if c != ' ' for i in pg[BOOT_SMALL[c][1]:BOOT_SMALL[c][1] + 16,
                                                                 BOOT_SMALL[c][0]:BOOT_SMALL[c][0] + 16].flatten() if i)
    gs = [np.array([[c == '#' for c in r] for r in BOOT_VER_FONT[ch_].split('|')]) for ch_ in 'v' + RELEASE_VERSION]
    vw = sum(g.shape[1] for g in gs) + len(gs) - 1; stamp = np.zeros((6, vw + 1), np.uint8); x = 0
    for g in gs:
        ys, xs = np.nonzero(g); stamp[ys + 1, xs + x + 1] = 2; x += g.shape[1] + 1
    x = 0
    for g in gs:
        ys, xs = np.nonzero(g); stamp[ys, xs + x] = 1; x += g.shape[1] + 1
    assert BOOT_VER['u'] >= 16 and BOOT_VER['u'] + vw + 1 <= 256, 'version stamp'
    blobs.append((V['font'][0] + BOOT_VER['u'] // 4, V['font'][1], (vw + 4) // 4, 6, _boot_4bpp(stamp, (vw + 4) // 4)))
    cl = [list(map(int, frames[0])), bpal, list(map(int, p9[BOOT_FONT_PAL[0]])), list(map(int, p9[BOOT_FONT_PAL[1]])),
          [0, int(p9[BOOT_FONT_PAL[0]][ink.most_common(1)[0][0]]), M8K_HINT_CLUT[2]] + [0] * 13]
    blobs.append((V['clut'], V['clut_y'] + 2, 80, 1, sum(cl, [])))
    # texts
    A = BOOT_AT; items, pieces = [], []
    rows = dict(enumerate(A['rows']))
    def text(t, row, kind):                                     # kind: caption, value, press
        big = kind == 'value'; cells = boot_layout(t, big); x0, x1, y0, y1 = _boot_ink(ch, cells, big)
        if kind == 'press': X, Y = A['press'][0] - x0, A['press'][1] - y0
        else:                                                    # captions (small font) over the values, all centered
            X = A['center'] - (x1 - x0) // 2 - x0; Y = rows[row] - (A['caption'] if kind == 'caption' else 0) - y0
        al, ar, ay = (X + x0 - A['gap'] - 5, X + x1 + A['gap'], rows[row] + (y1 - y0 - 9) // 2) if big else (0, 0, 0)
        items.append((len(pieces), len(cells), al, ar, ay))
        pieces.extend((X + dx, Y, u, v) for dx, u, v in cells)
    T = BOOT_TEXT
    for t, row, kind in ((T[0], 2, 'caption'), (T[1], 2, 'value'), (T[2], 2, 'value'), (T[3], None, 'press')):
        text(t, row, kind)                                      # 0-3: MUSIC, its values, PRESS START TO EXIT
    items.append((len(pieces), 0, BOOT_VER['right'] - vw, BOOT_VER['top'], vw + 1))      # 4: the version stamp
    for t, row, kind in ((T[4], 3, 'caption'), (T[1], 3, 'value'), (T[2], 3, 'value')):  # 5-7: item 13's ENEMY LAYOUT row
        text(t, row, kind)
    jpp = bool(jp)
    for t, row, kind in ((T[5], 0, 'caption'), (T[7], 0, 'value')):                     # 8-9: VERSION, ENGLISH
        text(t, row, kind)
    if jpp: text(T[8], 0, 'value')                              # 10: JAPANESE (only with the JP disc)
    else: items.append((len(pieces), 0, 0, 0, 0))
    for t, row, kind in ((T[6], 1, 'caption'), (T[9], 1, 'value')):                     # 11-12: SUBTITLES, OFF
        text(t, row, kind)
    if jpp: text(T[10], 1, 'value')                             # 13: ON (only with the JP discs)
    else: items.append((len(pieces), 0, 0, 0, 0))
    # the title and the window (CUSTOMIZE MODE layout)
    ti, tw = boot_title()
    blobs.append(V['title'] + ((tw + 3) // 4, 16, _boot_4bpp(ti, (tw + 3) // 4)))
    pa, pb, _ = boot_pv(); PW, PH = BOOT_PV['size']
    blobs.append(V['pv'][0] + ((PW + 3) // 4, PH, _boot_4bpp(pa, (PW + 3) // 4)))
    blobs.append(V['pv'][1] + ((PW + 3) // 4, PH, _boot_4bpp(pb, (PW + 3) // 4)))
    sp9 = np.frombuffer(pac_chunks('psx', 'SELECT')[9], '<u2').reshape(-1, 16)
    pvc = list(map(int, sp9[BOOT_PV['pal'] + 2]))
    f_, c_, n_ = BOOT_PV_CORNERS['pal']; red = int(np.frombuffer(pac_chunks('psx', f_)[c_], '<u2').reshape(-1, 16)[n_][BOOT_PV_CORNERS['index']])
    assert (red & 31) > 2 * (red >> 5 & 31) and (red & 31) > (red >> 10 & 31), 'corner red'   # a red entry
    rows = {int(y) for i in BOOT_PV_CORNERS['map'] for y in np.nonzero(pa == i)[0]}   # the window's corner blocks
    assert rows and all(y < 16 or y > PH - 16 for y in rows), 'corner colors elsewhere'   # in Mega Man's red
    for i, f in BOOT_PV_CORNERS['map'].items():                 # each shade: the red scaled per 5-bit channel
        c = sum(min(31, int((red >> sh & 31) * f + 0.5)) << sh for sh in (0, 5, 10)); pvc[i] = c | (pvc[i] & 0x8000)
    cl2 = [list(map(int, p9[BOOT_TITLE['pal']])), pvc, list(map(int, sp9[BOOT_PV['pal'] + 3]))]
    blobs.append((V['clut'] + 80, V['clut_y'] + 2, 48, 1, sum(cl2, [])))
    npic = 0                                                    # item 13: the window's pictures, PSX then Saturn
    for sat in (0, 1):                                          # (left and right halves; uploaded by the boot screen)
        pic = ene_picture(sat); hw = ENE_PIC['size'] // 2
        for k in (0, 1):
            blobs.append(V['pic'][k] + (hw, ENE_PIC['size'], [int(v) for v in pic[:, k * hw:(k + 1) * hw].flatten()])); npic += 1
    cdcl = []
    for kind in ('psx', 'sat'):                                         # MUSIC: the CD of each version (8 bpp)
        ix, cl = cd_picture(kind); n = CD_PIC['size']
        blobs.append(V['pic'][0] + (n // 2, n, [int(ix[y, x]) | int(ix[y, x + 1]) << 8 for y in range(n) for x in range(0, n, 2)])); npic += 1
        cdcl += [int(c) for c in cl.flatten()]
    for lg in boot_version_pics(jp):                                    # VERSION: each version's logo (left / right halves)
        hw = ENE_PIC['size'] // 2
        for k in (0, 1):
            blobs.append(V['pic'][k] + (hw, lg.shape[0], [int(v) for v in lg[:, k * hw:(k + 1) * hw].flatten()])); npic += 1
    off, on, (r0, r1) = boot_sub_pics()                                 # SUBTITLES: the movie picture (both halves), then
    for k in (0, 1):                                                    # with the JP discs (ON) the rows its subtitle covers,
        blobs.append(V['pic'][k] + (hw, ENE_PIC['size'], [int(v) for v in off[:, k * hw:(k + 1) * hw].flatten()])); npic += 1
    for k in (0, 1) if jpp else ():                                     # uploaded over it
        x, y = V['pic'][k]
        blobs.append((x, y + r0, hw, r1 - r0, [int(v) for v in on[r0:r1, k * hw:(k + 1) * hw].flatten()])); npic += 1
    blobs += hblobs                                                     # each row's help text (M8K_BOOT_NHELP loads)
    cx, cy = V['cd_clut']                                               # the CD's CLUT rows overlap no picture
    assert not any(x < cx + 256 and cx < x + w and y < cy + 2 and cy < y + h for x, y, w, h, _ in blobs), 'CD CLUT'
    n_ = lambda k: items[k][1]                                  # words per frame in b_draw (BOOT_PRIMS: 0x400 per buffer)
    words = 5 * (n_(3) + max(n_(1), n_(2)) + n_(0) + max(n_(6), n_(7)) + n_(5) + max(n_(9), n_(10)) + n_(8) + n_(11) + n_(12) + 4)
    words += 5 * (1 + 2 + -(-(BOOT_BOX_DRAW_H - 64) // 64) + 1 + 1 + 2 + 2 + 2 + 2) + 4 * 7 + 2 * 12
    assert words <= 0x400, ('boot screen primitives', words)
    hdr = 28; load_off = hdr; item_off = load_off + 12 * len(blobs); piece_off = item_off + 12 * len(items)
    frames_off = piece_off + 8 * len(pieces); cd_off = frames_off + 2 * frames.size; data_off = cd_off + 2 * len(cdcl)
    out = bytearray(struct.pack('<4H5I', len(blobs), len(items), npic, 1 if jpp else 0, frames_off, load_off, item_off, piece_off, cd_off))
    tail = bytearray(); offs = []
    for x, y, w, h, words in blobs:
        assert len(words) == w * h, (x, y, w, h, len(words))
        offs.append(data_off + len(tail)); tail += struct.pack(f'<{len(words)}H', *words)
        tail += bytes(-len(tail) % 4)                         # every LoadImage source on a word (00 item 123)
    for (x, y, w, h, words), o in zip(blobs, offs): out += struct.pack('<4hI', x, y, w, h, o)
    for it in items: out += struct.pack('<2H3hH', *it, 0)
    for x, y, u, v in pieces: out += struct.pack('<2h2BH', x, y, u, v, 0)
    out += struct.pack(f'<{frames.size}H', *map(int, frames.flatten()))
    out += struct.pack(f'<{len(cdcl)}H', *cdcl)
    assert len(out) == data_off and data_off % 4 == 0
    out += tail
    assert BOOT_BUF + len(out) <= BOOT_BUF_END, ('boot data size', hex(len(out)))
    return bytes(out), dict(boot_bytes=len(out), boot_has_ver=jpp, boot_loads=len(blobs), boot_pieces=len(pieces))

# ----------------------------------------------------------------- M8t4: the stage-select ticker (item 11's music toggles)
# Stage select (02b §Stage select): mode function 0x800FF8C4, state struct 0x8017054C (+0 state, 1 = waiting for input;
# +4 = stage under the cursor, Tengu Man = 3). Its init 0x800FF948 reloads DEMO.BIN (overlay 0) when another overlay
# is loaded, then streams file 0x72 (`jal 0x800FB9C0` at 0x800FF9C8, a0 = 0x72) and waits for it; every frame after
# that it renders through `jal 0x800F96C0` at 0x800FF92C. M8t4: the ticker overlay is part of DEMO.BIN (after the M7
# code), so it is in RAM whenever the stage select runs and the stage select's CD reads stay the game's own (an extra
# read of the ticker before file 0x72 froze real hardware intermittently with either CD loader); DEMO.BIN moves to a
# larger slot in the free sectors. The render call goes through tk_frame (first word of the ticker code). With the cursor on a portrait with a music choice, tk_frame draws the pedestal ticker ("♪ PLAYSTATION" / "♪ SATURN",
# from that level's choice) and the blinking hint under the platform ("- [SELECT] : CHANGE MUSIC -") while the stage select is on
# screen: state 1 (waiting for input), 3 (boss chosen) and 4 up to step 1 (the banner sliding in; step 3 = the white
# flash and the boss-intro screen, +1 = step). In state 1 Select flips that level's override (OV) and plays the toggle sound; mus_apply
# applies it when the stage select is left (item 11). Everything is drawn on the fade's OT entry with
# 4-bpp sprites from VRAM x 960-1023, y 256-290 (unused there).
M8K_BASE = 0x801DD000                 # highest link address checked for the ticker code (it now sits inside DEMO.BIN)
M8K_PRIMS = 0x801E8000                # 2 x 0x800 bytes of primitives (free RAM at the stage select)
M8K_INIT_CALL, M8K_INIT_FP = 0x800FF9C8, '926c3991090f'     # jal 0x800FB9C0 (stream file 0x72), a0 set in the delay slot
M8K_RENDER_CALL, M8K_RENDER_FP = 0x800FF92C, 'd6e9aa9f4173' # jal 0x800F96C0 (render the rest)
M8K_REC3_CALL, M8K_REC3_FP = 0x80134AE0, '74db13f2e1f2'     # title object init: jal 0x80105864 (delete) for record 3 =
                                     # the logo's subtitle, deleted by the US code; repointed to title_rec3 (README item 15)
M8K_REC_ALL = ((0x80134AD4, 'f314a38734ec'), (0x80134ADC, '05f187ceda9b'))   # the init's "record 3 only" branch and
                                     # its sb zero, 5(s0): both become nop, so title_rec3 runs for every title record
PSX_OBJ_ANIM, PSX_TITLE_SUBSTATE = 0x801048DC, 0x801CF844   # set an object's animation step; the title's sub-state byte
PSX_OBJ_DELETE = 0x80105864
M8K_SELECT = 0x100                    # pad bit of Select (pad pressed this frame 0x801B2958)
M8K_SOUND = 0x0E                      # common-bank sound (PCOMMON, loaded everywhere; chosen for the toggle)
M8K_TICK_GAP = 40                     # px between ticker passes; 1 px every 2 frames (30 px/s)
M8K_BLINK = (60, 60)                  # hint shown / hidden, frames (1 s / 1 s; hard switch)
M8K_HINT_XY = (202, 220)              # hint's top-left on screen (its shadow adds a row and a column): centered
                                      # under the platform, its last row inside 8 lines of overscan
M8K_INK = 0x57F1                      # ticker letters: the panel's screen green
M8K_HINT_CLUT = (0, 0x7FFF, 0x1442, 0x5AB5)   # transparent, white, dark shadow, light gray (button corners)
M8K_SPANS = ((209, 286), (208, 287), (208, 287), (207, 288), (207, 288), (207, 288), (210, 285))  # panel rows y 204-210
M8K_NOTE = ('..#..', '..##.', '..#.#', '..#..', '.##..', '###..', '.#...')
M8K_SMALL = {'S': '###|#..|###|..#|###', 'E': '###|#..|##.|#..|###', 'L': '#..|#..|#..|#..|###',
             'C': '.##|#..|#..|#..|.##', 'T': '###|.#.|.#.|.#.|.#.', 'H': '#.#|#.#|###|#.#|#.#',
             'A': '.#.|#.#|###|#.#|#.#', 'N': '#..#|##.#|#.##|#..#|#..#', 'G': '.##|#..|#.#|#.#|.##',
             'M': '#...#|##.##|#.#.#|#...#|#...#', 'U': '#.#|#.#|#.#|#.#|###', 'I': '###|.#.|.#.|.#.|###',
             '-': '...|...|###|...|...', ':': '.|#|.|#|.'}   # the hint's small letters (5 rows, own widths)

def m8k_text(word, note=False):
    """Columns (lists of 7 bools) of `word` in TEXT_FONT, 1-px letter gap; `note` puts the tool's note and 4 px first."""
    cols = [[r[x] == '#' for r in M8K_NOTE] for x in range(5)] + [[False] * 7] * 4 if note else []
    for k, ch in enumerate(word):
        g = TEXT_FONT[ch].split('|')
        cols += [[g[y][x] == '#' for y in range(7)] for x in range(5)]
        if k < len(word) - 1: cols.append([False] * 7)
    return cols

def m8k_4bpp(rows, hw):
    """4-bpp image (u16 list, `hw` halfwords per row) of index rows."""
    out = []
    for r in rows:
        for x4 in range(hw):
            out.append(sum((r[4 * x4 + k] if 4 * x4 + k < len(r) else 0) << (4 * k) for k in range(4)))
    return out

def m8k_small(text):
    """Columns (lists of 5 bools) of `text` in the small letters, 1-px gap; a space is 2 px."""
    out = []
    for k, ch in enumerate(text):
        if ch == ' ': out += [[False] * 5] * 2; continue
        g = M8K_SMALL[ch].split('|'); out += [[g[y][x] == '#' for y in range(5)] for x in range(len(g[0]))]
        if k < len(text) - 1: out.append([False] * 5)
    return out

def m8k_hint():
    """The hint line as index rows (1 white, 2 shadow, 3 gray corner): '- ', the button (15 x 4 over the small
    'SELECT'), ' : CHANGE MUSIC -', all in the small letters; 10 rows of glyphs (text on rows 3-7), the shadow one
    row and column further."""
    lab = m8k_small('SELECT'); H = 10
    btn = [[(4 <= x < 19 and y < 4) or (y >= 5 and lab[x][y - 5]) for y in range(H)] for x in range(len(lab))]
    corner = {(x, y) for x in (4, 18) for y in (0, 3)}
    lift = lambda cs: [[False] * 3 + c + [False] * 2 for c in cs]
    left = lift(m8k_small('- ')); right = lift(m8k_small(' : CHANGE MUSIC -'))
    cols = left + [[False] * H] + btn + right
    o = len(left) + 1
    w, h = len(cols) + 1, H + 1
    img = [[0] * w for _ in range(h)]
    ink = lambda x, y: 0 <= x < len(cols) and 0 <= y < H and cols[x][y]
    for x in range(len(cols)):
        for y in range(H):
            if not cols[x][y]: continue
            for dx, dy in ((1, 1), (1, 0), (0, 1)):
                if not ink(x + dx, y + dy): img[y + dy][x + dx] = 2
    for x in range(len(cols)):
        for y in range(H):
            if cols[x][y]: img[y][x] = 3 if (x - o, y) in corner else 1
    return img

M8K_C = r"""
typedef unsigned char u8; typedef unsigned short u16; typedef unsigned int u32; typedef signed short s16;
extern void render_rest(void);                 /* 0x800F96C0 */
extern void add_prim(void *ot, void *p);       /* 0x800D313C: libgpu AddPrim */
extern void load_image(void *rect, void *src); /* 0x800D3E84: libgpu LoadImage */
extern void sound_centered(int id, int a);      /* 0x800FD100 */
extern void yield_(int n);                     /* 0x800F7ECC: wait n frames */
extern void mus_apply(u32 any, u32 sat);       /* resident (item 11): every music entry = the PSX file / the Saturn bank */
#define PAD_HELD   (*(volatile u16 *)0x801B2954)
#define PAD_NEW    (*(volatile u16 *)0x801B2958)
#define DRAWBUF    (*(volatile u32 *)0x80162A8C)
#define DRAWSTRUCT (*(volatile u32 *)0x80170334)
#define SS_STATE   (*(volatile u8 *)0x8017054C)
#define SS_STEP    (*(volatile u8 *)0x8017054D)
#define SS_CUR     (*(volatile u8 *)0x80170550)
#define SS_NEXT    (*(volatile u8 *)0x8017055A)   /* state after state 3's countdown */
#define SS_PHASE   (*(volatile u8 *)0x801C336C)   /* story phase: the Wily castle is open from 5 */
#define PRIMS      ((u32 *)@PRIMS@)
#define MUS        ((volatile u8 *)@MUS@)      /* item 11's state (resident): G, then one override per portrait */
#define G_         (MUS[@G@])                  /* global choice: 0 PSX, 1 Saturn */
#define OV         (MUS + @OV@)                /* per stage-select cursor value: 0 = follow G, 1 = PSX, 2 = Saturn */
/* filled in by the build: the images */
u16 img_ps[64 * 7] __attribute__((aligned(4), section(".data"))) = {1};
u16 img_sat[64 * 7] __attribute__((aligned(4), section(".data"))) = {1};
u16 img_hint[@HINT_HW@ * @HINT_H@] __attribute__((aligned(4), section(".data"))) = {1};
static const u16 tk_l[7] = @SPAN_L@, tk_r[7] = @SPAN_R@;
static const s16 r_ps[4] = {960, 256, 64, 7}, r_sat[4] = {960, 264, 64, 7}, r_clut[4] = {960, 272, 16, 1};
static const s16 r_hint[4] = {960, 280, @HINT_HW@, @HINT_H@}, r_hclut[4] = {976, 272, 16, 1};
static const u16 clut_tk[16] = {0, @INK@}, clut_hint[16] = @HINT_CLUT@;
static u32 frames __attribute__((section(".data"))) = 0, blink __attribute__((section(".data"))) = 0;
static u8 was __attribute__((section(".data"))) = 0, prev __attribute__((section(".data"))) = 0;
static u32 is_level(u32 c) { return c < 16 && (@LEVELS@ >> c & 1); }   /* a portrait with a toggle */
static u32 eff(u32 c) { u32 o = OV[c]; return o ? o - 1 : G_; }        /* the version that level plays */
void tk_frame(void)
{
  /* shown while the stage select is on screen: waiting for input (1), the portrait chosen (3), the banner sliding
     in (4, step 1), and the fade-outs (fade 0x0B, its quads on +0x94 cover it) to a stage without the boss intro (2:
     a beaten boss, Duo's stage, the intro stage), to the Wily map (5, step 0) and to Dr. Light's lab (6). Gone from the
     boss intro's white flash on (4, step 2+) and on the Wily map (5, step 1+). Not on the visit that unlocks the Wily
     castle (its opening goes through state 3 into state 8, the unlock animation): shown from state 1 on */
  u32 st = SS_STATE, cur = SS_CUR, stp = SS_STEP, lev = is_level(cur) && (cur != 0x0A || SS_PHASE >= 5);   /* Wily: once open */
  u32 on = st == 1 || st == 2 || (st == 3 && SS_NEXT != 8) || (st == 4 && stp <= 1) || (st == 5 && stp == 0) || st == 6;
  /* the stage select leaves its input state (x on a portrait, the frame it is pressed): every music entry = that
     level's version (the global choice for anything else) until the stage select's init sets the global choice again;
     the boss-intro banner's jingle (state 3) and everything of the level come after this */
  if (prev == 1 && st != 1) mus_apply(0, lev ? eff(cur) : G_);
  prev = st;
  if (on && lev) {
    u32 *p = PRIMS + (DRAWBUF & 1) * 0x200;
    int sat = eff(cur), j;
    u32 tw, vb, P, pos, y, y0;
    if (!was) { load_image((void *)r_ps, img_ps); load_image((void *)r_sat, img_sat); load_image((void *)r_clut, (void *)clut_tk);
                load_image((void *)r_hint, img_hint); load_image((void *)r_hclut, (void *)clut_hint); was = 1; frames = 0; blink = 0; }
    else if (cur != was - 1) frames = 0;                       /* another portrait: the ticker starts again */
    was = cur + 1;
    if (st == 1 && (PAD_NEW & @SELECT@)) {
      sat ^= 1; OV[cur] = sat ? 2 : 1;
      sound_centered(@SOUND@, 0); frames = 0;
    }
    tw = sat ? @PX_SAT@ : @PX_PS@; vb = sat ? 8 : 0; P = tw + @GAP@; pos = (frames >> 1) % P;
    /* Clipped to the panel's row spans by the drawing area (E3 / E4 per row), the strip always drawn from u = 0:
       the earlier version clipped by starting at u = lo - xc, and real consoles garbled the ticker once its left
       end reached the panel edge (emulators drew it correctly). Packets go to the head of entry +0x90, so the one
       added first (the drawing area put back from the draw struct's own E3 / E4) is drawn last. Entry +0x90 is empty
       at the stage select and drawn after the screen's sprites and backgrounds (+0x70 to +0x8C) and before the fade
       task's quads (+0x94), so the ticker and the hint stay behind the opening wipe. */
    p[0] = 2 << 24; p[1] = *(volatile u32 *)(DRAWSTRUCT + 0x20); p[2] = *(volatile u32 *)(DRAWSTRUCT + 0x24);
    add_prim((void *)(DRAWSTRUCT + 0x90), p); p += 3;
    y0 = (*(volatile u32 *)(DRAWSTRUCT + 0x20) >> 10) & 0x1FF;     /* this buffer's top row in VRAM */
    for (y = 0; y < 7; y++) {
      int l = tk_l[y], r = tk_r[y];
      u32 *q = p, n = 2;
      q[1] = 0xE3u << 24 | (y0 + 204 + y) << 10 | l;
      q[2] = 0xE4u << 24 | (y0 + 204 + y) << 10 | r;
      for (j = (frames >> 1) >= P ? -1 : 0; j <= 1; j++) {   /* no earlier pass right after a (re)start */
        int xc = 289 - (int)pos + j * (int)P;
        if (xc > r || xc + (int)tw - 1 < l) continue;
        q[n + 1] = 0x65u << 24 | 0x808080;
        q[n + 2] = (204 + y) << 16 | (xc & 0xFFFF);
        q[n + 3] = (u32)(272 << 6 | 960 >> 4) << 16 | (vb + y) << 8;
        q[n + 4] = 1 << 16 | tw;
        n += 4;
      }
      if (n == 2) continue;
      q[0] = n << 24;
      add_prim((void *)(DRAWSTRUCT + 0x90), q); p += n + 1;
    }
    if (blink < @BLINK_ON@) {
      p[0] = 4 << 24; p[1] = 0x65u << 24 | 0x808080;
      p[2] = @HINT_Y@ << 16 | @HINT_X@;
      p[3] = (u32)(272 << 6 | 976 >> 4) << 16 | 24 << 8 | 0;
      p[4] = @HINT_H@ << 16 | @HINT_PX@;
      add_prim((void *)(DRAWSTRUCT + 0x90), p); p += 5;
    }
    if (++blink >= @BLINK_ON@ + @BLINK_OFF@) blink = 0;
    frames++;
    p[0] = 1 << 24; p[1] = 0xE1u << 24 | 1 << 10 | 1 << 4 | 15;     /* draw mode: texture page x 960, y 256, 4 bpp */
    add_prim((void *)(DRAWSTRUCT + 0x90), p);
  } else was = 0;
  render_rest();
}
/* Item 11's boot screen (front-end mode 0, once per power-on, before the intro movie; called by the resident boot
   hook after it loaded this overlay; 03 §Open plans item 11 "Boot screen design"). It reads the boot data (the
   pictures, read from the user's discs by the builder) through the virtual file entry boot_vfe to @BUF@, uploads them
   to VRAM x 640-1023, y 256-511 (unused before the title) and draws, back to front: the stage select's rays with
   their palette cycle, the selection box with the rows VERSION, SUBTITLES, MUSIC and ENEMY LAYOUT (a white small-font
   caption over each value; the highlighted value orange with blinking arrows), the window with the highlighted row's
   picture (VERSION: that version's title logo; SUBTITLES: a movie frame, with its subtitle when ON; MUSIC: the spinning CD of the chosen version, its CLUTs
   rewritten every @CD_STEP@ frames; ENEMY LAYOUT: that layout's scene), the help box with the highlighted row's help
   (uploaded with the row), PRESS START TO EXIT, the version stamp. The screen opens on VERSION.
   Up / Down: the row above / below, wrapping (sound @S_ROW@); Left / Right: the highlighted row's value (sound
   @S_VAL@); a locked row (VERSION without the JP discs; SUBTITLES unless VERSION is JAPANESE: OFF) has no arrows and
   plays @S_LOCK@; VERSION set to ENGLISH sets SUBTITLES to OFF. Start alone confirms (sound @S_OK@), sets the version
   byte, the subtitles byte, the global music choice and the enemies byte, fades to black and waits until every
   button is released, so the press does not skip the intro. */
typedef struct { s16 x, y, w, h; u32 off; } BLoad;
typedef struct { u16 first, n; s16 al, ar, ay, z; } BItem;
typedef struct { s16 x, y; u8 u, v; u16 z; } BPiece;
typedef struct { u16 nload, nitem, npic, z; u32 frames, load, item, piece, cd; } BHdr;
extern void file_load(int idx, void *dst);     /* 0x800FB7A4 */
extern int load_done(void);                    /* 0x800FC1E0 */
u32 boot_vfe[6] __attribute__((aligned(4), section(".data"))) = {1};   /* the builder writes the entry in here */
u32 boot_labo[@NJF@ * 5] __attribute__((aligned(4), section(".data"))) = {1}; /* the builder, per switched file
                     (LABO.PAC, COMNCHAR.PAC, GETDEMO.PAC, PCOMMON.PAC): its file-table entry address, its US (LBA,
                     size), the JP copy's (LBA, size); used only with the JP disc */
u32 boot_jmus[@JMUS_W@] __attribute__((aligned(4), section(".data"))) = {1};  /* the builder: item 11's tables (first
                     LBA and sectors of every music file and Saturn bank) for the JP sound sets; used with JAPANESE */
u32 boot_jspu[1] __attribute__((aligned(4), section(".data"))) = {1};   /* the builder: the music bank's SPU address
                     after the JP common bank */
u32 jp_cred[@JCW@] __attribute__((aligned(4), section(".data"))) = {1};   /* the builder: the credits' page state
                     with the JP page timing (JAPANESE; the credits run with this overlay loaded) */
u32 title_voice_w[4] __attribute__((aligned(4), section(".data"))) = {1};   /* the builder: the title's (count, sound),
                     then the JP title's second (count, sound) (0 without the JP disc) */
void title_voice(u32 c)                        /* the title's voice, called with the counter it counts down: the US */
{                                              /* title says its name; with JAPANESE the JP title's second line too */
  if (c == title_voice_w[0]) sound_centered(title_voice_w[1], 0);
  if (MUS[@V@] && title_voice_w[3] && c == title_voice_w[2]) sound_centered(title_voice_w[3], 0);
}
extern void psx_stream(u32 file);              /* 0x800FB9C0: stream a PAC through the dest table at @DESTP@ */
extern void vab_close(s16 id);                 /* 0x800C699C: libsnd SsVabClose */
#define BUF   ((u8 *)@BUF@)
#define OT    ((void *)(DRAWSTRUCT + 0x94))
#define CLUT(x, y) ((u32)((y) << 6 | (x) >> 4))
#define GRAY(c) ((u32)(c) << 16 | (u32)(c) << 8 | (u32)(c))
#define TP(x, y, bpp, abr) (1u << 10 | (abr) << 5 | (bpp) << 7 | ((y) >> 8) << 4 | (x) >> 6)
static u32 *bp __attribute__((section(".data"))) = 0;
static void b_mode(u32 tp) { bp[0] = 1 << 24; bp[1] = 0xE1u << 24 | tp; add_prim(OT, bp); bp += 2; }
static void b_sprt(int x, int y, int u, int v, int w, int h, u32 clut)
{
  bp[0] = 4 << 24; bp[1] = 0x65u << 24 | 0x808080; bp[2] = (u32)(y & 0xFFFF) << 16 | (x & 0xFFFF);
  bp[3] = clut << 16 | v << 8 | u; bp[4] = h << 16 | w; add_prim(OT, bp); bp += 5;
}
static void b_tile(int x, int y, int w, int h, u32 code, u32 c)   /* 0x60 opaque, 0x62 semi-transparent */
{
  bp[0] = 3 << 24; bp[1] = code << 24 | c; bp[2] = (u32)y << 16 | x; bp[3] = h << 16 | w; add_prim(OT, bp); bp += 4;
}
static void b_text(const BHdr *h, int k, u32 clut, int arrows)
{
  const BItem *it = (const BItem *)(BUF + h->item) + k;
  const BPiece *p = (const BPiece *)(BUF + h->piece) + it->first;
  u32 i;
  if (arrows && it->n) { b_sprt(it->al, it->ay, 0, 0, 5, 9, clut); b_sprt(it->ar, it->ay, 8, 0, 5, 9, clut); }
  for (i = 0; i < it->n; i++) b_sprt(p[i].x, p[i].y, p[i].u, p[i].v, 16, 16, clut);
}
/* one frame; prims added to the fade's OT entry are drawn in reverse order, so the front comes first */
static void b_draw(const BHdr *h, u32 ver, u32 sub, u32 sat, u32 ene, u32 row, u32 arrows, u32 dark)   /* arrows: bit 0 the arrows,
                                                                                  bit 1 PRESS START TO EXIT */
{
  static const u32 cl_w = CLUT(@CLUT_X@ + 32, @CLUT_Y@ + 2), cl_o = CLUT(@CLUT_X@ + 48, @CLUT_Y@ + 2);
  bp = (u32 *)@BPRIMS@ + (DRAWBUF & 1) * 0x400;
  if (dark) { b_tile(0, 0, 320, 240, 0x62, GRAY(dark)); b_mode(TP(0, 0, 0, 2)); }       /* B - F: towards black */
  { const BItem *vs = (const BItem *)(BUF + h->item) + 4;                       /* the version stamp (6 rows) */
    b_sprt(vs->al, vs->ar, @VER_U@, 0, vs->ay, 6, CLUT(@CLUT_X@ + 64, @CLUT_Y@ + 2)); }
  if (arrows & 2) b_text(h, 3, cl_w, 0);
  b_text(h, 9 + ver, row == 0 ? cl_o : cl_w, row == 0 && (arrows & 1) && h->z); b_text(h, 8, cl_w, 0);   /* VERSION */
  b_text(h, 12 + sub, row == 1 ? cl_o : cl_w, row == 1 && (arrows & 1) && h->z && ver); b_text(h, 11, cl_w, 0);   /* SUBTITLES */
  b_text(h, 1 + sat, row == 2 ? cl_o : cl_w, row == 2 && (arrows & 1)); b_text(h, 0, cl_w, 0);   /* captions white */
  b_text(h, 6 + ene, row == 3 ? cl_o : cl_w, row == 3 && (arrows & 1)); b_text(h, 5, cl_w, 0);   /* item 13: ENEMY LAYOUT */
  b_mode(TP(@FONT_X@, @FONT_Y@, 0, 0));
  { int k_, n_; u32 cb = CLUT(@CLUT_X@ + 16, @CLUT_Y@ + 2);     /* the box: its ends, its middle band in 64-row pieces */
    b_sprt(@BOX_SX@, @BOX_SY@, (@BOX_X@ & 63) * 4, @BOX_Y@ & 255, @BOX_W@, 32, cb);
    for (k_ = 0; k_ < @BOX_DH@ - 64; k_ += n_) {
      n_ = @BOX_DH@ - 64 - k_ < 64 ? @BOX_DH@ - 64 - k_ : 64;
      b_sprt(@BOX_SX@, @BOX_SY@ + 32 + k_, (@BOX_X@ & 63) * 4, (@BOX_Y@ + 32) & 255, @BOX_W@, n_, cb);
    }
    b_sprt(@BOX_SX@, @BOX_SY@ + @BOX_DH@ - 32, (@BOX_X@ & 63) * 4, (@BOX_Y@ + @BOX_H@ - 32) & 255, @BOX_W@, 32, cb); }
  b_mode(TP(@BOX_X@, @BOX_Y@, 0, 0));
  b_sprt(@HT_SX@, @HT_SY@, (@HT_X@ & 63) * 4, @HT_Y@ & 255, 256, @HT_RH@,
         CLUT(@HTC_X@, @HTC_Y@));                                                  /* the highlighted row's help */
  b_sprt(@HT_SX@ + 256, @HT_SY@, (@HT2_X@ & 63) * 4, @HT2_Y@ & 255, @HT2_W@, @HT_RH@,
         CLUT(@HTC_X@, @HTC_Y@));                                                  /* its last 256+ columns */
@HELP_BOX@
  b_sprt(@TI_SX@, @TI_SY@, 0, @TI_Y@ & 255, @TI_W@, 16, CLUT(@CLUT_X@ + 80, @CLUT_Y@ + 2));       /* CUSTOMIZE MODE */
  b_sprt(@PV_SX@, @PV_SY@, 0, @PA_Y@ & 255, @PV_W@, @PV_H@, CLUT(@CLUT_X@ + 96, @CLUT_Y@ + 2));  /* the window's frame */
  b_mode(TP(@PA_X@, @PA_Y@, 0, 0));
  b_sprt(@PV_SX@, @PV_SY@, 0, @PB_Y@ & 255, @PV_W@, @PV_H@, CLUT(@CLUT_X@ + 112, @CLUT_Y@ + 2)); /* its sprocket strips */
  b_mode(TP(@PB_X@, @PB_Y@, 0, 0));
  if (row != 2) {                         /* the window's picture: ENEMY LAYOUT's scene, SUBTITLES' movie frame or VERSION's logo (15 bpp) */
    int y = @PV_SY@ + @PI_Y@ + (row ? 0 : @LOGO_Y@), ph_ = row ? @PIC_H@ : @LOGO_H@;
    b_sprt(@PV_SX@ + @PI_X@ + @PIC_W@, y, @PIC1_X@ & 63, @PIC1_Y@ & 255, @PIC_W@, ph_, 0);
    b_mode(TP(@PIC1_X@, @PIC1_Y@, 2, 0));
    b_sprt(@PV_SX@ + @PI_X@, y, @PIC0_X@ & 63, @PIC0_Y@ & 255, @PIC_W@, ph_, 0);
    b_mode(TP(@PIC0_X@, @PIC0_Y@, 2, 0));
  } else {                                /* MUSIC's CD (8 bpp): top and bottom halves, each with its own CLUT */
    b_sprt(@PV_SX@ + @PI_X@, @PV_SY@ + @PI_Y@ + @CD_H@, (@PIC0_X@ & 63) * 2, (@PIC0_Y@ + @CD_H@) & 255, 2 * @PIC_W@, @PIC_H@ - @CD_H@, CLUT(@CDX@, @CDY@ + 1));
    b_sprt(@PV_SX@ + @PI_X@, @PV_SY@ + @PI_Y@, (@PIC0_X@ & 63) * 2, @PIC0_Y@ & 255, 2 * @PIC_W@, @CD_H@, CLUT(@CDX@, @CDY@));
    b_mode(TP(@PIC0_X@, @PIC0_Y@, 1, 0));
  }
  b_tile(@PV_SX@ + @PI_X@, @PV_SY@ + @PI_Y@, @PI_W@, @PI_H@, 0x60, 0);                          /* black inside */
  b_sprt(256, 0, 0, @RAYS_Y@ & 255, 64, 240, CLUT(@CLUT_X@, @CLUT_Y@ + 2)); b_mode(TP(@RAYS_X@ + 64, @RAYS_Y@, 0, 0));
  b_sprt(0, 0, 0, @RAYS_Y@ & 255, 256, 240, CLUT(@CLUT_X@, @CLUT_Y@ + 2)); b_mode(TP(@RAYS_X@, @RAYS_Y@, 0, 0));
  b_tile(0, 0, 320, 240, 0x60, 0);                                   /* added last = drawn first: black */
  render_rest();
  yield_(1);
}
static void b_clut(const BHdr *h, u32 sat, u32 k)                    /* the CD's CLUTs of step k */
{
  static s16 r[4] = {@CDX@, @CDY@, 256, 2};
  load_image((void *)r, BUF + h->cd + 1024 * (32 * sat + k));
}
static void b_pic(const BHdr *h, u32 row, u32 ver, u32 sub, u32 sat, u32 ene, u32 k)  /* upload the highlighted row's picture */
{                                                                             /* and help text */
  const BLoad *l = (const BLoad *)(BUF + h->load) + h->nload - @NHELP@ + 2 * row;
  load_image((void *)l, BUF + l->off); load_image((void *)(l + 1), BUF + l[1].off);
  l = (const BLoad *)(BUF + h->load) + h->nload - @NHELP@ - h->npic;
  l += row == 3 ? 2 * ene : row == 2 ? 4 + sat : row == 1 ? 8 + 2 * h->z : 6 + 2 * ver;   /* (h->z: the JP logo too) */
  load_image((void *)l, BUF + l->off);
  if (row != 2) load_image((void *)(l + 1), BUF + l[1].off); else b_clut(h, sat, k);
  if (row == 1 && sub) { load_image((void *)(l + 2), BUF + l[2].off); load_image((void *)(l + 3), BUF + l[3].off); }   /* ON */
}
/* The title objects' init ends here for every record (the title runs with DEMO.BIN loaded).
   README item 15: the US title deletes title record 3 (the logo's subtitle, an empty frame on the US disc; the JP title
   shows it): with the Japanese version the object stays and is shown again, as on the JP disc.
   Record 4 (the logo's stripe and letter shadow) reaches its finished frame only on the title's white flash (step 4,
   palette add - 1, state 3); a title set up without the fly-in (sub-state 2: back from OPTION MODE, the continue screen
   or Bonus Mode) has no flash, so both discs left it on its first frame without the shadow. It is finished here. */
extern void obj_delete(u8 *o);                 /* 0x80105864 */
extern void obj_anim(u8 *o, u32 a, u32 s);     /* 0x801048DC */
void title_rec3(u8 *o)
{
  if (o[7] == 3) { if (MUS[@V@]) o[5] = 1; else { o[5] = 0; obj_delete(o); } }
  else if (o[7] == 4 && *(volatile signed char *)@SUBST@ == 2 && o[1] == 2) { obj_anim(o, 0, 4); o[0x24]--; o[1] = 3; }
}
void boot_screen(void)
{
  const BHdr *h = (const BHdr *)BUF;
  u32 n, k, fk = 0, ver = MUS[@V@], sub = MUS[@SUBB@], sat = G_, ene = MUS[@E@], row = 0, step = 0, ph = 0, cs = 0, ck = 0;
  file_load(((u32)boot_vfe - @FILETAB@ + 11) / 12, BUF);
  while (!load_done()) yield_(1);
  for (k = 0; k < h->nload - h->npic - @NHELP@; k++) load_image((void *)((const BLoad *)(BUF + h->load) + k), BUF + ((const BLoad *)(BUF + h->load) + k)->off);
  if (!h->z) ver = 0;                                                /* without the JP discs: ENGLISH, locked */
  if (!h->z || !ver || sub > 1) sub = 0;                             /* SUBTITLES only with JAPANESE */
  b_pic(h, row, ver, sub, sat, ene, ck);
  for (n = 0; ; n++) {
    u32 key = PAD_NEW;
    if (n >= @WAIT@ && (key & 0x800)) break;                          /* Start only */
    if (key & (0x1000 | 0x4000)) {                                     /* Up / Down (wrapping) */
      row = (row + (key & 0x1000 ? 3 : 1)) & 3; b_pic(h, row, ver, sub, sat, ene, ck); sound_centered(@S_ROW@, 0); ph = 0;
    } else if (key & (0x8000 | 0x2000)) {                              /* Left / Right */
      if ((row == 1 && !(h->z && ver)) || (row == 0 && !h->z)) sound_centered(@S_LOCK@, 0);   /* locked: VERSION without */
      else {                                                           /* JP discs, SUBTITLES unless JAPANESE */
        if (row == 0) { ver ^= 1; if (!ver) sub = 0; } else if (row == 1) sub ^= 1; else if (row == 2) sat ^= 1; else ene ^= 1;
        b_pic(h, row, ver, sub, sat, ene, ck); sound_centered(@S_VAL@, 0);
      }
      ph = 0;
    }
    if (++cs >= @CD_STEP@) { cs = 0; ck = (ck + 1) & 31; b_clut(h, sat, ck); }   /* the CD turns one step */
    if (++step >= @RAY_STEP@) {                                        /* the rays' palette cycle */
      static s16 r[4] = {@CLUT_X@, @CLUT_Y@ + 2, 16, 1};
      step = 0; if (++fk >= 14) fk = 0;
      load_image((void *)r, BUF + h->frames + 32 * fk);
    }
    b_draw(h, ver, sub, sat, ene, row, (ph < @BLINK@) | (n % (2 * @PBLINK@) < @PBLINK@) << 1, 0);
    if (++ph >= 2 * @BLINK@) ph = 0;
  }
  sound_centered(@S_OK@, 0);
  G_ = sat; MUS[@V@] = ver; MUS[@SUBB@] = sub; MUS[@E@] = ene;
  if (h->z)                                                          /* the logos follow the version */
    for (k = 0; k < @NJF@ * 5; k += 5) {
      u32 *e = (u32 *)boot_labo[k];
      e[0] = boot_labo[k + 1 + 2 * ver]; e[1] = boot_labo[k + 2 + 2 * ver];
    }
  if (h->z && ver) {                                                 /* JAPANESE: the JP sound sets (music entries */
    for (k = 0; k < @JMUS_N@; k++) MUS[@PB@ + k] = ((const u8 *)boot_jmus)[k];   /* follow item 11's tables) */
    *(volatile u32 *)@REC1_SPU@ = boot_jspu[0];                     /* the music bank after the larger common bank */
  }
  for (n = 1; n <= @FADE@; n++) b_draw(h, ver, sub, sat, ene, row, 2, 255 * n / @FADE@);
  while (PAD_HELD) b_draw(h, ver, sub, sat, ene, row, 2, 255);
  b_draw(h, ver, sub, sat, ene, row, 2, 255);
  if (h->z && ver) {                                                 /* JAPANESE: reload the common sound bank (its */
    vab_close(*(volatile s16 *)@REC0_ID@);                          /* entry now names the JP copy), as the sound */
    *(volatile u32 *)@DESTP@ = @BGM_DEST@;                          /* init loads it; the music loaded with it is */
    psx_stream(@PCOMMON_FILE@);                                      /* overwritten, so it is marked unloaded */
    while (!load_done()) yield_(1);
    *(volatile u8 *)@BANKNUM@ = 0xFF;
  }
}
"""
# DEMO.BIN grows past its 9-sector slot with the ticker inside it; it moves to a slot of this many sectors in the free
# area, with room left for a test image's own additions.
PSX_DEMO_SLOT_M8K = 14
M8K_BOOT_WAIT, M8K_BOOT_BLINK, M8K_BOOT_RAY_STEP = 30, 36, 3   # frames: before Start counts; arrows shown / hidden; per ray palette step
M8K_BOOT_PRESS_BLINK = 60             # frames PRESS START TO EXIT is shown / hidden (1 s / 1 s; shown through the fade)
M8K_BOOT_CD_STEP = 3                     # frames per step of the MUSIC picture's CD (32 steps: one turn in 1.6 s)
M8K_BOOT_FADE = 30                       # the fade to black, frames
M8K_BOOT_SOUNDS = (0x14, 0x0E, 0x43, 0x39)   # PCOMMON: row, value, Start, a locked row's Left / Right
M8K_BOOT_NHELP = 8                       # the boot data's last loads: each row's help text (two parts), uploaded with the row
MUS_V = 2                                # the version byte (0 English, 1 Japanese; set by CUSTOMIZE MODE's VERSION row)
MUS_S = 0xA8                             # the subtitles byte (0 OFF, 1 ON; SUBTITLES row): the 4 bytes between the tables
                                         # and the boot hook (MUS_SATSEC + MUS_N .. MUS_CODE), unused

@_memo
def m8k_images():
    """(ticker 'PLAYSTATION' u16 list, its width, 'SATURN' list, width, hint u16 list, hint width px, hint hw)."""
    def strip(word):
        cols = m8k_text(word, note=True); w = len(cols); assert w <= 256
        return m8k_4bpp([[1 if cols[x][y] else 0 for x in range(w)] for y in range(7)], 64), w
    ps, wp = strip('PLAYSTATION'); sa, ws = strip('SATURN')
    h = m8k_hint(); hpx = len(h[0]); hhw = (hpx + 3) // 4
    return ps, wp, sa, ws, m8k_4bpp(h, hhw), hpx, hhw

def m8k_overlay(mus_apply, workdir=None, base=M8K_BASE):
    """The ticker and boot-screen code (bytes, symbols), linked at `base`; mus_apply = the resident routine's address."""
    ps, wp, sa, ws, hint, hpx, hhw = m8k_images()
    src = M8K_C
    V, A = BOOT_VRAM, BOOT_AT
    c = lambda xs: '{' + ','.join(str(x) for x in xs) + '}'
    for k, v in dict(PRIMS_=f'{M8K_PRIMS:#x}', HINT_HW_=str(hhw), HINT_H_=str(len(m8k_hint())),
                     SPAN_L_=c(l for l, r in M8K_SPANS), SPAN_R_=c(r for l, r in M8K_SPANS),
                     INK_=f'{M8K_INK:#x}', HINT_CLUT_='{' + ','.join(f'{x:#x}' for x in M8K_HINT_CLUT) + '}',
                     SELECT_=f'{M8K_SELECT:#x}', SOUND_=f'{M8K_SOUND:#x}', PX_SAT_=str(ws), PX_PS_=str(wp), GAP_=str(M8K_TICK_GAP),
                     BLINK_ON_=str(M8K_BLINK[0]), BLINK_OFF_=str(M8K_BLINK[1]), HINT_Y_=str(M8K_HINT_XY[1]),
                     HINT_X_=str(M8K_HINT_XY[0]), HINT_PX_=str(hpx), MUS_=f'{MUS_DATA:#x}', G_=str(MUS_G), OV_=str(MUS_OV),
                     LEVELS_=f'{sum(1 << c_ for c_ in MUS_LEVELS):#x}u', BUF_=f'{BOOT_BUF:#x}', FILETAB_=f'{PSX_FILETAB:#x}u',
                     E_=str(ENE_E), NJF_=str(JP_SWITCH_N), JCW_=str(JP_CRED_W), JMUS_W_=str(JP_MUS_N // 4), JMUS_N_=str(JP_MUS_N), PB_=str(MUS_PSXBASE),
                     REC1_SPU_=f'{PSX_BGM_LOAD_RECS + 16 + 12:#x}', REC0_ID_=f'{psx_rec0_id():#x}', DESTP_=f'{PSX_STREAM_DEST:#x}',
                     BGM_DEST_=f'{PSX_BGM_DEST:#x}', PCOMMON_FILE_=f'{psx_pcommon_file():#x}', BANKNUM_=f'{PSX_BANK_NUM:#x}', SUBST_=f'{PSX_TITLE_SUBSTATE:#x}', BPRIMS_=f'{BOOT_PRIMS:#x}', V_=str(MUS_V), SUBB_=str(MUS_S), NHELP_=str(M8K_BOOT_NHELP), S_LOCK_=f'{M8K_BOOT_SOUNDS[3]:#x}', WAIT_=str(M8K_BOOT_WAIT), BLINK_=str(M8K_BOOT_BLINK), PBLINK_=str(M8K_BOOT_PRESS_BLINK), RAY_STEP_=str(M8K_BOOT_RAY_STEP),
                     FADE_=str(M8K_BOOT_FADE), S_ROW_=f'{M8K_BOOT_SOUNDS[0]:#x}',
                     S_VAL_=f'{M8K_BOOT_SOUNDS[1]:#x}', S_OK_=f'{M8K_BOOT_SOUNDS[2]:#x}', VER_U_=str(BOOT_VER['u']), CLUT_X_=str(V['clut']), CLUT_Y_=str(V['clut_y']),
                     FONT_X_=str(V['font'][0]), FONT_Y_=str(V['font'][1]), BOX_X_=str(V['box'][0]), BOX_Y_=str(V['box'][1]),
                     BOX_SX_=str(A['box'][0]), BOX_SY_=str(A['box'][1]), BOX_W_=str(BOOT_BOX[0]), BOX_H_=str(BOOT_BOX[1]),
                     BOX_DH_=str(BOOT_BOX_DRAW_H), HB_SX_=str(A['help'][0]), HB_SY_=str(A['help'][1]), HB_W_=str(A['help'][2]), HB_H_=str(A['help'][3]),
                     HELP_BOX_=_boot_help_c(), HTC_X_=str(V['help_text_clut'][0]), HTC_Y_=str(V['help_text_clut'][1]),
                     HT_SX_=str(A['help_text'][0]), HT_SY_=str(A['help_text'][1]), HT_X_=str(V['help_text'][0][0]),
                     HT_Y_=str(V['help_text'][0][1]), HT_RH_=str(BOOT_HELP['line'] * BOOT_HELP['rows']),
                     HT2_X_=str(V['help_text'][1][0]), HT2_Y_=str(V['help_text'][1][1]), HT2_W_=str((BOOT_HELP['w'] + 7) // 4 * 4 - 256),
                     RAYS_X_=str(V['rays'][0]), RAYS_Y_=str(V['rays'][1]),
                     TI_SX_=str((321 - boot_title()[1]) // 2), TI_SY_=str(BOOT_TITLE['y']), TI_W_=str(boot_title()[1]),
                     TI_Y_=str(V['title'][1]), PV_SX_=str(A['pv'][0]), PV_SY_=str(A['pv'][1]), PV_W_=str(BOOT_PV['size'][0]),
                     PV_H_=str(BOOT_PV['size'][1]), PA_X_=str(V['pv'][0][0]), PA_Y_=str(V['pv'][0][1]), PB_X_=str(V['pv'][1][0]),
                     PB_Y_=str(V['pv'][1][1]), PI_X_=str(boot_pv()[2][0]), PI_Y_=str(boot_pv()[2][1]), PI_W_=str(boot_pv()[2][2]),
                     PI_H_=str(boot_pv()[2][3]), PIC_W_=str(ENE_PIC['size'] // 2), PIC_H_=str(ENE_PIC['size']),
                     PIC0_X_=str(V['pic'][0][0]), PIC0_Y_=str(V['pic'][0][1]), PIC1_X_=str(V['pic'][1][0]),
                     PIC1_Y_=str(V['pic'][1][1]), CDX_=str(V['cd_clut'][0]), CDY_=str(V['cd_clut'][1]),
                     CD_H_=str(CD_PIC['size'] // 2), CD_STEP_=str(M8K_BOOT_CD_STEP), LOGO_H_=str(boot_version_pics()[0].shape[0]),
                     LOGO_Y_=str((ENE_PIC['size'] - boot_version_pics()[0].shape[0]) // 2)).items():
        src = src.replace('@' + k[:-1] + '@', v)
    assert '@' not in src
    data, sy = m7_compile([('ticker.c', src)], 'ticker', base,
                          dict(render_rest=0x800F96C0, add_prim=0x800D313C, load_image=0x800D3E84, sound_centered=0x800FD100,
                               yield_=PSX_YIELD, mus_apply=mus_apply, file_load=0x800FB7A4, load_done=PSX_LOAD_DONE, obj_delete=PSX_OBJ_DELETE,
                               obj_anim=PSX_OBJ_ANIM, psx_stream=PSX_STREAM, vab_close=PSX_VAB_CLOSE),
                          'tk_frame', workdir and os.path.join(workdir, 'm8k_ticker'))
    assert sy['tk_frame'] == base and base + len(data) <= M8K_PRIMS, 'ticker overlay'
    out = bytearray(data)
    def put(sym, words, fmt):
        o = sy[sym] - base; b = struct.pack(f'<{len(words)}{fmt}', *words); out[o:o + len(b)] = b
    put('img_ps', ps, 'H'); put('img_sat', sa, 'H'); put('img_hint', hint, 'H'); put('boot_vfe', [0] * 6, 'I'); put('boot_labo', [0] * 5 * JP_SWITCH_N, 'I')
    put('boot_jmus', [0] * (JP_MUS_N // 4), 'I'); put('boot_jspu', [0], 'I'); put('jp_cred', [0] * JP_CRED_W, 'I'); put('title_voice_w', [0] * 4, 'I')
    return bytes(out), sy

def m8k_demo_tail(demo_len, workdir=None):
    """What M8t4 appends to DEMO.BIN (`demo_len` bytes so far): padding, then the ticker and boot-screen code linked
    where it lands (it calls the resident mus_apply). Returns (bytes, info)."""
    out = bytes(-demo_len % 16)
    base = Psx.OVL_BASE + demo_len + len(out)
    ovl, sy = m8k_overlay(resident_block(workdir)[1]['mus_apply'], workdir, base)
    vf = (sy['boot_vfe'] - PSX_FILETAB + 11) // 12                 # the boot data's virtual file entry (inside boot_vfe)
    return out + ovl, dict(tk_frame=base, tk_ovl_size=len(ovl), boot_screen=sy['boot_screen'], boot_vf=vf,
                           title_rec3=sy['title_rec3'], boot_vf_off=len(out) + PSX_FILETAB + 12 * vf - base, boot_labo_off=len(out) + sy['boot_labo'] - base,
                           boot_jmus_off=len(out) + sy['boot_jmus'] - base, boot_jspu_off=len(out) + sy['boot_jspu'] - base, jcred_off=len(out) + sy['jp_cred'] - base, jp_cred=sy['jp_cred'],
                           tv_off=len(out) + sy['title_voice_w'] - base, title_voice=sy['title_voice'])

def patch_m8_ticker(disc, lba, workdir=None, jp=None):
    """M8t4 / item 11: the ticker and boot-screen code appended to DEMO.BIN (patch_m7a's, disc.m7_demo; after the M7
    code), DEMO.BIN written to a PSX_DEMO_SLOT_M8K-sector slot at the free sectors at `lba` (file-table entry 8 and its
    ISO record), the stage-select render call repointed to tk_frame. The init's stream of file 0x72 stays the game's.
    The boot screen's data (boot_data(jp): jp = the JP PSX Track 1 or None) follows the slot; DEMO.BIN's virtual entry
    boot_vf points at it."""
    rd = lambda a: disc.exe_words(a, 1)[0]
    assert fp(rd(M8K_INIT_CALL)) == M8K_INIT_FP and fp(rd(M8K_RENDER_CALL)) == M8K_RENDER_FP, 'stage-select calls'
    assert fp(rd(M8K_REC3_CALL)) == M8K_REC3_FP and rd(M8K_REC3_CALL) == 3 << 26 | (PSX_OBJ_DELETE >> 2) & 0x3FFFFFF, 'title record 3 delete'
    assert all(fp(rd(a)) == f for a, f in M8K_REC_ALL), 'title init: record 3 branch'
    e = disc.file_entry(PSX_DEMO_FILE)
    demo = disc.m7_demo                          # DEMO.BIN as patch_m7a built it (not written to the original slot)
    m7len = len(demo)
    tail, info = m8k_demo_tail(len(demo), workdir)
    bdata, binfo = boot_data(jp)
    blba = lba + PSX_DEMO_SLOT_M8K
    o = len(demo) + info['boot_vf_off']
    demo = demo + tail
    assert demo[o:o + 12] == bytes(12)
    demo = demo[:o] + struct.pack('<3I', blba, len(bdata), 0) + demo[o + 12:]
    jfiles = jp_logo_files(jp) if jp else None             # README item 15: the JP-logo files after the boot data
    if jfiles:
        ol = len(demo) - len(tail) + info['boot_labo_off']; assert demo[ol:ol + 20 * len(jfiles)] == bytes(20 * len(jfiles))
        jlba = l_ = blba + (len(bdata) + 2047) // 2048; words = []
        for name, (b_, i_) in jfiles:
            rl_, ro_, ext_, sz_ = disc.iso_record(name)
            li = [i for i in range(PSX_FILE_COUNT) if disc.file_entry(i)[:2] == (ext_, sz_)]; assert len(li) == 1, name
            words += [PSX_FILETAB + 12 * li[0], ext_, sz_, l_, len(b_)]; l_ += (len(b_) + 2047) // 2048
        demo = demo[:ol] + struct.pack(f'<{len(words)}I', *words) + demo[ol + 4 * len(words):]
    to_ = m7len + info['tv_off']; assert demo[to_:to_ + 16] == bytes(16)   # the title's voice (with JAPANESE its 2nd line)
    demo = demo[:to_] + struct.pack('<4I', *title_voice_words(disc, jp)) + demo[to_ + 16:]
    disc.exe_write_words(M8K_TITLE_VOICE, [3 << 26 | (info['title_voice'] >> 2) & 0x3FFFFFF, m_r(3, 0, 4, 0, 0x21), 0, 0, 0])   # jal title_voice; addu a0, v1, zero
    slot = PSX_DEMO_SLOT_M8K * 2048
    assert len(demo) <= slot, f'DEMO.BIN grows to {len(demo):#x}'
    nsec = place_file(disc, lba, demo + bytes(slot - len(demo)))
    disc.set_file_entry(PSX_DEMO_FILE, lba, len(demo))
    rl, ro, ext, sz = disc.iso_record('OVL/DEMO.BIN')
    assert ext == e[0]
    disc.write(rl, ro + 2, struct.pack('<I', lba) + struct.pack('>I', lba) + struct.pack('<I', len(demo)) + struct.pack('>I', len(demo)))
    disc.exe_write_words(M8K_RENDER_CALL, [3 << 26 | (info['tk_frame'] >> 2) & 0x3FFFFFF])
    disc.exe_write_words(M8K_REC3_CALL, [3 << 26 | (info['title_rec3'] >> 2) & 0x3FFFFFF])   # item 15: the logo's subtitle
    for a, f in M8K_REC_ALL: disc.exe_write_words(a, [0])          # title_rec3 for every record (the logo's stripe too)
    bsec = place_file(disc, blba, bdata)
    if jfiles:
        l_ = jlba
        for name, (b_, i_) in jfiles:
            bsec += place_file(disc, l_, b_); info['jp_' + os.path.basename(name)[:-4].lower()] = (l_, len(b_)); l_ += (len(b_) + 2047) // 2048
        info.update(**{'jp_labo_' + k: v for k, v in jfiles[0][1][1].items()}, **{'jp_logo_' + k: v for k, v in jfiles[1][1][1].items()})
    info.update(demo_lba=lba, tk_sectors=nsec + bsec, tk_demo_size=len(demo), boot_lba=blba, **binfo,
                jsw_row=m7len + info['boot_labo_off'] + 20 * len(JP_LOGO_FILES), jmus_at=m7len + info['boot_jmus_off'],
                jspu_at=m7len + info['boot_jspu_off'], jcred_at=m7len + info['jcred_off'])   # steps 2 / 4's words (patch_jp_sound, patch_jp_ending)
    return info

def sat_ill_image(n):
    """Official illustration n (BONUS/ILLnn.PAC): (256 BGR555 colors, 256x256 index array). Chunk 9 = 1024-color CRAM
    image whose bank 2 (entries 512-767) holds the picture's colors; chunk 0x102 = 256 characters of 16x16 8-bpp pixels
    (linear, 16 bytes per row) in a 16 x 16 grid."""
    import numpy as np
    ch = {t: b for t, o, b in unpac(os.path.join(SAT_FILES, 'BONUS', f'ILL{n:02d}.PAC'))}
    pal = struct.unpack('>256H', ch[9][0x400:0x600])
    px = np.frombuffer(ch[0x102], np.uint8).reshape(16, 16, 16, 16).transpose(0, 2, 1, 3).reshape(256, 256)
    return pal, px

# ----------------------------------------------------------------- M7: Bonus Mode
# PSX title (02 §PSX title menu): front-end loop 0x800FEA40, mode 1 = title with sub-states 0x80137930[0x801CF844]:
# 0 setup 0x800FEBEC (DEMO overlay n = 0, LABO.PAC, music 0x10), 2 menu 0x800FEF94 (cursor 0x801D284C), 4 = fade out ->
# continue 0x8011F0A8(1) / options 0x8011DC78 -> menu again. Menu items are P4 type 0x0B title objects (handler
# 0x801348E4; records 0x801527C4, 8 bytes: set, palette add, step, +0x26, x, y; cursor positions 0x801527B4), all
# frames from LABO.PAC sprite set 0x70, which already holds the Saturn's BONUS MODE frame (step 11 = frame 20).
PSX_DEMO_FILE = 8                    # OVL/DEMO.BIN (title overlay n = 0) at LBA 126122; STAGE00.BIN follows at 126131
PSX_DEMO_SLOT = 9                    # sectors of DEMO.BIN's slot (0x4800 bytes; the original is 0x41C8)
PSX_DEMO_MD5 = '1bfa7492b3fc60f97a1aac7a7c492bbf'
M7_MAGIC = b'MM8R-M7\0'
M7_BONUS_BASE = 0x801E4690           # bonus overlay, loaded by the title hook above the resident DEMO overlay. M7e: moved up
                                     # from 0x801E0000 (M7a-M7d) so that the music virtual entries 0x801E4658-0x801E4687
                                     # (patch_music_hook, one vf0 for every overlay) stay free: the sound test plays music
                                     # 0x47 / 0x49 (PBGM47 / PBGM49) through them; bonus_main copies them there
M7E_MUSIC_VF = 0x801E4658            # = PSX_FILETAB + 12 * (vf0 + 0x46); entries for music 0x46-0x49 (checked in patch_m7a)

# ---- Wood Man's / Cut Man's appear jingle (music 0x46 / 0x48) follows the level's music choice (README item 11): both
# stage overlays hold BGM_VF_N entries at M7E_MUSIC_VF (music 0x46-0x49, then 0x46 PSX / Saturn, 0x48 PSX / Saturn,
# then the six JAPANESE entries in JP_CW_ORDER)
# and bgm_sel right after them; the two ports' play_bgm calls go to bgm_sel, which copies the version the level's
# other music uses (the file-table entry of Stage Boss Appear's music: a converted Saturn bank or the PSX file) into
# the 0x46 / 0x48 entry before play_bgm. The Bonus Mode overlay (above the first four entries) never plays them.
BGM_VF_N = 14                        # + README items 14-16: 0x46 PSX / Saturn, 0x48 PSX / Saturn, 0x47, 0x49 with JAPANESE
BGM_SEL = (M7E_MUSIC_VF + 12 * BGM_VF_N + 15) & ~15   # .text is 16-aligned
SAT_PLAY_BGM = 0x0600C610            # Saturn play_bgm (helper map: PSX_PLAY_BGM)
for _spec in (WOOD_SPEC, CUT_SPEC): _spec['helper_addr'] = {SAT_PLAY_BGM: BGM_SEL}
BGM_SEL_C = r"""
typedef unsigned char u8; typedef unsigned int u32;
#define VF      ((volatile u32 *)VF_)           /* music 0x46-0x49, then 0x46 PSX / Saturn, 0x48 PSX / Saturn (LBA, size, type) */
#define REF     (*(volatile u32 *)REF_)         /* LBA in the file-table entry of Stage Boss Appear's music (item 11 sets it) */
#define SATBASE (*(volatile u32 *)SATBASE_)     /* item 11: first LBA of the converted Saturn banks */
#define BANK    (*(volatile u8 *)BANK_)         /* loaded music number (0xFF = none) */
#define VER     (*(volatile u8 *)VER_)          /* CUSTOMIZE MODE's version: 1 = JAPANESE (then the entries after the */
static void sel(u32 m, volatile u32 *s)         /* pairs: 0x46 / 0x48 PSX / Saturn, then 0x47, 0x49, Japanese lines) */
{
  volatile u32 *e = VF + 3 * m;
  if (e[0] != s[0]) { e[0] = s[0]; e[1] = s[1]; e[2] = s[2]; if (BANK == N0_ + m) BANK = 0xFF; }
}
u32 bgm_sel(u32 n, u32 b, u32 c, u32 d)
{
  if (n >= N0_ && n < N0_ + 4) {
    u32 m = n - N0_, j = VER ? 4 : 0;
    if (!(m & 1)) sel(m, VF + 12 + 3 * (j + m + (REF >= SATBASE)));
    if (j) sel(m | 1, VF + 36 + 3 * (m >> 1));   /* the boss's theme too: its Japanese lines */
  }
  return ((u32 (*)(u32, u32, u32, u32))PLAY_)(n, b, c, d);
}
"""

def bgm_sel_blob(workdir=None):
    """bgm_sel's code, linked at BGM_SEL (appended to both stage overlays after their music entries)."""
    import tempfile
    ref = [n for n, f in sat_music_numbers().items() if f == APPEAR_TUNE_BANK]
    assert len(ref) == 1
    src = BGM_SEL_C
    for k, v in dict(VF_=f'{M7E_MUSIC_VF:#x}', REF_=f'{PSX_FILETAB + 12 * (0x17 + ref[0]):#x}', N0_=f'{PSX_BGM_FIRST_NEW:#x}',
                     SATBASE_=f'{MUS_DATA + MUS_SATBASE:#x}', BANK_=f'{PSX_BANK_NUM:#x}', PLAY_=f'{PSX_PLAY_BGM:#x}',
                     VER_=f'{MUS_DATA + MUS_V:#x}').items():
        src = src.replace(k, v)
    wd = os.path.join(workdir, 'bgm_sel') if workdir else tempfile.mkdtemp(prefix='mm8bgm_')
    os.makedirs(wd, exist_ok=True)
    path = os.path.join(wd, 'bgm_sel.c'); open(path, 'w').write(src)
    data, sy = compile_c([path], BGM_SEL, {}, workdir=wd)
    assert sy['bgm_sel'] == BGM_SEL and not check_r3000(data, BGM_SEL), 'bgm_sel'
    return data
PSX_TITLE_RECS, PSX_TITLE_CURPOS, PSX_TITLE_GROUPS = 0x801527C4, 0x801527B4, 0x80137968
SAT_TITLE_RECS, SAT_TITLE_CURPOS = 0x295714, 0x295704       # the same tables on the Saturn (P4 0x0B = 0x26C564)
M7_TITLE_CODE = [                    # (address, fingerprint of the original word, change): the menu gets a 4th item
    (0x800FF024, '6f2dca0550c3', 4),       # confirm: cursor 1..3 -> sub-state 4 (slti v0, v0, 3 -> immediate 4)
    (0x800FF060, '51b2bf988493', 3),       # Down wraps after item 3 (slti v0, v0, 2 -> immediate 3)
    (0x800FF0B8, '3f66bfbb7b6b', 3),       # Up from item 0 goes to item 3 (ori v0, zero, 2 -> immediate 3)
    (0x80134CF4, 'e1c66a0f7c87', 0x13),    # the menu box spawns items 14..18 (slti v0, s0, 0x12 -> immediate 0x13)
    (0x800FF1B0, 'a74c827d0100', None),    # jal 0x8011F0A8 (continue screen) -> j title_hook (DEMO overlay)
    (0x800FEFD4, 'f2cd1272b0f6', 'title_confirm'),  # jal 0x800FD100 (confirm sound 0x15A) -> jal title_confirm (M7g)
]
M7_TITLE_HOOK_S = r'''
    .set noreorder
    .section .text.title_hook,"ax",@progbits
    .globl title_hook
# Jumped to from sub-state 4 (0x800FF1B0, a0 = 1 set in the delay slot) once the screen has faded out, inside that
# function's stack frame. Otherwise the continue screen as before and back into the original code. Cursor 3 = BONUS
# MODE: run it, then return from the title's frame function 0x800FEB44 itself (its frame: 0x20 bytes, ra at +0x18,
# no saved registers; sub-state 4's: 0x18 bytes, ra only), so this frame is not drawn: drawing the old title objects
# with no fade running flashed the title for one frame (M7a test). Sub-state 0 sets the title up next frame and fades
# it in, exactly as at boot.
title_hook:
    lui   $t0, 0x801d
    lb    $t0, 0x284c($t0)
    li    $t1, 3
    beq   $t0, $t1, 1f
    nop
    jal   cont_screen
    nop
    j     title_rebuild
    nop
1:  jal   bonus_enter
    nop
    lw    $ra, 0x30($sp)        # 0x18 (sub-state 4 frame) + 0x18 (ra in the title frame function's frame)
    nop
    jr    $ra
    addiu $sp, $sp, 0x38

# M7g: the Saturn title (0x20989A) shows the bonus menu's hidden ANIMATION item when BONUS MODE is confirmed
# while Start + L + R are held (held pad & 0x888; Start may be the confirming press), by setting 0x0602DABC (= PSX
# 0x801B29A0) to 1, else 0. Here: called instead of the confirm sound (a0 = 0x15A), cursor 3 = BONUS MODE, held pad
# 0x801B2954 & (Start 0x800 | L1 4 | R1 8) (L1 + R1 + Start), then the sound as before.
    .globl title_confirm
title_confirm:
    lui   $t0, 0x801d
    lb    $t0, 0x284c($t0)
    li    $t1, 3
    bne   $t0, $t1, 2f
    lui   $t2, 0x801b
    lhu   $t0, 0x2954($t2)
    li    $t1, 0x80c
    and   $t0, $t0, $t1
    xor   $t0, $t0, $t1
    sltiu $t0, $t0, 1
    sb    $t0, 0x29a0($t2)
2:  j     confirm_sound
    nop

'''
M7_BONUS_ENTER_C = r'''
typedef signed char s8;
extern char bonus_vf[];                       /* linker symbol = virtual file number of the bonus overlay */
extern void file_load(int idx, void *dst);    /* 0x800FB7A4: start reading file idx to dst */
extern int load_done(void);                   /* 0x800FC1E0: 1 when the read has finished */
extern void yield_(int n);                    /* 0x800F7ECC: wait n frames (task switch) */
#define CURSOR   (*(volatile s8 *)0x801D284C)
#define SUBSTATE (*(volatile s8 *)0x801CF844)
#define MENUFLAG (*(volatile s8 *)0x801D1848)
void bonus_enter(void)
{
    file_load((int)bonus_vf, (void *)BONUS_BASE);
    while (!load_done()) yield_(1);
    ((void (*)(void))BONUS_BASE)();
    CURSOR = 3;          /* back to the title: sub-state 0 sets the title up again with the menu open */
    MENUFLAG = 0;
    SUBSTATE = 0;
}
'''
M7_SYMS = dict(cont_screen=0x8011F0A8, title_rebuild=0x800FF1B8, file_load=0x800FB7A4, confirm_sound=0x800FD100,
               load_done=0x800FC1E0, yield_=0x800F7ECC, stop_bgm=0x800FCD84)

def sat_title_records(first=0, n=21):
    """Saturn title-object records (0x295714, big-endian): [(set, pal_add, step, f26, x, y)]."""
    sat = Sat()
    return [struct.unpack('>BBBBhh', sat.raw(SAT_TITLE_RECS + 8 * v, 8)) for v in range(first, first + n)]

def m7_compile(src_text, name, base, symbols, entry, workdir=None):
    """Compile C sources for the stage 7 port at base with the given symbols and entry, checking for illegal instructions."""
    import tempfile
    wd = workdir or tempfile.mkdtemp(prefix='mm8m7_')
    os.makedirs(wd, exist_ok=True)
    srcs = []
    for k, (fn, txt) in enumerate(src_text):
        p = os.path.join(wd, fn); open(p, 'w').write(txt); srcs.append(p)
    data, sy = compile_c(srcs, base, symbols, entry_first=entry, workdir=wd)
    bad = check_r3000(data, base)
    assert not bad, bad
    # nothing may live past the file (.bss is not loaded: the overlay loader reads the file size only)
    past = [k for k, v in sy.items() if base + len(data) <= v < base + 0x100000 and k not in symbols]
    assert not past, f'symbols outside the loaded image (.bss?): {past}'
    return data, sy

@_memo
def build_m7_overlays(demo, workdir=None, pairs=None):
    """M7a: (new DEMO.BIN, BONUS overlay, info). DEMO.BIN (the title overlay, resident while the title runs) gets
    marker + one virtual file entry (the bonus overlay; the caller fills in its LBA/size) + the title hook and
    bonus_enter; it must still fit its 9-sector slot. The bonus overlay is linked at M7_BONUS_BASE."""
    assert md5_bytes(demo) == PSX_DEMO_MD5, 'unexpected DEMO.BIN (already patched?)'
    base = Psx.OVL_BASE
    out = bytearray(demo)
    while len(out) % 4: out.append(0)
    out += M7_MAGIC
    while (base + len(out) - PSX_FILETAB) % 12: out += bytes(4)
    vf_off = len(out); vf = (base + vf_off - PSX_FILETAB) // 12
    out += bytes(12)
    while len(out) % 16: out.append(0)
    code_base = base + len(out)
    syms = dict(M7_SYMS, bonus_vf=vf)
    wd = workdir and os.path.join(workdir, 'm7_demo')
    data, sy = m7_compile([('title_hook.S', M7_TITLE_HOOK_S), ('bonus_enter.c', M7_BONUS_ENTER_C.replace('BONUS_BASE', f'{M7_BONUS_BASE:#x}'))],
                          'demo', code_base, syms, 'title_hook', wd)
    assert sy['title_hook'] == code_base
    out += data
    assert len(out) <= PSX_DEMO_SLOT * 2048, f'DEMO.BIN grows to {len(out):#x}'
    bonus, binfo = build_m7b_bonus(workdir, pairs)     # M7b: the Saturn bonus menu, lifted
    return out, bonus, dict(demo_size=len(out), vf=vf, vf_off=vf_off, title_hook=sy['title_hook'], title_confirm=sy['title_confirm'],
                            bonus_enter=sy['bonus_enter'], **binfo)

def m8s_sttab(disc, pairs, sat):
    """The pairs sound test's table: per entry (file-table entry address, LBA, size) of its version (PSX: the user's
    disc; SAT: the placed bank; 0s for songs with one version)."""
    out = b''
    for i, m, v in m8s_names(pairs)['entries']:
        if v == 2: out += bytes(12); continue
        lba, size = disc.file_entry(0x17 + m)[:2] if v == 0 else sat[m]
        out += struct.pack('<3I', PSX_FILETAB + 12 * (0x17 + m), lba, size)
    return out

def patch_title_menu(disc, title_hook, title_confirm):
    """EXE: the title menu gets BONUS MODE as a 4th item, laid out as on the Saturn (cursor positions and item records
    14-18 from the Saturn tables; item 18 = set 0x70 step 11 = the BONUS MODE frame LABO.PAC already holds); cursor 3
    confirmed -> sub-state 4 -> title_hook. The PSX's own prompt line (record 13, PSX buttons) is kept."""
    rd = lambda a: disc.exe_words(a, 1)[0]
    # title_hook unwinds sub-state 4's and the title frame function's stack frames: check their prologues
    assert fp([rd(0x800FEB4C), rd(0x800FEB50), rd(0x800FF150), rd(0x800FF158)]) == '767b38c7fa35'
    for a, ofp, new in M7_TITLE_CODE:
        old = rd(a)
        assert fp(old) == ofp, f'{a:#x}: unexpected code'
        if new == 'title_confirm': new = 3 << 26 | (title_confirm >> 2) & 0x3FFFFFF      # jal
        elif new is None: new = 2 << 26 | (title_hook >> 2) & 0x3FFFFFF                  # j
        else: new = old & 0xFFFF0000 | new                                                # new immediate
        disc.exe_write_words(a, [new])
    sat = Sat()
    cur = struct.unpack('>8h', sat.raw(SAT_TITLE_CURPOS, 16))
    assert fp(struct.unpack('<8h', disc.exe_read(PSX_TITLE_CURPOS, 16))) == '510b41516904'
    disc.exe_write(PSX_TITLE_CURPOS, struct.pack('<8h', *cur))
    recs = sat_title_records(14, 5)
    disc.exe_write(PSX_TITLE_RECS + 8 * 14, b''.join(struct.pack('<BBBBhh', *r) for r in recs))
    g = disc.exe_read(PSX_TITLE_GROUPS, 8)
    assert fp(list(g)) == 'cb118e431aec'
    disc.exe_write(PSX_TITLE_GROUPS + 7, bytes([18]))   # group 3 (menu shown at once, e.g. back from Bonus Mode): 12..18
    return dict(title_cursor=cur, title_recs=recs)

def patch_m7a(disc, lba, workdir=None, vf0=None, tengu=None, sat_music=None):
    """M7a: DEMO.BIN rebuilt (title hook, bonus entry, virtual file entry; left in disc.m7_demo for patch_m8_ticker,
    which appends the ticker code and writes it to its own slot, so the original slot stays as on the disc), the bonus
    overlay written to the free sectors at `lba` (reached through the virtual entry in DEMO.BIN), title-menu EXE
    patches. Returns info."""
    e = disc.file_entry(PSX_DEMO_FILE)
    demo = disc.read(e[0], e[1])
    pairs = tuple(sorted(sat_music))
    new, bonus, info = build_m7_overlays(demo, workdir, pairs)
    slabo = m7b_slabo_pac(pairs); slabo_lba = lba + (len(bonus) + 2047) // 2048
    bonus = bytearray(bonus); bonus[info['slabo_vf_off']:info['slabo_vf_off'] + 12] = struct.pack('<3I', slabo_lba, len(slabo), 0x14)
    ill_lba0 = slabo_lba + (len(slabo) + 2047) // 2048; ill_sec = (M7C_ILL_BYTES + 2047) // 2048
    for n in range(M7C_ILL_COUNT):                  # M7c: ILL00-29 after SLABO (reached through the overlay's entries)
        o = info['ill_vf_off'] + 12 * n
        bonus[o:o + 12] = struct.pack('<3I', ill_lba0 + ill_sec * n, M7C_ILL_BYTES, 0x14)
    lfiles, _ = m7d_letter()                        # M7d: the LETTER files after ILL29
    let_lba = ill_lba0 + ill_sec * M7C_ILL_COUNT; info['letter_lba'] = let_lba; lb = let_lba
    for k, f in enumerate(lfiles):
        o = info['letter_vf_off'] + 12 * k
        bonus[o:o + 12] = struct.pack('<3I', lb, len(f), 0x14); lb += (len(f) + 2047) // 2048
    # M7e: the music 0x46-0x49 entries, copied from the STAGE09 overlay (already placed by build_image; its entries sit at
    # the play_bgm hook's address M7E_MUSIC_VF, which bonus_main fills with these at entry)
    if vf0 is None: vf0 = disc.exe_words(PSX_BGM_FILE_SITES[0] + 12, 1)[0] & 0xFFFF      # once patch_music_hook has run
    assert PSX_FILETAB + 12 * (vf0 + PSX_BGM_FIRST_NEW) == M7E_MUSIC_VF
    l9, s9, _ = disc.file_entry(PSX_STAGE09_FILE); o9 = disc.read(l9, s9)[M7E_MUSIC_VF - Psx.OVL_BASE:][:48]
    assert len(o9) == 48 and all(struct.unpack_from('<3I', o9, 12 * k)[2] == 4 for k in range(4))
    bonus[info['music_vf_off']:info['music_vf_off'] + 48] = o9
    if tengu is None: tengu = find_m8_tengu_bank(disc)       # M8t5: music 5's file entry, PSX then the Saturn bank
    bonus[info['st_off']:info['st_off'] + 12 * info['st_entries']] = m8s_sttab(disc, pairs, {**sat_music, PSX_TENGU_MUSIC: tengu})
    bonus = bytes(bonus)
    new[info['vf_off']:info['vf_off'] + 12] = struct.pack('<3I', lba, len(bonus), 5)
    disc.m7_demo = bytes(new)
    info['bonus_lba'] = lba; info['bonus_sectors'] = place_file(disc, lba, bonus)
    assert lba + info['bonus_sectors'] == slabo_lba
    info['slabo_lba'] = slabo_lba; info['slabo_size'] = len(slabo); info['slabo_sectors'] = place_file(disc, slabo_lba, slabo)
    assert slabo_lba + info['slabo_sectors'] == ill_lba0
    info['ill_lba'] = ill_lba0; info['ill_sectors'] = 0
    for n in range(M7C_ILL_COUNT):
        f = m7c_ill_file(n); assert len(f) == M7C_ILL_BYTES
        info['ill_sectors'] += place_file(disc, ill_lba0 + ill_sec * n, f)
    info['letter_sectors'] = 0
    for f in lfiles: info['letter_sectors'] += place_file(disc, let_lba + info['letter_sectors'], f)
    info['m7_sectors'] = info['bonus_sectors'] + info['slabo_sectors'] + info['ill_sectors'] + info['letter_sectors']
    info.update(patch_title_menu(disc, info['title_hook'], info['title_confirm']))
    return info

# ----------------------------------------------------------------- M7b: Bonus Mode menu
# The Saturn bonus menu (02 §Saturn Bonus Mode, "M7b") is lifted from 2NDREAD with the SH-2 lifter: the menu loop
# 0x27AAD0 (state block 0x2C2DF4, states 0x29B2D0: 0 init 0x27AB98, 1 input 0x27AC50, 2 sub-screen 0x27AD5E, 3 exit
# 0x27AE6A, 4 enter sub-screen 0x27AE9A), the object spawner 0x2761DC (lists 0x296694) and the P4 handlers 0x40/0x41
# (0x275E00 / 0x275E58, states 0x2966AC). The menu runs on the PSX engine exactly like the PSX's own continue screen
# (Saturn 0x279978 <-> PSX 0x8011F0A8 call for call), so its engine calls map to the PSX functions below. Sub-screens
# (postcards 0x27B1C0, illustrations 0x27B440, sound/voice test 0x27B0F8, animation 0x27AFFA) are external functions,
# replaced by stubs until M7c-M7e.
# Saturn engine function -> PSX, verified by aligned code: continue loop 0x279978 / 0x8011F0A8 (state fn,
# 0x060140AA, 0x00210DA4, 0x00210E4C, 0x06010CA8, 0x06011BC8, sound, 0x06008160(1)); continue init 0x2799D0 /
# 0x8011F184 (0x060147D8, 0x00210DFA x2 on the layer structs +0x30/+0x60, 0x06012E70(2)); title setup 0x2095xx /
# 0x800FEBEC (stream LABO.PAC, 0x0600C0A8(0x10) / 0x800FCA4C(0x10), 0x06014D64 = 0x801061DC(dst, src, n) for the
# screens and palettes, CRAM dirty 0x0602FEEC = 0x8016CA90, 0x060147D8, E20C/E20A = 0x8016EC10/0x8016EC0C); title
# demo end 0x209C64 / 0x800FF528 (stop BGM 0x0600C2B8 = 0x800FCD84, then 0x0600C3CE = 0x800FCDE4 = key off the SE voices).
# Bodies compared too: 0x060140AA / 0x80104C04 clear 13 bytes (0x0602E20E / 0x8015C978); 0x00210DFA / 0x8011EFE0 set the
# same layer fields; 0x00210DA4 / 0x8011EF28 = P4 loop (counter 0x0603622F / 0x801B291C, +0x34/+0x36 <- X/Y).
M7B_FRONTEND_HELPERS = {0x060140AA: 0x80104C04, 0x00210E4C: 0x8011F024, 0x06010CA8: 0x800F88FC, 0x06011BC8: 0x800F96C0,
                        0x060147D8: 0x801058F0, 0x00210DFA: 0x8011EFE0, 0x06014D64: 0x801061DC, 0x0600C0A8: 0x800FCA4C,
                        0x0600C3CE: 0x800FCDE4,
                        0x060081B4: 0x800F7F58}   # M7e: end task n (02 §Engine helpers, 0x06012E70 row)
M7B_P4_LOOP = (0x00210DA4, 0x8011EF28)       # replaced by a copy with the 66-entry table (types 0x40/0x41 added)
M7B_P4_TABLE, M7B_P4_LOOP_FP = 0x8015029C, 'a244f619c456'

def m7b_p4_loop_asm():
    """Top-level asm for the generated bonus C: psx_p4_loop = the PSX P4 loop 0x8011EF28 copied from the user's disc (up
    to its `jr ra` + delay slot), with the lui/addiu pair that loads the P4 table 0x8015029C pointed at m7b_p4tab. The
    function has only PC-relative branches and absolute data addresses, so the copy runs anywhere."""
    e = Psx().exe; a = M7B_P4_LOOP[1]; words = []
    while not words or words[-2:-1] != [0x03E00008]:          # jr ra, then its delay slot
        words.append(e.u32(a + 4 * len(words))); assert len(words) < 64
    k = next(i for i in range(len(words) - 1) if words[i] >> 26 == 0x0F and words[i + 1] >> 26 == 0x09
             and Psx.lui_addiu(e, a + 4 * i) == M7B_P4_TABLE)
    r = words[k] >> 16 & 31
    assert fp(words[:k] + words[k + 2:]) == M7B_P4_LOOP_FP, 'unexpected code at 0x8011EF28'
    assert not any(w >> 26 in (2, 3) for w in words), 'absolute jump in the copied function'
    body = [f'.word {w:#010x}' for w in words[:k]] + [f'lui ${r}, %hi(m7b_p4tab)', f'addiu ${r}, ${r}, %lo(m7b_p4tab)'] + \
           [f'.word {w:#010x}' for w in words[k + 2:]]
    return ('__asm__(".section .text.psx_p4_loop,\\"ax\\",@progbits\\n.set push\\n.set noreorder\\n.set noat\\n.globl psx_p4_loop\\n'
            'psx_p4_loop:\\n' + '\\n'.join(body) + '\\n.set pop\\n.previous");')
# Saturn pad words (verified, Mednafen: key held, save state): 0x0602DA40 held, +2 previous, +4 pressed this frame (pad 2:
# +6..+0xA; 0x0602DA4A <-> 0x801B2960 in globals_map). Bits: Up 0x1000, Down 0x2000, Left 0x4000, Right 0x8000, Start 0x800,
# A 0x400, C 0x200, B 0x100, X 0x40, Y 0x20, Z 0x10, L 8, R 0x80. PSX 0x801B2954 held / 56 previous / 58 pressed: Up 0x1000,
# Right 0x2000, Down 0x4000, Left 0x8000, Start 0x800, x 0x40, circle 0x20, triangle 0x10, L1 4, R1 8. Decision:
# x = confirm (Saturn A), triangle = cancel (Saturn B); circle and square do nothing on the bonus screens.
M7B_PAD_MAP = [(0x1000, 0x1000), (0x4000, 0x2000), (0x8000, 0x4000), (0x2000, 0x8000), (0x0800, 0x0800),
               (0x0040, 0x0400), (0x0010, 0x0100), (0x0004, 0x0008), (0x0008, 0x0080)]   # (PSX bit, Saturn bit)
# Saturn RAM -> PSX RAM with the same layout (any access size): PAC load buffers by chunk type (Saturn dest table
# 0x0602C3B0 read from a Mednafen state <-> PSX 0x80137850), live screens, working palettes, layer structs, P4 pool.
M7B_MEM = [(0x0602FEF0, 0x0602FF80, 0x801D2914, 'BG layer structs 0-2 (camera)'),
           (0x0602EACC, 0x0602FACC, 0x80158F64, 'working palettes (CRAM shadow)'),
           (0x0029E5A0, 0x0029F5A0, 0x8015A064, 'chunk 9 load buffer'),
           (0x0029F5A0, 0x0029F6E0, 0x801AE840, 'chunk 0xB load buffer'),
           (0x002A26A0, 0x002C06A0, 0x80190040, 'chunk 3 load buffer'),
           (0x06036438, 0x06054438, 0x80171C3C, 'live screens'),
           (0x06033EE0, 0x06035EE1, 0x801CF848, 'P4 pool (+ end pointer: the spawner loops to 0x06035EE0)'),
           (0x0602DF08, 0x0602E108, 0x80170348, 'chunk 7 (sprite-set bases)'),
           (0x0602E108, 0x0602E208, 0x80159F64, 'chunk 8'),
           (0x0602E20A, 0x0602E20C, 0x8016EC0C, 'BG X copy'), (0x0602E20C, 0x0602E20E, 0x8016EC10, 'BG Y copy'),
           (0x0602FEEC, 0x0602FEED, 0x8016CA90, 'palette dirty flag'),
           (0x260C0000, 0x260C3C00, 0x801F4000, 'LETTER palettes (M7d; reserved)'),
           (0x26080000, 0x26091000, 0x80048000, 'ILLnn.PAC whole-file load buffer (M7c) = PSX movie buffer area (free outside movies)'),
           (0x060733CE, 0x060733CF, 0x801D28F8, 'M7e: music bank loaded by the sound driver = PSX music number (both play_bgm and 0x0600C85E load file table[n])')]
# Saturn-only variables -> bonus_ram (in the overlay, zeroed at each load): menu / illustration state blocks (2NDREAD
# bss), the Saturn-format pad words, the VDP2 register shadow (display enable bit; no PSX counterpart needed: the
# screen is faded out whenever the code touches it).
M7B_RAM = [(0x002C2DF4, 0x002C2E20, 'menu/illustration state blocks'), (0x0602DA40, 0x0602DA4C, 'Saturn pad words'),
           (0x060673B4, 0x060674C4, 'VDP2 register shadow (M7c: sprite color calculation read by h_06010ca8)'),
           (0x0602D91C, 0x0602D920, 'color offset enable'),
           (0x0602FEED, 0x0602FEF0, 'VDP update flags next to the palette dirty flag (Saturn only; M7c)'),
           (0x0605F070, 0x0605F080, 'PAC dest-table pointers (M7c: the glue loads ILL files itself)'),
           (0x0602C3B0, 0x0602C460, 'Saturn PAC dest tables (only their addresses are stored, M7c)'),
           (0x060733C4, 0x060733C8, 'M7e: Saturn CD-DA status word (0x06017804 writes it; the PSX front end plays no CD audio)')]
M7B_DATA = [(0x002964EC, 0x00296700), (0x0029B2D0, 0x0029B300), (0x0029B490, 0x0029B4A4),   # P4 data incl. the y table 0x2966DA[6 * (variant >> 4) + cursor]
            (0x0027CDAC, 0x0027CDCC + 4 * 0xA6)]   # M7e: sound-test music numbers (32 bytes) + voice-test entries (u16 bank, u16 sound; 0xA6 = the player's bound)
M7E_HALF_DATA = [(0x0027CDCC, 2 * 0xA6)]   # u16 halfwords swapped to LE
M7B_PTR_TABLES = [(0x00296694, 6)]           # spawn-list pointers (lists inside M7B_DATA)
M7B_CODE_TABLES = {0x0029B2D0: 5, 0x002966AC: 9, 0x0029B490: 5}
M7B_WORD_DATA = [(0x0029B2F8, 2), (0x0029B2E4, 5)]   # u32 auto-repeat counters; movie-name pointers (ROCK8_0-4.CPK)
M7C_ILL_NAMES, M7C_ILL_COUNT, M7C_ILL_BYTES = 0x0029B308, 30, 2048 + 65536    # M7c: ILLnn.PAC names; PSX file = chunk 9 + texture
M7B_GLUE_C = r'''
/* Hand-written glue for the lifted bonus menu (M7b). */
extern void psx_p4_exe_table(void);
extern void psx_yield(u32 n);                       /* 0x800F7ECC: wait n frames */
extern void psx_stream(u32 file);                   /* 0x800FB9C0: stream a PAC through the dest table at 0x8016D294 */
extern u32 psx_load_done(void);                     /* 0x800FC1E0: nonzero when the read has finished */
extern char bonus_slabo_vf[];                       /* linker symbol = virtual file number of the converted SLABO.PAC */
extern void bonus_p4_40(u32), bonus_p4_41(u32), bonus_spawn(u32);
void (*m7b_p4tab[66])(u32) __attribute__((section(".data"))) = {0};   /* read by psx_p4_loop (below) */
u8 bonus_ram[BONUS_RAM_SIZE] __attribute__((aligned(4), section(".data"))) = {0};
static const u16 padmap[][2] = PAD_MAP;
#define ILL_BUF_ 0x80048000                         /* movie buffer area: ILL / LETTER file loads (Saturn 0x26080000) */
static u16 sat_pad(u16 v) { u32 k, r = 0; for (k = 0; k < sizeof padmap / sizeof padmap[0]; k++) if (v & padmap[k][0]) r |= padmap[k][1]; return r; }
/* Saturn 0x06008160(n) = wait n frames (PSX 0x800F7ECC); then the PSX pad (0x801B2954 held / 56 previous / 58 pressed,
   updated once per frame) is translated into the Saturn pad words the lifted code reads. */
__attribute__((noinline, noipa)) u32 h_06008160(u32 n, u32 b, u32 c, u32 d)
{
  volatile u16 *pp = (volatile u16 *)0x801B2954, *sp = (volatile u16 *)(bonus_ram + PAD_OFF);
  psx_yield(n);
  sp[0] = sat_pad(pp[0]); sp[1] = sat_pad(pp[1]); sp[2] = sat_pad(pp[2]);
  return 0;
}
/* Saturn 0x00210DA4 = PSX 0x8011EF28: run every P4 object. psx_p4_loop = a copy of the PSX function taken from the
   user's disc at build time (m7b_p4_loop_asm), with its table pointer (the EXE's 64 entries at 0x8015029C) moved to
   m7b_p4tab: the EXE's 64 + the Saturn-only types 0x40/0x41. */
extern void psx_p4_loop(void);
__attribute__((noinline, noipa)) u32 h_00210da4(u32 a, u32 b, u32 c, u32 d) { psx_p4_loop(); return 0; }
/* Saturn 0x27B3D2(n) = load bonus PAC n (0 SLABO.PAC, 1 LETTER.PAC) through the stage dest tables and wait. PSX: the
   converted SLABO.PAC through a virtual file entry, like the PSX title loads LABO.PAC (same dest tables: 0x8016D294 =
   0x80137850, 0x801B1240 = 0x801378A8 = Saturn 0x0605F070 / 0x0605F07C); LETTER (M7d) = letter_load below. */
static void letter_load(void);
extern void psx_draw_sync(u32);                     /* 0x800D3C5C: libgpu DrawSync */
__attribute__((noinline, noipa)) u32 h_0027b3d2(u32 n, u32 b, u32 c, u32 d)
{
  if (n == 1) { letter_load(); return 0; }
  if (n != 0) return 0;
  *(volatile u32 *)0x8016D294 = 0x80137850; *(volatile u32 *)0x801B1240 = 0x801378A8;
  psx_stream((u32)bonus_slabo_vf);
  while (!psx_load_done()) psx_yield(1);
  psx_yield(1);   /* M7d fix: like the PSX title after LABO.PAC (0x800FEC58): the streamer's VRAM sectors go through its
                     sector buffers at 0x80011000 and the GPU queue; without this frame (and the DrawSync) the next stream
                     (music 0x14) reused those buffers before the last uploads were done, and SLABO's last 0x103 tiles (the
                     postcard shadows 605-623) kept old VRAM contents (garbage in DuckStation; Mednafen lost tiles 624-639) */
  psx_draw_sync(0);
  return 0;
}
/* M7d: BOSS CHARACTER POSTCARD. The menu jumps to 0x27B1C0 (lifted: bonus_pc) with its state block. LETTER (m7d_letter):
   the card palettes go to 0x801F4000 (Saturn 0x260C0000), the cards' 8-bpp characters to the 8-bit texture pages 5-13
   where the converted sets 0xA2 / 0x98 point (Saturn block b -> VRAM (320 + 128 b, 0)), one rectangle per character-row
   span; the files are read one after another into the movie buffer (DrawSync before it is reused). */
extern void bonus_pc(u32);
extern char bonus_letter_vf[];
extern void psx_draw_sync(u32);                     /* 0x800D3C5C: libgpu DrawSync */
extern void psx_file_load(u32 file, u32 dst);       /* 0x800FB7A4 (below) */
extern void psx_load_image(void *rect, void *src);  /* 0x800D3E84 (below) */
static const s16 letter_rect[][4] = LETTER_RECTS;
static const u32 letter_off[] = LETTER_OFFS;        /* file << 24 | offset in the file */
static void letter_load(void)
{
  u32 f, k;
  for (f = 0; f < LETTER_NFILES; f++) {
    psx_file_load((u32)bonus_letter_vf + f, ILL_BUF_);
    while (!psx_load_done()) psx_yield(1);
    psx_yield(1);                                   /* as after the SLABO stream (above) */
    if (f == 0) { volatile u32 *s = (volatile u32 *)ILL_BUF_, *d = (volatile u32 *)0x801F4000; for (k = 0; k < 30 * 512 / 4; k++) d[k] = s[k]; }
    for (k = 0; k < sizeof letter_off / sizeof letter_off[0]; k++)
      if (letter_off[k] >> 24 == f) psx_load_image((void *)letter_rect[k], (void *)(ILL_BUF_ + (letter_off[k] & 0xFFFFFF)));
    psx_draw_sync(0);
  }
}
__attribute__((noinline, noipa)) u32 h_0027b1c0(u32 st, u32 b, u32 c, u32 d) { bonus_pc(st); return 0; }
/* M7e: SOUND TEST / VOICE TEST. The menu jumps to 0x27B0F8 (lifted: bonus_st) with its state block; on x it tail-jumps
   to the player 0x209088 (lifted: bonus_sndplay; r4 = entry, r5 = 0 sound test / 1 voice test). The player's engine
   calls are Saturn sound-driver and CD functions; the glue below does the same on the PSX sound code (02 §M7b "M7e").
   Busy flag: Saturn 0x06073356 = PSX 0x801CF53C (globals map; set by an async music load, cleared by task 1). */
extern void bonus_st(u32), bonus_sndplay(u32, u32);
extern void psx_seq_close(s32);                     /* 0x800C5A44 (play_bgm closes the open sequence with it) */
extern void psx_vab_close(s32);                     /* 0x800C699C */
extern void psx_se_release(void);                   /* 0x800FD240: wait for bank sounds (ID >= 0x50) on voices 0x10-0x17 to end */
extern void psx_c0bf8(u32, u32);                    /* 0x800C0BF8: called by play_bgm before a bank load, same arguments */
extern void psx_bgm_async(u32);                     /* 0x800FCB80: play_bgm, async (task 1 opens and starts the song) */
extern void psx_sound(u32, u32);                    /* 0x800FD100: play sound centered */
extern void psx_task_start(u32, void (*)(void));    /* 0x800F7E08 */
extern void psx_task_exit(void);                    /* 0x800F7F00: end the calling task */
#define SEQ_HANDLE (*(volatile s16 *)0x80170548)    /* open sequence, 0xFF = none */
#define BANK_NUM   (*(volatile u8 *)0x801D28F8)     /* loaded music number (Saturn 0x060733CE) */
#define BANK_ID    (*(volatile u8 *)0x8015E9C4)     /* loaded bank = music number + 1 (sound IDs >= 0x51 check it) */
#define SND_BUSY   (*(volatile u8 *)0x801CF53C)
static u16 st_pending __attribute__((section(".data"))) = 0;   /* Saturn 0x060733C8: the sound to play once the bank is in */
/* Every music file-table entry the sound test can switch: saved when Bonus Mode starts (bonus_main) and put back as soon
   as the sound / voice test screen is left (its +7 leave flag) and again when Bonus Mode is left, so the Bonus menu's own
   music (and everything after) plays the version it had before; a loaded copy of a restored music is marked unloaded so
   the next play_bgm reloads it. */
static u32 st_save[2 * ST_NSW_] __attribute__((section(".data"))) = {1};
static const u32 st_fe[ST_NSW_] = ST_FE_;
static void st_restore(void)
{
  u32 j;
  for (j = 0; j < ST_NSW_; j++) {
    volatile u32 *e = (volatile u32 *)st_fe[j];
    if (e[0] != st_save[2 * j]) {
      e[0] = st_save[2 * j]; e[1] = st_save[2 * j + 1];
      if (BANK_NUM == (st_fe[j] - FILETAB_) / 12 - 0x17) BANK_NUM = 0xFF;
    }
  }
}
__attribute__((noinline, noipa)) u32 h_0027b0f8(u32 st, u32 b, u32 c, u32 d)
{
  bonus_st(st);
  if (*(volatile s8 *)(st + 7)) st_restore();
  return 0;
}
/* The sound test with both versions of every song that has a Saturn bank: entry n plays the Saturn table's
   entry st_sat[n]; before that, music st_mus[n]'s file-table entry is set to the entry's version (bonus_sttab: entry
   address, LBA, size; address 0 = one version only) and a loaded copy of that music is marked unloaded. Every switched
   entry is put back when the screen is left (st_restore). */
extern char bonus_sttab[];
static const u8 st_sat[ST_N_] = ST_SAT_;
static const u8 st_mus[ST_N_] = ST_MUS_;
/* The voice test's Wood Man / Cut Man entries (the Saturn table after the US list; m8v_voice): with JAPANESE all of
   them as the JP Saturn lists them, with ENGLISH only those with sound on the US Saturn, mapped to their table entries.
   The test screen's last entry (lifted code) follows the version. */
#define VT_VER (*(volatile u8 *)VT_VER_)
static const u8 vt_en[VT_NEN_] = VT_EN_;
u32 vt_last(void) { return VT_VER ? VT_NJP_ - 1 : VT_NUS_ + VT_NEN_ - 1; }
__attribute__((noinline, noipa)) u32 h_00209088(u32 n, u32 v, u32 c, u32 d)
{
  n &= 0xFF;
  if (v == 1 && !VT_VER && n >= VT_NUS_ && n < VT_NUS_ + VT_NEN_) n = vt_en[n - VT_NUS_];   /* ENGLISH: the entries with sound */
  if (v == 0) {
    const volatile u32 *t;
    if (n >= ST_N_) n = 0;
    t = (const volatile u32 *)bonus_sttab + 3 * n;
    if (t[0] && !SND_BUSY) {
      volatile u32 *e = (volatile u32 *)t[0];
      if (e[0] != t[1]) { e[0] = t[1]; e[1] = t[2]; if (BANK_NUM == st_mus[n]) BANK_NUM = 0xFF; }
    }
    n = st_sat[n];
  }
  bonus_sndplay(n, v); return 0;
}
/* Saturn CD-DA status / stop (0x06017804 reads the CD status word into r4; 0x060171C0 / 0x06017AB8 stop CD-DA play when
   it is nonzero). Nothing in the PSX front end plays CD audio (the title music is sequence 0x10), so the status is 0. */
__attribute__((noinline, noipa)) u32 h_06017804(u32 p, u32 b, u32 c, u32 d) { *(u16 *)p = 0; return 0; }
__attribute__((noinline, noipa)) u32 h_060171c0(u32 a, u32 b, u32 c, u32 d) { return 0; }
__attribute__((noinline, noipa)) u32 h_06017ab8(u32 a, u32 b, u32 c, u32 d) { return 0; }
/* Saturn 0x0600BEB6(0, id, 16) + 0x0600BC8C() = queue and send "play sound id" (exactly Saturn 0x0600C358, play sound
   centered = PSX 0x800FD100); used by the player for the two COMMON voice entries. */
__attribute__((noinline, noipa)) u32 h_0600beb6(u32 a, u32 id, u32 c, u32 d) { psx_sound(id & 0xFFFF, 0); return 0; }
__attribute__((noinline, noipa)) u32 h_0600bc8c(u32 a, u32 b, u32 c, u32 d) { return 0; }
/* Saturn 0x0600C610(n) = play_bgm, ignored while a load is busy; PSX 0x800FCB80 has no such check (the game never asks
   during a load), so the glue adds the Saturn's. */
__attribute__((noinline, noipa)) u32 h_0600c610(u32 n, u32 b, u32 c, u32 d) { if (!SND_BUSY) psx_bgm_async(n & 0xFF); return 0; }
/* Saturn 0x0600C516 = stop every song slot; the player's exit calls it only while a load is busy. Every PSX load that sets
   the busy flag (0x800FCB80, voice_bank_task below) has already closed the sequence, so only the handle is cleared. */
__attribute__((noinline, noipa)) u32 h_0600c516(u32 a, u32 b, u32 c, u32 d) { SEQ_HANDLE = 0xFF; return 0; }
/* Saturn 0x0600A956 = abort the file read. The PSX streamer has no abort: wait until it has finished (the menu's next
   play_bgm starts a new stream). */
__attribute__((noinline, noipa)) u32 h_0600a956(u32 a, u32 b, u32 c, u32 d) { while (!psx_load_done()) psx_yield(1); return 0; }
/* Saturn task 0x0600CAD8 (started by 0x0600C85E): wait for the bank, clear the busy flag, play the sound, end. */
static void voice_bank_task(void)
{
  while (!psx_load_done()) psx_yield(1);
  SND_BUSY = 0;
  psx_sound(st_pending, 0);
  psx_task_exit();
}
/* Saturn 0x0600C85E(bank, sound) = play a sound of music bank `bank`: ignored while busy; stop the sound effects; if the
   bank is loaded, play the sound at once; otherwise stop the songs, load the bank's sound data (not its song) in the
   background (busy flag, task 1) and play the sound when it is in. PSX: the bank load of play_bgm 0x800FCB80 (close the
   sequence, 0x800FD240, 0x800C0BF8, close the VAB, music number / bank ID, stream PBGMnn through the sound dest table
   0x801378BC) with voice_bank_task in place of the song start. The sound effects were already keyed off by the player
   (0x0600C3CE = 0x800FCDE4). */
__attribute__((noinline, noipa)) u32 h_0600c85e(u32 bank, u32 snd, u32 c, u32 d)
{
  bank &= 0xFF;
  if (SND_BUSY) return 0;
  st_pending = snd & 0xFFFF;
  if (BANK_NUM == bank) { psx_sound(st_pending, 0); return 0; }
  if (SEQ_HANDLE != 0xFF) { psx_seq_close(SEQ_HANDLE); SEQ_HANDLE = 0xFF; }
  psx_se_release();
  psx_c0bf8(0, 0x1FFFF);
  BANK_NUM = bank; BANK_ID = bank + 1;
  psx_vab_close(*(volatile s16 *)0x801C3358);
  *(volatile u32 *)0x8016D294 = 0x801378BC;
  psx_stream(bank < BGM_FIRST_NEW_ ? 0x17 + bank : CW_FILE0_ + bank - BGM_FIRST_NEW_);   /* music 0x46-0x49 (Wood Man's / Cut Man's entries): the virtual file entries bonus_main fills, as play_bgm's hook */
  SND_BUSY = 1;
  psx_task_start(1, voice_bank_task);
  return 0;
}
__attribute__((noinline, noipa)) /* Saturn 0x06017FFC(name) = play a Cinepak movie (blocking). The ANIMATION screen passes 0x29B2E4[cursor] = the names
   ROCK8_0-4.CPK at 0x27BE7C + 12 n; the PSX plays the same movies as file-table entries 3 + n with 0x800FD444. */
/* Skip rule: the PSX's own, Start or x (the Saturn's Start only would need the player's code changed). The PSX player
   takes the button mask from its movie table's flag (0x801378F4, row n = entry 3 + n: 0 = any button for the opening,
   1 = Start / x); the bonus screen sets the row's flag to 1 while the movie plays, then puts it back (data only). */
extern void psx_movie(u32 entry);
#define MOVIE_FLAG(n) (((volatile u8 *)PSX_MOVIE_TABLE_)[4 * (n) + 1])
/* GAME INFORMATION (README item 14): with JAPANESE and the JP disc's adverts on the disc, the ANIMATION screen gets a
   6th movie before EXIT. gi_ent = the advert's LBA, size (2336-byte units) and movie-table row (entry 3, flag 1 =
   Start / x, the JP disc's stop frame), filled in by the build (zero without the JP disc). The lifted screen reads its
   last cursor value (gi_last), its spawn lists (gi_ptrs: screen 5 with GAME INFORMATION, EXIT and PRESS START one row lower), the head
   cursor's y table (gi_ytab) and the movie names (gi_names) through these functions (m7g_patch_anim). */
u32 gi_ent[3] __attribute__((section(".data"))) = {0, 0, 0};
static u8 gi_scr __attribute__((section(".data"))) = 0;          /* the screen the spawner set up last */
static u32 gi_tab[6] __attribute__((section(".data"))) = {0};
static u32 gi_nm[6] __attribute__((section(".data"))) = {0};
extern u8 gi_list[], gi_y[];                                     /* generated: screen 5's list, the head's 7 rows */
#define GI_ON (VT_VER && gi_ent[0])
u32 gi_last(void) { return GI_ON ? 6 : 5; }
u32 gi_ptrs(u32 scr)
{
  u32 k;
  gi_scr = scr;
  for (k = 0; k < 6; k++) gi_tab[k] = sat_ptrs[k];
  if (GI_ON) gi_tab[5] = (u32)gi_list;
  return (u32)gi_tab;
}
u32 gi_ytab(void) { return GI_ON && gi_scr == 5 ? (u32)gi_y : (u32)sat_data + GI_YOFF_; }
u32 gi_names(void)
{
  u32 k;
  for (k = 0; k < 5; k++) gi_nm[k] = ((u32 *)((u32)sat_data + GI_NOFF_))[k];
  gi_nm[5] = 0x27BE7C + 12 * 5;
  return (u32)gi_nm;
}
__attribute__((noinline, noipa)) u32 h_06017ffc(u32 name, u32 b, u32 c, u32 d)
{
  u32 n = (name - 0x27BE7C) / 12;
  u8 f;
  if (name < 0x27BE7C || n > 5 || name != 0x27BE7C + 12 * n) return 0;
  if (n == 5) {                                /* GAME INFORMATION: movie entry 3 and its table row point at the advert
                                                  while it plays, then are put back (data only) */
    volatile u32 *fe = (volatile u32 *)GI_FE_, *row = (volatile u32 *)PSX_MOVIE_TABLE_;
    u32 a = fe[0], s = fe[1], r = row[0];
    if (!GI_ON) return 0;
    fe[0] = gi_ent[0]; fe[1] = gi_ent[1]; row[0] = gi_ent[2];
    psx_movie(3);
    fe[0] = a; fe[1] = s; row[0] = r;
    return 0;
  }
  f = MOVIE_FLAG(n);
  MOVIE_FLAG(n) = 1;
  psx_movie(3 + n);
  MOVIE_FLAG(n) = f;
  return 0;
}
/* M7c: OFFICIAL ILLUSTRATIONS. The menu calls the viewer loop 0x27B440 (lifted: bonus_ill). Its pictures are a P4 type
   0x40 object of set 0xA3 (13 x 13 pieces of 8-bpp 16 x 16 tiles, palette byte 0xA0 = CRAM bank 2 = PSX CLUT row 482);
   ILLnn.PAC holds the palette (chunk 9) and the tiles (chunk 0x102). PSX files ILL00-29 (converted at build time,
   m7c_ill_file): 2048 bytes of chunk 9, then the 256 x 256 8-bpp texture for VRAM (512, 0) = the 0x102 dest, 33 sectors,
   reached through 30 virtual file entries in this overlay (bonus_ill_vf = the first). Loads go to 0x80048000 (Saturn
   0x26080000, M7B_MEM). */
extern void bonus_ill(u32);
extern void psx_file_load(u32 file, u32 dst);       /* 0x800FB7A4: start a read (waits while the CD is busy) */
extern void psx_load_image(void *rect, void *src);  /* 0x800D3E84: libgpu LoadImage */
extern void psx_render_sprites(void);               /* 0x800F88FC: sprite render (Saturn 0x06010CA8) */
extern char bonus_ill_vf[];                         /* linker symbol = virtual file number of ILL00 */
#define ILL_BUF 0x80048000
#define ILL_NAMES 0x29B308                          /* Saturn: "ILLnn.PAC" names, 13 bytes apart */
static u8 ill_pending __attribute__((section(".data"))) = 0;
static u8 ill_cur __attribute__((section(".data"))) = 0;
static s16 ill_rect[4] __attribute__((section(".data"))) = {512, 0, 128, 256};
/* The swap blend (h_06010ca8) needs the shown picture's card rectangle (all 30 cards are exact rectangles inside the
   13 x 13 tiles: x0, y0, x1, y1, from m7c_ill_file) and two 256-entry CLUTs, all black and all white (STP set), at VRAM
   (704, 510) / (704, 511) (free: no title, menu or illustration data there). */
static const u8 ill_card[30][4] = ILL_CARDS;
static u8 ill_shown __attribute__((section(".data"))) = 0;
static u16 ill_bw[512] __attribute__((section(".data"))) = {0};
static s16 ill_bw_rect[4] __attribute__((section(".data"))) = {704, 510, 256, 2};
static void ill_distribute(void)                    /* Saturn 0x0600B54C: the chunks to their dests */
{
  u32 k; volatile u32 *s = (volatile u32 *)ILL_BUF, *d = (volatile u32 *)0x8015A064;
  for (k = 0; k < 512; k++) d[k] = s[k];             /* chunk 9 -> chunk-9 buffer (Saturn 0x29E5A0) */
  psx_load_image(ill_rect, (void *)(ILL_BUF + 2048)); /* chunk 0x102 -> VRAM */
  for (k = 0; k < 512; k++) ill_bw[k] = k < 256 ? 0x8000 : 0xFFFF;
  psx_load_image(ill_bw_rect, ill_bw);
  ill_shown = ill_cur;
}
/* The reads use the game's own loader unchanged: when a read ends, its ready callback (interrupt time) stops the drive
   with CdControlB(CdlPause) at 0x800FC1A4 and waits for the pause to complete, so a new picture holds for a few frames
   before the swap (an earlier version turned that call into the non-blocking CdControl during these reads; real
   consoles were reported to freeze in this screen with it, and it was the only change to the game's CD handling, so it was removed). */
static u32 ill_start(u32 name)
{
  u32 n = (name - ILL_NAMES) / 13;
  if (name < ILL_NAMES || n >= 30 || name != ILL_NAMES + 13 * n) return 0;
  psx_file_load((u32)bonus_ill_vf + n, ILL_BUF);
  ill_cur = n;
  return 1;
}
__attribute__((noinline, noipa)) u32 h_0027b440(u32 a, u32 b, u32 c, u32 d) { bonus_ill(a); return 0; }
__attribute__((noinline, noipa)) u32 h_060099b0(u32 a, u32 b, u32 c, u32 d) { return 0; }   /* VBlank: skip VDP updates (0x0602D913) */
__attribute__((noinline, noipa)) u32 h_0600a6c8(u32 a, u32 b, u32 c, u32 d) { return 0; }   /* CD file system mode */
__attribute__((noinline, noipa)) u32 h_0600a646(u32 a, u32 b, u32 c, u32 d) { return 0; }   /* end of a file read */
__attribute__((noinline, noipa)) u32 h_0600a204(u32 a, u32 b, u32 c, u32 d) { return 0; }   /* change directory ("BONUS" / root) */
__attribute__((noinline, noipa)) u32 h_0600e0a8(u32 a, u32 b, u32 c, u32 d) { return 0; }   /* clear VDP2 maps (the menu sets its layers up again) */
/* 0x0600A760(name, 0x26080000): read a whole file; 0x0600B50C(name): stream a PAC to its dests; 0x0600A928(): busy. */
__attribute__((noinline, noipa)) u32 h_0600a760(u32 name, u32 b, u32 c, u32 d) { ill_start(name); return 0; }
__attribute__((noinline, noipa)) u32 h_0600b50c(u32 name, u32 b, u32 c, u32 d) { ill_pending = ill_start(name); return 0; }
__attribute__((noinline, noipa)) u32 h_0600a928(u32 a, u32 b, u32 c, u32 d)
{
  if (!psx_load_done()) return 1;
  if (ill_pending) { ill_pending = 0; ill_distribute(); }
  return 0;
}
__attribute__((noinline, noipa)) u32 h_0600b54c(u32 buf, u32 b, u32 c, u32 d) { ill_distribute(); return 0; }
/* 0x27BA94: the screen's objects (spawner, screen 2), then the picture object: P4 type 0x40 at (0xCC, 0x78). Written out:
   the new object comes back from the engine's spawn function, so the lifter cannot see that the X / Y stores are object
   fields (Saturn integer halfwords +0x0C / +0x10 = PSX +0x0E / +0x12, the high halves of the LE fixed-point words). */
extern u32 h_0601470c(u32, u32, u32, u32);
__attribute__((noinline, noipa)) u32 h_0027ba94(u32 a, u32 b, u32 c, u32 d)
{
  u8 *o;
  h_002761dc(2, 0, 0, 0);
  o = (u8 *)h_0601470c(0, 0, 0, 0);
  if (o) { o[0] = 1; o[6] = 0x40; *(u16 *)(o + 0x0E) = 0xCC; *(u16 *)(o + 0x12) = 0x78; o[1] = 0; }
  return (u32)o;
}
/* 0x27BB28(layer struct, +5): the viewer's layer set-up (called with each of the three structs; same layout on the PSX,
   M7B_MEM), written out because the lifter sees its pointer argument both as a constant and as a parameter. */
__attribute__((noinline, noipa)) u32 h_0027bb28(u32 p, u32 v, u32 c, u32 d)
{
  u8 *b = (u8 *)p; u16 *h = (u16 *)p; u32 k;
  b[0] = 1; b[5] = v; b[1] = 1;
  h[4] = h[3] = 0x100;
  for (k = 9; k <= 15; k++) h[k] = 0x100;            /* +0x12 .. +0x1E */
  h[20] = 1; h[19] = 1; h[8] = 0; h[7] = 0;          /* +0x28, +0x26, +0x10, +0x0E */
  return 0;
}
/* Saturn 0x06012E70(mode) = PSX 0x80102E84: fade request; the fade task (slot 2) starts on the next frame. */
extern void psx_fade(u32 mode);
extern void psx_add_prim(void *ot, void *prim);     /* 0x800D313C: libgpu AddPrim */
static u8 fade_req __attribute__((section(".data"))) = 0;
__attribute__((noinline, noipa)) u32 h_06012e70(u32 mode, u32 b, u32 c, u32 d) { fade_req = 1; psx_fade(mode); return 0; }
#define FADE_MODE (*(volatile u8 *)0x8015D225)
#define FADE_BUSY (*(volatile u8 *)0x8015D226)
#define DB (*(volatile s8 *)0x80162A8C)
static u32 prims[2][7][10] __attribute__((section(".data"))) = {{{0}}};
static u32 dark_tile[2][4] __attribute__((section(".data"))) = {{0}};
static void ft4(u32 *p, u32 rgb, u32 x, u32 y, u32 w, u32 h, u32 clut, u32 tpage)
{
  p[0] = 9 << 24; p[1] = 0x2E000000 | rgb;          /* POLY_FT4, semi-transparent, modulated */
  p[2] = y << 16 | x;           p[3] = clut << 16;
  p[4] = y << 16 | (x + w);     p[5] = tpage << 16 | w;
  p[6] = (y + h) << 16 | x;     p[7] = h << 8;
  p[8] = (y + h) << 16 | (x + w); p[9] = h << 8 | w;
}
/* Saturn 0x06010CA8 = PSX 0x800F88FC (sprite render), plus two things the Saturn's VDPs do for free:
   1. Fades. The Saturn keeps its color offset at black after a fade-out until the next fade-in runs. The PSX fade task
      draws its darkening quads only while it runs (0x8015D226 busy), so a frame drawn after a finished fade-out, or in
      the frame a fade-in is requested (the task starts one frame later), showed at full brightness (M7c test: the screen
      flashed entering / leaving the illustrations; the menu requests the next fade-in while the screen is black). Such
      frames get an opaque black tile in the fade's own OT entry (*0x80170334 + 0x94).
   2. The picture swap (illustrations): sprite color calculation CCCTL (VDP2 shadow +0xEC) bit 6, ratio r = CCRSA (+0x100)
      = picture weight a = (31 - r)/32 against the background (0x27BAEE, 16 frames each way). The PSX has no blend ratio,
      so: n black half-transparent quads over the card (mode 0: background x 1/2 each), n the largest with 2^-n >= 1 - a,
      one subtractive quad of the background's mean color x (2^-n - (1 - a)) (mode 2; background mean (204, 113, 32)
      measured in Mednafen under the card area, std about 20), then the picture's own pieces additive (mode 1) at color a.
      Background weight is then exactly 1 - a in its mean (its texture contrast is 2^-n), the picture weight exactly a.
      The quads use the picture's texture page with the all-black / all-white CLUTs and go to the head of the OT entry
      holding the picture's pieces (found by walking the OT entries of this frame's draw struct *0x80170334; Mednafen
      state: the sprite pieces hang off +0x74, the fade quads +0x94). If none is found the pieces stay opaque. */
__attribute__((noinline, noipa)) u32 h_06010ca8(u32 a, u32 b, u32 c, u32 d)
{
  volatile u16 *vdp = (volatile u16 *)(bonus_ram + VDP_OFF);
  u32 n, k, r, w, q, nd, kq, db = DB, *ot = 0, e;
  s32 minx = 0x7FFF, miny = 0x7FFF;
  u8 *p, *first = 0;
  psx_render_sprites();
  if (FADE_BUSY) fade_req = 0;
  if (fade_req ? FADE_MODE == 2 || FADE_MODE == 8 : !FADE_BUSY && (FADE_MODE == 3 || FADE_MODE == 9)) {
    u32 *t = dark_tile[db];
    t[0] = 3 << 24; t[1] = 0x60000000; t[2] = 0; t[3] = 240 << 16 | 320;
    psx_add_prim((void *)(*(volatile u32 *)0x80170334 + 0x94), t);
    return 0;
  }
  if (!(vdp[0xEC / 2] & 0x40)) return 0;
  r = vdp[0x100 / 2] & 31; w = 31 - r; q = r + 1;   /* weights in 1/32: picture w (Saturn: 31 - r), background q */
  if (r == 0) return 0;
  n = *(volatile u16 *)0x1F800012;
  p = (u8 *)(0x80162A90 + 0x5000 * db);
  for (k = 0; k < n; k++, p += 40) {
    u16 tp = *(u16 *)(p + 0x16);
    if ((tp & 0x9F) != 0x88) continue;
    if (!first) first = p;
    if (*(s16 *)(p + 8) < minx) minx = *(s16 *)(p + 8);
    if (*(s16 *)(p + 10) < miny) miny = *(s16 *)(p + 10);
  }
  if (!first) return 0;
  {                                                  /* the OT entry whose chain holds the picture */
    u32 base = *(volatile u32 *)0x80170334;          /* this frame's draw struct (0x801CF3FC + 0xA0 x buffer) */
    for (e = 0x70 / 4; e < 0xA0 / 4 && !ot; e++) {   /* the OT entries (+0x70..+0x9C, Mednafen state) */
      u32 *x = (u32 *)(base + 4 * e), steps;
      for (steps = 0; steps < 2048; steps++) {
        x = (u32 *)((*x & 0xFFFFFF) | 0x80000000);
        if ((u32)x - base < 0xA0 || (u32)x >= 0x80200000) break;   /* reached the next entry / end tag */
        if ((u8 *)x == first) { ot = (u32 *)(base + 4 * e); break; }
      }
    }
  }
  if (!ot) return 0;
  for (p = first, k = 0; k < n; k++, p += 40) {      /* the picture's pieces: additive at weight a */
    u16 tp = *(u16 *)(p + 0x16);
    if ((u32)(p - (u8 *)(0x80162A90 + 0x5000 * db)) >= 40 * n) break;
    if ((tp & 0x9F) != 0x88) continue;
    p[7] |= 2; *(u16 *)(p + 0x16) = (tp & ~0x60) | 0x20;
    p[4] = p[5] = p[6] = (u8)(w * 4);
  }
  for (nd = 0; (32u >> nd) >= q * 2 && nd < 5; nd++) ;  /* largest n with 2^-n >= q/32 */
  kq = (32u >> nd) - q;                              /* subtract (kq/32) x mean background */
  {
    const u8 *cd = ill_card[ill_shown];
    u32 x = minx + cd[0], y = miny + cd[1], ww = cd[2] - cd[0] + 1, hh = cd[3] - cd[1] + 1, i = 0;
    if (kq) {                                        /* white CLUT, color = mean x kq/32 (5-bit: 248 x m / 128) */
      u32 cr = kq * 204 / 62, cg = kq * 113 / 62, cb = kq * 32 / 62;
      ft4(prims[db][i], cb << 16 | cg << 8 | cr, x, y, ww, hh, (511 << 6) | (704 >> 4), 0x88 | 0x40);
      psx_add_prim(ot, prims[db][i]); i++;
    }
    for (k = 0; k < nd; k++, i++) {                  /* black CLUT, half-transparent */
      ft4(prims[db][i], 0x808080, x, y, ww, hh, (510 << 6) | (704 >> 4), 0x88);
      psx_add_prim(ot, prims[db][i]);
    }
  }
  return 0;
}
__attribute__((noinline, noipa)) u32 h_002761dc(u32 a, u32 b, u32 c, u32 d) { bonus_spawn(a); return 0; }
extern void bonus_menu(u32);
extern void psx_stop_bgm(void);
extern char bonus_music_vf[];                       /* linker symbol: address of the music entries in this overlay's file */
extern u32 st_anim[];                                /* M8t5: the sound test's name animation (one step per entry, generated) */
extern u32 vt_anim[];                                /* the voice test's name animation with ENGLISH (generated) */
extern u32 st_anim_jp[], vt_anim_jp[];               /* both with JAPANESE: the Japanese names (generated) */
extern u32 gi_anim[];                                /* set 0xA9's animation 0 with GAME INFORMATION (generated) */
void bonus_main(void)
{
  u32 k;
  psx_stop_bgm();                              /* the Saturn title stops its music (0x0600C2B8) before 0x27AAD0 (0x2099C0) */
  for (k = 0; k < 64; k++) m7b_p4tab[k] = ((void (**)(u32))0x8015029C)[k];
  m7b_p4tab[0x40] = bonus_p4_40; m7b_p4tab[0x41] = bonus_p4_41;
  /* M7e: the music virtual entries 0x46-0x49 (the same as the stage overlays'; filled in by the build) where the play_bgm
     hook reads them, for the sound test's CUTMAN STAGE / WOODMAN STAGE (music 0x49 / 0x47) and the voice test's Wood Man /
     Cut Man entries; with JAPANESE the four after them (the JP banks: their Japanese lines) */
  for (k = 0; k < 12; k++) ((volatile u32 *)0x801E4658)[k] = ((volatile u32 *)bonus_music_vf)[k + (VT_VER ? 12 : 0)];
  {
    /* the sound-test names play as steps of set 0xAD's animation 0 (the generated list replaces the EXE's while Bonus
       Mode runs), the voice test's as steps of animation 1 (ENGLISH's own list, JAPANESE's every entry with the
       Japanese names, while Bonus Mode runs); every music file-table entry the sound test can switch is put back afterwards (st_restore) */
    volatile u32 *anim = (volatile u32 *)ST_ANIM_PTR_;
    u32 a0 = anim[0], a1 = anim[1], j;
    volatile u32 *a9 = (volatile u32 *)GI_ANIM_PTR_;   /* set 0xA9's animation 0 (one step per frame) with the GAME
                                                         INFORMATION frame added (gi_anim, generated) */
    u32 a9s = a9[0];
    for (j = 0; j < ST_NSW_; j++) { st_save[2 * j] = ((volatile u32 *)st_fe[j])[0]; st_save[2 * j + 1] = ((volatile u32 *)st_fe[j])[1]; }
    anim[0] = (u32)(VT_VER ? st_anim_jp : st_anim);
    anim[1] = (u32)(VT_VER ? vt_anim_jp : vt_anim);
    a9[0] = (u32)gi_anim;
    bonus_menu(0);                             /* Saturn 0x27AAD0: runs until its state 5 (EXIT) */
    anim[0] = a0; anim[1] = a1; a9[0] = a9s;
    st_restore();
  }
}
'''


def m8s_glue_pairs(glue, sn):
    """M7B_GLUE_C's sound-test player and bonus_main's save / restore of every switched music entry, filled in for
    the entries of m8s_names."""
    ents = sn['entries']; fes = sorted({m for i, m, v in ents if v < 2})
    fe = lambda m: PSX_FILETAB + 12 * (0x17 + m)
    for k, v in dict(ST_N_=str(len(ents)), ST_SAT_='{' + ','.join(str(i) for i, m, v in ents) + '}',
                     ST_MUS_='{' + ','.join(str(m) for i, m, v in ents) + '}', ST_NSW_=str(len(fes)),
                     ST_FE_='{' + ','.join(f'{fe(m):#x}' for m in fes) + '}', FILETAB_=f'{PSX_FILETAB:#x}',
                     PSX_MOVIE_TABLE_=f'{PSX_MOVIE_TABLE:#x}', BGM_FIRST_NEW_=f'{PSX_BGM_FIRST_NEW:#x}').items():
        glue = glue.replace(k, v)
    vt = m8v_voice()                                  # the voice test's Wood Man / Cut Man entries
    for k, v in dict(VT_VER_=f'{MUS_DATA + MUS_V:#x}', VT_NEN_=str(len(vt['en'])), VT_EN_='{' + ','.join(map(str, vt['en'])) + '}',
                     VT_NJP_=str(vt['n_jp']), VT_NUS_=str(vt['n_us']),
                     CW_FILE0_=f'{(M7E_MUSIC_VF - PSX_FILETAB) // 12:#x}').items():
        assert k in glue; glue = glue.replace(k, v)
    return glue

M7B_GLUE_SYMS = dict(psx_yield=0x800F7ECC, psx_stream=0x800FB9C0, psx_load_done=0x800FC1E0, psx_stop_bgm=0x800FCD84, psx_movie=0x800FD444,
                     psx_file_load=0x800FB7A4, psx_load_image=0x800D3E84, psx_render_sprites=0x800F88FC,
                     psx_fade=0x80102E84, psx_add_prim=0x800D313C, psx_draw_sync=0x800D3C5C,
                     # M7e: the PSX sound calls of play_bgm 0x800FCB80 and the task functions
                     psx_seq_close=0x800C5A44, psx_vab_close=0x800C699C, psx_se_release=0x800FD240, psx_c0bf8=0x800C0BF8,
                     psx_bgm_async=0x800FCB80, psx_sound=0x800FD100, psx_task_start=0x800F7E08, psx_task_exit=0x800F7F00)
M7B_CUSTOM = (0x06008160, 0x00210DA4, 0x0027B3D2, 0x0027B1C0, 0x0027B0F8, 0x0027B440, 0x002761DC, 0x06017FFC,
              # M7c: Saturn system functions of the illustration viewer, and the sprite render with the picture's color calc
              0x060099B0, 0x0600A6C8, 0x0600A760, 0x0600A928, 0x0600A646, 0x0600B50C, 0x0600B54C, 0x0600A204, 0x0600E0A8,
              0x06010CA8, 0x0027BB28, 0x0027BA94,
              0x06012E70,   # fade request (M7c fix: no full-brightness frame between a finished fade and the next)
              # M7e: the sound/voice-test player 0x209088 (lifted, reached by a tail jump) and the Saturn sound-driver /
              # CD calls it and the test screen make (glue below)
              0x00209088, 0x06017804, 0x060171C0, 0x06017AB8, 0x0600C85E, 0x0600BEB6, 0x0600BC8C, 0x0600C610, 0x0600C516, 0x0600A956)

def m7b_spawn_lists(sat=None):
    """Spawn lists of 0x2761DC: pointer table 0x296694 (6 screens) -> 8-byte records (variant, +0x39, +0x3A, +0x38,
    s16 x, s16 y), ended by variant 0xFF. Returns {screen: [(addr, record bytes)]}."""
    sat = sat or Sat(); out = {}
    for k in range(6):
        p = sat.u32(0x296694 + 4 * k); recs = []
        while True:
            r = sat.raw(p, 8); recs.append((p, r))
            if r[0] == 0xFF: break
            p += 8
        out[k] = recs
    return out

class BonusPort(BossPort):
    """BossPort for the bonus menu: several Saturn data regions (concatenated into sat_data, non-const), pointer tables
    (sat_ptrs, PSX addresses), Saturn-only variables (bonus_ram) and same-layout RAM blocks (M7B_MEM), any access size."""
    def __init__(self, spec):
        """Set up the bonus-mode port: data regions, pointer tables and RAM areas with their packed offsets."""
        BossPort.__init__(self, dict(spec, data=(0, 0)))
        self.regions, off = [], 0
        for lo, hi in spec['regions']: self.regions.append((lo, hi, off)); off += (hi - lo + 3) & ~3
        self.data_len = off
        self.ptrs = []; off = 0
        for t, n in spec['ptr_tables']: self.ptrs.append((t, t + 4 * n, off)); off += 4 * n
        self.ram = []; off = 0
        for lo, hi, nm in spec['ram']: self.ram.append((lo, hi, off)); off += (hi - lo + 3) & ~3
        self.ram_len = off
        self.mem = spec['mem']
        self.hm = dict(self.hm); self.hm.update(spec['frontend'])
        self.custom = {a: '' for a in spec['custom']}
        self.raw_values = set(spec.get('raw_values', ()))
    def _sym(self, v):
        """C expression for a Saturn address in a pointer table, data region, RAM area or memory region; None if unmapped."""
        for t, e, off in self.ptrs:
            if t <= v < e: return f'((u32)sat_ptrs + {off + v - t:#x})'
        for lo, hi, off in self.regions:
            if lo <= v < hi: return f'((u32)sat_data + {off + v - lo:#x})'
        for lo, hi, off in self.ram:
            if lo <= v < hi: return f'((u32)bonus_ram + {off + v - lo:#x})'
        for lo, hi, p, nm in self.mem:
            if lo <= v < hi: return f'{p + v - lo:#x}'
        return None
    def region_of(self, v):
        """Return (kind, index) of the mapped region containing a Saturn address, or None."""
        for k, (t, e, off) in enumerate(self.ptrs):
            if t <= v < e: return ('p', k)
        for k, (lo, hi, off) in enumerate(self.regions):
            if lo <= v < hi: return ('d', k)
        for k, (lo, hi, off) in enumerate(self.ram):
            if lo <= v < hi: return ('r', k)
        for k, (lo, hi, p, nm) in enumerate(self.mem):
            if lo <= v < hi: return ('m', k)
        return None
    def value(self, v, a):
        """Translate a Saturn constant to C, using the bonus-mode regions before the boss rules."""
        if v in self.raw_values: return f'{v:#x} /* Saturn address kept: decoded by the glue */'
        r = self._sym(v) if _addr_like(v) or 0x26000000 <= v < 0x26100000 else None
        return r if r is not None else BossPort.value(self, v, a)
    def const_addr(self, sat, size, kind, a):
        """C expression for a constant address, using the bonus-mode regions before the boss rules."""
        r = self._sym(sat)
        return r if r is not None else BossPort.const_addr(self, sat, size, kind, a)
    def cx_addr(self, B, sat, size, kind, a, expr, disp):
        """C expression for an indexed access; allowed when base and target are in the same mapped region."""
        rb, rs = self.region_of(B), self.region_of(sat)
        if rb is not None and rb == rs: return f'({expr} + ({disp}))'
        return BossPort.cx_addr(self, B, sat, size, kind, a, expr, disp)
    def helper(self, sat, a):
        """C name of a helper, preferring custom helpers over the mapped PSX ones."""
        if sat in self.custom: self.used_custom.add(sat); return f'h_{sat:08x}'
        return BossPort.helper(self, sat, a)

M7B_SPEC = dict(name='bonus', regions=M7B_DATA, ptr_tables=M7B_PTR_TABLES, ram=M7B_RAM, mem=M7B_MEM,
                frontend=M7B_FRONTEND_HELPERS, custom=M7B_CUSTOM, code_tables=M7B_CODE_TABLES, globals=WM_GLOBALS,
                blocks=CUT_BLOCKS, cfile='m7b_bonus.c',
                # spawner 0x2761DC: r14 walks the 8-byte spawn records; in the delay slot of 0x27627A it points 8 bytes
                # further, so @(3,r14) at 0x276286 reaches record field 3 at offset 11, which is not an object word field
                raw_at={0x276286},
                raw_values={M7C_ILL_NAMES},      # the viewer passes 0x29B308 + 13 n ("ILLnn.PAC") to the file functions
                handlers=[('bonus_menu', 0x27AAD0, None, [0x0029B2D0], (), (0x27B3D2, 0x27B440, 0x2761DC, 0x27B1C0, 0x27B0F8)),
                          ('bonus_st', 0x27B0F8, None, [], (), (0x209088,)),    # M7e: sound / voice test screen (state block in r4)
                          ('bonus_sndplay', 0x209088, None, [], (), ()),        # M7e: play test entry r4 (r5 = 0 sound test, 1 voice test)
                          ('bonus_pc', 0x27B1C0, None, [], (), ()),          # M7d: postcard screen (state block in r4)
                          ('bonus_ill', 0x27B440, None, [0x0029B490], (), (0x2761DC, 0x27BB28, 0x27BA94)),
                          ('bonus_spawn', 0x2761DC, None, [], OBJ_WORD_FIELDS, ()),
                          ('bonus_p4_40', 0x275E00, 0x40, [], OBJ_WORD_FIELDS, ()),
                          ('bonus_p4_41', 0x275E58, 0x41, [0x002966AC], OBJ_WORD_FIELDS, ())])

def m7b_data_bytes(sat, port):
    """sat_data: the M7B_DATA regions (code tables and u32 words swapped to LE, spawn-record x/y halfwords swapped);
    sat_ptrs: the pointer tables as PSX offsets into sat_data (+ sat_data's address at link time)."""
    d = bytearray()
    for lo, hi, off in port.regions:
        d += sat.raw(lo, hi - lo); d += bytes(((hi - lo + 3) & ~3) - (hi - lo))
    def at(v):
        for lo, hi, off in port.regions:
            if lo <= v < hi: return off + v - lo
        raise ValueError(f'{v:#x} outside the data regions')
    for t, n in list(M7B_CODE_TABLES.items()) + M7B_WORD_DATA:
        for k in range(n): o = at(t + 4 * k); d[o:o + 4] = d[o:o + 4][::-1]
    for t, n in M7E_HALF_DATA:
        for k in range(n): o = at(t + 2 * k); d[o:o + 2] = d[o:o + 2][::-1]
    done = set()                      # screens 3 and 4 (sound / voice test) share one list: swap each record once
    for scr, recs in m7b_spawn_lists(sat).items():
        for p, r in recs:
            if r[0] == 0xFF or p in done: continue
            done.add(p)
            for f in (4, 6): o = at(p + f); d[o:o + 2] = d[o:o + 2][::-1]
    ptr_offs = [at(sat.u32(t + 4 * k)) for t, n in M7B_PTR_TABLES for k in range(n)]
    return bytes(d), ptr_offs

def m7b_lift(pairs=None):
    """Lift the bonus menu, spawner and P4 0x40/0x41 to C. Returns (C source, BonusPort). pairs: the sound test with
    both versions of every song (m8s_names)."""
    sat = Sat(); code = Code([(sat.BASE2, sat.p2), (sat.BASE1, sat.p1)])
    port = BonusPort(M7B_SPEC); bodies = []
    for name, entry, typ, tabkeys, words, stops in M7B_SPEC['handlers']:
        port.word_fields = words
        src, _ = lift(code, name, entry, {k: M7B_CODE_TABLES[k] for k in tabkeys}, port, stops=stops, stack_words=96,
                      nargs=2 if name == 'bonus_sndplay' else 1)
        bodies.append(src)
    data, ptr_offs = m7b_data_bytes(sat, port)
    hm = port.hm
    out = ['/* Generated by mm8tool (SH-2 lifter) from Saturn 2NDREAD.PRG: Bonus Mode menu (M7b) - do not edit. */',
           'typedef signed char s8; typedef unsigned char u8; typedef short s16; typedef unsigned short u16;',
           'typedef int s32; typedef unsigned int u32;']
    for h in sorted(port.used_helpers): out.append(f'extern u32 h_{h:08x}(u32, u32, u32, u32);   /* PSX {hm[h]:#010x} */')
    out.append(f'u8 sat_data[{len(data)}] __attribute__((aligned(4), section(".data"))) = {{  /* Saturn data regions, tables converted */')
    for k in range(0, len(data), 16): out.append('  ' + ', '.join(f'{b:#04x}' for b in data[k:k + 16]) + ',')
    out.append('};')
    out.append(f'const u32 sat_ptrs[{len(ptr_offs)}] = {{ ' + ', '.join(f'(u32)sat_data + {o:#x}' for o in ptr_offs) + ' };')
    for h in sorted(port.used_custom): out.append(f'u32 h_{h:08x}(u32, u32, u32, u32);')
    pad_off = next(off for lo, hi, off in port.ram if lo == 0x0602DA40)
    vdp_off = next(off for lo, hi, off in port.ram if lo == 0x060673B4)
    cards = '{' + ', '.join('{%d, %d, %d, %d}' % m7c_card(n) for n in range(M7C_ILL_COUNT)) + '}'
    lfiles, lspans = m7d_letter()
    glue = (M7B_GLUE_C.replace('LETTER_RECTS', '{' + ', '.join('{%d, %d, %d, %d}' % sp[2:] for sp in lspans) + '}')
            .replace('LETTER_OFFS', '{' + ', '.join(f'{sp[0] << 24 | sp[1]:#x}' for sp in lspans) + '}').replace('LETTER_NFILES', str(len(lfiles)))
            .replace('BONUS_RAM_SIZE', str(port.ram_len)).replace('PAD_OFF', str(pad_off)).replace('VDP_OFF', str(vdp_off)).replace('ILL_CARDS', cards)
            .replace('PAD_MAP', '{' + ', '.join(f'{{{p:#x}, {s:#x}}}' for p, s in M7B_PAD_MAP) + '}'))
    sn = m8s_names(pairs)                           # the sound test with both versions of every song
    glue = m8s_glue_pairs(glue, sn)
    glue = gi_glue(glue, port)                      # GAME INFORMATION on the ANIMATION screen
    glue = glue.replace('ST_ANIM_PTR_', f"{sn['anim_ptr']:#x}")
    glue += ('\nu32 st_anim[%d] __attribute__((section(".data"))) = {' % len(sn['steps'])) + ', '.join(f'{w:#x}' for w in sn['steps']) + '};\n'
    ve = m8v_voice()['steps_en']                    # the voice test's names with ENGLISH
    glue += ('\nu32 vt_anim[%d] __attribute__((section(".data"))) = {' % len(ve)) + ', '.join(f'{w:#x}' for w in ve) + '};\n'
    sj, vj = m8j_steps(sn)                          # the Japanese names with JAPANESE
    glue += ('\nu32 st_anim_jp[%d] __attribute__((section(".data"))) = {' % len(sj)) + ', '.join(f'{w:#x}' for w in sj) + '};\n'
    glue += ('\nu32 vt_anim_jp[%d] __attribute__((section(".data"))) = {' % len(vj)) + ', '.join(f'{w:#x}' for w in vj) + '};\n'
    return '\n'.join(out) + '\n' + glue + '\n' + m7b_p4_loop_asm() + '\n' + '\n'.join(bodies), port



# ---- The sound test with both versions of every song (M8t5 for Tengu Man's stage, README item 10 for every Saturn song).
# The test screen (0x27B0F8, lifted) keeps the entry in its state block +6 (mirrored to 0x801B29A2); the name is P4 0x41
# variant 7 = set 0xAD playing animation 0 at step = entry (0x801048DC); that animation's 32 steps show frames 0x74-0x93
# (one name each), from the EXE's animation lists (0x8014FF74[set] -> 4 animation pointers; set 0xAD's are there although
# the PSX has no Bonus Mode). The Saturn's music table 0x27CDAC gives the song of each entry. Every entry with a Saturn
# version becomes "... (PSX)" and "... (SAT)" (m8s_names_pairs): a generated animation in the bonus overlay replaces the
# EXE's while Bonus Mode runs, the test screen's last entry follows (lifted code), the player sets the entry's music
# file-table entry (M7B_GLUE_C). "(", ")" are the tool's own glyphs in blank tiles of the bonus font page, and so is "X"
# (the font has none); the other letters are the font's (frames 0x74-0x93).
M8S_SET, M8S_FIRST_FRAME = 0xAD, 0x74
M8S_GLYPH_TILES = {'(': 139, ')': 140, 'X': 141}     # blank tiles of the bonus font page (not in a page's last tile row: its last line is not drawn)
M8S_GLYPHS = {'(': ('....77..', '...77...', '..77....', '..77....', '..77....', '..77....', '..77....', '..77....', '..77....',
                    '...77...', '....77..'),
              ')': ('..77....', '...77...', '....77..', '....77..', '....77..', '....77..', '....77..', '....77..', '....77..',
                    '...77...', '..77....'),
              'X': ('77....77', '672..276', '573..375', '25733752', '.257752.', '..2772..', '.257752.', '25733752', '573..375',
                    '672..276', '77....77')}       # rows 5-15 of the 16 x 16 tile (the letters' rows), colors as the font's
                                                   # (7 white, 2-6 its edge shades); X = the font's Y diagonals mirrored
M8S_WORD_GAP, M8S_STEP = 14, 8                      # piece x step between words / letters in the existing names

def m8s_pairs():
    """Music numbers with a converted Saturn bank (the sound test lists both versions of each)."""
    return tuple(sorted(sat_music_numbers()))

def m8s_names(pairs=None):
    """Sound-test layout facts read from the discs (m8s_names_pairs) for the music numbers `pairs` with a Saturn
    version (None = m8s_pairs(), every converted song)."""
    return m8s_names_pairs(tuple(pairs) if pairs is not None else m8s_pairs())

M8S_PAIR_FRAME0 = 0x94                 # new frames of set 0xAD (the "(SAT)" names) after the 148 the set has

@_memo
def m8s_names_pairs(pairs):
    """The sound test with both versions of every song that has a Saturn bank (music 5 always): entries
    [(Saturn table index, music, version 0 PSX / 1 SAT / 2 one version)], the animation steps (the PSX entry keeps its
    frame 0x74 + index, renamed "... (PSX)"; the SAT entry gets a new frame), frames {index: new frame}, entry = Tengu Man's
    stage's index in the Saturn table."""
    sat, ps = Sat(), Psx()
    table = list(sat.raw(0x27CDAC, 32))
    anims = ps.exe.u32(0x8014FF74 + 4 * M8S_SET); a0 = ps.exe.u32(anims); steps = []
    while True:
        w = ps.exe.u32(a0 + 4 * len(steps)); steps.append(w)
        if w & 0x8000: break
    assert len(steps) == 32 and [w & 0x7FFF for w in steps] == list(range(M8S_FIRST_FRAME, M8S_FIRST_FRAME + 32))
    both = set(pairs) | {PSX_TENGU_MUSIC}
    entry = table.index(PSX_TENGU_MUSIC); assert table.count(PSX_TENGU_MUSIC) == 1
    entries, new, frames = [], [], {}
    for i, m in enumerate(table):
        w = steps[i] & ~0x8000
        if m in both and m < PSX_BGM_FIRST_NEW:
            f = M8S_PAIR_FRAME0 + len(frames); frames[i] = f
            entries += [(i, m, 0), (i, m, 1)]; new += [w, (w & ~0x7FFF) | f]
        else:
            entries.append((i, m, 2)); new.append(w)
    new[-1] |= 0x8000
    return dict(entry=entry, anim_ptr=anims, steps=new, music=table, entries=entries, frames=frames)

# ---- The voice test's Wood Man / Cut Man entries (README items 14-16). The Saturn voice table (0x27CDCC) holds them after
# the US list (banks = music 0x46-0x49; the US Saturn wraps before them, the JP Saturn lists them all, named "Cut Man 1-8",
# "Wood Man 1-8"); the EXE's set-0xAD animation 1 has one step per entry (frame = entry), and the frames after the US
# list hold one placeholder piece each. JAPANESE lists every entry, ENGLISH only those whose sound plays on the US
# Saturn (a sound-ID entry in the US bank: the others are muted there), numbered per boss from 1.
M8V_NAMES = {0x46: 'WOOD MAN', 0x47: 'WOOD MAN', 0x48: 'CUT MAN', 0x49: 'CUT MAN'}   # by music bank (PSX_BGM_FIRST_NEW + k)

def m8v_us_banks():
    """The US banks of music 0x46-0x49 (as the stage overlays' entries)."""
    return {0x46: build_boss_intro_bank('WOOD1.PAC')[0], 0x47: build_music_bank('WOOD2.PAC')[0],
            0x48: build_boss_intro_bank('CUT1.PAC')[0], 0x49: build_music_bank('CUT2.PAC')[0]}

@_memo
def m8v_voice():
    """The voice test's Wood Man / Cut Man entries: n_us (the US list), n_jp (every entry), en (the table entries
    ENGLISH lists), names {frame: text} (one per entry after the US list), steps_en (ENGLISH's animation 1)."""
    ps = Psx(); a1 = ps.exe.u32(ps.exe.u32(0x8014FF74 + 4 * M8S_SET) + 4); steps = []
    while True:
        w = ps.exe.u32(a1 + 4 * len(steps)); steps.append(w)
        if w & 0x8000: break
    n_jp = len(steps); assert [w & 0x7FFF for w in steps] == list(range(n_jp))
    raw = Sat().raw(0x27CDCC, 4 * n_jp); tab = [struct.unpack_from('>HH', raw, 4 * i) for i in range(n_jp)]
    n_us = next(i for i, (b, s) in enumerate(tab) if b in M8V_NAMES)
    assert all(b in M8V_NAMES for b, s in tab[n_us:]) and not any(b in M8V_NAMES for b, s in tab[:n_us])
    us = m8v_us_banks(); ids = {b: {t: c for t, o, c in unpac_bytes(p)}[5] for b, p in us.items()}
    names, cnt, en, cnt_en, fr_en = {}, collections.Counter(), [], collections.Counter(), []
    first = {}
    for i in range(n_us, n_jp):
        b, snd = tab[i]; nm = M8V_NAMES[b]; cnt[nm] += 1; assert cnt[nm] < 10
        names[i] = f'{nm} {cnt[nm]}'; first.setdefault(nm, i)
        assert names[i] == f'{nm} {i - first[nm] + 1}'        # each boss's entries together
        if any(ids[b][4 * snd:4 * snd + 4]): en.append(i); cnt_en[nm] += 1; fr_en.append(first[nm] + cnt_en[nm] - 1)
    st = [w & ~0x8000 for w in steps[:n_us]] + [(steps[f] & ~0x7FFF & ~0x8000) | f for f in fr_en]
    st[-1] |= 0x8000
    return dict(n_us=n_us, n_jp=n_jp, en=en, names=names, steps_en=st)

def m8v_pieces(fr, text):
    """Pieces of a voice-test name in the layout of the existing ones (words 8 px a letter, the word gap and the number's
    x as in CLOWN MAN 1, entry 0x27), letters from names whose text is known."""
    def word(f, t):
        pcs = sorted(fr[f], key=lambda p: p[2]); letters = [c for c in t if c != ' ']
        assert len(pcs) == len(letters), (hex(f), t)
        return pcs, {c: p for c, p in zip(letters, pcs)}
    ref, m = word(0x27, 'CLOWN MAN 1')
    for f, t in ((0x12, 'DUO 1'), (0x31, 'TENGU MAN 1')) + tuple((k, f'MEGAMAN {k + 1}') for k in range(9)):
        m.update({c: p for c, p in word(f, t)[1].items() if c not in m})
    gap = ref[5][2] - ref[4][2]; x0, y0, xn = ref[0][2], ref[0][3], ref[-1][2]
    words = text.split(' '); out = []; x = x0
    for w in words[:-1]:
        for c in w: t, b1 = m[c][0], m[c][1]; out.append((t, b1, x, y0)); x += M8S_STEP
        x += gap - M8S_STEP
    assert x - gap + M8S_STEP < xn and len(words[-1]) == 1
    c = words[-1]; out.append((m[c][0], m[c][1], xn, y0))
    return out

def m8s_suffix_pieces(base, suffix):
    """Pieces of a name frame `base` followed by a word gap and `suffix` (font letters, the tool's glyphs)."""
    out = list(base); x = max(p[2] for p in base) + M8S_WORD_GAP; y = base[0][3]; b1 = base[0][1] & 0xFC
    tiles = m8s_font_tiles()
    for ch in suffix:
        t = M8S_GLYPH_TILES[ch] if ch in M8S_GLYPH_TILES else tiles[ch]
        out.append((t, b1 | t >> 8, x, y)); x += M8S_STEP
    assert x - M8S_STEP < 128
    return out

def m8s_put_glyphs(g):
    """The tool's own glyphs (parentheses, X) drawn into their free tiles of the font page g (4 bpp, 8 x 8)."""
    for ch, tl in M8S_GLYPH_TILES.items():
        assert not any(psx_tile(g, tl))
        rows = ['........'] * 5 + list(M8S_GLYPHS[ch])
        img = bytearray(128)
        for y, r in enumerate(rows):
            for x, c in enumerate(r):
                v = int(c) if c != '.' else 0
                img[8 * y + x // 2] |= v << (4 * (x & 1))
        psx_put_tile(g, tl, bytes(img))

# ---- The Japanese names in the sound and voice tests (README items 14-16, with JAPANESE): the names the JP Saturn's
# Bonus Mode gives in katakana, written in the US name font (as the dialogue's Japanese names): Rockman, Forte, Dr. Right,
# Blues, Rightot; in the sound test Dr. Right's lab and Forte. New frames of set 0xAD after the sound test's pairs, and
# with JAPANESE the bonus overlay's own animations (st_anim_jp, vt_anim_jp) show them in place of the US frames.
M8J_VOICE_US = (('MEGAMAN', 15), ('DR. WILY', 3), ('DUO', 2), ('BASS', 3), ('DR. LIGHT', 0), ('ROLL', 2), ('PROTOMAN', 0),
                ('RUSH', 0), ('AUTO', 0), ('EDDIE', 0), ('FROST MAN', 9), ('CLOWN MAN', 10))
                                                                 # the US voice list's first entries (0 = no number)
M8J_VOICE_TAIL = ('READY', 'JUMP', 'SLIDE', 'GORI-THREE')        # its last four entries
M8J_VOICE = {'MEGAMAN': 'ROCKMAN', 'BASS': 'FORTE', 'DR. LIGHT': 'DR. RIGHT', 'PROTOMAN': 'BLUES', 'AUTO': 'RIGHTOT'}
M8J_SOUND = {"DR. LIGHT'S LAB": "DR. RIGHT'S LAB", 'BASS': 'FORTE'}   # sound-test names (by the Saturn table's entry)
M8J_SOUND_US = {2: "DR. LIGHT'S LAB", 25: 'BASS'}               # their entries in the Saturn's sound-test table

def m8j_voice_texts():
    """{entry: (US text, Japanese text)} of the voice-test entries whose name changes with JAPANESE, and {entry: US
    text} of every entry whose text is known (letters for the new names)."""
    n_us = m8v_voice()['n_us']; known, chg, e = {}, {}, 0
    for nm, n in M8J_VOICE_US:
        for k in range(max(n, 1)):
            t = f'{nm} {k + 1}' if n else nm; known[e] = t
            if nm in M8J_VOICE: chg[e] = (t, t.replace(nm, M8J_VOICE[nm], 1))
            e += 1
    for k, t in enumerate(M8J_VOICE_TAIL): known[n_us - len(M8J_VOICE_TAIL) + k] = t
    return chg, known

def m8j_plan(sn):
    """New frame numbers of the Japanese names: voice {entry: frame}, sound {old frame: new frame} (the sound test's
    paired entries get a (PSX) and a (SAT) frame each), in the order m8j_frames builds them."""
    f = M8S_PAIR_FRAME0 + len(sn['frames']); voice, sound = {}, {}
    for e in sorted(m8j_voice_texts()[0]): voice[e] = f; f += 1
    for i in sorted(M8J_SOUND_US):
        sound[M8S_FIRST_FRAME + i] = f; f += 1
        if i in sn['frames']: sound[sn['frames'][i]] = f; f += 1
    return dict(voice=voice, sound=sound, end=f)

def m8j_letters(fr):
    """{letter: (tile, byte 1)} of the name font, read from name frames whose text is known; K (in no US name) is the
    font tile between J and L."""
    m = {}
    def word(f, t):
        pcs = sorted(fr[f], key=lambda p: p[2]); letters = [c for c in t if c != ' ']
        assert len(pcs) == len(letters), (hex(f), t)
        for c, p in zip(letters, pcs): m.setdefault(c, (p[0], p[1]))
    for e, t in m8j_voice_texts()[1].items(): word(e, t)
    for i, t in M8J_SOUND_US.items(): word(M8S_FIRST_FRAME + i, t)
    assert m['L'][0] == m['J'][0] + 2 and m['L'][1] == m['J'][1] and 'K' not in m
    m['K'] = (m['J'][0] + 1, m['J'][1])
    return m

def m8j_retext(pcs, old, new, m):
    """Pieces of a name frame with text `old` rewritten to `new`: same layout letter for letter when the words have the
    same lengths, else the first word's letters from its x at the font's step with any number pieces kept."""
    pcs = sorted(pcs, key=lambda p: p[2]); lo = [c for c in old if c != ' ']
    assert len(pcs) == len(lo), (old, len(pcs))
    if [len(w) for w in old.split(' ')] == [len(w) for w in new.split(' ')]:
        return [(m[c][0], m[c][1], p[2], p[3]) for c, p in zip([c for c in new if c != ' '], pcs)]
    ow, nw = old.split(' '), new.split(' ')
    assert ow[1:] == nw[1:] and (len(ow) == 1 or (len(ow) == 2 and ow[1].isdigit())), (old, new)
    num = pcs[len(ow[0]):]; x0, y0 = pcs[0][2], pcs[0][3]
    out = [(m[c][0], m[c][1], x0 + M8S_STEP * k, y0) for k, c in enumerate(nw[0])]
    assert not num or out[-1][2] + M8S_STEP < num[0][2]
    return out + num

def m8j_frames(fr, sn):
    """The Japanese name frames {frame: pieces} (m8j_plan), from the US frames `fr` before the sound test's suffixes."""
    plan = m8j_plan(sn); m = m8j_letters(fr); out = {}
    for e, (old, new) in m8j_voice_texts()[0].items(): out[plan['voice'][e]] = m8j_retext(fr[e], old, new, m)
    for i, old in M8J_SOUND_US.items():
        base = m8j_retext(fr[M8S_FIRST_FRAME + i], old, M8J_SOUND[old], m)
        if i in sn['frames']:
            out[plan['sound'][M8S_FIRST_FRAME + i]] = m8s_suffix_pieces(base, '(PSX)')
            out[plan['sound'][sn['frames'][i]]] = m8s_suffix_pieces(base, '(SAT)')
        else: out[plan['sound'][M8S_FIRST_FRAME + i]] = base
    assert sorted(out) == list(range(M8S_PAIR_FRAME0 + len(sn['frames']), plan['end']))
    return out

def m8j_steps(sn):
    """With JAPANESE: the sound test's animation (st_anim with the new frames) and the voice test's (the EXE's animation
    1, one step per entry, with the new frames)."""
    plan = m8j_plan(sn); ps = Psx(); a1 = ps.exe.u32(ps.exe.u32(0x8014FF74 + 4 * M8S_SET) + 4); vs = []
    while True:
        w = ps.exe.u32(a1 + 4 * len(vs)); vs.append(w)
        if w & 0x8000: break
    sw = lambda w, mp: (w & ~0x7FFF) | mp.get(w & 0x7FFF, w & 0x7FFF)
    st = [sw(w, plan['sound']) for w in sn['steps']]
    vt = [sw(w, plan['voice']) for w in vs]
    assert sum(1 for a, b in zip(st, sn['steps']) if a != b) == len(plan['sound']) and sum(1 for a, b in zip(vt, vs) if a != b) == len(plan['voice'])
    return st, vt

def m8s_slabo_pairs(c5, c6, g, sn):
    """The sound test's names in the converted SLABO chunks (5 = frames, 0x101 = font page `g`): set 0xAD's frame table is rebuilt at the end of chunk 5 with room for the
    new frames (chunk 6 points at it); every frame's pieces are copied after it, the paired names get their suffixes."""
    fr = m8s_frames((bytes(c5), bytes(c6)))
    assert len(fr) == M8S_PAIR_FRAME0
    m8s_put_glyphs(g)
    for f, t in m8v_voice()['names'].items():      # the voice test's Wood Man / Cut Man names
        assert len(fr[f]) == 1; fr[f] = m8v_pieces(fr, t)
    jf = m8j_frames(fr, sn)                       # the Japanese names (frames after the sound test's pairs)
    for i, f in sn['frames'].items():
        base = fr[M8S_FIRST_FRAME + i]
        fr[M8S_FIRST_FRAME + i] = m8s_suffix_pieces(base, '(PSX)')
        fr[f] = m8s_suffix_pieces(base, '(SAT)')
    fr.update(jf)
    n = max(fr) + 1; assert sorted(fr) == list(range(n))
    while len(c5) % 4: c5.append(0)
    nfo = len(c5); tab = bytearray(4 * n); body = bytearray()
    for f in range(n):
        struct.pack_into('<HH', tab, 4 * f, len(fr[f]), 4 * n + len(body))
        body += b''.join(bytes([t & 0xFF, b1, x & 0xFF, y & 0xFF]) for t, b1, x, y in fr[f])
    assert 4 * n + len(body) < 0x10000
    c5 += tab + body
    struct.pack_into('<I', c6, 4 * M8S_SET, nfo)

@_memo
def m8s_font_tiles():
    """Tiles of the name font for the letters the new names need, read from frames whose text is known: TITLE (frame
    0x74), TENGUMAN STAGE (frame 0x74 + Tengu Man's entry), plus P from OPENING and 1 from OPENING STAGE 1 (frame 0x77)."""
    fr = m8s_frames(m7b_slabo_base())
    def word(f, text):
        pcs = sorted(fr[f], key=lambda p: p[2]); letters = [c for c in text if c != ' ']
        assert len(pcs) == len(letters), (hex(f), len(pcs), text)
        return {c: p[0] for c, p in zip(letters, pcs)}
    m = {}
    e = m8s_names()['entry']
    m.update(word(M8S_FIRST_FRAME + e, 'TENGUMAN STAGE'))
    m.update(word(M8S_FIRST_FRAME, 'TITLE'))
    m.update(word(M8S_FIRST_FRAME + 3, 'OPENING STAGE 1'))
    return m

def m8s_patch_st(csrc, last):
    """The lifted test screen 0x27B0F8: the sound test's last entry (the Saturn's r6 = 0x1F before the shared
    up/down routine 0x27B2BE) becomes `last`; the voice test's (the US Saturn's 0x63) follows the version (vt_last in
    the glue: JAPANESE every Wood Man / Cut Man entry, ENGLISH those with sound)."""
    s = csrc.index('void bonus_st(u32 obj)'); e = csrc.index('\nvoid ', s + 10)
    body = csrc[s:e]; old = 'L_27b1aa:\n  r6 = 0x1f;'; vold = 'r6 = %#x;' % (m8v_voice()['n_us'] - 1)
    assert body.count(old) == 1 and body.count(vold) == 1 and last < m8v_voice()['n_us'] - 1
    return csrc[:s] + body.replace(old, 'L_27b1aa:\n  r6 = 0x%x;' % last).replace(vold, 'r6 = vt_last();') + csrc[e:]

def m8s_frames(c56):
    """Decode the animation frames of the stage 8 sprite set from chunks 5 and 6 into per-frame part lists."""
    c5, c6 = c56; fo = struct.unpack_from('<I', c6, 4 * M8S_SET)[0]; out = {}
    s8 = lambda v: v - 256 if v > 127 else v
    first = struct.unpack_from('<HH', c5, fo)[1]
    for f in range(first // 4):
        cnt, po = struct.unpack_from('<HH', c5, fo + 4 * f)
        out[f] = [(c5[fo + po + 4 * k] | (c5[fo + po + 4 * k + 1] & 3) << 8, c5[fo + po + 4 * k + 1], s8(c5[fo + po + 4 * k + 2]), s8(c5[fo + po + 4 * k + 3])) for k in range(cnt)]
    return out

@_memo
def m7b_slabo_base():
    """Chunks 5 and 6 of SLABO.PAC converted, before the PSX edits (for reading the name frames)."""
    ch = {t: front_pac_sat_to_psx(t, b) for t, o, b in unpac(os.path.join(SAT_FILES, 'SLABO.PAC'))}
    return ch[5], ch[6]

# ---- M7b build: converted SLABO.PAC and the bonus overlay
M7B_BONUS_MAGIC = b'MM8R-B7b'
M7B_BONUS_LIMIT = 0x801F4000                # LETTER palettes are reserved from here (M7B_MEM)

def front_pac_sat_to_psx(t, b):
    """One chunk of a Saturn front-end PAC (LABO / SLABO layout) -> PSX. Checked on LABO.PAC (verify): chunks 0-8, 0x12,
    0x100, 0x102, 0x103 reproduce the PSX file byte for byte; 0x101 in 745 of 768 tiles (PSX-edited glyphs); chunk 9 in
    colors (the PSX set STP on a few LABO sprite palettes). STP: background palettes (>= 0x40) on every non-zero color,
    sprite palettes clear (the stage rule)."""
    if t in (0, 1, 2, 8, 0x12, 0x13, 0x14): return b
    if t == 3: return b''.join(b[i:i + 2][::-1] for i in range(0, len(b), 2))
    if t == 4: return blocks_sat_to_psx(b)
    if t in (5, 6): return swap32(b)
    if t == 7:
        n = len(b) // 2; a = struct.unpack('>%dH' % n, b)
        return struct.pack('<%dH' % n, *(sprite_base_sat_to_psx(i, v) for i, v in enumerate(a)))
    if t == 9:
        a = struct.unpack('>%dH' % (len(b) // 2), b)
        return struct.pack('<%dH' % len(a), *[(v | 0x8000) if v and k // 16 >= 0x40 else v & 0x7FFF for k, v in enumerate(a)])
    if t == 0xB:                          # palette frames: SLABO's color schemes go to background palettes 0x40/0x41
        a = struct.unpack('>%dH' % (len(b) // 2), b)
        return struct.pack('<%dH' % len(a), *[(v | 0x8000) if v else 0 for v in a])
    if t in (0x100, 0x101, 0x102): return gfx_sat_to_psx(b, False)
    if t == 0x103: return gfx_sat_to_psx(b, True)
    raise ValueError(f'chunk {t:#x}')

# PSX button labels on the bonus screens: the menu prompt (set 0xA9 frame 0x11, "PRESS START, A OR C
# BUTTON") becomes "PRESS START OR (x) BUTTON", the PSX title's own wording, set from SLABO's small font (0x101 tiles:
# letters 212-240, relative to the set base 0xB00). The font's small circled-x glyph (tile 301, drawn for another palette:
# in the text palette 3 its ring colors 8-15 are 0x0000 = transparent on the PSX) is recolored into the blank last tile
# 767 (ring 15/14/12 -> 3/6/5, cross 7/8 -> 1/2: a light disc with a dark x, like the PSX title's).
M7B_PROMPT_SET, M7B_PROMPT_FRAME, M7B_PROMPT_TEXT = 0xA9, 0x11, 'PRESS START OR @ BUTTON'
M7B_FONT = {'P': 235, 'R': 237, 'E': 224, 'S': 238, 'T': 239, 'A': 212, 'O': 234, 'C': 214, 'B': 213, 'U': 240, 'N': 233}
M7B_XGLYPH_SRC, M7B_XGLYPH_TILE, M7B_XGLYPH_MAP = 301, 767, {15: 3, 14: 6, 12: 5, 7: 1, 8: 2}

def m7b_prompt_pieces(text=M7B_PROMPT_TEXT):
    """Pieces (tile, x, y) of the PSX prompt line, centered where the Saturn's line is (x -120..+87 -> center -16)."""
    x, out = 0, []
    for c in text:
        if c == ' ': x += 8
        elif c == '@': out.append((M7B_XGLYPH_TILE, x - 3, -12)); x += 11      # glyph pixels 3..12 of its tile
        else: out.append((M7B_FONT[c], x, -8)); x += 8
    x0 = -16 - x // 2
    return [(t, px + x0, y) for t, px, y in out]

# M7c: the button labels "A.C...CHOOSE" / "B...EXIT" (set 0xA9 frames 0x36 / 0x37 on the illustration screen, 10 / 11 on
# the postcard screen; small label font: letters 11 px tall in tile rows 5-15, 8 px apart) get the PSX buttons from the
# same font (x = confirm, triangle = back): tile 199 = cross, 198 = triangle (14 x 14 in rows 1-14; y -6 centers them
# on the letters), left-aligned with the other lines at -120, then the ellipsis 221 and the word with the Saturn's gaps.
M7C_LAB_FONT = {'C': 162, 'H': 167, 'O': 206, 'S': 178, 'E': 164, 'X': 183, 'I': 200, 'T': 179}
def _m7c_label(btn, word):
    """Sprite part list for a bonus-mode button label: the button icon plus one glyph per letter of the word."""
    return [(btn, -121, -6), (221, -103, -8)] + [(M7C_LAB_FONT[c], -92 + 8 * k, -8) for k, c in enumerate(word)]
# The font's triangle (tile 198) is drawn in the label palette's mid tones 3/4/5 (the cross in white 7/8): a white copy in
# the blank tile 766 (3, 4 -> 7, 5 -> 6) matches the letters. The glyphs' disc colors (12-15) are transparent there.
M7C_TRI_SRC, M7C_TRI_TILE, M7C_TRI_MAP = 198, 766, {3: 7, 4: 7, 5: 6}
M7C_LABELS = {0x36: _m7c_label(199, 'CHOOSE'), 0x37: _m7c_label(M7C_TRI_TILE, 'EXIT'), 10: _m7c_label(199, 'CHOOSE'), 11: _m7c_label(M7C_TRI_TILE, 'EXIT')}

def unpac_dict_sat_slabo():
    """Return the Saturn SLABO.PAC chunks as a {type: bytes} dict."""
    return {t: b for t, o, b in unpac(os.path.join(SAT_FILES, 'SLABO.PAC'))}

@_memo
def m7b_slabo_pac(pairs=None):
    """SLABO.PAC (Saturn only: bonus backgrounds, fonts, cursors) converted to a PSX PAC, loaded like LABO.PAC; prompt
    line with the PSX button (above). pairs: the sound test's names for both versions of every song (m8s_names)."""
    ch = [(t, bytearray(front_pac_sat_to_psx(t, b))) for t, o, b in unpac(os.path.join(SAT_FILES, 'SLABO.PAC'))]
    d = dict(ch)
    c5, c6 = d[5], d[6]
    fo = struct.unpack_from('<I', c6, 4 * M7B_PROMPT_SET)[0]
    cnt, po = struct.unpack_from('<HH', c5, fo + 4 * M7B_PROMPT_FRAME)
    pcs = m7b_prompt_pieces()
    assert cnt == 21 and len(pcs) <= cnt and all(c5[fo + po + 4 * k + 1] & 0xFC == 0 for k in range(cnt))
    for k, (t, x, y) in enumerate(pcs): c5[fo + po + 4 * k:fo + po + 4 * k + 4] = bytes([t & 0xFF, t >> 8, x & 0xFF, y & 0xFF])
    struct.pack_into('<H', c5, fo + 4 * M7B_PROMPT_FRAME, len(pcs))
    for fr, pcs in M7C_LABELS.items():             # M7c: "x...CHOOSE" / "triangle...EXIT" (PSX buttons)
        cnt, po = struct.unpack_from('<HH', c5, fo + 4 * fr)
        assert len(pcs) <= cnt and all(c5[fo + po + 4 * k + 1] & 0xFC == 0 for k in range(cnt))
        for k, (t, x, y) in enumerate(pcs): c5[fo + po + 4 * k:fo + po + 4 * k + 4] = bytes([t & 0xFF, t >> 8, x & 0xFF, y & 0xFF])
        struct.pack_into('<H', c5, fo + 4 * fr, len(pcs))
    for s_ in M7D_CARD_SETS:                       # M7d: the 8-bpp card sets point at LETTER's characters (pages 5-13)
        sb = struct.unpack_from('>H', unpac_dict_sat_slabo()[7], 2 * s_)[0]
        struct.pack_into('<H', d[7], 2 * s_, m7d_psx_base(sb))
    g = d[0x101]
    assert not any(psx_tile(g, M7B_XGLYPH_TILE))
    src = psx_tile(g, M7B_XGLYPH_SRC)
    nib = lambda v: M7B_XGLYPH_MAP.get(v, v) if v else 0
    psx_put_tile(g, M7B_XGLYPH_TILE, bytes(nib(b & 15) | nib(b >> 4) << 4 for b in src))
    assert not any(psx_tile(g, M7C_TRI_TILE))
    tri = lambda v: M7C_TRI_MAP.get(v, v)
    psx_put_tile(g, M7C_TRI_TILE, bytes(tri(b & 15) | tri(b >> 4) << 4 for b in psx_tile(g, M7C_TRI_SRC)))
    m8s_slabo_pairs(c5, c6, g, m8s_names(pairs))   # the sound test's names, both versions of every song
    gi_slabo(c5, c6)                               # GAME INFORMATION's label (set 0xA9)
    return pac_build([(t, bytes(b)) for t, b in ch])

# ---- GAME INFORMATION (README item 14): the JP PSX disc's adverts (MOVIE/ROCKBC.STR: the Rockman Battle & Chase and
# Super Adventure Rockman previews, the JP title menu's GAME INFORMATION) as a 6th movie on Bonus Mode's ANIMATION screen,
# before EXIT, with JAPANESE only (gi_* in M7B_GLUE_C). The rows keep their 24-px step: EXIT moves down one step and
# the PRESS START line sits as far below EXIT as EXIT's letters sit below GAME INFORMATION's (gi_ink); the label is a
# new frame of set 0xA9 in the menu's own font.
GI_SET, GI_TEXT, GI_SCREEN = 0xA9, 'GAME INFORMATION', 5
GI_FONT_FRAMES = {0: 'BOSS CHARACTER POSTCARD', 1: 'OFFICIAL ILLUSTRATIONS', 4: 'ANIMATION', 12: 'OPENING',
                  14: 'A MYSTERIOUS ROBOT'}          # frames of set 0xA9 whose text is known: the font's tiles and step
GI_YTAB, GI_NAMES = 0x002966DA, 0x0029B2E4    # Saturn: the head cursor's y per row (group 0), the movie-name pointers
JP_GI_FILE, JP_GI_TAIL = 'MOVIE/ROCKBC.STR', 150   # sectors kept after the last video sector (the file ends in ~12 s of
                                                   # empty slots the player never reaches: it stops at its last frame)

def gi_set_frames(c5, c6, st=GI_SET):
    """{frame: [(tile, byte 1, x, y)]} of a sprite set in converted SLABO chunks 5 / 6."""
    fo = struct.unpack_from('<I', c6, 4 * st)[0]; s8 = lambda v: v - 256 if v > 127 else v
    first = struct.unpack_from('<HH', c5, fo)[1]; out = {}
    for f in range(first // 4):
        cnt, po = struct.unpack_from('<HH', c5, fo + 4 * f)
        out[f] = [(c5[fo + po + 4 * k] | (c5[fo + po + 4 * k + 1] & 3) << 8, c5[fo + po + 4 * k + 1],
                   s8(c5[fo + po + 4 * k + 2]), s8(c5[fo + po + 4 * k + 3])) for k in range(cnt)]
    return out

@_memo
def gi_label():
    """(new frame number, pieces of GAME INFORMATION): the menu font's letters and step read from frames of set 0xA9
    whose text is known (every letter one piece, a fixed step, a space one step more), the line starting where theirs do."""
    fr = gi_set_frames(*m7b_slabo_base()); tiles, steps, x0, y0 = {}, set(), set(), set()
    for f, text in GI_FONT_FRAMES.items():
        pcs = sorted(fr[f], key=lambda p: p[2]); letters = [c for c in text if c != ' ']
        assert len(pcs) == len(letters) and all(p[1] == 0 for p in pcs), hex(f)
        x0.add(pcs[0][2]); y0.update(p[3] for p in pcs)
        for c, p in zip(letters, pcs): tiles.setdefault(c, set()).add(p[0])
        k, gap = 0, False
        for c in text:
            if c == ' ': gap = True; continue
            if k: steps.add((gap, pcs[k][2] - pcs[k - 1][2]))
            gap = False; k += 1
    st = {d for g, d in steps if not g}; sp = {d for g, d in steps if g}
    assert len(x0) == len(y0) == len(st) == len(sp) == 1 and all(len(v) == 1 for v in tiles.values())
    (x, ), (y, ), (step, ), (space, ) = x0, y0, st, sp; out = []
    for c in GI_TEXT:
        if c == ' ': x += space - step; continue
        out.append((next(iter(tiles[c])), 0, x, y)); x += step
    return len(fr), out

def gi_slabo(c5, c6):
    """The converted SLABO's set 0xA9 with the GAME INFORMATION frame: its frame table rebuilt at the end of chunk 5
    (chunk 6 points at it), every frame's pieces copied after it, the new frame last."""
    fr = gi_set_frames(c5, c6); f, pcs = gi_label()
    assert len(fr) == f; fr[f] = pcs; n = f + 1
    while len(c5) % 4: c5.append(0)
    nfo = len(c5); tab = bytearray(4 * n); body = bytearray()
    for k in range(n):
        struct.pack_into('<HH', tab, 4 * k, len(fr[k]), 4 * n + len(body))
        body += b''.join(bytes([t & 0xFF, b1, x & 0xFF, y & 0xFF]) for t, b1, x, y in fr[k])
    assert 4 * n + len(body) < 0x10000
    c5 += tab + body
    struct.pack_into('<I', c6, 4 * GI_SET, nfo)

def gi_anim():
    """(set 0xA9's animation-0 slot, steps): the EXE's animation 0 (one step per frame, the last flagged 0x8000) with a
    step for the GAME INFORMATION frame after it."""
    ps = Psx(); f, _ = gi_label(); slot = ps.exe.u32(0x8014FF74 + 4 * GI_SET); a0 = ps.exe.u32(slot); steps = []
    while True:
        w = ps.exe.u32(a0 + 4 * len(steps)); steps.append(w)
        if w & 0x8000: break
    assert [w & 0x7FFF for w in steps] == list(range(f)), 'set 0xA9 animation 0'
    return slot, steps[:-1] + [steps[-1] & ~0x8000, steps[-1] & ~0x7FFF | f]

def gi_ink(*frames):
    """[(top, bottom)] per frame of set 0xA9: the first and last pixel rows of its pieces, relative to the frame's y
    (the converted SLABO.PAC with the PSX prompt and the GAME INFORMATION label)."""
    pk = {t: b for t, o, b in unpac_bytes(m7b_slabo_pac())}; fr = gi_set_frames(pk[5], pk[6]); out = []
    for f in frames:
        rs = {y + r for t, b1, x, y in fr[f] for r in range(16)
              if any(psx_tile(pk[0x101], t)[8 * r:8 * r + 8])}
        out.append((min(rs), max(rs)))
    return out

def gi_screen(sat=None):
    """(list bytes, row y values): ANIMATION's spawn list (screen 5) with GAME INFORMATION: the rows keep their step,
    GAME INFORMATION (a copy of the last movie's record with the new frame and row number 5) takes EXIT's place and
    EXIT (row 6) one step lower; the PRESS START line (the only record below EXIT) is placed so that the blank lines
    between EXIT's letters and its own equal those between GAME INFORMATION's and EXIT's. Records as m7b_data_bytes
    converts them (x / y little-endian)."""
    sat = sat or Sat(); recs = [r for p, r in m7b_spawn_lists(sat)[GI_SCREEN]]
    rows = [k for k, r in enumerate(recs) if r[0] == 3 and r[3] < 6]
    assert [recs[k][3] for k in rows] == list(range(6)), 'ANIMATION rows'
    ys = [struct.unpack('>h', recs[k][6:8])[0] for k in rows]
    step = ys[1] - ys[0]
    assert list(sat.raw(GI_YTAB, 6)) == ys and ys == [ys[0] + step * k for k in range(6)], 'ANIMATION row y'
    ny = [ys[0] + step * k for k in range(7)]
    f, _ = gi_label()
    low = [r for r in recs if r[0] != 0xFF and struct.unpack('>h', r[6:8])[0] > ys[5]]
    exit_f = recs[rows[5]][1]
    assert len(low) == 1 and low[0][1] == M7B_PROMPT_FRAME, 'ANIMATION: records below EXIT'
    (_, gb), (et, eb), (pt, pb) = gi_ink(f, exit_f, M7B_PROMPT_FRAME)
    gap = ny[6] + et - (ny[5] + gb) - 1                # blank lines between GAME INFORMATION and EXIT
    py = ny[6] + eb + 1 + gap - pt                     # the prompt's y: the same blank lines below EXIT
    assert gap > 0 and py + pb < 240 - 4, 'ANIMATION: bottom edge'

    out = []
    for k, r in enumerate(recs):
        r = bytearray(r)
        if k in rows:
            row = r[3] + (r[3] == 5)
            r[3] = row; r[6:8] = struct.pack('>h', ny[row])
        elif r[0] != 0xFF and struct.unpack('>h', r[6:8])[0] > ys[5]:
            r[6:8] = struct.pack('>h', py)
        if r[0] != 0xFF: r[4:6], r[6:8] = r[4:6][::-1], r[6:8][::-1]
        out.append(bytes(r))
        if k == rows[4]:
            g = bytearray(r); g[1] = f; g[3] = 5; g[6:8] = struct.pack('<h', ny[5]); out.append(bytes(g))
    return b''.join(out), ny

def m7g_patch_anim(csrc, port):
    """The lifted ANIMATION screen (0x27AFFA in bonus_menu), the spawner and the head cursor (bonus_p4_41) read the
    values GAME INFORMATION changes through the glue's gi_* functions: the last cursor value (the Saturn's 5 = EXIT,
    three times), the spawn-list pointers, the head's y table and the movie names."""
    at = lambda v: next(off + v - lo for lo, hi, off in port.regions if lo <= v < hi)
    def sub(name, start, end, reps):
        s = csrc.index(name); a = csrc.index(start, s); b = csrc.index(end, a); body = csrc[a:b]
        for old, new, n in reps:
            assert body.count(old) == n, (name, old); body = body.replace(old, new)
        return csrc[:a] + body + csrc[b:]
    csrc = sub('void bonus_menu(', 'L_27affa:', 'L_27b0ec:',
               [('T = r0 == 0x5;', 'T = r0 == gi_last();', 2), ('r0 = 0x5;\n', 'r0 = gi_last();\n', 1),
                ('r0 = ((u32)sat_data + %#x);' % at(GI_NAMES), 'r0 = gi_names();', 1)])
    csrc = sub('void bonus_spawn(', 'L_2761dc:', 'goto RET;', [('r0 = ((u32)sat_ptrs + 0x0);', 'r0 = gi_ptrs(r11);', 1)])
    csrc = sub('void bonus_p4_41(', 'L_275fc4:', 'goto RET;', [('r2 = ((u32)sat_data + %#x);' % at(GI_YTAB), 'r2 = gi_ytab();', 1)])
    return csrc

def gi_glue(glue, port):
    """M7B_GLUE_C's GAME INFORMATION placeholders and its generated data (gi_list, gi_y, gi_anim)."""
    at = lambda v: next(off + v - lo for lo, hi, off in port.regions if lo <= v < hi)
    slot, steps = gi_anim(); lst, ny = gi_screen()
    for k, v in dict(GI_FE_=f'{PSX_FILETAB + 12 * PSX_MOVIE_FIRST:#x}', GI_YOFF_=f'{at(GI_YTAB):#x}',
                     GI_NOFF_=f'{at(GI_NAMES):#x}', GI_ANIM_PTR_=f'{slot:#x}').items():
        assert k in glue; glue = glue.replace(k, v)
    glue += ('\nu8 gi_list[%d] __attribute__((aligned(4), section(".data"))) = {' % len(lst)) + ', '.join(f'{b:#04x}' for b in lst) + '};\n'
    glue += ('u8 gi_y[%d] __attribute__((section(".data"))) = {' % len(ny)) + ', '.join(map(str, ny)) + '};\n'
    glue += ('u32 gi_anim[%d] __attribute__((section(".data"))) = {' % len(steps)) + ', '.join(f'{w:#x}' for w in steps) + '};\n'
    return glue

@_memo
def jp_gi_extent(jp):
    """(JP extent, sectors kept) of ROCKBC.STR: up to its last video sector (STR header 0x0160 / 0x8001) + JP_GI_TAIL."""
    rl, ro, ext, size = RawTrack(jp).iso_record(JP_GI_FILE); n = size // 2048; last = None
    with open(jp, 'rb') as f:
        for k in range(n):
            f.seek((ext + k) * 2352 + 24); h = f.read(4)
            if h == b'\x60\x01\x01\x80': last = k
    assert last is not None and last + 1 + JP_GI_TAIL <= n, 'ROCKBC.STR'
    return ext, last + 1 + JP_GI_TAIL

def jp_gi_sectors(jp):
    """Sectors GAME INFORMATION's advert takes on the disc."""
    return jp_gi_extent(jp)[1]

def jp_gi_words(disc, jp, lba):
    """The bonus overlay's gi_ent for the advert placed at `lba`: LBA, size in the file table's 2336-byte units (as
    the US movie entries), the movie-table row (entry 3, flag 1, the JP disc's stop frame for ROCKBC)."""
    ext, n = jp_gi_extent(jp); jw = _jp_exe_words(jp)
    us = disc.exe_words(PSX_FILETAB + 12 * PSX_MOVIE_FIRST, 2)
    unit = us[1] // (disc.iso_record('MOVIE/ROCK8_0.STR')[3] // 2048)
    jf = [k for k in range(16) if jw(JP_FILETAB + 12 * k, 1)[0] == ext]; assert len(jf) == 1, 'JP file table: ROCKBC'
    row = [w for w in jw(JP_MOVIE_TABLE, PSX_MOVIE_N + 1) if w & 0xFF == jf[0]]
    assert len(row) == 1 and row[0] >> 8 & 0xFF == 1, 'JP movie table: ROCKBC'
    return [lba, unit * n, row[0] & 0xFFFF0000 | 1 << 8 | PSX_MOVIE_FIRST]

def build_m7b_bonus(workdir=None, pairs=None):
    """Bonus overlay (linked at M7_BONUS_BASE, entry bonus_main): glue + lifted menu, then marker and one virtual file
    entry for the converted SLABO.PAC (the caller fills in LBA/size). Two passes: the entry's file number is a linker
    symbol and its address follows the code."""
    import tempfile
    wd = workdir and os.path.join(workdir, 'm7b_bonus') or tempfile.mkdtemp(prefix='mm8m7b_')
    os.makedirs(wd, exist_ok=True)
    csrc, port = m7b_lift(pairs)
    nst = len(m8s_names(pairs)['entries'])
    csrc = m8s_patch_st(csrc, nst - 1)                 # the sound test's last entry
    csrc = m7g_patch_anim(csrc, port)                 # GAME INFORMATION on the ANIMATION screen
    nletter = len(m7d_letter()[0])
    syms = dict(helper_symbols(), **M7B_GLUE_SYMS, **{f'h_{k:08x}': v for k, v in M7B_FRONTEND_HELPERS.items()})
    for k in M7B_CUSTOM: syms.pop(f'h_{k:08x}', None)  # defined in the glue
    vf = 0
    for _ in range(3):
        mvf = M7_BONUS_BASE + 12 * (vf + 1 + M7C_ILL_COUNT + nletter) - (M7_BONUS_BASE - PSX_FILETAB) if vf else 0
        data, sy = m7_compile([('m7b_bonus.c', csrc)], 'bonus', M7_BONUS_BASE, dict(syms, bonus_slabo_vf=vf, bonus_ill_vf=vf + 1,
                                                                                    bonus_letter_vf=vf + 1 + M7C_ILL_COUNT,
                                                                                    bonus_music_vf=mvf,
                                                                                    bonus_sttab=mvf + 96 if vf else 0),
                              'bonus_main', wd)
        assert sy['bonus_main'] == M7_BONUS_BASE
        out = bytearray(data)
        while len(out) % 4: out.append(0)
        out += M7B_BONUS_MAGIC
        while (M7_BONUS_BASE + len(out) - PSX_FILETAB) % 12: out += bytes(4)
        vf_off = len(out); new_vf = (M7_BONUS_BASE + vf_off - PSX_FILETAB) // 12
        out += bytes(12 * (1 + M7C_ILL_COUNT + nletter))   # SLABO, then ILL00-29 (M7c), then the LETTER files (M7d)
        music_off = len(out); out += bytes(12 * 8)          # M7e: copies of the music 0x46-0x49 entries (bonus_main moves them), then the JP ones
        st_off = len(out); out += bytes(12 * nst)           # (file entry address, LBA, size) per sound-test entry
        if new_vf == vf: break
        vf = new_vf
    assert vf == new_vf and M7_BONUS_BASE + len(out) <= M7B_BONUS_LIMIT, hex(M7_BONUS_BASE + len(out))
    assert M7_BONUS_BASE + music_off == mvf and M7_BONUS_BASE >= M7E_MUSIC_VF + 48
    return bytes(out), dict(slabo_vf=vf, slabo_vf_off=vf_off, ill_vf=vf + 1, ill_vf_off=vf_off + 12, bonus_size=len(out),
                            letter_vf=vf + 1 + M7C_ILL_COUNT, letter_vf_off=vf_off + 12 * (1 + M7C_ILL_COUNT), letter_files=nletter,
                            music_vf_off=music_off, st_off=st_off, st_entries=nst, gi_off=sy['gi_ent'] - M7_BONUS_BASE,
                            csrc=os.path.join(wd, 'm7b_bonus.c'), bonus_menu=sy['bonus_menu'], bonus_ill=sy['bonus_ill'],
                            sat_data=sy['sat_data'], bonus_ram=sy['bonus_ram'])

# ---- M7c: OFFICIAL ILLUSTRATIONS. Saturn BONUS/ILLnn.PAC = chunk 9 (1024 colors, the picture in CRAM bank 2 =
# entries 512-767) + chunk 0x102 (256 16 x 16 8-bpp characters, 16 bytes per row, in a 16 x 16 grid; set 0xA3 draws 13 x 13
# of them). PSX file: chunk 9 as LE BGR555 (entry 512 = 0 = transparent; the other picture colors get STP so the
# viewer's semi-transparent swap applies to them; the zero entries stay zero like the Saturn's), then the 256 x 256 texture
# (one byte per texel, 256 bytes per line) that LoadImage puts at VRAM (512, 0) as 128 x 256 halfwords: the renderer's
# 8-bit path reads tile t of page 8 at u = (t & 15) x 16, v = t & 0xF0 (02 §Sprite renderer).

def m7c_card(n):
    """Card rectangle (x0, y0, x1, y1) of illustration n inside set 0xA3's 208 x 208 tiles: every texel inside is opaque
    and none outside (all 30 cards are exact rectangles; asserted)."""
    import numpy as np
    pal, px = sat_ill_image(n); v = px != 0
    ys, xs = np.where(v); y0, y1, x0, x1 = int(ys.min()), int(ys.max()), int(xs.min()), int(xs.max())
    assert v[y0:y1 + 1, x0:x1 + 1].all() and v.sum() == (y1 - y0 + 1) * (x1 - x0 + 1) and x1 < 208 and y1 < 208, n
    return x0, y0, x1, y1

@_memo
def m7c_ill_file(n):
    """Build the PSX illustration file for a Saturn bonus illustration: converted palette followed by the linear texture."""
    ch = {t: b for t, o, b in unpac(os.path.join(SAT_FILES, 'BONUS', f'ILL{n:02d}.PAC'))}
    assert sorted(ch) == [9, 0x102] and len(ch[9]) == 2048 and len(ch[0x102]) == 65536
    pal = list(struct.unpack('>1024H', ch[9]))
    out = [0 if k == 512 else (v | 0x8000) if 512 < k < 768 else v & 0x7FFF for k, v in enumerate(pal)]
    g = ch[0x102]; tex = bytearray(65536)
    for t in range(256):
        u0, v0 = (t & 15) * 16, (t >> 4) * 16
        for y in range(16): tex[(v0 + y) * 256 + u0:(v0 + y) * 256 + u0 + 16] = g[256 * t + 16 * y:256 * t + 16 * y + 16]
    return struct.pack('<1024H', *out) + bytes(tex)

# ---- M7d: BOSS CHARACTER POSTCARD. Saturn screen 0x27B1C0 (lifted: bonus_pc; state block +6 = number in the
# box, +7 = leave, +8 = sound; 0x0602DABD = box cursor NO./EXIT, DABE = card shown, DABF = number shown): Right/Left change
# the number (Up/Down move the box cursor), L/R change number and card at once, A/C on NO. show that card with sound
# 0x189 or 0x18A (RNG), B or A/C on EXIT leave (sound 0x38). The card is a P4 0x41 object (variant 5, state 6 = 0x276140):
# card k < 24 = set 0xA2 frame k, k >= 24 = set 0x98 frame k - 24, palette byte chunk8 | 0x80 (8-bit), and on each change
# it copies LETTER palette k (0x260C0000 + 0x200 k, 256 colors) to CRAM palettes 0x20-0x2F (0x0602EECC) and sets the
# dirty flag. Wily's comment = a P4 0x41 object (variant 4, state 5 = 0x2760F8) showing set 0xA9 frame 0x16 + k (SLABO's
# own font: already converted in M7b). LETTER.PAC chunk 0x100 = 8-bpp 16 x 16 characters in 64 KB blocks (256 chars in a
# 16 x 16 grid, 224 used per block); a piece's character = sprite VRAM byte base x 128 + tile x 256 (all 30 cards decode
# with this rule). PSX: the renderer's 8-bit path takes the texture page from (base >> 8) + 2 x (tile >> 8) and u/v from
# (base + tile) & 0xFF (0x800F92B8), i.e. one 8-bpp page per 256 characters, the Saturn's block layout. Saturn sprite VRAM
# offset 0 = PSX page 5 (as for the illustrations: 0x300 -> 0x800), so block b -> page 5 + 2 b = VRAM (320 + 128 b, 0)
# (pages 5-13: LABO.PAC's 0x100/0x102 area, unused by every bonus screen; the title reloads LABO afterwards). Only the
# characters the cards use are uploaded (per character row the span of used columns), from files read into the movie
# buffer 0x80048000 (192 KB, so the data is split into files of at most M7D_BUF bytes); LETTER's palettes go to
# 0x801F4000 (M7B_MEM). Loaded by 0x27B3D2(1) whenever the menu's +9 flag is clear (after the illustrations too, which
# overwrite pages 8-9).
M7D_CARD_SETS = (0xA2, 0x98)           # read by 0x276140: card < 24 -> 0xA2 frame card, else 0x98 frame card - 24
M7D_CARDS, M7D_SPLIT = 30, 24
M7D_PAGE0 = 5                          # PSX texture page of Saturn sprite VRAM offset 0
M7D_BUF = 0x30000                      # load buffer 0x80048000-0x80078000

def m7d_psx_base(b):
    """Saturn sprite-set base (128-byte units) of an 8-bpp set -> PSX base for the 8-bit path (page = base >> 8)."""
    c = b // 2                          # first 8-bpp character (256 bytes)
    assert b % 2 == 0 and c & 0xFF == 0
    return (M7D_PAGE0 + 2 * (c >> 8)) << 8

def m7d_card_chars(sat_slabo=None):
    """Per card: [(Saturn character number, x, y)] of its frame (character = base / 2 + tile)."""
    ch = sat_slabo or {t: b for t, o, b in unpac(os.path.join(SAT_FILES, 'SLABO.PAC'))}
    c5, c6 = swap32(ch[5]), swap32(ch[6]); out = []
    for card in range(M7D_CARDS):
        s, f = (M7D_CARD_SETS[0], card) if card < M7D_SPLIT else (M7D_CARD_SETS[1], card - M7D_SPLIT)
        base = struct.unpack_from('>H', ch[7], 2 * s)[0]
        fo = struct.unpack_from('<I', c6, 4 * s)[0]; cnt, po = struct.unpack_from('<HH', c5, fo + 4 * f)
        pcs = []
        for k in range(cnt):
            p = c5[fo + po + 4 * k:fo + po + 4 * k + 4]
            assert p[1] & 0xFC == 0                # no flips on the cards
            pcs.append((base // 2 + (p[0] | (p[1] & 3) << 8), struct.unpack('b', p[2:3])[0], struct.unpack('b', p[3:4])[0]))
        out.append(pcs)
    return out

def m7d_char_vram(c):
    """PSX VRAM position (halfword x, line y) of Saturn 8-bpp character c."""
    return 64 * (M7D_PAGE0 + 2 * (c >> 8)) + 8 * (c & 15), 16 * ((c >> 4) & 15)

@_memo
def m7d_letter():
    """LETTER.PAC for the PSX: (files, spans). File 0 starts with the 30 card palettes (256 colors each, LE; entry 0 = 0
    transparent, the rest with STP so black stays opaque, like the illustrations), then the character data; each span =
    (file, offset, x, y, w, h): the used columns of one character row of a block, 16 lines of w halfwords."""
    L = {t: b for t, o, b in unpac(os.path.join(SAT_FILES, 'LETTER.PAC'))}
    pal, g = L[0x11], L[0x100]
    assert len(pal) == 512 * M7D_CARDS
    pals = b''.join(struct.pack('<256H', *[0 if k == 0 else v | 0x8000 for k, v in enumerate(struct.unpack('>256H', pal[512 * n:512 * n + 512]))])
                    for n in range(M7D_CARDS))
    used = {c for pcs in m7d_card_chars() for c, x, y in pcs}
    rows = sorted({c >> 4 for c in used})
    files, spans, cur = [], [], bytearray(pals)
    for r in rows:
        cols = [c & 15 for c in used if c >> 4 == r]; c0, c1 = min(cols), max(cols)
        data = b''.join(g[256 * (16 * r + c) + 16 * y:256 * (16 * r + c) + 16 * y + 16] for y in range(16) for c in range(c0, c1 + 1))
        if len(cur) + len(data) > M7D_BUF: files.append(bytes(cur)); cur = bytearray()
        x, y = m7d_char_vram(16 * r + c0)
        spans.append((len(files), len(cur), x, y, 8 * (c1 - c0 + 1), 16)); cur += data
    files.append(bytes(cur))
    return files, spans

# ----------------------------------------------------------------- CLI

# ----------------------------------------------------------------- release builder (M6)
# The user's discs are checked against the Redump dumps, every track of both discs: each Track 1 (RELEASE_IN_MD5) and
# the audio tracks (RELEASE_AUDIO_MD5; each counted from its INDEX 00, as Redump's per-track files). Users give the
# complete disc: a missing track stops the builder. A Track 1 that differs stops it; an audio track that differs only
# gives a note, because most rippers don't correct the drive's read offset (the audio is shifted by a few samples,
# inaudible, but the md5 differs); Track 2 (and with the JP discs the JP PlayStation Tracks 2-3) is copied into the
# output as the user gave it, Track 3 (ZNULL) is left off and a silent track ends the disc. The md5
# of the image the tested toolchain produces is RELEASE_OUT_MD5; another compiler build may give a different (still valid) image.
RELEASE_VERSION = '1.1.0'
RELEASE_IN_MD5 = {'psx': '4e9e6dcf27ea0e15c5f4d1f93c800378', 'sat': 'a4d575cd681b7d7c88b45d639ed7ffb7',
                  'jp': '344c936c22eae6366af2ba77ddab2a29',   # jp / jpsat: Rockman 8: Metal Heroes (Japan) on the
                  'jpsat': 'afa3fc604ddbcb5783f778d2634c5064'}   # PlayStation / Saturn: optional, both together
RELEASE_AUDIO_MD5 = {'psx': {2: 'a75dcbb5c831a966c47563e7ea4150c9', 3: '2d7b5e8e94a91bf5423b2356f6a34863'},
                     'sat': {2: 'a2201327867523e4e31de62c445e2996'},
                     'jp': {2: '6edb62869b5d6adf05b4aadebe99d617', 3: 'f0e12267d54a0e3ea83627c2dc7484c2', 4: '2d7b5e8e94a91bf5423b2356f6a34863'},
                     'jpsat': {2: '6edb62869b5d6adf05b4aadebe99d617', 3: 'cdbf5a1dcb5d6c86adda6507177e463a'}}
RELEASE_OUT_MD5 = {'us': '3fc60ae8c2b2acbd7bdb6812f03d8a22',   # the tested Track 1: the US discs only,
                   'jp': '16a25a5ff0306b8a746733d93ccfddd5'}   # with both Japanese discs
RELEASE_NAME = 'Mega Man 8 - Complete'
_RAW_SYNC = b'\x00' + b'\xff' * 10 + b'\x00'

def cue_tracks(cue):
    """Tracks of a .cue sheet as [{'no', 'mode', 'file', 'start', 'end', 'pregap'}] with byte offsets in their
    file: a track's data starts at its INDEX 00 (Redump keeps a pregap with the track that follows it) and ends where
    the next track in the same file starts. One file per track and one file for the whole disc both work."""
    import shlex
    base = os.path.dirname(os.path.abspath(cue)); S = 2352
    msf = lambda t: (lambda m, s, f: (m * 60 + s) * 75 + f)(*map(int, t.split(':')))
    tracks, cur_file = [], None
    for ln in open(cue, encoding='utf-8', errors='replace').read().splitlines():
        w = ln.strip()
        if not w: continue
        key = w.split()[0].upper()
        if key == 'FILE':
            name = shlex.split(w[4:].strip(), posix=True)[0] if '"' in w else w.split()[1]
            cur_file = os.path.join(base, name)
        elif key == 'TRACK':
            p = w.split(); tracks.append({'no': int(p[1]), 'mode': p[2].upper(), 'file': cur_file, 'idx': {}})
        elif key == 'INDEX' and tracks:
            p = w.split(); tracks[-1]['idx'][int(p[1])] = msf(p[2]) * S
    if not tracks: raise SystemExit(f'{cue}: no tracks found')
    for k, t in enumerate(tracks):
        t['start'] = t['idx'].get(0, t['idx'].get(1, 0))
        t['pregap'] = t['idx'].get(1, t['start']) - t['start']
        nxt = tracks[k + 1] if k + 1 < len(tracks) and tracks[k + 1]['file'] == t['file'] else None
        t['end'] = nxt['idx'].get(0, nxt['idx'].get(1)) if nxt else (os.path.getsize(t['file']) if os.path.exists(t['file']) else None)
    return tracks

def _copy_range(src, start, end, dst, h=None):
    """Copy bytes [start, end) of src to a new file dst, updating hash h if given."""
    with open(src, 'rb') as f, open(dst, 'wb') as o:
        f.seek(start); left = end - start
        while left > 0:
            b = f.read(min(left, 1 << 22))
            if not b: break
            o.write(b); left -= len(b)
            if h: h.update(b)

def _md5_range(path, start, end):
    """MD5 hex digest of bytes [start, end) of a file."""
    h = hashlib.md5()
    with open(path, 'rb') as f:
        f.seek(start); left = end - start
        while left > 0:
            b = f.read(min(left, 1 << 22))
            if not b: break
            h.update(b); left -= len(b)
    return h.hexdigest()

def disc_kind(track):
    """'psx' / 'sat' / None from the first sectors of a raw track 1."""
    with open(track['file'], 'rb') as f:
        f.seek(track['start']); head = f.read(2352 * 17)
    if head[:12] != _RAW_SYNC: return None
    if head[16:32] == b'SEGA SEGASATURN ': return 'sat'
    if head[16 * 2352 + 25:16 * 2352 + 30] == b'CD001' and b'PLAYSTATION' in head[16 * 2352 + 24:16 * 2352 + 64]: return 'psx'
    return None

RELEASE_NOTES = []                     # audio tracks that differ from the Redump dump (find_disc), repeated at the end

RELEASE_DISC_NAMES = {'psx': 'Mega Man 8 (USA) for PlayStation (SLUS-00453)', 'sat': 'Mega Man 8 (USA) for Sega Saturn (T-1216H)',
                      'jp': 'Rockman 8: Metal Heroes (Japan) for PlayStation (SLPS-00630)',
                      'jpsat': 'Rockman 8: Metal Heroes (Japan) for Sega Saturn (T-1214G)'}

def find_disc(kind, path):
    """The disc of `kind` ('psx' / 'sat' = the US discs, 'jp' / 'jpsat' = the Japanese PlayStation / Saturn disc) in `path`: a .cue file,
    or a folder holding its .cue and .bin files (searched with subfolders). Returns (cue, tracks); every problem ends
    with a message for the user."""
    other = {'psx': 'sat', 'sat': 'psx', 'jp': 'sat', 'jpsat': 'psx'}[kind]
    folder = {'psx': 'sat', 'sat': 'psx', 'jp': 'satjp', 'jpsat': 'psxjp'}[kind]   # where the other kind belongs
    label = {'psx': 'PlayStation', 'sat': 'Saturn', 'jp': 'Japanese PlayStation', 'jpsat': 'Japanese Saturn'}
    if not os.path.exists(path):
        raise SystemExit(f'Folder not found: {path}\n  Copy the folder holding the {label[kind]} disc (its .cue and .bin files) into '
                         f'"{os.path.dirname(path) or "."}" and rename it to "{os.path.basename(path)}".')
    if os.path.isdir(path):
        cues = [os.path.join(r, f) for r, _, fs in sorted(os.walk(path)) for f in sorted(fs) if f.lower().endswith('.cue')]
    elif path.lower().endswith('.cue'): cues = [path]
    else: raise SystemExit(f"{path}: give the disc's .cue file (or a folder holding it), not the .bin")
    if not cues:
        raise SystemExit(f'No .cue file in {path}\n  Put the {label[kind]} disc there as BIN/CUE (the .cue together with its .bin files).')
    notes = []
    for c in cues:
        try: tr = cue_tracks(c)
        except SystemExit as e: notes.append(f'  {c}: {e}'); continue
        if not os.path.exists(tr[0]['file']):
            notes.append(f'  {c}: its Track 1 file "{os.path.basename(tr[0]["file"])}" is not next to it'); continue
        k = disc_kind(tr[0])
        if k is None: notes.append(f'  {c}: not a PlayStation or Saturn disc image (raw BIN/CUE needed)'); continue
        if k == other:
            notes.append(f'  {c}: this is a {label[other]} disc; it belongs in the "{folder}" folder'); continue
        print(f'  checking {os.path.basename(c)} ...', flush=True)
        m = _md5_range(tr[0]['file'], tr[0]['start'], tr[0]['end'])
        if m == RELEASE_IN_MD5[kind]:
            notes = check_audio_tracks(c, tr, RELEASE_AUDIO_MD5[kind]) if kind in RELEASE_AUDIO_MD5 else []
            print(f'  found {RELEASE_DISC_NAMES[kind]} (Track 1 md5 OK' + (', audio tracks OK)' if kind in RELEASE_AUDIO_MD5 and not notes else ')'))
            for n in notes:
                print(f'  note: {n}'); RELEASE_NOTES.append(f'{RELEASE_DISC_NAMES[kind]}: {n}')
            return c, tr
        notes.append(f'  {c}: Track 1 md5 is {m}, expected {RELEASE_IN_MD5[kind]}: a different version or region, '
                     'or a modified/bad dump')
    raise SystemExit('\n'.join([f'\nCould not find {RELEASE_DISC_NAMES[kind]} in {path}:'] + notes +
                                ['  The builder needs a Redump-style BIN/CUE of the ' + ('Japanese' if kind in ('jp', 'jpsat') else 'US') + ' disc (see the instructions).']))

def check_audio_tracks(cue, tr, expect):
    """Check a disc's audio tracks against the Redump tracks (`expect` = {track number: md5}, from RELEASE_AUDIO_MD5).
    A missing or extra track stops the builder (it needs the complete disc); a track whose md5 differs returns a note
    (usually a rip without read-offset correction: the same audio a few samples shifted). Returns the notes."""
    nos = [t['no'] for t in tr[1:]]; stop, notes = [], []
    if sorted(nos) != sorted(expect): stop.append(f'  the disc has tracks {[1] + nos}, expected {[1] + sorted(expect)}')
    for t in tr[1:]:
        if t['no'] not in expect: continue
        if not os.path.exists(t['file']):
            stop.append(f'  Track {t["no"]} ("{os.path.basename(t["file"])}") is missing'); continue
        m = _md5_range(t['file'], t['start'], t['end'])
        if m != expect[t['no']]: notes.append(f'Track {t["no"]} md5 is {m}, the Redump dump has {expect[t["no"]]}')
    if stop:
        raise SystemExit('\n'.join([f'\n{cue}: Track 1 is right, but the disc is not complete:'] + stop +
                                    ['  The builder needs the complete disc: the .cue together with every track\'s .bin '
                                     '(one .bin per track, or one .bin for the whole disc).']))
    return notes

# ----------------------------------------------------------------- console progress bar (release build only)
class ProgressBar:
    """The release build's progress: one console line such as `[2/4] [############------------]  52%  Saturn music
    34/66  0:41`, redrawn in place when the work moves on and once a second (the clock), so a long step never looks
    stuck. The % comes from each phase's share of the build time (PHASES: step, start %, share %) and the work counted
    inside the phase; it never goes back. Without a console (output to a file or a pipe) it prints a plain line at
    every new step and every 10 %."""
    PHASES = {'read': (1, 0, 4), 'music': (2, 4, 72), 'build': (2, 76, 17), 'check': (3, 93, 5), 'write': (4, 98, 2)}
    WIDTH = 24
    def __init__(self, out=None):
        """Set up the build progress display (a redraw thread when output is a terminal)."""
        import threading, time
        self.time, self.out = time.time, out or sys.stdout
        self.tty = bool(getattr(self.out, 'isatty', lambda: False)())
        self.t0, self.step, self.pct, self.note, self.shown, self.plain = self.time(), 0, 0.0, '', 0, None
        self.lock, self.stop = threading.Lock(), threading.Event()
        self.th = threading.Thread(target=self._tick, daemon=True) if self.tty else None
        if self.th: self.th.start()
    def _tick(self):
        """Background loop redrawing the bar once a second so the elapsed time advances."""
        while not self.stop.wait(1.0):
            with self.lock:
                if self.step: self._draw()
    def update(self, phase, done=0, total=1, note=''):
        """Move to a build phase and advance the overall percentage from the work done within it."""
        step, start, share = self.PHASES[phase]
        with self.lock:
            self.step, self.note = step, note
            self.pct = min(100.0, max(self.pct, start + share * min(done, total) / max(total, 1)))
            self._draw()
    def _draw(self):
        """Draw the bar on a terminal, or print a plain line each time progress crosses a ten-percent step."""
        p = int(self.pct)
        if not self.tty:
            if (self.step, p // 10) != self.plain:
                self.plain = (self.step, p // 10)
                print(f'[{self.step}/4] {p:3d}%  {self.note}', file=self.out, flush=True)
            return
        s, n = int(self.time() - self.t0), int(self.WIDTH * self.pct / 100)
        line = f'[{self.step}/4] [{"#" * n}{"-" * (self.WIDTH - n)}] {p:3d}%  {self.note}  {s // 60}:{s % 60:02d}'
        self.out.write('\r' + line + ' ' * max(0, self.shown - len(line))); self.out.flush()
        self.shown = len(line)
    def close(self):
        """Stop the redraw thread and finish the output line."""
        self.stop.set()
        if self.th: self.th.join()
        with self.lock:
            if self.shown: self.out.write('\n'); self.out.flush(); self.shown = 0

PROGRESS = None                        # the ProgressBar while release_build runs

def progress(phase, done=0, total=1, note=''):
    """Moves the release build's progress bar (does nothing outside release_build)."""
    if PROGRESS is not None: PROGRESS.update(phase, done, total, note)

def release_build(discs, out_dir, keep_work=False):
    """The release build (no debug options): extracts the user's discs into $MM8_WORK, builds the patched PSX
    Track 1, checks it (check_build) and writes a complete bin/cue (Track 1 new, Track 2 copied; the silent Track 3 is
    left off, drop_znull; with the JP discs the JP PlayStation disc's Tracks 2-3, the JP ending song, as Tracks 3-4;
    then a short silent last track, SILENT_TAIL_SECTORS) into out_dir. discs: 'psx', 'sat', and 'jp' with 'jpsat'
    (both or neither)."""
    import shutil, tempfile
    pcue, ptr = discs['psx']; _, st = discs['sat']
    assert bool(discs.get('jp')) == bool(discs.get('jpsat')), 'the Japanese discs: both or neither'
    for t in ptr[1:]:
        if not os.path.exists(t['file']):
            raise SystemExit(f'{pcue}: Track {t["no"]} ("{os.path.basename(t["file"])}") is missing; the PlayStation disc needs every track')
    os.makedirs(out_dir, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix='mm8rel_', dir=WORK if os.path.isdir(WORK) else None)
    global PROGRESS
    PROGRESS = ProgressBar()
    try:
        def track1(tr, name):              # Track 1 as its own file (a whole-disc .bin is cut at Track 2)
            t = tr[0]
            if t['start'] == 0 and t['end'] == os.path.getsize(t['file']): return t['file']
            p = os.path.join(tmp, name); _copy_range(t['file'], t['start'], t['end'], p); return p
        psx_t1, sat_t1 = track1(ptr, 'psx_track1.bin'), track1(st, 'sat_track1.bin')
        jp_t1 = track1(discs['jp'][1], 'jp_track1.bin') if discs.get('jp') else None
        jps_t1 = track1(discs['jpsat'][1], 'jpsat_track1.bin') if discs.get('jpsat') else None
        for i, (side, src) in enumerate((('sat', sat_t1), ('psx', psx_t1))):
            progress('read', i, 2, 'Reading the discs')
            d = os.path.join(WORK, side); os.makedirs(d, exist_ok=True)
            iso = os.path.join(d, 'track1.iso')
            raw_to_iso(src, iso)
            extract_iso(iso, os.path.join(d, 'files'))
            pacroot = os.path.join(d, 'pac')
            for root, _, fs in os.walk(os.path.join(d, 'files')):
                for fn in fs:
                    if fn.upper().endswith('.PAC'):
                        od = os.path.join(pacroot, fn.split('.')[0]); os.makedirs(od, exist_ok=True)
                        for t, o, b in unpac(os.path.join(root, fn)):
                            with open(os.path.join(od, f'{t:03x}.bin'), 'wb') as fo: fo.write(b)
            os.remove(iso)
        _file.cache_clear()
        t1_name = f'{RELEASE_NAME} (Track 1).bin'
        out_t1 = os.path.join(out_dir, t1_name)
        tempfile.tempdir = tmp             # the compiler's scratch folders go into tmp and are removed with it
        with build_cache():
            banks = sat_music_banks_parallel(_music_bank_jobs(), tmp)
            build_image(psx_t1, out_t1, saturn_music=banks, jp=jp_t1, jp_sat=jps_t1)
            progress('check', 0, 1, 'Checking the new image')
            check_build(psx_t1, out_t1, saturn_music=banks, jp=jp_t1, jp_sat=jps_t1)
        keep = [(t['no'], t) for t in ptr[1:] if t['no'] != PSX_ZNULL_TRACK]
        if jp_t1:                          # step 4: the JP ending song, the JP disc's tracks 2-3 as tracks 3-4
            jtr = {t['no']: t for t in discs['jp'][1]}; secs = jp_end_tracks(jp_t1)[1]
            for k, no in enumerate((2, 3)):
                t = jtr[no]
                if t['end'] - t['start'] != (150 + secs[k]) * 2352 or t['idx'].get(1) != t['start'] + 150 * 2352:
                    raise SystemExit(f'{discs["jp"][0]}: Track {no} is not laid out as the Redump dump (a 2-second pregap, then '
                                     f'{secs[k]} sectors); the builder needs that track as Redump has it')
                keep.append((len(keep) + 2, t))
        progress('write', 0, len(keep) + 1, 'Writing the tracks')
        lines = [f'FILE "{t1_name}" BINARY', f'  TRACK 01 {ptr[0]["mode"]}', '    INDEX 01 00:00:00']
        tf = lambda b: '%02d:%02d:%02d' % (b // 2352 // 75 // 60, b // 2352 // 75 % 60, b // 2352 % 75)
        for no, t in keep:
            name = f'{RELEASE_NAME} (Track {no}).bin'
            _copy_range(t['file'], t['start'], t['end'], os.path.join(out_dir, name))
            progress('write', no - 1, len(keep) + 1, 'Writing the tracks')
            lines += [f'FILE "{name}" BINARY', f'  TRACK {no:02d} {t["mode"]}']
            for i, b in sorted(t['idx'].items()): lines.append(f'    INDEX {i:02d} {tf(b - t["start"])}')
        no = len(keep) + 2; name = f'{RELEASE_NAME} (Track {no}).bin'   # the silent last track (SILENT_TAIL_SECTORS)
        with open(os.path.join(out_dir, name), 'wb') as f: f.write(bytes(2352 * SILENT_TAIL_SECTORS))
        lines += [f'FILE "{name}" BINARY', f'  TRACK {no:02d} AUDIO', '    INDEX 00 00:00:00', '    INDEX 01 00:02:00']
        with open(os.path.join(out_dir, f'{RELEASE_NAME}.cue'), 'w', newline='\r\n') as f: f.write('\n'.join(lines) + '\n')
        h = _md5_range(out_t1, 0, os.path.getsize(out_t1))
        progress('write', len(keep) + 1, len(keep) + 1, 'Writing the tracks')
        return h
    finally:
        PROGRESS.close(); PROGRESS = None
        tempfile.tempdir = None
        shutil.rmtree(tmp, ignore_errors=True)
        if not keep_work:
            for side in ('sat', 'psx'): shutil.rmtree(os.path.join(WORK, side), ignore_errors=True)

def release_main(argv=None):
    """Entry point of the release builder (also `mm8tool.py release`)."""
    ap = argparse.ArgumentParser(prog='mm8tool.py release', description=f'{RELEASE_NAME} v{RELEASE_VERSION} builder')
    dd = os.environ.get('MM8_DISCS', 'discs')
    ap.add_argument('--psx', default=os.path.join(dd, 'psx'), help='US PlayStation disc: its .cue or a folder holding it (default: discs/psx)')
    ap.add_argument('--sat', default=os.path.join(dd, 'sat'), help='US Saturn disc: its .cue or a folder holding it (default: discs/sat)')
    ap.add_argument('--jp', default=os.path.join(dd, 'psxjp'), help='Japanese PlayStation disc (optional, together with --jp-sat: the Japanese version): its .cue or a folder holding it (default: discs/psxjp)')
    ap.add_argument('--jp-sat', default=os.path.join(dd, 'satjp'), help='Japanese Saturn disc (optional, together with --jp: the Japanese version): its .cue or a folder holding it (default: discs/satjp)')
    ap.add_argument('--out', default=os.environ.get('MM8_OUTPUT', 'output'), help='folder for the finished bin/cue (default: ./output)')
    ap.add_argument('--keep-work', action='store_true', help='keep the extracted disc files in $MM8_WORK')
    a = ap.parse_args(argv)
    print(f'{RELEASE_NAME} v{RELEASE_VERSION} builder\n')
    print('Looking for the discs ...', flush=True)
    discs = {'psx': find_disc('psx', a.psx), 'sat': find_disc('sat', a.sat)}
    has_cue = lambda p: os.path.isdir(p) and any(f.lower().endswith('.cue') for r, _, fs in os.walk(p) for f in fs) or p.lower().endswith('.cue')
    jp, jps = has_cue(a.jp), has_cue(a.jp_sat)
    if jp and jps:                                     # the Japanese version needs both Japanese discs
        discs['jp'] = find_disc('jp', a.jp); discs['jpsat'] = find_disc('jpsat', a.jp_sat)
    elif jp or jps:
        have, miss = (a.jp, a.jp_sat) if jp else (a.jp_sat, a.jp)
        raise SystemExit(f'\nFound a Japanese disc in {have}, but not the other one in {miss}.\n'
                         '  The Japanese version needs both Japanese discs (PlayStation and Saturn). Add the missing one, '
                         'or remove both to build without the Japanese version.')
    else: print('  no Japanese discs given: the Japanese version will be locked')
    if os.path.isdir(os.path.join(WORK, 'sat')) or os.path.isdir(os.path.join(WORK, 'psx')):
        raise SystemExit(f'{WORK} already holds extracted discs; give MM8_WORK an empty folder')
    os.makedirs(WORK, exist_ok=True)
    md5 = release_build(discs, a.out, a.keep_work)
    print(f'\nDone. Your image is in: {os.path.abspath(a.out)}')
    print(f'  Open "{RELEASE_NAME}.cue" in your emulator (or burn the .cue).')
    print(f'  Track 1 md5: {md5}' + ('  (matches the tested build)' if md5 == RELEASE_OUT_MD5['jp' if discs.get('jp') else 'us'] else
          '\n  Note: this differs from the tested build (another compiler/library version made slightly different code). '
          'The image passed its checks, but please mention this md5 if you report a problem.'))
    if RELEASE_NOTES:
        print('\n  Note: these audio tracks are not byte-identical to the Redump dump:')
        for n in RELEASE_NOTES: print(f'    {n}')
        print('  This usually means the ripping program did not correct the drive\'s read offset: the music is the same, '
              'shifted by a fraction of a millisecond, and the build is fine. The audio tracks were copied as '
              'you gave them. For an exact match, dump the discs with redumper, DiscImageCreator or MPF.')

def main():
    """Command-line entry point."""
    argv = sys.argv[1:]
    if argv[:1] == ['_music-bank-worker']: return _music_bank_worker()
    if argv[:1] == ['release']: argv = argv[1:]
    release_main(argv)

if __name__ == '__main__':
    main()
