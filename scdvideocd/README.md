# scdvideocd: video to Sega CD converter

`scdvideocd.py` turns one or more videos into a bootable Sega CD / Mega-CD
disc image (ISO + CUE). Each video becomes a chapter. The chapters play one
after another, and the controller skips between them.

It combines:

- the [CinepakForSegaCDEncoder](https://github.com/TrekkiesUnite118/CinepakForSegaCDEncoder)
  (`scdcpk`) for the video and audio encoding, with up to 4 palettes per frame
  and rate control;
- the patched Sega Cinepak player from
  [SegaCD_VideoCD_Converter](https://github.com/Newbilius/SegaCD_VideoCD_Converter)
  (long-film loader, pause, AudioTime overflow fix), extended here with a
  chapter playlist and controller navigation;
- `scdmake`/`scdasm` from scdtools and the [asmx](https://github.com/db-electronics/asmx)
  assembler to build the disc.

## Setup (Windows)

1. Install Python 3, Perl (Strawberry or ActivePerl), FFmpeg with ffprobe,
   and Visual Studio with the C++ workload.
2. Put `ffmpeg`, `ffprobe` and `perl` on `PATH`.
3. Run `build.bat`. It builds `bin\scdcpk.exe` and `bin\asmx.exe`.

## Usage

```
python scdvideocd.py intro.mp4 episode1.mkv episode2.mkv -o out
```

This writes `out\VIDEO.ISO` and `out\VIDEO.CUE`. Load the CUE in an emulator
or burn it to a CD-R. `python scdvideocd.py --help` lists every option.

The defaults aim for the best picture the player supports:

| Setting | Default | Notes |
| --- | --- | --- |
| `--size` | 256x192 | Largest size the player supports (768 tiles, double-buffered). |
| `--fps` | 15 | |
| `--palettes` | 4 | 60 colors per frame, one 16-color palette per 8x8 tile. |
| `--rate` | about 122000 B/s | Video plus 16276 B/s of PCM audio use 90% of what a 1x drive reads (153600 B/s). See below. |
| `--quant-fraction` | 0.5 | The encoder's default is 0.1. In tests this lowered the error by up to 14%. |
| `--repal` | 1.2 | The encoder's default is 1.5. New palettes are computed more often. |

Encoding at these settings runs at about 1x to 4x real time on a 12-thread
CPU, depending on the content. `--quant-fraction 0.1 --repal 1.5` is
2 to 3 times faster.

Audio is mixed to mono 8-bit PCM at 16276 Hz. Each chapter's peak is
raised to full scale unless you pass `--no-normalize`.

### Pausing instead of seeking

A CD drive cannot slow down: it always delivers 1x (153600 B/s). The
stream needs less than that, so the drive has to stop now and then. The
player streams each film into a ring buffer of up to 192 KiB. Sega's stock
player handles a full buffer badly:

- It stops taking sectors but lets the drive read on. When room frees up,
  it seeks back over everything the drive read in the meantime.
- It asks for 4096 sectors at a time, so it also pauses and seeks back once
  every 4096 sectors (about once a minute).

This player is patched to avoid both:

- It reads each film with one command, from the first sector to the last.
- When the buffer is full, it pauses the drive at once. A paused drive
  stays on the spot it was reading. Reading resumes once 96 KiB of the
  buffer are free (the stock player resumed at 32 KiB), so pauses are less
  frequent.

Resuming starts 5 sectors before the next sector the player needs. That
step back is less than one turn of the disc, so the pickup does not move
across the disc. It is the same small jump a paused drive makes on every
turn to stay in place. The stock BIOS read routine uses these 5 sectors as
lead-in so the decoder is locked on before the needed sector arrives.

The default stream (video plus audio) uses 90% of 1x, which leaves the
drive slack for read retries. The encoder also models the drive and buffer
for every frame. It lowers quality early while the buffer runs low, and
caps a frame only as a last resort, so the stream can never outrun a 1x
drive. After each film the converter replays it against a 1x drive and
prints how often the drive pauses, plus a warning if the stream would
ever run dry. Simple pictures need fewer bytes and pause the drive more
often; each pause is harmless.

### Filling a whole disc

The total length of all videos may be up to the length of the CD. At the
default rate an 80 minute disc holds about 86 minutes of video. Longer
videos get a lower rate so they fit, down to 24000 B/s of video. Use
`--disc-minutes 74` for 74 minute media.

### Automatic splitting

The Cinepak player loads the whole sample table (one entry per video frame
and per 16 KiB audio chunk) into the sub CPU's 300 KiB heap before playback.
Too many entries crash the player or starve its CD buffer. The converter
therefore splits any chapter that would exceed `--segment-entries` (default
16000, about 16 minutes at 15 fps) into several films on the same disc.
They play back to back. At each split the last frame stays on screen for
about a second while the next film loads.

Every frame is also capped at 16 KiB. The player copies samples that wrap
its CD ring buffer into a 16 KiB overflow area, so a larger frame would
overwrite memory.

## Controller

| Button | Action |
| --- | --- |
| Start or A | Pause / resume |
| Right or C | Next chapter (after the last one, back to the first) |
| Left or B | Restart the chapter; within its first 3 seconds, go to the previous chapter |

After the last chapter the player holds the last frame and waits for
Right/C or Left/B.

## Layout

- `scdvideocd.py`: the converter.
- `disc/`: player and disc build files. `SP.ASM` (sub CPU) holds the
  chapter loop and the read patches; `IP.ASM` (main CPU) reads the controller. `MAINPLAY.BIN` and
  `SUBPLAY.BIN` are Sega's Cinepak 1.2 player.
- `third_party/scdcpk`: encoder source (GPL-2.0-or-later), with added
  options: `--max-frame` enforces the 16 KiB limit, and `--cd-rate` and
  `--cd-buffer` model the drive and buffer.
- `third_party/asmx`: assembler source (GPL-3.0), with `compat/unistd.h` so
  it builds with MSVC.

Vendored versions: scdcpk 5fc8ad12a91a, asmx 6856c2cb732d, and the player
files from SegaCD_VideoCD_Converter e8db428edbbd.
