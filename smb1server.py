"""Minimal SMB1 (CIFS, "NT LM 0.12") file server for Open PS2 Loader.

Modern Windows no longer accepts the NTLMv1 logins OPL makes, so the built-in
Windows file sharing cannot serve a PS2. This server speaks just enough SMB1
for OPL: it accepts any user/password, never asks for signing, supports files
over 4 GB, and serves one folder as one share. Standard library only.

Logins are checked with the classic LM / NTLMv1 challenge-response that OPL
sends (pure-Python DES and MD4 below, as modern crypto libraries dropped them).
That scheme is weak by today's standards, so also restrict who can reach the
port with a firewall rule (the loader's setup step allows only the PS2).
A blank password switches the login check off.
"""

import fnmatch
import os
import shutil
import socket
import socketserver
import struct
import threading
import time

# ---- NT status codes -------------------------------------------------------
OK = 0
NO_MORE_FILES = 0x80000006
NOT_IMPLEMENTED = 0xC0000002
INVALID_HANDLE = 0xC0000008
INVALID_PARAMETER = 0xC000000D
NO_SUCH_FILE = 0xC000000F
ACCESS_DENIED = 0xC0000022
NAME_NOT_FOUND = 0xC0000034
NAME_COLLISION = 0xC0000035
PATH_NOT_FOUND = 0xC000003A
DISK_FULL = 0xC000007F
FILE_IS_A_DIRECTORY = 0xC00000BA
NOT_SUPPORTED = 0xC00000BB
BAD_NETWORK_NAME = 0xC00000CC
DIRECTORY_NOT_EMPTY = 0xC0000101
INVALID_LEVEL = 0xC0000148
LOGON_FAILURE = 0xC000006D
TOO_MANY_OPENED_FILES = 0xC000011F
NO_SERVER_RESOURCES = 0xC0000205

# (error class, error code) for clients that did not ask for NT status codes
DOS_ERRORS = {
    NO_MORE_FILES: (1, 18), NOT_IMPLEMENTED: (2, 0xFFFF), INVALID_HANDLE: (1, 6),
    INVALID_PARAMETER: (1, 87), NO_SUCH_FILE: (1, 2), ACCESS_DENIED: (1, 5),
    NAME_NOT_FOUND: (1, 2), NAME_COLLISION: (1, 80), PATH_NOT_FOUND: (1, 3),
    DISK_FULL: (3, 39), FILE_IS_A_DIRECTORY: (1, 5), NOT_SUPPORTED: (2, 0xFFFF),
    BAD_NETWORK_NAME: (2, 6), DIRECTORY_NOT_EMPTY: (1, 145), INVALID_LEVEL: (1, 124),
    LOGON_FAILURE: (2, 2), TOO_MANY_OPENED_FILES: (1, 4), NO_SERVER_RESOURCES: (2, 89),
}

# ---- commands --------------------------------------------------------------
C_MKDIR, C_RMDIR, C_CLOSE, C_FLUSH, C_DELETE, C_RENAME = 0x00, 0x01, 0x04, 0x05, 0x06, 0x07
C_QINFO, C_SETINFO, C_CHECKDIR, C_SEEK, C_SETINFO2 = 0x08, 0x09, 0x10, 0x12, 0x22
C_LOCKING, C_TRANS, C_ECHO, C_OPEN_ANDX, C_READ_ANDX, C_WRITE_ANDX = 0x24, 0x25, 0x2B, 0x2D, 0x2E, 0x2F
C_TRANS2, C_FIND_CLOSE2, C_TREE_DISCONNECT, C_NEGOTIATE = 0x32, 0x34, 0x71, 0x72
C_SESSION_SETUP, C_LOGOFF, C_TREE_CONNECT, C_QDISK, C_NT_TRANS, C_NT_CREATE = 0x73, 0x74, 0x75, 0x80, 0xA0, 0xA2
ANDX = {C_LOCKING, C_OPEN_ANDX, C_READ_ANDX, C_WRITE_ANDX, C_SESSION_SETUP, C_LOGOFF,
        C_TREE_CONNECT, C_NT_CREATE}

CAP_LARGE_FILES, CAP_NT_SMBS, CAP_STATUS32, CAP_NT_FIND = 0x08, 0x10, 0x40, 0x200
CAP_LARGE_READX, CAP_LARGE_WRITEX = 0x4000, 0x8000
CAPABILITIES = (CAP_LARGE_FILES | CAP_NT_SMBS | CAP_STATUS32 | CAP_NT_FIND
                | CAP_LARGE_READX | CAP_LARGE_WRITEX)
MAX_READ = 1 << 20
MAX_CHAIN = 8                           # most commands accepted in one chained (AndX) request
# A console that is switched off never says goodbye. Windows then asks "still there?" after
# this much silence, and gives up after 10 unanswered tries. A console that is merely quiet
# (in a menu, or a paused game) answers, so it is never dropped by this.
KEEPALIVE_IDLE_MS, KEEPALIVE_INTERVAL_MS = 120000, 30000    # gentle: a dead PS2 is dropped after ~7 min
ATTR_READONLY, ATTR_DIRECTORY, ATTR_ARCHIVE, ATTR_NORMAL = 0x01, 0x10, 0x20, 0x80


# ---- LM / NTLMv1 challenge-response (DES + MD4, pure Python) ----------------
_IP = [58, 50, 42, 34, 26, 18, 10, 2, 60, 52, 44, 36, 28, 20, 12, 4, 62, 54, 46, 38, 30, 22, 14, 6,
       64, 56, 48, 40, 32, 24, 16, 8, 57, 49, 41, 33, 25, 17, 9, 1, 59, 51, 43, 35, 27, 19, 11, 3,
       61, 53, 45, 37, 29, 21, 13, 5, 63, 55, 47, 39, 31, 23, 15, 7]
_FP = [40, 8, 48, 16, 56, 24, 64, 32, 39, 7, 47, 15, 55, 23, 63, 31, 38, 6, 46, 14, 54, 22, 62, 30,
       37, 5, 45, 13, 53, 21, 61, 29, 36, 4, 44, 12, 52, 20, 60, 28, 35, 3, 43, 11, 51, 19, 59, 27,
       34, 2, 42, 10, 50, 18, 58, 26, 33, 1, 41, 9, 49, 17, 57, 25]
_E = [32, 1, 2, 3, 4, 5, 4, 5, 6, 7, 8, 9, 8, 9, 10, 11, 12, 13, 12, 13, 14, 15, 16, 17,
      16, 17, 18, 19, 20, 21, 20, 21, 22, 23, 24, 25, 24, 25, 26, 27, 28, 29, 28, 29, 30, 31, 32, 1]
_P = [16, 7, 20, 21, 29, 12, 28, 17, 1, 15, 23, 26, 5, 18, 31, 10,
      2, 8, 24, 14, 32, 27, 3, 9, 19, 13, 30, 6, 22, 11, 4, 25]
_PC1 = [57, 49, 41, 33, 25, 17, 9, 1, 58, 50, 42, 34, 26, 18, 10, 2, 59, 51, 43, 35, 27, 19, 11, 3,
        60, 52, 44, 36, 63, 55, 47, 39, 31, 23, 15, 7, 62, 54, 46, 38, 30, 22, 14, 6,
        61, 53, 45, 37, 29, 21, 13, 5, 28, 20, 12, 4]
_PC2 = [14, 17, 11, 24, 1, 5, 3, 28, 15, 6, 21, 10, 23, 19, 12, 4, 26, 8, 16, 7, 27, 20, 13, 2,
        41, 52, 31, 37, 47, 55, 30, 40, 51, 45, 33, 48, 44, 49, 39, 56, 34, 53, 46, 42, 50, 36, 29, 32]
_SHIFTS = [1, 1, 2, 2, 2, 2, 2, 2, 1, 2, 2, 2, 2, 2, 2, 1]
_SBOX = [
    [14, 4, 13, 1, 2, 15, 11, 8, 3, 10, 6, 12, 5, 9, 0, 7, 0, 15, 7, 4, 14, 2, 13, 1, 10, 6, 12, 11, 9, 5, 3, 8,
     4, 1, 14, 8, 13, 6, 2, 11, 15, 12, 9, 7, 3, 10, 5, 0, 15, 12, 8, 2, 4, 9, 1, 7, 5, 11, 3, 14, 10, 0, 6, 13],
    [15, 1, 8, 14, 6, 11, 3, 4, 9, 7, 2, 13, 12, 0, 5, 10, 3, 13, 4, 7, 15, 2, 8, 14, 12, 0, 1, 10, 6, 9, 11, 5,
     0, 14, 7, 11, 10, 4, 13, 1, 5, 8, 12, 6, 9, 3, 2, 15, 13, 8, 10, 1, 3, 15, 4, 2, 11, 6, 7, 12, 0, 5, 14, 9],
    [10, 0, 9, 14, 6, 3, 15, 5, 1, 13, 12, 7, 11, 4, 2, 8, 13, 7, 0, 9, 3, 4, 6, 10, 2, 8, 5, 14, 12, 11, 15, 1,
     13, 6, 4, 9, 8, 15, 3, 0, 11, 1, 2, 12, 5, 10, 14, 7, 1, 10, 13, 0, 6, 9, 8, 7, 4, 15, 14, 3, 11, 5, 2, 12],
    [7, 13, 14, 3, 0, 6, 9, 10, 1, 2, 8, 5, 11, 12, 4, 15, 13, 8, 11, 5, 6, 15, 0, 3, 4, 7, 2, 12, 1, 10, 14, 9,
     10, 6, 9, 0, 12, 11, 7, 13, 15, 1, 3, 14, 5, 2, 8, 4, 3, 15, 0, 6, 10, 1, 13, 8, 9, 4, 5, 11, 12, 7, 2, 14],
    [2, 12, 4, 1, 7, 10, 11, 6, 8, 5, 3, 15, 13, 0, 14, 9, 14, 11, 2, 12, 4, 7, 13, 1, 5, 0, 15, 10, 3, 9, 8, 6,
     4, 2, 1, 11, 10, 13, 7, 8, 15, 9, 12, 5, 6, 3, 0, 14, 11, 8, 12, 7, 1, 14, 2, 13, 6, 15, 0, 9, 10, 4, 5, 3],
    [12, 1, 10, 15, 9, 2, 6, 8, 0, 13, 3, 4, 14, 7, 5, 11, 10, 15, 4, 2, 7, 12, 9, 5, 6, 1, 13, 14, 0, 11, 3, 8,
     9, 14, 15, 5, 2, 8, 12, 3, 7, 0, 4, 10, 1, 13, 11, 6, 4, 3, 2, 12, 9, 5, 15, 10, 11, 14, 1, 7, 6, 0, 8, 13],
    [4, 11, 2, 14, 15, 0, 8, 13, 3, 12, 9, 7, 5, 10, 6, 1, 13, 0, 11, 7, 4, 9, 1, 10, 14, 3, 5, 12, 2, 15, 8, 6,
     1, 4, 11, 13, 12, 3, 7, 14, 10, 15, 6, 8, 0, 5, 9, 2, 6, 11, 13, 8, 1, 4, 10, 7, 9, 5, 0, 15, 14, 2, 3, 12],
    [13, 2, 8, 4, 6, 15, 11, 1, 10, 9, 3, 14, 5, 0, 12, 7, 1, 15, 13, 8, 10, 3, 7, 4, 12, 5, 6, 11, 0, 14, 9, 2,
     7, 11, 4, 1, 9, 12, 14, 2, 0, 6, 10, 13, 15, 3, 5, 8, 2, 1, 14, 7, 4, 10, 8, 13, 15, 12, 9, 0, 3, 5, 6, 11],
]


def _permute(value, table, width):
    out = 0
    for pos in table:
        out = (out << 1) | ((value >> (width - pos)) & 1)
    return out


def des_encrypt(key8, block8):
    """Single-block DES encryption (ECB)."""
    k = _permute(int.from_bytes(key8, "big"), _PC1, 64)
    c, d = k >> 28, k & 0xFFFFFFF
    subkeys = []
    for shift in _SHIFTS:
        c = ((c << shift) | (c >> (28 - shift))) & 0xFFFFFFF
        d = ((d << shift) | (d >> (28 - shift))) & 0xFFFFFFF
        subkeys.append(_permute((c << 28) | d, _PC2, 56))
    block = _permute(int.from_bytes(block8, "big"), _IP, 64)
    left, right = block >> 32, block & 0xFFFFFFFF
    for sk in subkeys:
        x = _permute(right, _E, 32) ^ sk
        f = 0
        for i in range(8):
            six = (x >> (42 - 6 * i)) & 0x3F
            row, col = ((six >> 4) & 2) | (six & 1), (six >> 1) & 0xF
            f = (f << 4) | _SBOX[i][row * 16 + col]
        left, right = right, left ^ _permute(f, _P, 32)
    return _permute((right << 32) | left, _FP, 64).to_bytes(8, "big")


def _key7(s):
    """Spread a 7-byte key over 8 bytes (parity bits unused)."""
    return bytes([s[0] & 0xFE, ((s[0] << 7) | (s[1] >> 1)) & 0xFE, ((s[1] << 6) | (s[2] >> 2)) & 0xFE,
                  ((s[2] << 5) | (s[3] >> 3)) & 0xFE, ((s[3] << 4) | (s[4] >> 4)) & 0xFE,
                  ((s[4] << 3) | (s[5] >> 5)) & 0xFE, ((s[5] << 2) | (s[6] >> 6)) & 0xFE,
                  (s[6] << 1) & 0xFE])


def md4(data):
    def rol(x, n):
        return ((x << n) | (x >> (32 - n))) & 0xFFFFFFFF
    msg = data + b"\x80" + b"\0" * ((55 - len(data)) % 64) + struct.pack("<Q", len(data) * 8)
    a, b, c, d = 0x67452301, 0xEFCDAB89, 0x98BADCFE, 0x10325476
    for off in range(0, len(msg), 64):
        x = struct.unpack_from("<16I", msg, off)
        aa, bb, cc, dd = a, b, c, d
        for i in range(16):
            k, s = i, (3, 7, 11, 19)[i % 4]
            a = rol((a + ((b & c) | (~b & d)) + x[k]) & 0xFFFFFFFF, s)
            a, b, c, d = d, a, b, c
        for i in range(16):
            k, s = (i % 4) * 4 + i // 4, (3, 5, 9, 13)[i % 4]
            a = rol((a + ((b & c) | (b & d) | (c & d)) + x[k] + 0x5A827999) & 0xFFFFFFFF, s)
            a, b, c, d = d, a, b, c
        for i, k in enumerate((0, 8, 4, 12, 2, 10, 6, 14, 1, 9, 5, 13, 3, 11, 7, 15)):
            s = (3, 9, 11, 15)[i % 4]
            a = rol((a + (b ^ c ^ d) + x[k] + 0x6ED9EBA1) & 0xFFFFFFFF, s)
            a, b, c, d = d, a, b, c
        a, b, c, d = (a + aa) & 0xFFFFFFFF, (b + bb) & 0xFFFFFFFF, (c + cc) & 0xFFFFFFFF, (d + dd) & 0xFFFFFFFF
    return struct.pack("<4I", a, b, c, d)


def nt_hash(password):
    return md4(password.encode("utf-16-le"))


def lm_hash(password):
    pw = password.upper().encode("latin-1", "replace")[:14].ljust(14, b"\0")
    return des_encrypt(_key7(pw[:7]), b"KGS!@#$%") + des_encrypt(_key7(pw[7:]), b"KGS!@#$%")


def challenge_response(hash16, challenge):
    h = hash16.ljust(21, b"\0")
    return b"".join(des_encrypt(_key7(h[i:i + 7]), challenge) for i in (0, 7, 14))


def password_ok(password, challenge, oem_blob, unicode_blob):
    """True if either blob is a valid LM / NTLM response (or the plain password)."""
    nt = challenge_response(nt_hash(password), challenge)
    if nt in (unicode_blob, oem_blob):
        return True
    if len(password) <= 14 and challenge_response(lm_hash(password), challenge) in (oem_blob, unicode_blob):
        return True
    plain = password.encode("latin-1", "replace")
    return oem_blob.rstrip(b"\0") == plain and bool(plain)


class SMBError(Exception):
    def __init__(self, status):
        super().__init__(hex(status))
        self.status = status


def filetime(t):
    return int((t + 11644473600) * 10000000)


def dos_datetime(t):
    lt = time.localtime(max(t, 315532800))
    date = ((lt.tm_year - 1980) << 9) | (lt.tm_mon << 5) | lt.tm_mday
    tm = (lt.tm_hour << 11) | (lt.tm_min << 5) | (lt.tm_sec // 2)
    return date, tm


def os_error_status(e):
    if isinstance(e, FileNotFoundError):
        return NAME_NOT_FOUND
    if isinstance(e, FileExistsError):
        return NAME_COLLISION
    if isinstance(e, PermissionError):
        return ACCESS_DENIED
    if isinstance(e, OSError) and e.errno == 28:
        return DISK_FULL
    if isinstance(e, OSError) and e.errno in (39, 41, 66):
        return DIRECTORY_NOT_EMPTY
    return ACCESS_DENIED


class Info:
    """File metadata in the shapes SMB wants."""

    def __init__(self, path, name=None):
        st = os.stat(path)
        self.name = name if name is not None else os.path.basename(path)
        self.is_dir = os.path.isdir(path)
        self.size = 0 if self.is_dir else st.st_size
        self.alloc = (self.size + 4095) & ~4095
        self.ctime, self.atime, self.mtime = st.st_ctime, st.st_atime, st.st_mtime
        if self.is_dir:
            self.attrs = ATTR_DIRECTORY
        else:
            self.attrs = ATTR_ARCHIVE | (0 if os.access(path, os.W_OK) else ATTR_READONLY)

    def times(self):
        return struct.pack("<QQQQ", filetime(self.ctime), filetime(self.atime),
                           filetime(self.mtime), filetime(self.mtime))


class Request:
    def __init__(self, conn, cmd, pkt, off, resp_off, unicode, ctx):
        self.conn, self.cmd, self.pkt, self.unicode, self.ctx = conn, cmd, pkt, unicode, ctx
        wc = pkt[off]
        self.words = pkt[off + 1:off + 1 + 2 * wc]
        bc = struct.unpack_from("<H", pkt, off + 1 + 2 * wc)[0]
        self.data_off = off + 3 + 2 * wc              # absolute offset of data in pkt
        self.data = pkt[self.data_off:self.data_off + bc]
        self.resp_off = resp_off                      # where this block lands in the reply

    def resp_data_start(self, words_len):
        return self.resp_off + 1 + words_len + 2

    def get_str(self, buf, pos, base):
        """Read a null-terminated string; base = absolute packet offset of buf[0]."""
        if self.unicode:
            if (base + pos) & 1:
                pos += 1
            end = pos
            while end + 1 < len(buf) and buf[end:end + 2] != b"\0\0":
                end += 2
            return buf[pos:end].decode("utf-16-le", "replace"), end + 2
        end = buf.find(b"\0", pos)
        if end < 0:
            end = len(buf)
        return buf[pos:end].decode("latin-1"), end + 1

    def put_str(self, s, abs_off=None, terminate=True):
        """Encode a string; abs_off (if given) is used to add Unicode alignment."""
        if self.unicode:
            pad = b"\0" if abs_off is not None and abs_off & 1 else b""
            return pad + s.encode("utf-16-le") + (b"\0\0" if terminate else b"")
        return s.encode("latin-1", "replace") + (b"\0" if terminate else b"")


class Connection(socketserver.BaseRequestHandler):
    def setup(self):
        self.request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        try:
            self.request.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            if hasattr(socket, "SIO_KEEPALIVE_VALS"):
                self.request.ioctl(socket.SIO_KEEPALIVE_VALS, (1, KEEPALIVE_IDLE_MS, KEEPALIVE_INTERVAL_MS))
        except (OSError, ValueError):                   # not vital: without it a dead console just lingers
            pass
        self.srv = self.server.owner
        self.fids, self.searches, self.trees = {}, {}, {}
        self.next_fid, self.next_sid, self.next_tid = 0x4000, 1, 1
        self.user = ""
        self.challenge = os.urandom(8)
        self.logged_in = False
        self.peer = self.client_address[0]
        self.srv.active += 1
        now = time.time()
        self.info = {"peer": self.peer, "iso": None, "since": now, "last": now, "read": 0.0}
        self.srv.sessions[id(self)] = self.info
        self.srv.conns[id(self)] = self.request
        self.srv.emit(f"{self.peer} connected")

    def finish(self):
        for h in self.fids.values():
            if h["file"]:
                try:
                    h["file"].close()
                except OSError:
                    pass
        self.fids.clear()
        self.srv.active -= 1
        self.srv.sessions.pop(id(self), None)
        self.srv.conns.pop(id(self), None)
        self.srv.emit(f"{self.peer} disconnected")

    # ---- transport ----
    def recv_exact(self, n):
        chunks, got = [], 0
        while got < n:
            c = self.request.recv(min(n - got, 1 << 16))
            if not c:
                return None
            chunks.append(c)
            got += len(c)
        return b"".join(chunks)

    def handle(self):
        try:
            while True:
                hdr = self.recv_exact(4)
                if not hdr:
                    return
                length = int.from_bytes(hdr[1:4], "big")
                payload = self.recv_exact(length) if length else b""
                if payload is None:
                    return
                if hdr[0] == 0x81:                      # NetBIOS session request
                    self.request.sendall(b"\x82\x00\x00\x00")
                    continue
                if hdr[0] != 0x00:                      # keep-alive etc.
                    continue
                if payload[:4] != b"\xffSMB" or len(payload) < 35:
                    self.srv.emit(f"{self.peer} sent a non-SMB1 packet; closing")
                    return
                reply = self.dispatch(payload)
                if reply:
                    self.request.sendall(len(reply).to_bytes(4, "big") + reply)
        except (ConnectionError, TimeoutError, OSError):
            return

    # ---- dispatch (with AndX chaining) ----
    def dispatch(self, pkt):
        self.info["last"] = time.time()
        first_cmd = cmd = pkt[4]
        flags, flags2 = pkt[9], struct.unpack_from("<H", pkt, 10)[0]
        tid, pid, uid, mid = struct.unpack_from("<HHHH", pkt, 24)
        ctx = {"tid": tid, "uid": uid, "noreply": False}
        unicode = bool(flags2 & 0x8000)
        status, blocks, off, resp_off = OK, [], 32, 32
        while True:
            name = HANDLERS.get(cmd)
            try:
                if off + 3 > len(pkt):
                    raise SMBError(INVALID_PARAMETER)
                req = Request(self, cmd, pkt, off, resp_off, unicode, ctx)
                if name is None:
                    self.srv.emit(f"{self.peer} unsupported SMB command 0x{cmd:02x}")
                    raise SMBError(NOT_IMPLEMENTED)
                if self.srv.verbose:
                    self.srv.emit(f"  cmd 0x{cmd:02x} {name}")
                words, data = getattr(self, name)(req)
            except SMBError as e:
                status = e.status
                if self.srv.verbose:
                    self.srv.emit(f"  -> error 0x{status:08x} for command 0x{cmd:02x}")
                blocks.append((cmd, b"", b""))
                break
            except OSError as e:
                status = os_error_status(e)
                blocks.append((cmd, b"", b""))
                break
            except (struct.error, IndexError, ValueError, OverflowError) as e:
                self.srv.emit(f"{self.peer} malformed 0x{cmd:02x} request: {e}")
                status = INVALID_PARAMETER
                blocks.append((cmd, b"", b""))
                break
            blocks.append((cmd, words, data))
            resp_off += 1 + len(words) + 2 + len(data)
            if cmd in ANDX and len(req.words) >= 4 and req.words[0] != 0xFF:
                cmd, nxt = req.words[0], struct.unpack_from("<H", req.words, 2)[0]
                # the next command must lie further on in the packet, and chains are short
                if nxt <= off or nxt + 3 > len(pkt) or len(blocks) >= MAX_CHAIN:
                    self.srv.emit(f"{self.peer} malformed chained request (command 0x{cmd:02x})")
                    status = INVALID_PARAMETER
                    blocks.append((cmd, b"", b""))
                    break
                off = nxt
                continue
            break
        if ctx["noreply"]:
            return None
        if status and not flags2 & 0x4000:
            cls, code = DOS_ERRORS.get(status, (2, 1))
            status_bytes = struct.pack("<BBH", cls, 0, code)
        else:
            status_bytes = struct.pack("<I", status)
        out = bytearray(b"\xffSMB" + bytes([first_cmd]) + status_bytes
                        + bytes([flags | 0x80])
                        + struct.pack("<H", flags2 & 0xC001)
                        + pkt[12:14] + b"\0" * 10
                        + struct.pack("<HHHH", ctx["tid"], pid, ctx["uid"], mid))
        for i, (_cmd, words, data) in enumerate(blocks):
            if len(words) >= 4 and i + 1 < len(blocks):
                # AndX header: name the next command and where its block starts
                nxt = len(out) + 1 + len(words) + 2 + len(data)
                words = bytes([blocks[i + 1][0], 0]) + struct.pack("<H", nxt) + words[4:]
            out += bytes([len(words) // 2]) + words + struct.pack("<H", len(data) & 0xFFFF) + data
        return bytes(out)

    # ---- helpers ----
    def root_for(self, req):
        tree = self.trees.get(req.ctx["tid"])
        if tree is None or tree == "IPC":
            raise SMBError(ACCESS_DENIED)
        return tree

    def resolve(self, req, name):
        root = self.root_for(req)
        parts = [p for p in name.replace("/", "\\").split("\\") if p not in ("", ".")]
        for p in parts:
            if p == ".." or ":" in p or "\0" in p:
                raise SMBError(NAME_NOT_FOUND)
        return os.path.join(root, *parts) if parts else root

    def new_fid(self, path, fobj):
        fid = self.next_fid
        for _ in range(0xC000):                         # 0x4001..0xFFFE, round and round, skipping any in use
            fid = fid + 1 if fid < 0xFFFE else 0x4001
            if fid not in self.fids:
                break
        else:
            if fobj:
                fobj.close()
            raise SMBError(TOO_MANY_OPENED_FILES)
        self.next_fid = fid
        self.fids[fid] = {"path": path, "file": fobj, "pos": 0, "game": False}
        return fid

    def drop_fid(self, fid):
        """Forget a handle and close its file (also used when an open fails half way)."""
        h = self.fids.pop(fid, None)
        if h is None:
            return None
        try:
            if h["file"]:
                h["file"].close()
        finally:
            if h["path"] == self.info["iso"]:
                # the game shown as being played is whichever game file is still open
                games = [x["path"] for x in self.fids.values() if x["game"]]
                self.info["iso"] = h["path"] if h["path"] in games else (games[-1] if games else None)
        return h

    def handle_of(self, fid):
        h = self.fids.get(fid)
        if h is None:
            raise SMBError(INVALID_HANDLE)
        return h

    def open_path(self, req, name, want_write, disposition, want_dir=False):
        """disposition: NT CreateDisposition. Returns (fid, action, Info)."""
        path = self.resolve(req, name)
        exists = os.path.exists(path)
        action = 1
        if want_dir or (exists and os.path.isdir(path)):
            if not exists:
                if disposition not in (2, 3):
                    raise SMBError(NAME_NOT_FOUND)
                os.mkdir(path)
                action = 2
            elif not os.path.isdir(path):
                raise SMBError(NAME_COLLISION)
            return self.new_fid(path, None), action, Info(path)
        if not exists:
            if disposition in (1, 4):
                raise SMBError(NAME_NOT_FOUND if os.path.isdir(os.path.dirname(path))
                               else PATH_NOT_FOUND)
            f = open(path, "w+b", buffering=0)
            action = 2
        elif disposition == 2:
            raise SMBError(NAME_COLLISION)
        elif disposition in (0, 4, 5):
            f = open(path, "w+b", buffering=0)
            action = 3
        elif want_write:
            try:
                f = open(path, "r+b", buffering=0)
            except PermissionError:
                f = open(path, "rb", buffering=0)
        else:
            f = open(path, "rb", buffering=0)
        fid = self.new_fid(path, f)
        try:
            info = Info(path)
        except OSError:
            self.drop_fid(fid)
            raise
        if path.lower().endswith((".iso", ".zso")):
            self.fids[fid]["game"] = True
            self.info["iso"] = path
            self.srv.emit(f"{self.peer} opened {os.path.basename(path)}")
        return fid, action, info

    # ---- session ----
    def negotiate(self, req):
        dialects = [d for d in req.data.split(b"\x02")[1:]]
        names = [d.split(b"\0")[0] for d in dialects]
        if b"NT LM 0.12" not in names:
            return struct.pack("<H", 0xFFFF), b""
        words = struct.pack("<HBHHIIIIQhB", names.index(b"NT LM 0.12"), 0x03, 50, 1,
                            16644, 65536, 0, CAPABILITIES, filetime(time.time()),
                            0, 8)
        return words, self.challenge + b"WORKGROUP\0" + b"PS2LOADER\0"

    def session_setup(self, req):
        w = req.words
        oem_blob = uni_blob = b""
        if len(w) == 26:                                # NT LM 0.12, no extended security
            oem_len, uni_len = struct.unpack_from("<HH", w, 14)
            oem_blob = bytes(req.data[:oem_len])
            uni_blob = bytes(req.data[oem_len:oem_len + uni_len])
            try:
                self.user = req.get_str(req.data, oem_len + uni_len, req.data_off)[0]
            except (IndexError, ValueError):
                self.user = "?"
        elif len(w) == 24:                              # extended security: never offered
            raise SMBError(NOT_SUPPORTED)
        if self.srv.password:
            user_ok = not self.srv.user or self.user.lower() == self.srv.user.lower()
            if not (user_ok and password_ok(self.srv.password, self.challenge, oem_blob, uni_blob)):
                self.srv.emit(f"{self.peer} login REJECTED for '{self.user}' "
                              "(wrong user name or password)")
                raise SMBError(LOGON_FAILURE)
        self.logged_in = True
        req.ctx["uid"] = 1
        self.srv.emit(f"{self.peer} logged in as '{self.user or 'guest'}'")
        start = req.resp_data_start(6)
        data = req.put_str("Windows", start) + req.put_str("PS2 Loader") + req.put_str("WORKGROUP")
        return struct.pack("<BBHH", 0xFF, 0, 0, 0), data

    def logoff(self, req):
        return struct.pack("<BBH", 0xFF, 0, 0), b""

    def tree_connect(self, req):
        if not self.logged_in:
            raise SMBError(ACCESS_DENIED)
        pw_len = struct.unpack_from("<H", req.words, 6)[0]
        path, _ = req.get_str(req.data, pw_len, req.data_off)
        share = path.replace("/", "\\").rstrip("\\").split("\\")[-1]
        ipc = share.upper() == "IPC$"
        if not ipc and share.lower() != self.srv.share.lower():
            self.srv.emit(f"{self.peer} asked for share '{share}' - serving '{self.srv.share}' anyway")
        tid = self.next_tid
        for _ in range(0xFFFF):                         # 1..0xFFFE, round and round, skipping any in use
            if tid not in self.trees:
                break
            tid = tid + 1 if tid < 0xFFFE else 1
        else:
            raise SMBError(NO_SERVER_RESOURCES)
        self.next_tid = tid + 1 if tid < 0xFFFE else 1
        self.trees[tid] = "IPC" if ipc else self.srv.root
        req.ctx["tid"] = tid
        if not ipc:
            self.srv.emit(f"{self.peer} opened the games share")
        service = b"IPC\0" if ipc else b"A:\0"
        start = req.resp_data_start(6) + len(service)
        return struct.pack("<BBHH", 0xFF, 0, 0, 1), service + req.put_str("" if ipc else "NTFS", start)

    def tree_disconnect(self, req):
        self.trees.pop(req.ctx["tid"], None)
        return b"", b""

    def echo(self, req):
        if len(req.words) >= 2 and struct.unpack_from("<H", req.words)[0] == 0:
            req.ctx["noreply"] = True
        return struct.pack("<H", 1), bytes(req.data)

    # ---- open / close ----
    def nt_create(self, req):
        (name_len, _flags, _rootfid, access, _alloc, _attrs, _share, disposition,
         options) = struct.unpack_from("<HIIIQIIII", req.words, 5)
        raw = req.data
        if req.unicode:
            pad = req.data_off & 1
            name = raw[pad:pad + name_len].decode("utf-16-le", "replace")
        else:
            name = raw[:name_len].decode("latin-1")
        name = name.rstrip("\0")
        want_write = bool(access & (0x2 | 0x4 | 0x10000 | 0x40000000 | 0x10000000 | 0x02000000))
        fid, action, info = self.open_path(req, name, want_write, disposition, bool(options & 1))
        try:
            words = (struct.pack("<BBHBHI", 0xFF, 0, 0, 0, fid, action) + info.times()
                     + struct.pack("<IQQHHB", info.attrs, info.alloc, info.size, 0, 0, int(info.is_dir)))
        except (struct.error, ValueError, OverflowError):
            self.drop_fid(fid)                          # no answer can be sent, so do not keep it open
            raise
        return words, b""

    def open_andx(self, req):
        _flags, mode, _sattr, _fattr, _ctime, func = struct.unpack_from("<HHHHIH", req.words, 4)
        name, _ = req.get_str(req.data, 0, req.data_off)
        exists_action, create = func & 3, bool(func & 0x10)
        if exists_action == 2:
            disposition = 5 if create else 4
        elif exists_action == 1:
            disposition = 3 if create else 1
        else:
            disposition = 2
        fid, action, info = self.open_path(req, name, (mode & 7) in (1, 2), disposition)
        try:
            words = struct.pack("<BBHHHIIHHHHIH", 0xFF, 0, 0, fid, info.attrs, int(info.mtime),
                                min(info.size, 0xFFFFFFFF), mode & 7, 0, 0, action, 0, 0)
        except (struct.error, ValueError, OverflowError):
            self.drop_fid(fid)                          # no answer can be sent, so do not keep it open
            raise
        return words, b""

    def close(self, req):
        fid = struct.unpack_from("<H", req.words)[0]
        if self.drop_fid(fid) is None:
            raise SMBError(INVALID_HANDLE)
        return b"", b""

    def flush(self, req):
        return b"", b""

    # ---- read / write ----
    def read_andx(self, req):
        fid, offset, count, _min, high = struct.unpack_from("<HIHHI", req.words, 4)
        if len(req.words) >= 24:
            offset |= struct.unpack_from("<I", req.words, 20)[0] << 32
        if high != 0xFFFFFFFF:
            count |= (high & 0xFFFF) << 16
        h = self.handle_of(fid)
        if not h["file"]:
            raise SMBError(FILE_IS_A_DIRECTORY)
        h["file"].seek(offset)
        content = h["file"].read(min(count, MAX_READ)) or b""
        self.srv.note_read(len(content))
        if h["game"]:
            self.info["iso"] = h["path"]                # the game being read is the one being played
            self.info["read"] = self.info["last"]
        pad = req.resp_data_start(24) & 1               # align data like Windows does
        words = struct.pack("<BBHHHHHHH", 0xFF, 0, 0, 0, 0, 0, len(content) & 0xFFFF,
                            req.resp_data_start(24) + pad, len(content) >> 16) + b"\0" * 8
        return words, b"\0" * pad + content

    def write_andx(self, req):
        fid, offset, _timeout, _mode, _remaining, len_high, length, data_off = \
            struct.unpack_from("<HIIHHHHH", req.words, 4)
        if len(req.words) >= 28:
            offset |= struct.unpack_from("<I", req.words, 24)[0] << 32
        length |= len_high << 16
        h = self.handle_of(fid)
        if not h["file"]:
            raise SMBError(FILE_IS_A_DIRECTORY)
        payload = req.pkt[data_off:data_off + length]
        h["file"].seek(offset)
        try:
            written = h["file"].write(payload) if payload else 0
        except (OSError, ValueError) as e:
            raise SMBError(ACCESS_DENIED) from e
        return struct.pack("<BBHHHHH", 0xFF, 0, 0, written & 0xFFFF, 0xFFFF, written >> 16, 0), b""

    def seek(self, req):
        fid, mode, off = struct.unpack_from("<HHi", req.words)
        h = self.handle_of(fid)
        size = os.path.getsize(h["path"]) if h["file"] else 0
        pos = off if mode == 0 else (h["pos"] + off if mode == 1 else size + off)
        h["pos"] = max(pos, 0)
        return struct.pack("<I", h["pos"] & 0xFFFFFFFF), b""

    def locking(self, req):
        return struct.pack("<BBH", 0xFF, 0, 0), b""

    # ---- path operations ----
    def _path_arg(self, req, pos=0):
        if pos < len(req.data) and req.data[pos] == 0x04:
            pos += 1
        return req.get_str(req.data, pos, req.data_off)

    def mkdir(self, req):
        os.mkdir(self.resolve(req, self._path_arg(req)[0]))
        return b"", b""

    def rmdir(self, req):
        os.rmdir(self.resolve(req, self._path_arg(req)[0]))
        return b"", b""

    def delete(self, req):
        path = self.resolve(req, self._path_arg(req)[0])
        if os.path.isdir(path):
            raise SMBError(FILE_IS_A_DIRECTORY)
        os.remove(path)
        return b"", b""

    def rename(self, req):
        old, pos = self._path_arg(req)
        new, _ = self._path_arg(req, pos)
        dst = self.resolve(req, new)
        if os.path.exists(dst):
            raise SMBError(NAME_COLLISION)
        os.rename(self.resolve(req, old), dst)
        return b"", b""

    def checkdir(self, req):
        if not os.path.isdir(self.resolve(req, self._path_arg(req)[0])):
            raise SMBError(PATH_NOT_FOUND)
        return b"", b""

    def query_information(self, req):
        path = self.resolve(req, self._path_arg(req)[0])
        if not os.path.exists(path):
            raise SMBError(NAME_NOT_FOUND)
        info = Info(path)
        return struct.pack("<HII", info.attrs, int(info.mtime), min(info.size, 0xFFFFFFFF)) + b"\0" * 10, b""

    def set_information(self, req):
        return b"", b""

    def query_disk(self, req):
        du = shutil.disk_usage(self.root_for(req))
        unit = 32768
        return struct.pack("<HHHHH", min(du.total // unit, 0xFFFF), 64, 512,
                           min(du.free // unit, 0xFFFF), 0), b""

    def find_close2(self, req):
        self.searches.pop(struct.unpack_from("<H", req.words)[0], None)
        return b"", b""

    def unsupported(self, req):
        raise SMBError(NOT_SUPPORTED)

    # ---- TRANSACTION2 ----
    def trans2(self, req):
        (_tpc, _tdc, _mpc, max_data, _msc, _r, _flags, _timeout, _r2,
         pc, po, dc, do, setup_count, _r3) = struct.unpack_from("<HHHHBBHIHHHHHBB", req.words)
        if not setup_count:
            raise SMBError(INVALID_PARAMETER)
        sub = struct.unpack_from("<H", req.words, 28)[0]
        params, tdata = req.pkt[po:po + pc], req.pkt[do:do + dc]
        fn = TRANS2.get(sub)
        if fn is None:
            self.srv.emit(f"{self.peer} unsupported TRANS2 subcommand 0x{sub:02x}")
            raise SMBError(NOT_SUPPORTED)
        if self.srv.verbose:
            self.srv.emit(f"    trans2 0x{sub:02x} {fn}")
        rparams, rdata = getattr(self, fn)(req, params, po, tdata, max_data or 65535)
        start = req.resp_data_start(20)
        pad1 = (4 - start % 4) % 4
        p_off = start + pad1
        pad2 = (4 - (p_off + len(rparams)) % 4) % 4
        d_off = p_off + len(rparams) + pad2
        words = struct.pack("<HHHHHHHHHBB", len(rparams), len(rdata), 0, len(rparams), p_off, 0,
                            len(rdata), d_off, 0, 0, 0)
        return words, b"\0" * pad1 + rparams + b"\0" * pad2 + rdata

    def _dir_entry(self, req, level, info, with_resume):
        name = req.put_str(info.name, terminate=False)
        if level == 1:
            cd, ct = dos_datetime(info.ctime)
            ad, at = dos_datetime(info.atime)
            wd, wt = dos_datetime(info.mtime)
            head = struct.pack("<I", 0) if with_resume else b""
            return (head + struct.pack("<HHHHHHIIHB", cd, ct, ad, at, wd, wt,
                                       min(info.size, 0xFFFFFFFF), min(info.alloc, 0xFFFFFFFF),
                                       info.attrs, len(name))
                    + name + (b"\0\0" if req.unicode else b"\0"))
        if level == 0x103:
            body = struct.pack("<II", 0, len(name)) + name
        else:
            body = (struct.pack("<I", 0) + info.times()
                    + struct.pack("<QQII", info.size, info.alloc, info.attrs, len(name)))
            if level in (0x102, 0x104):
                body += struct.pack("<I", 0)
            if level == 0x104:
                body += b"\0" * 26                      # no 8.3 short name
            elif level != 0x101 and level != 0x102:
                raise SMBError(INVALID_LEVEL)
            body += name
        total = 4 + len(body)
        total += (8 - total % 8) % 8
        return struct.pack("<I", total) + body + b"\0" * (total - 4 - len(body))

    def _fill_search(self, req, search, count, level, max_data, with_resume):
        out, n, last = bytearray(), 0, 0
        while search and n < max(count, 1):
            entry = self._dir_entry(req, level, search[0], with_resume)
            if n and len(out) + len(entry) > max_data:
                break
            last = len(out)
            out += entry
            search.pop(0)
            n += 1
        if level != 1 and n:
            out[last:last + 4] = b"\0\0\0\0"            # last entry: NextEntryOffset = 0
        return bytes(out), n, last

    def t2_find_first(self, req, params, po, tdata, max_data):
        _sattr, count, flags, level, _storage = struct.unpack_from("<HHHHI", params)
        pattern, _ = req.get_str(params, 12, po)
        pattern = pattern.replace("/", "\\")
        folder, _, mask = pattern.rpartition("\\")
        path = self.resolve(req, folder)
        if not os.path.isdir(path):
            raise SMBError(PATH_NOT_FOUND)
        mask = mask or "*"
        if any(c in mask for c in '*?<>"'):
            glob = mask.replace("<", "*").replace(">", "?").replace('"', ".").lower()
            match_all = glob in ("*", "*.*")
            entries = []
            for special in (".", ".."):
                if match_all:
                    entries.append(Info(path, special))
            for name in sorted(os.listdir(path), key=str.lower):
                if match_all or fnmatch.fnmatchcase(name.lower(), glob):
                    try:
                        entries.append(Info(os.path.join(path, name), name))
                    except OSError:
                        pass
        else:
            target = os.path.join(path, mask)
            entries = [Info(target, mask)] if os.path.exists(target) else []
        if not entries:
            raise SMBError(NO_SUCH_FILE)
        data, n, last = self._fill_search(req, entries, count, level, max_data, bool(flags & 4))
        end = not entries
        sid = self.next_sid
        self.next_sid = self.next_sid % 0x7FFF + 1
        if not (flags & 1 or (flags & 2 and end)):
            self.searches[sid] = entries
        return struct.pack("<HHHHH", sid, n, int(end), 0, last), data

    def t2_find_next(self, req, params, po, tdata, max_data):
        sid, count, level, _resume, flags = struct.unpack_from("<HHHIH", params)
        entries = self.searches.get(sid)
        if not entries:
            # OPL keeps asking until it gets an error; answer the way Windows does
            self.searches.pop(sid, None)
            raise SMBError(NO_MORE_FILES)
        data, n, last = self._fill_search(req, entries, count, level, max_data, bool(flags & 4))
        end = not entries
        if flags & 1 or (flags & 2 and end):
            self.searches.pop(sid, None)
        return struct.pack("<HHHH", n, int(end), 0, last), data

    def _file_info(self, req, level, info):
        level = {1004: 0x101, 1005: 0x102, 1007: 0x103, 1018: 0x107}.get(level, level)
        basic = info.times() + struct.pack("<II", info.attrs, 0)
        standard = struct.pack("<QQIBB", info.alloc, info.size, 1, 0, int(info.is_dir))
        if level == 1 or level == 2:
            cd, ct = dos_datetime(info.ctime)
            ad, at = dos_datetime(info.atime)
            wd, wt = dos_datetime(info.mtime)
            out = struct.pack("<HHHHHHIIH", cd, ct, ad, at, wd, wt, min(info.size, 0xFFFFFFFF),
                              min(info.alloc, 0xFFFFFFFF), info.attrs)
            return out + (struct.pack("<I", 0) if level == 2 else b"")
        if level == 0x101:
            return basic
        if level == 0x102:
            return standard
        if level == 0x103:
            return struct.pack("<I", 0)
        if level == 0x107:
            name = info.name.encode("utf-16-le")
            return basic + standard + b"\0\0" + struct.pack("<II", 0, len(name)) + name
        raise SMBError(INVALID_LEVEL)

    def t2_query_path(self, req, params, po, tdata, max_data):
        level = struct.unpack_from("<H", params)[0]
        name, _ = req.get_str(params, 6, po)
        path = self.resolve(req, name)
        if not os.path.exists(path):
            raise SMBError(NAME_NOT_FOUND if os.path.isdir(os.path.dirname(path)) else PATH_NOT_FOUND)
        return b"\0\0", self._file_info(req, level, Info(path))

    def t2_query_file(self, req, params, po, tdata, max_data):
        fid, level = struct.unpack_from("<HH", params)
        return b"\0\0", self._file_info(req, level, Info(self.handle_of(fid)["path"]))

    def t2_set_info(self, req, params, po, tdata, max_data):
        if len(params) >= 4 and len(tdata) >= 8:
            fid, level = struct.unpack_from("<HH", params)
            h = self.fids.get(fid)
            if level in (0x104, 1020) and h and h["file"]:
                h["file"].truncate(struct.unpack_from("<Q", tdata)[0])
        return b"\0\0", b""

    def t2_query_fs(self, req, params, po, tdata, max_data):
        level = struct.unpack_from("<H", params)[0]
        du = shutil.disk_usage(self.root_for(req))
        label = "PS2".encode("utf-16-le")
        if level == 1:
            return b"", struct.pack("<IIIIH", 0, 8, min(du.total // 4096, 0xFFFFFFFF),
                                    min(du.free // 4096, 0xFFFFFFFF), 512)
        if level == 2:
            return b"", struct.pack("<IB", 0x50533200, 3) + b"PS2\0"
        if level in (0x102, 1001):
            return b"", struct.pack("<QIIH", filetime(0), 0x50533200, len(label), 0) + label
        if level in (0x103, 1003):
            return b"", struct.pack("<QQII", du.total // 4096, du.free // 4096, 8, 512)
        if level in (0x104, 1004):
            return b"", struct.pack("<II", 7, 0)
        if level in (0x105, 1005):
            fs = "NTFS".encode("utf-16-le")
            return b"", struct.pack("<III", 0x07, 255, len(fs)) + fs
        if level == 1007:
            units = du.total // 4096, du.free // 4096, du.free // 4096
            return b"", struct.pack("<QQQII", *units, 8, 512)
        raise SMBError(INVALID_LEVEL)


HANDLERS = {
    C_NEGOTIATE: "negotiate", C_SESSION_SETUP: "session_setup", C_LOGOFF: "logoff",
    C_TREE_CONNECT: "tree_connect", C_TREE_DISCONNECT: "tree_disconnect", C_ECHO: "echo",
    C_NT_CREATE: "nt_create", C_OPEN_ANDX: "open_andx", C_CLOSE: "close", C_FLUSH: "flush",
    C_READ_ANDX: "read_andx", C_WRITE_ANDX: "write_andx", C_SEEK: "seek", C_LOCKING: "locking",
    C_MKDIR: "mkdir", C_RMDIR: "rmdir", C_DELETE: "delete", C_RENAME: "rename",
    C_CHECKDIR: "checkdir", C_QINFO: "query_information", C_SETINFO: "set_information",
    C_SETINFO2: "set_information", C_QDISK: "query_disk", C_FIND_CLOSE2: "find_close2",
    C_TRANS2: "trans2", C_TRANS: "unsupported", C_NT_TRANS: "unsupported",
}
TRANS2 = {0x01: "t2_find_first", 0x02: "t2_find_next", 0x03: "t2_query_fs",
          0x05: "t2_query_path", 0x06: "t2_set_info", 0x07: "t2_query_file", 0x08: "t2_set_info"}


class _TCPServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = False
    request_queue_size = 16


class SMB1Server:
    def __init__(self, root, share="PS2SMB", host="0.0.0.0", port=4450, on_event=None,
                 verbose=False, user="", password=""):
        self.root, self.share, self.host, self.port = os.path.abspath(root), share, host, port
        self.user, self.password = user, password       # blank password = no login check
        self.on_event, self.verbose = on_event, verbose
        self._tcp = None
        self._thread = None
        self.active = 0                                 # connections open right now
        self.reads = []                                 # (time, bytes) of recent game reads, for a speed figure
        self.sessions = {}                              # live connections: peer, open game, last activity
        self.conns = {}                                 # live connections: their sockets (for stop)

    def note_read(self, n):
        now = time.time()
        reads = self.reads
        reads.append((now, n))
        if len(reads) > 4000 or (reads and now - reads[0][0] > 120):
            self.reads = [r for r in reads if now - r[0] <= 60]

    def read_speed(self, window=30.0):
        """(MB/s over the busiest second, MB read) in the last `window` seconds; (0, 0) if idle."""
        now = time.time()
        per_second = {}
        for when, n in list(self.reads):
            if now - when <= window:
                per_second[int(when)] = per_second.get(int(when), 0) + n
        if not per_second:
            return 0.0, 0.0
        return max(per_second.values()) / 2**20, sum(per_second.values()) / 2**20

    def emit(self, text):
        if self.on_event:
            try:
                self.on_event(text)
            except Exception:                           # a logger must never kill a connection
                pass

    def status(self):
        """Snapshot of the connected consoles: list of dicts
        (peer, iso = path of the game being read or None, since, last, read)."""
        return [dict(v) for v in list(self.sessions.values())]

    @property
    def running(self):
        return self._tcp is not None

    def start(self):
        """Bind and serve in a background thread. Raises OSError if the port is taken."""
        if self._tcp:
            return
        tcp = _TCPServer((self.host, self.port), Connection)
        tcp.owner = self
        self._tcp = tcp
        self._thread = threading.Thread(target=tcp.serve_forever, daemon=True)
        self._thread.start()
        self.emit(f"game server listening on port {self.port}, serving {self.root}")

    def stop(self):
        if self._tcp:
            self._tcp.shutdown()
            self._tcp.server_close()
            self._tcp = None
            # hang up on the consoles still connected, so their open files are let go and
            # nobody carries on with the old folder or login
            for sock in list(self.conns.values()):
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    sock.close()
                except OSError:
                    pass
            deadline = time.time() + 2.0                # give their threads a moment to tidy up
            while self.conns and time.time() < deadline:
                time.sleep(0.02)
            self.emit("game server stopped")

    def serve_forever(self):
        self.start()
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            self.stop()
