"""Bridge between hdl_dump and a PS2 hard drive served by OPL's NBD server.

hdl_dump knows how to install games on a PS2 HDD, but on Windows it can only
reach a real disk or its own old UDP "HDL server" protocol. Recent OPL builds
expose the drive over NBD instead. This bridge pretends to be that old UDP
server on 127.0.0.1 and forwards every sector read/write to the PS2 over NBD,
so the proven hdl_dump does all the disk-format work and no driver is needed.

    hdl_dump  --UDP 127.0.0.1:12345-->  bridge  --NBD 10809-->  PS2 (OPL)

Run:  python hdlbridge.py <ps2-ip> [--read-only]
      python hdlbridge.py --image <file> [--read-only]     (local test image)
"""

import atexit
import os
import json
import socket
import struct
import sys
import threading
import time
import weakref

SECTOR = 512
BLOCK = 64 * 1024                 # read cache block
# Writes are gathered into pieces this big before they go to the PS2. Measured on a real PS2
# (OPL 1.2.0 Beta, same bytes written back, 8 MB x 3): 64 KB pieces 0.82 MB/s, 256 KB 1.45,
# 512 KB 1.56, 1 MB 1.61. Reads gain nothing from bigger pieces.
WRITE_BLOCK = 512 * 1024
CMD_STAT, CMD_READ, CMD_WRITE, CMD_SYNC, CMD_SHUTDOWN = 1, 2, 3, 4, 5
MAGIC = b"AoE"
NBD_REQ, NBD_REPLY = 0x25609513, 0x67446698
NBD_READ, NBD_WRITE, NBD_DISC, NBD_FLUSH = 0, 1, 2, 3


class BackendError(Exception):
    pass


# --------------------------------------------------------------------------
# Talking to OPL's NBD server (lwNBD) without upsetting it
#
# The server runs in one small thread on the PS2 and takes one connection at a time. It
# stops answering - until it is started again on the PS2 - when connections are not ended
# tidily or follow each other too closely. So, everywhere in this program:
#   * one connection at a time, and NBD_GAP seconds between one ending and the next
#     starting (the gate below);
#   * a connection is always ended the NBD way: "disconnect" in the transfer phase,
#     "abort" during the handshake;
#   * the socket is then closed without a reset: we stop sending, take whatever the PS2
#     still has to say, and only then close. (Closing a socket that holds unread data -
#     such as the server's greeting - makes Windows send a reset instead of a goodbye.)
#   * only whole 512-byte sectors are asked for: the server divides offset and length
#     by 512 and sends back fewer bytes than asked for otherwise, and both ends then
#     wait for each other for ever.
# --------------------------------------------------------------------------
NBD_GAP = 5.0                           # seconds between one connection ending and the next starting
NBD_OPT_EXPORT_NAME, NBD_OPT_ABORT = 1, 2
_gate = {"ended": 0.0, "lock": threading.Lock()}
_open = weakref.WeakSet()               # every NBDBackend that is connected right now


# ---- how many of the PS2 server's connections have been used since it was started ----
WRITE_HELP = ("On the PS2: stop the NBD server, then in OPL go to Settings, turn on "
              "'Enable Write Operations', choose Save Changes, and start the NBD server again.")
SLOTS = 5                               # OPL's NBD server stops accepting after this many (measured)
_slots = {"used": 0, "path": None}


def slots_file(path):
    """Keep the count in this file, so it survives closing and reopening the program."""
    _slots["path"] = path
    try:
        with open(path, "r", encoding="utf-8") as f:
            _slots["used"] = max(0, int(json.load(f).get("used", 0)))
    except (OSError, ValueError, AttributeError, TypeError):
        _slots["used"] = 0


def slots_used():
    return _slots["used"]


def _slots_set(n):
    if n == _slots["used"]:
        return
    _slots["used"] = n
    if _slots["path"]:
        try:
            with open(_slots["path"], "w", encoding="utf-8") as f:
                json.dump({"used": n}, f)
        except OSError:
            pass


def _wait_gap():
    """Before connecting; call with the gate lock held."""
    left = NBD_GAP - (time.time() - _gate["ended"])
    if 0 < left <= NBD_GAP:
        time.sleep(left)


def _ended():
    _gate["ended"] = time.time()


def _recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(min(n - len(buf), 1 << 16))
        if not chunk:
            raise BackendError("PS2 closed the NBD connection")
        buf += chunk
    return bytes(buf)


def _goodbye(sock):
    """Close a socket with a goodbye, never a reset."""
    try:
        sock.shutdown(socket.SHUT_WR)                   # we have nothing more to send
        sock.settimeout(1.0)
        for _ in range(64):                             # take what the PS2 still has, until it closes too
            if not sock.recv(4096):
                break
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


def nbd_port_open(host, port=10809, timeout=2.0):
    """Is the PS2's NBD server accepting connections? A complete, polite visit: connect,
    hear its greeting, say "abort" (the NBD way to leave during the handshake), close.
    When the program already has its one kept connection, that is asked instead: the
    server serves one client at a time, so a knock would only be kept waiting."""
    with _kept["lock"]:
        dev = _kept["dev"]
        if dev is not None and _kept["key"][:2] == (host, int(port)):
            if dev.lock.locked() or dev.alive(max(timeout, 3.0)):
                return True
            _drop_kept()                                # it has gone: the PS2's server was restarted
            _slots_set(0)
    with _gate["lock"]:
        _wait_gap()
        try:
            sock = socket.create_connection((host, int(port)), timeout=timeout)
        except OSError as e:
            if isinstance(e, ConnectionRefusedError):
                _slots_set(0)                           # not listening: it starts afresh next time
            return False                                # nothing was connected, so no gap is needed
        try:
            sock.settimeout(max(timeout, 2.0))
            greeting = _recv_exact(sock, 18)
            if greeting[:16] == b"NBDMAGICIHAVEOPT":
                hflags = struct.unpack(">H", greeting[16:])[0]
                sock.sendall(struct.pack(">I", hflags & 3)
                             + b"IHAVEOPT" + struct.pack(">II", NBD_OPT_ABORT, 0))
                _recv_exact(sock, 20)                   # its acknowledgement
        except (OSError, BackendError):
            pass                                        # it answered the door; that is all we asked
        finally:
            _goodbye(sock)
            _ended()
        return True


def close_all():
    """End every open connection to the PS2 properly (the program is closing)."""
    for dev in list(_open):
        try:
            dev.close()
        except Exception:                               # closing must never stop the program closing
            pass


atexit.register(close_all)


class NBDBackend:
    def __init__(self, host, port=10809, export="hdd0"):
        self.lock = threading.Lock()                    # one request at a time, and no close in the middle of one
        self.closed = False
        self.whole_sectors = export.startswith("hdd")
        self.handle = 0
        with _gate["lock"]:
            _wait_gap()
            self.s = socket.create_connection((host, port), timeout=30)   # failing here: nothing to tidy up
            try:
                self.s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                if self._rx(8) != b"NBDMAGIC" or self._rx(8) != b"IHAVEOPT":
                    raise BackendError("not an NBD server")
                hflags = struct.unpack(">H", self._rx(2))[0]
                self.s.sendall(struct.pack(">I", hflags & 3))
                name = export.encode()
                self.s.sendall(b"IHAVEOPT" + struct.pack(">II", NBD_OPT_EXPORT_NAME, len(name)) + name)
                self.size, self.flags = struct.unpack(">QH", self._rx(10))
                if not hflags & 2:
                    self._rx(124)
            except BaseException:                       # the handshake failed: still leave tidily
                self.closed = True
                _goodbye(self.s)
                _ended()
                raise
        _open.add(self)

    def _rx(self, n):
        return _recv_exact(self.s, n)

    def _request(self, kind, offset, length, payload=b""):
        if self.closed:
            raise BackendError("the connection to the PS2 has been closed")
        if self.whole_sectors and kind in (NBD_READ, NBD_WRITE) and (offset % SECTOR or length % SECTOR):
            raise BackendError("the PS2 drive can only be read and written in whole 512-byte sectors "
                               f"(asked for {length} bytes at {offset})")
        self.handle += 1
        self.s.sendall(struct.pack(">IHHQQI", NBD_REQ, 0, kind, self.handle, offset, length) + payload)
        magic, error, handle = struct.unpack(">IIQ", self._rx(16))
        if magic != NBD_REPLY or handle != self.handle:
            raise BackendError("NBD reply out of step")
        if error:
            if kind == NBD_WRITE and error in (1, 30):  # "not permitted" / "read-only"
                raise BackendError("the PS2 refused to write: its NBD server is read-only. " + WRITE_HELP)
            raise BackendError(f"PS2 reported error {error} for {'write' if kind == NBD_WRITE else 'request'}")

    def read(self, offset, length):
        with self.lock:
            self._request(NBD_READ, offset, length)
            return self._rx(length)

    def write(self, offset, data):
        with self.lock:
            self._request(NBD_WRITE, offset, len(data), data)

    def flush(self):
        with self.lock:
            if self.flags & 4:
                self._request(NBD_FLUSH, 0, 0)

    def alive(self, timeout=5.0):
        """Does the PS2 still answer on this connection? (Reads one sector.)"""
        if self.closed:
            return False
        if not self.lock.acquire(timeout=timeout):
            return True                                 # busy with a request: it is in use, so alive
        try:
            self.s.settimeout(timeout)
            self._request(NBD_READ, 0, SECTOR)
            self._rx(SECTOR)
            self.s.settimeout(30)
            return True
        except (OSError, BackendError, struct.error):
            return False
        finally:
            self.lock.release()

    def close(self):
        """Say "disconnect" and close. Waits for a request that is under way (from another
        thread) to finish first, so the two can never be mixed up on the wire."""
        if self.closed:
            return
        free = self.lock.acquire(timeout=15)
        self.closed = True
        try:
            if free:                                    # else: a request is stuck; just hang up
                try:
                    self.s.sendall(struct.pack(">IHHQQI", NBD_REQ, 0, NBD_DISC, 0, 0, 0))
                except OSError:
                    pass
        finally:
            if free:
                self.lock.release()
        _goodbye(self.s)
        _open.discard(self)
        _ended()


# OPL's NBD server never frees a connection that has read or written the drive, however it
# is ended, and it has room for five (measured on a real PS2: the sixth is refused until
# the server is restarted). So the program keeps ONE connection and uses it for every job.
_kept = {"dev": None, "key": None, "lock": threading.RLock(), "made": 0}


def _drop_kept():
    """Forget the kept connection (call with the _kept lock held)."""
    dev, _kept["dev"], _kept["key"] = _kept["dev"], None, None
    if dev is not None:
        try:
            dev.close()
        except Exception:
            pass


class _Lease:
    """What a job gets: the kept connection, with a close() that only hands it back."""

    def __init__(self, dev):
        self._dev, self._done = dev, False
        self.size, self.flags = dev.size, dev.flags
        # dev.flags & 2 (NBD_FLAG_READ_ONLY) is NOT trusted: OPL's server sets it even when it
        # accepts writes (seen on a real PS2). A refused write is reported when it happens.

    def _use(self):
        if self._done:
            raise BackendError("the connection to the PS2 has been closed")
        return self._dev

    def read(self, offset, length):
        return self._use().read(offset, length)

    def write(self, offset, data):
        return self._use().write(offset, data)

    def flush(self):
        return self._use().flush()

    def close(self):
        self._done = True                               # the connection itself stays open


def connect(host, port=10809, export="hdd0"):
    """The program's one connection to the PS2's NBD server (opened now if need be)."""
    key = (host, int(port), export)
    with _kept["lock"]:
        dev = _kept["dev"]
        if dev is not None and _kept["key"] != key:
            _drop_kept()                                # another export is wanted
            dev = None
        elif dev is not None and not dev.alive(5.0):
            _drop_kept()                                # it has gone: the PS2's server was restarted
            _slots_set(0)
            dev = None
        if dev is None:
            try:
                dev = NBDBackend(host, int(port), export)
            except ConnectionRefusedError:
                _slots_set(0)
                raise
            _kept["dev"], _kept["key"] = dev, key
            _kept["made"] += 1
            _slots_set(_slots["used"] + 1)
        return _Lease(dev)


def kept_open():
    """Is the program's one connection to the PS2 open right now?"""
    dev = _kept["dev"]
    return dev is not None and not dev.closed


def connections_made():
    """How many real connections this run of the program has opened (each costs the PS2 a slot)."""
    return _kept["made"]


class FileBackend:
    def __init__(self, path, read_only=False):
        self.f = open(path, "rb" if read_only else "r+b", buffering=0)
        self.size = os.path.getsize(path)

    def read(self, offset, length):
        self.f.seek(offset)
        return self.f.read(length).ljust(length, b"\0")

    def write(self, offset, data):
        self.f.seek(offset)
        self.f.write(data)

    def flush(self):
        pass

    def close(self):
        self.f.close()


class Bridge:
    def __init__(self, backend, read_only=False, on_progress=None, listen=("127.0.0.1", 12345)):
        self.dev, self.read_only, self.on_progress = backend, read_only, on_progress
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
        self.sock.bind(listen)
        self.sock.settimeout(0.5)
        self.cache = {}                        # block number -> bytes (read cache)
        self.wstart, self.wbuf = None, bytearray()   # pending sequential write
        self.last_flushed = (None, b"")
        self.bytes_written = self.bytes_read = self.refused_writes = 0
        self.stop = False
        self.error = None                      # the last device error, for a clearer message
        self.skip = None                     # set by skip_filler() while a game is sent

    # ---- leaving out a game's blank filler ----
    def skip_filler(self, iso_path, skips):
        """Until end_skip(): the next writes are a game being installed from iso_path.
        hdl_dump sends the disc from its first byte to its last, in order, before
        anything else. Writes that fall wholly inside `skips` (byte ranges of the
        ISO that are only filler) are not sent to the drive. Every write is compared
        with the ISO first; the moment one does not match, skipping stops for good."""
        self.end_skip()
        self._flush_writes()
        self.skip = {"file": open(iso_path, "rb"), "map": list(skips), "pos": 0,
                     "end": os.path.getsize(iso_path), "last": None, "dropped": False,
                     "skipped": 0, "in_step": True}

    def end_skip(self):
        """Stop skipping. Returns (bytes left out, True if the stream matched the ISO throughout)."""
        sk, self.skip = self.skip, None
        if not sk:
            return 0, True
        sk["file"].close()
        return sk["skipped"], sk["in_step"] and sk["pos"] >= sk["end"]

    def _is_filler(self, sector, data):
        sk = self.skip
        if not sk or not sk["in_step"]:
            return False
        if sector == sk["last"]:               # the same packet sent again
            return sk["dropped"]
        if sk["pos"] >= sk["end"]:             # the disc is done; headers follow
            return False
        sk["file"].seek(sk["pos"])
        if sk["file"].read(len(data)).ljust(len(data), b"\0") != data:
            sk["in_step"] = False
            return False
        start = sk["pos"]
        sk["pos"] += len(data)
        sk["last"] = sector
        lo, hi, m = 0, len(sk["map"]), sk["map"]
        while lo < hi:
            mid = (lo + hi) // 2
            if m[mid][1] <= start:
                lo = mid + 1
            else:
                hi = mid
        sk["dropped"] = lo < len(m) and m[lo][0] <= start and start + len(data) <= m[lo][1]
        if sk["dropped"]:
            sk["skipped"] += len(data)
        return sk["dropped"]

    # ---- device access with cache / write coalescing ----
    def _flush_writes(self):
        if self.wstart is None:
            return
        data = bytes(self.wbuf)
        self.dev.write(self.wstart * SECTOR, data)
        first, last = (self.wstart * SECTOR) // BLOCK, (self.wstart * SECTOR + len(data) - 1) // BLOCK
        for b in range(first, last + 1):
            self.cache.pop(b, None)
        self.bytes_written += len(data)
        self.last_flushed = (self.wstart, data)
        self.wstart, self.wbuf = None, bytearray()
        if self.on_progress:
            self.on_progress(self)

    def _read(self, sector, count):
        self._flush_writes()                   # reads always see completed writes
        offset, length = sector * SECTOR, count * SECTOR
        out = bytearray()
        while length:
            b = offset // BLOCK
            block = self.cache.get(b)
            if block is None:
                want = min(BLOCK, self.dev.size - b * BLOCK)
                block = self.dev.read(b * BLOCK, want)
                self.bytes_read += want
                if len(self.cache) >= 128:
                    self.cache.pop(next(iter(self.cache)))
                self.cache[b] = block
            start = offset - b * BLOCK
            piece = block[start:start + length]
            if not piece:
                raise BackendError("read past the end of the drive")
            out += piece
            offset += len(piece)
            length -= len(piece)
        return bytes(out)

    def _already_written(self, sector, data):
        """True for a retransmitted write whose data we already hold."""
        for start, buf in ((self.wstart, self.wbuf), self.last_flushed):
            if start is not None and start <= sector:
                rel = (sector - start) * SECTOR
                if rel + len(data) <= len(buf) and buf[rel:rel + len(data)] == data:
                    return True
        return False

    def _write(self, sector, data):
        if self._is_filler(sector, data):
            return
        if self._already_written(sector, data):
            return
        if self.wstart is not None and sector == self.wstart + len(self.wbuf) // SECTOR:
            self.wbuf += data
        else:
            self._flush_writes()
            self.wstart, self.wbuf = sector, bytearray(data)
        if len(self.wbuf) >= WRITE_BLOCK:
            self._flush_writes()

    # ---- UDP protocol ----
    def serve(self):
        try:
            while not self.stop:
                try:
                    pkt, addr = self.sock.recvfrom(2048)
                except socket.timeout:
                    continue
                except ConnectionResetError:
                    # Windows reports here that our last reply found nobody listening: the tool
                    # was stopped part-way (a cancelled or skipped check). The next one is fine.
                    continue
                except OSError:
                    break
                if len(pkt) < 14 or pkt[:3] != MAGIC:
                    continue
                seq, start, _res, cmd, count = pkt[3], *struct.unpack(">II", pkt[4:12]), pkt[12], pkt[13]
                head = lambda result: MAGIC + bytes([seq]) + struct.pack(">II", start, result) + bytes([cmd, count])
                try:
                    if cmd == CMD_STAT:
                        reply = head(min(self.dev.size // SECTOR, 0xFFFFFFFF))
                    elif cmd == CMD_READ:
                        reply = head(0) + self._read(start, count)
                    elif cmd == CMD_WRITE:
                        data = pkt[14:14 + count * SECTOR]
                        if self.read_only or len(data) != count * SECTOR:
                            self.refused_writes += 1
                            reply = head(1)
                        else:
                            self._write(start, data)
                            reply = head(0)
                    elif cmd == CMD_SYNC:
                        self._flush_writes()
                        self.dev.flush()
                        reply = head(0)
                    else:                               # never power the console off
                        reply = head(0)
                except (BackendError, OSError) as e:    # OSError: connection lost, drive unplugged
                    self.error = str(e) or type(e).__name__
                    try:
                        print(f"bridge: {self.error}", flush=True)
                    except (OSError, AttributeError, ValueError):   # no console in the windowed program
                        pass
                    reply = head(1)
                try:
                    self.sock.sendto(reply, addr)
                except ConnectionResetError:
                    continue                            # the tool that asked has gone
                except OSError:
                    break
            try:
                self._flush_writes()
            except (BackendError, OSError) as e:
                self.error = str(e) or type(e).__name__
        finally:
            self.sock.close()


def main(argv):
    read_only = "--read-only" in argv
    args = [a for a in argv if not a.startswith("--") or a == "--image"]
    if args and args[0] == "--image":
        dev = FileBackend(args[1], read_only)
        what = args[1]
    elif args:
        dev = NBDBackend(args[0])
        what = f"PS2 at {args[0]} (NBD flags 0x{dev.flags:x})"
    else:
        print(__doc__)
        return 2
    last = [time.time()]

    def progress(b):
        if time.time() - last[0] > 5:
            last[0] = time.time()
            print(f"bridge: written {b.bytes_written / 2**20:.1f} MB, read {b.bytes_read / 2**20:.1f} MB", flush=True)

    bridge = Bridge(dev, read_only, progress)
    print(f"bridge: {what}, {dev.size / 2**30:.1f} GiB, {'READ-ONLY' if read_only else 'read/write'}; "
          "hdl_dump target is 127.0.0.1", flush=True)
    try:
        bridge.serve()
    except KeyboardInterrupt:
        pass
    finally:
        print(f"bridge: stopped; written {bridge.bytes_written} bytes, refused writes {bridge.refused_writes}",
              flush=True)
        dev.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
