#!/usr/bin/env python3
"""
big_sideload.py - `adb sideload` for OTA packages larger than 4 GiB.

Recovery images built from Android 12/12L sources compute a block's byte
offset as `block * block_size` with a 32-bit `block`
(bootable/recovery/fuse_sideload/fuse_sideload.cpp, fetch_block()). Once the
package is over 4 GiB that product wraps, so recovery no longer recognises the
final, partial block as the last one and waits for a full 64 KiB. adb sends
only the real remainder, and the transfer stalls at ~0% / "Verifying update
package...". Android 13 widened `block` to uint64_t, but OEM recoveries still
built from the Android 12 tree (e.g. Nothing Phone (2), "Pong") have the bug.

This script speaks the same `sideload-host` protocol as `adb sideload`, through
the local adb server, with one difference: when the package size triggers the
overflow, the final block is zero-padded to a full block. Recovery still knows
the real file size and never reads past it, and the package on disk is
untouched, so the OTA signature is verified as normal. For packages that don't
trigger the overflow, it behaves exactly like stock adb.

Don't use it with a recovery that has the fix (Android 13+) and a package over
4 GiB: that recovery expects the short final block, so the padding would shift
every later block and verification would fail. Use stock `adb sideload` there.

Requirements: Python 3.8+, Android platform-tools (adb), and the device in
recovery -> "Apply update from ADB" (listed as `sideload` by `adb devices`).

Usage:
    adb devices                                       # starts the adb server
    python3 big_sideload.py full_ota.zip              # sideload and install
    python3 big_sideload.py full_ota.zip --verify-only

Only use official, OEM-signed full OTA packages for your exact device.
"""
import argparse
import os
import socket
import sys
import time

ADB_SERVER = ("127.0.0.1", 5037)

# Block size requested from recovery. Same value stock adb uses.
BLOCK_SIZE = 64 * 1024

# Instead of a block number, recovery sends one of these when it is finished.
DONE = b"DONEDONE"
FAIL = b"FAILFAIL"

PROGRESS_INTERVAL = 5.0  # seconds between progress lines


def recovery_expects_full_last_block(size):
    """Return True if an Android 12 recovery will wait for a full final block.

    Mirrors the check in fetch_block(), where `block * block_size + fetch_size`
    is computed in 32 bits. Recovery reads exactly the number of bytes it
    expects, so the padding must match it: pad when this is True, never
    otherwise. In practice it is True for packages over 4 GiB (and the last
    64 KiB below that), and for any size that is a multiple of the block size
    (where there is nothing to pad anyway).
    """
    last_block = (size - 1) // BLOCK_SIZE
    end = (last_block * BLOCK_SIZE + BLOCK_SIZE) & 0xFFFFFFFF  # uint32 wraparound
    return end <= size


def recv_exact(sock, n):
    """Read exactly n bytes. Returns fewer only if the peer closed the socket."""
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            break
        buf += chunk
    return buf


def adb_request(sock, request):
    """Send one request to the adb server and fail unless it answers OKAY.

    Framing is the adb host protocol: 4 hex digits of payload length, then the
    payload. The server replies "OKAY", or "FAIL" + 4 hex digits + message.
    """
    sock.sendall(b"%04x" % len(request) + request.encode())
    status = recv_exact(sock, 4)
    if status == b"OKAY":
        return
    reason = repr(status)
    if status == b"FAIL":
        length = int(recv_exact(sock, 4), 16)
        reason = recv_exact(sock, length).decode(errors="replace")
    raise SystemExit("adb server refused %r: %s" % (request, reason))


def parse_args():
    ap = argparse.ArgumentParser(
        description="adb sideload for OTA packages larger than 4 GiB (zero-pads the final block)")
    ap.add_argument("package", help="OEM-signed full OTA zip")
    ap.add_argument("-s", "--serial",
                    help="device serial, if more than one device is connected")
    ap.add_argument("--verify-only", action="store_true",
                    help="disconnect once recovery has read the whole package (verification), "
                         "before the install pass")
    ap.add_argument("--no-pad", action="store_true",
                    help="never pad the final block, i.e. behave like stock adb (to reproduce the hang)")
    ap.add_argument("--log", help="also append progress output to this file")
    return ap.parse_args()


def main():
    args = parse_args()

    size = os.path.getsize(args.package)
    if size == 0:
        raise SystemExit("%s is empty" % args.package)
    nblocks = (size + BLOCK_SIZE - 1) // BLOCK_SIZE
    pad = recovery_expects_full_last_block(size) and not args.no_pad
    log = open(args.log, "a", buffering=1) if args.log else None

    def say(msg):
        line = time.strftime("%H:%M:%S ") + msg
        print(line, flush=True)
        if log:
            log.write(line + "\n")

    try:
        sock = socket.create_connection(ADB_SERVER)
    except OSError:
        raise SystemExit("Cannot reach the adb server on %s:%d. Run `adb devices` first." % ADB_SERVER)

    try:
        # Pick the device, then open the sideload service on it. This is the
        # same request `adb sideload` makes; the device now owns the socket.
        adb_request(sock, ("host:transport:" + args.serial) if args.serial else "host:transport-any")
        adb_request(sock, "sideload-host:%d:%d" % (size, BLOCK_SIZE))
        say("connected: %s, %d bytes, %d blocks, final block %s" % (
            os.path.basename(args.package), size, nblocks,
            "padded" if pad else "not padded (same as stock adb)"))
        return serve_blocks(sock, args.package, size, nblocks, pad, args.verify_only, say)
    finally:
        sock.close()
        if log:
            log.close()


def serve_blocks(sock, path, size, nblocks, pad, verify_only, say):
    """Answer recovery's block requests until it reports a result or disconnects.

    Recovery drives the transfer. Each request is the block number as 8 ASCII
    decimal digits, and the reply is that block's bytes. Blocks can be requested
    in any order and any number of times. An A/B full OTA is read in two
    passes: verification, then install.
    """
    requested = set()  # distinct block numbers asked for so far
    sent = 0           # bytes sent, padding included
    t_start = t_report = time.time()

    with open(path, "rb") as pkg:
        while True:
            header = recv_exact(sock, 8)
            if len(header) < 8:
                say("device closed the connection; check the device screen for the result")
                return 1
            if header in (DONE, FAIL):
                say("device reports %s; check the device screen for the result "
                    "(look for 'status: 0')" % header.decode())
                return 0 if header == DONE else 1

            block = int(header.decode())
            offset = block * BLOCK_SIZE

            # The protocol has no "verification finished" signal. Instead, the
            # start of the install pass is detected: recovery asks again for a
            # block in the first half of the file after it has already seen
            # nearly all of them.
            if (verify_only and block in requested and block < nblocks // 2
                    and len(requested) > nblocks * 0.98):
                say("whole package read once (verification finished); "
                    "--verify-only: disconnecting before install")
                return 0

            pkg.seek(offset)
            data = pkg.read(max(0, min(BLOCK_SIZE, size - offset)))

            # The workaround. An affected recovery waits for a full final
            # block, so send one with a zeroed tail. It uses the file size from
            # the sideload-host request and never reads past it. `pad` is only
            # set when recovery's own size check needs it (see
            # recovery_expects_full_last_block); otherwise the zeros would
            # stay in the stream and corrupt the next block.
            if pad and len(data) < BLOCK_SIZE:
                data += b"\0" * (BLOCK_SIZE - len(data))

            sock.sendall(data)
            requested.add(block)
            sent += len(data)

            now = time.time()
            if now - t_report >= PROGRESS_INTERVAL:
                # Approximate: still pass 1 until every block was requested once.
                pass_no = 1 if len(requested) < nblocks else 2
                say("pass %d: %5.1f%% of blocks seen, %.0f MiB sent, %.1f MiB/s" % (
                    pass_no, 100.0 * len(requested) / nblocks,
                    sent / 2**20, sent / 2**20 / (now - t_start)))
                t_report = now


if __name__ == "__main__":
    sys.exit(main())
