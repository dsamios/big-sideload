# big-sideload

A replacement for `adb sideload` for OTA packages larger than 4 GiB.

Recoveries built from Android 12/12L sources have a 32-bit overflow in their
sideload code. With a package over 4 GiB, `adb sideload` stalls at
`serving: '…' (~0%)` and the device sits at "Verifying update package…"
indefinitely. `big_sideload.py` speaks the same protocol as `adb sideload` but
works around the bug. The OTA file is not modified, and recovery verifies its
signature as usual.

I tested it on a Nothing Phone (2) (`Pong`) with a locked bootloader. It should
work on any device whose recovery still uses the Android 12 `fuse_sideload` code.

Use it at your own risk. See [Disclaimer](#disclaimer).

## Quick start

Requirements: Python 3.8+ and Android platform-tools (`adb`) on your `PATH`.
It runs on Linux, macOS and Windows and has no third-party dependencies.

1. On the device, boot into stock recovery and select **Apply update from ADB**.
2. On the host:

   ```sh
   adb devices                           # starts the adb server; device should show as "sideload"
   python3 big_sideload.py full_ota.zip
   ```

3. Wait for recovery to finish. An A/B full OTA is read twice, once to verify
   and once to install. For a 5.3 GB package at about 20 MB/s, that took
   roughly 12 minutes.
4. When the device shows `Install from ADB complete (status: 0)`, reboot. The
   first boot after the update can take several minutes.

### Options

| Flag | Description |
|---|---|
| `-s, --serial SERIAL` | Target a specific device when more than one is connected. |
| `--verify-only` | Disconnect after recovery has read the whole package once (the verification pass), before the install pass. See [Caveats](#caveats). |
| `--no-pad` | Never pad the last block, so it behaves like stock `adb sideload`. Useful to reproduce the hang. |
| `--log FILE` | Also append progress output to `FILE`. |

## Symptoms

- `adb sideload <ota>.zip` stays at `serving: '…' (~0%)` with every host OS,
  cable and platform-tools version.
- The device shows `Verifying update package...` and never moves on.
- The package is larger than 4 GiB (4,294,967,296 bytes).
- If you cancel and open *View recovery logs*, you see something like:

  ```
  Verifying update package...
  failed to read from adb host: Success
  E:Failed to read 6 bytes data at offset 5259758364: I/O error
  E:Failed to read footer
  Update package verification took 243.3 s (result 1).
  E:Signature verification failed
  ```

  The signature failure is a side effect of the read failure. The package
  itself is fine.

## Root cause

During a sideload, recovery doesn't copy the package to the device. It exposes
it as a FUSE file (`/sideload/package.zip`) and fetches 64 KiB blocks from the
host on demand, by block number. Because the last block is usually shorter than
64 KiB, recovery has to work out where the file ends.

In AOSP [`bootable/recovery`](https://android.googlesource.com/platform/bootable/recovery),
`fuse_sideload/fuse_sideload.cpp`, up to Android 12L:

```cpp
static int fetch_block(fuse_data* fd, uint32_t block) {
  ...
  uint32_t fetch_size = fd->block_size;
  if (block * fd->block_size + fetch_size > fd->file_size) {
    // If we're reading the last (partial) block of the file, expect a shorter response from the
    // host, and pad the rest of the block with zeroes.
```

`block` and `block_size` are both 32-bit, so `block * block_size` wraps once
the offset passes 4 GiB. For a 5,259,758,370-byte package:

| | Value |
|---|---|
| Last block index | 80,257 |
| Real offset of last block | 80,257 × 65,536 = 5,259,722,752 |
| Offset as computed (mod 2³²) | 964,755,456 |
| Bytes remaining in file | 35,618 |

Recovery concludes that the last block is a full block and waits for 65,536
bytes. adb correctly sends 35,618 and then waits for the next request. Neither
side moves again.

The first thing the package verifier reads is the signature footer, which is
in the last block. That's why progress never leaves 0%.

Android 13 changed the parameter to `uint64_t block`, which fixes it.
OEM recoveries that are still built on the Android 12 tree keep the bug. The
Nothing Phone (2) recovery is one of them: it reports a `Pong:12/SKQ1…`
fingerprint even on Android 16 builds.

## How the workaround works

`big_sideload.py` connects to the local adb server (`127.0.0.1:5037`), opens
the same `sideload-host:<size>:<block_size>` service that `adb sideload` uses,
and serves block requests from the package file. The only difference from
stock adb is that it zero-pads the final block to a full 64 KiB, which is what
an affected recovery is waiting for.

Recovery reads exactly as many bytes as it expects for each block, so the
padding has to match its (overflowed) size check. The script repeats that
32-bit calculation and pads only when recovery will wait for a full block, in
practice for packages over 4 GiB. Smaller packages are served exactly like
stock adb would serve them.

The padding is safe because:

- recovery still knows the real file size from the `sideload-host` request
  and never exposes bytes past it, which is the same zero-filled tail it
  would build itself;
- the file on disk is never modified, so the whole-file signature check works
  as usual.

## Caveats

- Only use official, OEM-signed full OTA packages built for your exact device.
  Sideloading one through stock recovery is the vendor-supported update path.
  This tool doesn't unlock, bypass or patch anything.
- Don't use it with a fixed recovery (Android 13 or later) and a package over
  4 GiB. That recovery expects the short final block, so the padding would
  shift every later block and verification would fail. Stock `adb sideload`
  works there.
- `--verify-only` is a heuristic. The protocol doesn't signal "verification
  done", so the script detects the start of the install pass: recovery asks
  again for a block from the first half of the file after it has already seen
  more than 98% of the blocks. Use it to check that the transfer and
  verification work, not as a guarantee that nothing is written.
- When the transfer ends, check the device screen for the result. The
  `DONEDONE` / `FAILFAIL` reply from recovery doesn't always give the full
  picture.
- Packages under 4 GiB don't need this. The script doesn't pad them, so it
  behaves like stock `adb sideload`.

## Disclaimer

This is an unofficial tool, provided as is, without warranty of any kind.
Updating firmware always carries some risk: an interrupted or failed install
can leave a device unbootable, and recovering from that may mean a factory
reset. You are responsible for your own device and data. Back up what you can
first, and only use official OTA packages for your exact device.

## Case study: Nothing Phone (2)

This tool came out of recovering a Nothing Phone (2) (`Pong`, A065, SM8475)
that was boot-looping into "Nothing CrashDump Mode / Minidump". The bootloader
was locked, and I didn't want a factory reset.

- **State:** build `Pong_B4.1-260818-1726` on slot `b`. Fastboot reported
  `current-slot:b`, `slot-unbootable:a:yes`, `snapshot-update-status:none`,
  locked, `unlock_ability 0`.
- **Incremental OTAs don't work.** Recovery reports an Android 12 fingerprint,
  so every incremental package fails its `pre-build` check. Only full OTAs can
  be sideloaded.
- **Package:** full OTA `Pong_B4.1-261014-1615.zip`, 5,259,758,370 bytes, from
  the [Nothing Archive](https://github.com/spike0en/nothing_archive). Its
  whole-file signature verifies against the `releasekey` in recovery's
  `otacerts.zip`.
- **First run:** recovery reset itself right at the end, and the active slot
  didn't change.
- **Second run:** `status: 0`, and fastboot then reported `current-slot:a`.
- **Result:** the phone booted normally, and all data was intact, including
  app data such as authenticator apps. The fault was in the slot `b` system
  images.

To confirm that an A/B install switched slots, choose *Reboot to bootloader*
from recovery before rebooting and run `fastboot getvar current-slot`.

## Credits

- [spike0en/nothing_archive](https://github.com/spike0en/nothing_archive) for
  the firmware archive and guides.
- AOSP `bootable/recovery`, for the source that made the bug findable.
