#!/usr/bin/env python3
"""Convert videos into a Sega CD / Mega-CD disc image with a chapter player.

Each input video becomes a chapter. Chapters play one after another, and
the controller skips between them. A video whose Cinepak film would hold
more samples than the player can index safely is split into several films
on the same disc, which play back to back.
"""

import argparse
import math
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
BIN = HERE / "bin"
DISC = HERE / "disc"

# The RF5C164 plays the player's PCM at 12.5 MHz / 384 * 0x400 / 0x800.
PCM_RATE = 12500000 / 384 * 0x400 / 0x800
PCM_CHUNK = 0x4000
# A single-speed drive delivers 75 sectors of 2048 bytes per second.
CD_READ_RATE = 75 * 2048
SECTOR = 2048
# The encoder's hard limit: the stream may never need more than a 1x drive
# delivers.
DRIVE_RATE = CD_READ_RATE
# Default stream rate (video plus audio). Staying below 1x leaves the drive
# slack for read retries; the patched player pauses the drive in place when
# the buffer is full instead of seeking.
STREAM_SHARE = 0.90
# The patched player resumes reading once this much of the ring is free.
RESUME_FREE = 0x18000
# Lowest video rate accepted when squeezing long videos onto one disc.
MIN_VIDEO_RATE = 24000
# Sectors on a disc: minutes * 60 * 75, minus the 2 second pregap and a
# lead-out margin that CD-R burners need.
DISC_SECTORS = {74: 74 * 60 * 75 - 150 - 600, 80: 80 * 60 * 75 - 150 - 600}
# The patched loader accepts up to 55040 STAB entries, but every entry
# costs heap that the CD ring buffer needs. 16000 entries (about 16
# minutes at 15 fps) keep the ring at its full 192 KiB.
DEFAULT_SEGMENT_ENTRIES = 16000
MAX_SEGMENT_ENTRIES = 36000
MAX_FRAME_BYTES = 0x4000
CD_FILES = (
    "IP.ASM", "SP.ASM", "MAINPLAY.BIN", "SUBPLAY.BIN", "scdasm", "scdmake",
    "scdmake_us_prop.bin", "scdmake_us_pad.bin",
    "scdmake_jp_prop.bin", "scdmake_jp_pad.bin",
    "scdmake_eu_prop.bin", "scdmake_eu_pad.bin",
)
REGION_NAMES = {"U": ("US",), "J": ("JP",), "E": ("EU",), "all": ("US", "JP", "EU")}


class ConvertError(Exception):
    pass


def positive_float(value):
    try:
        number = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("expected a number") from error
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("expected a positive number")
    return number


def frame_size(value):
    match = re.fullmatch(r"(\d+)x(\d+)", value)
    if match:
        width, height = map(int, match.groups())
        if 8 <= width <= 256 and 8 <= height <= 192 and not (width % 8 or height % 8):
            return width, height
    raise argparse.ArgumentTypeError("expected WIDTHxHEIGHT in multiples of 8, at most 256x192")


def disc_title(value):
    title = value.upper()
    if not re.fullmatch(r"[A-Z0-9 .,:!?'&()/-]{1,48}", title):
        raise argparse.ArgumentTypeError("use up to 48 letters, digits, spaces and simple punctuation")
    return title


def find_tool(name, env):
    local = BIN / f"{name}.exe"
    if local.is_file():
        return str(local)
    found = shutil.which(name, path=env["PATH"])
    if not found:
        raise ConvertError(f"{name} was not found. See README.md for setup.")
    return found


def tool_environment():
    env = os.environ.copy()
    env["PATH"] = os.pathsep.join([str(BIN), env.get("PATH", "")])
    # Native Windows Perl does not understand POSIX UTF-8 locales.
    env["LC_ALL"] = "C"
    return env


def probe(ffprobe, video, env):
    """Returns (duration in seconds, has audio)."""
    result = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries", "format=duration:stream=codec_type,duration",
         "-of", "default=noprint_wrappers=1", str(video)],
        env=env, capture_output=True, text=True,
    )
    if result.returncode:
        raise ConvertError(f"ffprobe could not read {video}: {result.stderr.strip()}")
    durations, types = [], []
    for line in result.stdout.splitlines():
        key, _, value = line.partition("=")
        if key == "codec_type":
            types.append(value)
        elif key == "duration":
            try:
                durations.append(float(value))
            except ValueError:
                pass
    if "video" not in types:
        raise ConvertError(f"{video} has no video stream")
    duration = max(durations, default=0)
    if duration <= 0:
        raise ConvertError(f"Could not determine the duration of {video}")
    return duration, "audio" in types


def audio_gain(ffmpeg, video, env):
    """Gain that brings the loudest sample of the chapter to full scale."""
    result = subprocess.run(
        [ffmpeg, "-nostdin", "-hide_banner", "-i", str(video), "-vn", "-map", "0:a:0",
         "-af", "volumedetect", "-f", "null", "-"],
        env=env, capture_output=True, text=True, errors="replace",
    )
    match = re.search(r"max_volume:\s*(-?[\d.]+) dB", result.stderr)
    if result.returncode or not match:
        return 1.0
    peak_db = float(match.group(1))
    # Leave a little headroom for the resampler's overshoot.
    return min(16.0, 10 ** ((-peak_db - 0.3) / 20))


def entries_per_frame(fps):
    """STAB entries per video frame, counting the interleaved PCM chunks."""
    return 1 + PCM_RATE / PCM_CHUNK / fps


def plan_segments(frames, fps, max_entries):
    """Splits a chapter of about `frames` frames into similar segments."""
    # Keep a margin for rounding and for durations ffprobe underestimates.
    per_segment = int((max_entries - 4) / entries_per_frame(fps) * 0.97)
    count = max(1, math.ceil(frames / per_segment))
    size = math.ceil(frames / count)
    return [(start, min(size, frames - start)) for start in range(0, frames, size)]


def ring_buffer(entries, has_audio):
    """Size of the CD ring buffer the player can allocate for a film."""
    heap = 0x4B000 - 256  # allocator headers and alignment
    header = 52 + 16 * entries
    if math.ceil(header / SECTOR) <= 66:
        # Stock loader: the whole FILM header stays in the heap.
        heap -= math.ceil(header / SECTOR) * SECTOR
    else:
        # Long-film loader: 4 bytes per entry, plus silence space without audio.
        heap -= 4 * entries + 16 + (0 if has_audio else 0x1020)
    ring = min(0x30000, (heap - 0x4000) // SECTOR * SECTOR)
    if ring < RESUME_FREE + 0x8000:
        raise ConvertError(f"A film with {entries} entries leaves no room for the CD buffer")
    return ring


def simulate_drive(path, ring, prefill, resume_delay=0.2):
    """Replays a film against a 1x drive feeding the player's ring buffer.

    Models the patched player: one read command for the whole film, and a
    drive pause when the ring is full, resumed once RESUME_FREE bytes are free (each
    resume backs up 5 sectors and takes `resume_delay` seconds). `prefill`
    is how long the drive reads while the film opens. FilmTask fetches each
    frame while the previous one is on screen.

    Returns (seconds the stream ran dry, pauses per minute).
    """
    with open(path, "rb") as stream:
        head = stream.read(52)
        count = struct.unpack(">I", head[48:52])[0]
        table = stream.read(16 * count)
    seconds_per_tick = 16000 / PCM_RATE / 600
    delivered = min(ring, prefill * CD_READ_RATE)
    consumed = 0.0
    now = 0.0
    reading = delivered < ring
    resume_at = 0.0
    pauses = 0
    dry = 0.0
    shown = 0.0  # time of the frame on screen while the next is fetched

    def advance(until):
        nonlocal delivered, reading, now, pauses, resume_at
        while now < until - 1e-9:
            if not reading:
                now = until
                return
            start = max(now, resume_at)
            if start >= until:
                now = until
                return
            room = consumed + ring - delivered
            step = min(until - start, room / CD_READ_RATE)
            delivered += step * CD_READ_RATE
            now = start + step
            if consumed + ring - delivered < 1:
                reading = False
                pauses += 1

    for offset in range(0, len(table), 16):
        _, size, when, _ = struct.unpack(">IIII", table[offset:offset + 16])
        advance(shown)
        if delivered < consumed + size:
            # The stream ran dry: wait for the drive.
            need = consumed + size - delivered
            wait = max(0.0, resume_at - now) + need / CD_READ_RATE
            dry += wait
            now += wait
            shown += wait
            delivered = consumed + size
        consumed += size
        if not reading and consumed + ring - delivered >= RESUME_FREE:
            reading = True
            resume_at = now + resume_delay
        if when != 0xFFFFFFFF:
            shown = max(shown, when * seconds_per_tick)
    total = max(now, 1e-9)
    return dry, pauses / total * 60


def read_cin(path):
    """Returns (entries, video frames, largest sample, payload bytes)."""
    with open(path, "rb") as stream:
        head = stream.read(52)
        if len(head) < 52 or head[:4] != b"FILM" or head[16:20] != b"FDSC" or head[36:40] != b"STAB":
            raise ConvertError(f"{path} is not a Cinepak film")
        film_length = struct.unpack(">I", head[4:8])[0]
        count = struct.unpack(">I", head[48:52])[0]
        table = stream.read(16 * count)
    frames = largest = 0
    for offset in range(0, len(table), 16):
        _, size, when, _ = struct.unpack(">IIII", table[offset:offset + 16])
        largest = max(largest, size)
        if when != 0xFFFFFFFF:
            frames += 1
    return count, frames, largest, os.path.getsize(path) - film_length


class Encoder:
    def __init__(self, args, tools, env, work):
        self.args = args
        self.tools = tools
        self.env = env
        self.work = work

    def video_filter(self):
        width, height = self.args.size
        # Fit the display aspect ratio (anamorphic sources included) inside
        # the frame and fill the rest with black, which every palette keeps
        # as color 0.
        return (
            f"fps={self.args.fps},"
            f"scale=w='max(2,trunc(min({width},{height}*dar)/2)*2)'"
            f":h='max(2,trunc(min({height},{width}/dar)/2)*2)'"
            f":flags=lanczos+accurate_rnd+full_chroma_int,"
            f"setsar=1,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black"
        )

    def encode(self, chapter, start, frames, output, last):
        """Encodes `frames` frames from `start`; the last segment runs to the end."""
        args = self.args
        width, height = args.size
        audio_rate = PCM_RATE if chapter["audio"] else 0
        # The encoder's rate control runs about 3% over its target; the CD
        # model in the encoder enforces the hard limit.
        video_rate = (self.stream_rate - audio_rate) * 0.97
        entries = int(frames * (1 + audio_rate / PCM_CHUNK / args.fps) * 1.05) + 4
        seek = ["-ss", f"{start / args.fps:.6f}"] if start else []
        length = [] if last else ["-t", f"{frames / args.fps:.6f}"]
        ffmpeg = [self.tools["ffmpeg"], "-nostdin", "-hide_banner", "-loglevel", "error"]
        encoder = [
            self.tools["scdcpk"], "video", "--size", f"{width}x{height}", "--fps", str(args.fps),
            "--pixfmt", "bgr24", "--palettes", str(args.palettes),
            "--rate", str(int(video_rate)), "--max-frame", str(MAX_FRAME_BYTES),
            "--cd-rate", str(int(DRIVE_RATE)), "--cd-buffer", str(ring_buffer(entries, chapter["audio"])),
            "--quant-fraction", str(args.quant_fraction), "--repal", str(args.repal),
            "--dither", args.dither, "-o", str(output),
        ]
        if chapter["audio"]:
            wav = output.with_suffix(".wav")
            subprocess.run(
                [*ffmpeg, *seek, "-i", str(chapter["path"]), *length, "-vn", "-map", "0:a:0",
                 "-ac", "1", "-c:a", "pcm_s16le", "-y", str(wav)],
                env=self.env, check=True,
            )
            encoder += ["--wav", str(wav), "--gain", f"{chapter['gain']:.4f}"]
        source = subprocess.Popen(
            [*ffmpeg, *seek, "-i", str(chapter["path"]), *length, "-an", "-sn",
             "-vf", self.video_filter(), "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
            env=self.env, stdout=subprocess.PIPE,
        )
        process = subprocess.Popen(
            encoder, env=self.env, stdin=source.stdout, stderr=subprocess.PIPE,
            text=True, errors="replace",
        )
        source.stdout.close()
        errors = []
        shown = 0
        for line in process.stderr:
            match = re.match(r"frame\s+(\d+):", line)
            if match:
                done = int(match.group(1)) + 1
                now = time.monotonic()
                if now - shown > 1 and sys.stdout.isatty():
                    shown = now
                    total = "" if last else f"/{frames}"
                    print(f"\r    frame {done}{total}", end="", flush=True)
            elif not re.match(r"\d+ frames,|.*: \d+ entries", line):
                errors.append(line.rstrip())
        if sys.stdout.isatty():
            print("\r" + " " * 40 + "\r", end="")
        if process.wait() or source.wait():
            details = "\n".join(errors[-5:])
            raise ConvertError(f"Encoding {output.name} failed\n{details}")
        if chapter["audio"]:
            output.with_suffix(".wav").unlink()


def convert(args):
    env = tool_environment()
    tools = {name: find_tool(name, env) for name in ("ffmpeg", "ffprobe", "scdcpk", "asmx", "perl")}
    regions = REGION_NAMES[args.region]
    output_dir = args.output_dir.resolve()
    names = [f"{args.name}_{suffix}" if len(regions) > 1 else args.name for suffix in regions]
    images = [output_dir / f"{name}.{ext}" for name in names for ext in ("ISO", "CUE")]
    for image in images:
        if image.exists() and not args.force:
            raise ConvertError(f"{image} already exists (use --force to replace it)")

    chapters = []
    for path in args.videos:
        path = path.resolve()
        if not path.is_file():
            raise ConvertError(f"No such file: {path}")
        duration, has_audio = probe(tools["ffprobe"], path, env)
        chapters.append({"path": path, "duration": duration, "audio": has_audio})
    total = sum(chapter["duration"] for chapter in chapters)

    # The stream (video plus PCM) runs at 90% of 1x by default, lowered when
    # the videos would not fit on the disc.
    capacity = DISC_SECTORS[args.disc_minutes] * SECTOR - 4 * 1024 * 1024
    entry_rate = 16 * (args.fps + PCM_RATE / PCM_CHUNK)
    budget = capacity / total * 0.98 - entry_rate
    if args.rate:
        stream_rate = args.rate + PCM_RATE
        if stream_rate > budget:
            raise ConvertError(
                f"{total / 60:.1f} minutes at {args.rate} B/s will not fit on a "
                f"{args.disc_minutes} minute disc; use --rate {int(budget - PCM_RATE)} or lower")
        if stream_rate > DRIVE_RATE:
            raise ConvertError(
                f"--rate {args.rate} plus {PCM_RATE:.0f} B/s of audio exceeds the "
                f"{DRIVE_RATE:.0f} B/s the player can count on from a 1x drive; "
                f"use --rate {int(DRIVE_RATE - PCM_RATE)} or lower")
    else:
        stream_rate = min(DRIVE_RATE * STREAM_SHARE, budget)
        if stream_rate - PCM_RATE < MIN_VIDEO_RATE:
            raise ConvertError(
                f"{total / 60:.1f} minutes of video do not fit on a {args.disc_minutes} minute disc")

    print(f"{len(chapters)} chapter(s), {total / 60:.1f} minutes, "
          f"stream {stream_rate:.0f} B/s ({stream_rate / CD_READ_RATE:.0%} of 1x), "
          f"{args.size[0]}x{args.size[1]} at {args.fps:g} fps")
    if stream_rate < DRIVE_RATE * STREAM_SHARE * 0.95:
        print(f"Note: at this length the drive idles about {1 - stream_rate / CD_READ_RATE:.0%} of the time")

    with tempfile.TemporaryDirectory(prefix="scdvideocd-") as temp:
        work = Path(args.keep_temp).resolve() if args.keep_temp else Path(temp)
        work.mkdir(parents=True, exist_ok=True)
        encoder = Encoder(args, tools, env, work)
        encoder.stream_rate = stream_rate

        segments = []  # (file name, chapter index, first of chapter)
        for index, chapter in enumerate(chapters, 1):
            if chapter["audio"]:
                chapter["gain"] = audio_gain(tools["ffmpeg"], chapter["path"], env) if args.normalize else 1.0
            frames = max(1, round(chapter["duration"] * args.fps))
            plan = plan_segments(frames, args.fps, args.segment_entries)
            print(f"Chapter {index}: {chapter['path'].name}, {chapter['duration']:.1f} s, "
                  f"{len(plan)} film(s)")
            first = True
            pending = list(plan)
            while pending:
                start, count = pending.pop(0)
                last = not pending
                name = f"V{len(segments) + 1:03d}.CIN"
                if len(segments) >= 999:
                    raise ConvertError("More than 999 films on one disc")
                print(f"  {name}: frames {start}-{start + count - 1 if not last else 'end'}")
                encoder.encode(chapter, start, count, work / name, last)
                entries, made, largest, _ = read_cin(work / name)
                if made == 0:
                    if first or not last:
                        raise ConvertError(f"No frames were encoded for {name}")
                    (work / name).unlink()
                    continue
                if entries > args.segment_entries:
                    if not last:
                        raise ConvertError(f"{name} has {entries} entries; lower --segment-entries")
                    # ffprobe underestimated the length; split the rest.
                    (work / name).unlink()
                    half = math.ceil(made / 2)
                    pending = [(start, half), (start + half, made - half)]
                    print(f"  {name} ran long ({made} frames), splitting it")
                    continue
                if largest > MAX_FRAME_BYTES:
                    raise ConvertError(f"{name} has a {largest} byte sample")
                ring = ring_buffer(entries, chapter["audio"])
                # A slow drive start is the worst case for running dry, a
                # fast one for filling the buffer and pausing.
                dry, _ = simulate_drive(work / name, ring, prefill=0.5)
                _, pauses = simulate_drive(work / name, ring, prefill=1.0)
                print(f"    {made} frames, drive pauses {pauses:.1f}/min"
                      + (f", WARNING: stream runs dry for {dry:.2f} s" if dry > 0.05 else ""))
                segments.append((name, index - 1, first))
                first = False

        payload = sum((work / name).stat().st_size for name, _, _ in segments)
        sectors = sum(math.ceil((work / name).stat().st_size / SECTOR) for name, _, _ in segments)
        if sectors + 2000 > DISC_SECTORS[args.disc_minutes]:
            raise ConvertError(
                f"The films need {payload / 2**20:.0f} MiB, more than a {args.disc_minutes} "
                f"minute disc holds; lower --rate")

        build_disc(args, tools, env, work, chapters, segments)
        output_dir.mkdir(parents=True, exist_ok=True)
        for name in names:
            for ext in ("ISO", "CUE"):
                source = work / "disc" / f"{name}.{ext}"
                if not source.is_file() or not source.stat().st_size:
                    raise ConvertError(f"The disc builder did not produce {source.name}")
                shutil.copyfile(source, output_dir / source.name)
        print(f"{len(segments)} film(s), {payload / 2**20:.1f} MiB of video")
        return [output_dir / f"{name}.{ext}" for name in names for ext in ("ISO", "CUE")]


def build_disc(args, tools, env, work, chapters, segments):
    disc = work / "disc"
    if disc.exists():
        shutil.rmtree(disc)
    disc.mkdir()
    for name in CD_FILES:
        shutil.copyfile(DISC / name, disc / name)
    for name, _, _ in segments:
        os.replace(work / name, disc / name)

    width, height = args.size
    (disc / "PLAYCFG.INC").write_text(
        ";; Generated by scdvideocd.py\n"
        f"FilmX: equ {(320 - width) // 16}\n"
        f"FilmY: equ {(224 - height) // 16}\n",
        newline="\n",
    )
    lines = [";; Generated by scdvideocd.py", "SegmentCount:", f"\tdc.w {len(segments)}",
             "ChapterCount:", f"\tdc.w {len(chapters)}", "SegmentTable:"]
    for name, chapter, first in segments:
        label = name.replace(".", "_")
        lines.append(f"\tdc.l FILE_{label}_START_SECTOR")
        lines.append(f"\tdc.l FILE_{label}_START_SECTOR+FILE_{label}_SIZE_SECTORS")
        lines.append(f"\tdc.w {chapter}, {1 if first else 0}")
        lines.append("\tdc.l 0")
    lines.append("ChapterFirst:")
    for chapter in range(len(chapters)):
        first = next(i for i, (_, c, f) in enumerate(segments) if c == chapter and f)
        lines.append(f"\tdc.w {first}")
    (disc / "PLAYLIST.INC").write_text("\n".join(lines) + "\n", newline="\n")

    region = {"U": "U", "J": "J", "E": "E", "all": "all"}[args.region]
    names = [name for name, _, _ in segments]
    config = [
        "# Generated by scdvideocd.py",
        "$scddiscid                = 'SEGADISCSYSTEM';",
        f"$scdvolumename            = '{args.name[:11]}';",
        "$scdvolumeversion         = '0000';",
        "$scdsystemname            = 'SCDMAKE';",
        "$scdsystemversion         = '0000';",
        # The header needs a T-xx licensee code with a 5 digit product code.
        "$scdcompanyname           = 'T-SV';",
        f"$scdgametitledomestic     = '{args.title}';",
        f"$scdgametitleoverseas     = '{args.title}';",
        "$scddisctype              = 'GM';",
        "$scdproductcode           = '00007';",
        "$scdproductversion        = '00';",
        "$scdio                    = 'J';",
        "$scdmodem                 = '';",
        f"$pvdvolumeid              = '{args.name}';",
        "$pvdvolumesetid           = '';",
        "$pvdpublisherid           = 'SCDVIDEOCD';",
        "$pvdpreparerid            = '';",
        "$pvdcopyrightfileid       = '';",
        "$pvdabstractfileid        = '';",
        "$pvdbibliographicalfileid = '';",
        "$ipprefix                 = 'IP';",
        "$ipassemble               = 1;",
        "$spprefix                 = 'SP';",
        f"$outprefix                = '{args.name}';",
        "$scdmakeincType = 0;",
        "$isoPublicDefault = 0;",
        "$joliet = 1;",
    ]
    for name in names:
        config.append(f"push @scdmakeinc, '{name}';")
        config.append(f"push @isoPublicFiles, '{name}';")
    (disc / "SCDMAKE.CFG").write_text("\n".join(config) + "\n", newline="\n")

    print("Building disc image")
    result = subprocess.run(
        [tools["perl"], "scdmake", f"-country={region}"], cwd=disc, env=env,
        capture_output=True, text=True, errors="replace",
    )
    if result.returncode or "Unsupported" in result.stderr:
        raise ConvertError(f"scdmake failed:\n{result.stdout[-2000:]}{result.stderr[-2000:]}")
    if args.verbose:
        print(result.stdout)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Controller: A/Start pause, Right/C next chapter, Left/B previous chapter "
               "(restarts the chapter after its first 3 seconds).",
    )
    parser.add_argument("videos", nargs="+", type=Path, help="videos to put on the disc, one chapter each, in order")
    parser.add_argument("-o", "--output-dir", type=Path, default=Path.cwd(),
                        help="where to write the ISO and CUE (default: current directory)")
    parser.add_argument("--name", default="VIDEO", type=lambda s: s.upper(),
                        help="base name of the ISO and CUE, also the volume name (default: VIDEO)")
    parser.add_argument("--title", type=disc_title, default="SEGA CD VIDEO",
                        help="disc title in the header (default: SEGA CD VIDEO)")
    parser.add_argument("--region", choices=("U", "J", "E", "all"), default="U",
                        help="USA, Japan, Europe, or one image for each (default: U)")
    parser.add_argument("--fps", type=positive_float, default=15.0, help="frame rate (default: 15)")
    parser.add_argument("--size", type=frame_size, default=(256, 192),
                        help="frame size, multiples of 8 up to 256x192 (default: 256x192)")
    parser.add_argument("--palettes", type=int, choices=(1, 2, 3, 4), default=4,
                        help="16 color palettes per frame (default: 4)")
    parser.add_argument("--rate", type=int,
                        help="video bytes per second (default: as much as a 1x drive delivers, "
                             "about 122000 with audio; lowered automatically when the videos would not fit)")
    parser.add_argument("--dither", choices=("off", "fast", "slow"), default="off",
                        help="palette dithering; it costs bits (default: off)")
    parser.add_argument("--quant-fraction", type=positive_float, default=0.5,
                        help="share of pixels the palette quantizer samples per pass, 0.01-10 "
                             "(default: 0.5; the encoder's own default is 0.1)")
    parser.add_argument("--repal", type=float, default=1.2,
                        help="recompute palettes when the error grows by this factor; 0 = every frame "
                             "(default: 1.2; the encoder's own default is 1.5)")
    parser.add_argument("--no-normalize", dest="normalize", action="store_false",
                        help="keep the original audio level instead of raising each chapter's peak to full scale")
    parser.add_argument("--disc-minutes", type=int, choices=(74, 80), default=80,
                        help="disc capacity to fit the videos into (default: 80)")
    parser.add_argument("--segment-entries", type=int, default=DEFAULT_SEGMENT_ENTRIES,
                        help="split a chapter into films of at most this many frames plus audio chunks "
                             f"(default: {DEFAULT_SEGMENT_ENTRIES}, maximum: {MAX_SEGMENT_ENTRIES})")
    parser.add_argument("--force", action="store_true", help="replace existing ISO and CUE files")
    parser.add_argument("--keep-temp", metavar="DIR", help="build in DIR and keep the intermediate files")
    parser.add_argument("-v", "--verbose", action="store_true", help="show the disc builder's output")
    args = parser.parse_args()
    if not 0.01 <= args.quant_fraction <= 10:
        parser.error("--quant-fraction must be 0.01-10")
    if args.repal < 0:
        parser.error("--repal must be 0 or more")
    if not 100 <= args.segment_entries <= MAX_SEGMENT_ENTRIES:
        parser.error(f"--segment-entries must be 100-{MAX_SEGMENT_ENTRIES}")
    if args.rate is not None and args.rate < MIN_VIDEO_RATE:
        parser.error(f"--rate must be at least {MIN_VIDEO_RATE}")
    if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,7}", args.name):
        parser.error("--name must be 1-8 letters, digits or underscores, starting with a letter")
    if 600 / args.fps * PCM_RATE / 16000 < 1:
        parser.error("--fps is too high for the player's 600 Hz clock")
    try:
        for image in convert(args):
            print(image)
    except ConvertError as error:
        sys.exit(f"Conversion failed: {error}")
    except subprocess.CalledProcessError as error:
        sys.exit(f"Conversion failed: {error}")
    except KeyboardInterrupt:
        sys.exit("Interrupted")


if __name__ == "__main__":
    main()
