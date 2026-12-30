"""WAV Folder -> `sfizz`-compatible `.sfz` kit builder.

Pure Python (stdlib only). Inspired by ConvertWithMoss-style filename mapping:
scans a folder of `.wav` files (one-shots or pre-chopped stem slices), infers
MIDI key / GM drum note, velocity layers (`v1`/`vel64`/`soft`/`hard`), and
round-robin cycles (`rr1`/`seq2`/`alt1`) from filenames when present, applies
sensible fallbacks (`key=60` for single untagged samples or sequential GM drum
slots for multi-file kits, contiguous `lovel`/`hivel` bands, and
`seq_length`/`seq_position` round-robin groups), and writes a clean `.sfz` file
into `coagulate/sfz_kits/<kit_name>.sfz` using relative POSIX paths and hi-hat
choke defaults (`group=10 off_by=10`) when drum/hat names are detected.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

# Standard GM Drum Map fallback order for untagged multi-file kits
GM_DRUM_SEQUENCE: tuple[int, ...] = (
    36,  # Acoustic Bass Drum (Kick)
    38,  # Acoustic Snare
    42,  # Closed Hi-Hat
    46,  # Open Hi-Hat
    39,  # Hand Clap
    37,  # Side Stick / Rim
    41,  # Low Floor Tom
    45,  # Low Tom
    48,  # Hi-Mid Tom
    49,  # Crash Cymbal 1
    51,  # Ride Cymbal 1
    44,  # Pedal Hi-Hat
    56,  # Cowbell
    54,  # Tambourine
    70,  # Maracas / Shaker
    43,  # High Floor Tom
    47,  # Low-Mid Tom
    50,  # High Tom
    52,  # Chinese Cymbal
    55,  # Splash Cymbal
    57,  # Crash Cymbal 2
)

GM_HIHAT_KEYS: frozenset[int] = frozenset({42, 44, 46})
DEFAULT_HIHAT_CHOKE_GROUP = 10

# Ordered drum-name patterns (specific multi-word/compound terms before generic ones)
DRUM_NAME_RULES: tuple[tuple[re.Pattern[str], int, bool], ...] = (
    # (pattern, gm_midi_note, is_hihat)
    (re.compile(r"(?:^|[_\-\s.])(?:open[_\-\s.]*(?:hi[_\-\s.]*)?hat|hat[_\-\s.]*open|hh[_\-\s.]*open|ohh|hho|oh)(?:$|[_\-\s.\d])", re.I), 46, True),
    (re.compile(r"(?:^|[_\-\s.])(?:pedal[_\-\s.]*(?:hi[_\-\s.]*)?hat|hat[_\-\s.]*pedal|hh[_\-\s.]*pedal|phh|hhp)(?:$|[_\-\s.\d])", re.I), 44, True),
    (re.compile(r"(?:^|[_\-\s.])(?:closed[_\-\s.]*(?:hi[_\-\s.]*)?hat|hat[_\-\s.]*closed|hh[_\-\s.]*closed|chh|hhc|ch)(?:$|[_\-\s.\d])", re.I), 42, True),
    (re.compile(r"(?:^|[_\-\s.])(?:hi[_\-\s.]*hat|hihat|hat|hh)(?:$|[_\-\s.\d])", re.I), 42, True),
    (re.compile(r"(?:^|[_\-\s.])(?:kick|bass[_\-\s.]*drum|bd|kck)(?:$|[_\-\s.\d])", re.I), 36, False),
    (re.compile(r"(?:^|[_\-\s.])(?:rim[_\-\s.]*shot|side[_\-\s.]*stick|cross[_\-\s.]*stick|rim)(?:$|[_\-\s.\d])", re.I), 37, False),
    (re.compile(r"(?:^|[_\-\s.])(?:snare|snr|sd)(?:$|[_\-\s.\d])", re.I), 38, False),
    (re.compile(r"(?:^|[_\-\s.])(?:hand[_\-\s.]*clap|clap|cp)(?:$|[_\-\s.\d])", re.I), 39, False),
    (re.compile(r"(?:^|[_\-\s.])(?:floor[_\-\s.]*tom|low[_\-\s.]*tom|lo[_\-\s.]*tom|tom[_\-\s.]*low)(?:$|[_\-\s.\d])", re.I), 41, False),
    (re.compile(r"(?:^|[_\-\s.])(?:hi[_\-\s.]*tom|high[_\-\s.]*tom|tom[_\-\s.]*high)(?:$|[_\-\s.\d])", re.I), 48, False),
    (re.compile(r"(?:^|[_\-\s.])(?:mid[_\-\s.]*tom|tom[_\-\s.]*mid|tom)(?:$|[_\-\s.\d])", re.I), 45, False),
    (re.compile(r"(?:^|[_\-\s.])(?:crash)(?:$|[_\-\s.\d])", re.I), 49, False),
    (re.compile(r"(?:^|[_\-\s.])(?:ride)(?:$|[_\-\s.\d])", re.I), 51, False),
    (re.compile(r"(?:^|[_\-\s.])(?:tambourine|tamb)(?:$|[_\-\s.\d])", re.I), 54, False),
    (re.compile(r"(?:^|[_\-\s.])(?:cowbell|cb)(?:$|[_\-\s.\d])", re.I), 56, False),
    (re.compile(r"(?:^|[_\-\s.])(?:shaker|maraca|cabasa)(?:$|[_\-\s.\d])", re.I), 70, False),
)

NOTE_BASE_SEMITONES: dict[str, int] = {
    "c": 0,
    "d": 2,
    "e": 4,
    "f": 5,
    "g": 7,
    "a": 9,
    "b": 11,
}

DYNAMIC_WORD_LAYERS: dict[str, int] = {
    "pp": 1,
    "soft": 1,
    "quiet": 1,
    "ghost": 1,
    "p": 2,
    "mp": 3,
    "med": 3,
    "medium": 3,
    "mid": 3,
    "mf": 4,
    "f": 5,
    "hard": 5,
    "loud": 5,
    "ff": 6,
    "accent": 6,
}

# Regexes for structured filename tokens
_RR_RE = re.compile(r"^(?:rr|seq|alt|var|take)(\d+)$", re.I)
_VEL_RANGE_RE = re.compile(r"^(?:vel|v)(\d{1,3})-(\d{1,3})$", re.I)
_VEL_TAG_RE = re.compile(r"^(vel|v|vl|layer)(\d{1,3})$", re.I)
_EXPLICIT_MIDI_RE = re.compile(r"^(?:key|midi|note|gm|n)(\d{1,3})$", re.I)
_PITCH_NAME_RE = re.compile(r"^([A-Ga-g])(#|[sb])?(-?\d)$")
_PLAIN_INT_RE = re.compile(r"^(\d{1,3})$")


class WavFolderImportError(RuntimeError):
    """Base error for WAV folder -> SFZ conversion failures."""


class EmptyWavFolderError(WavFolderImportError):
    """Raised when the target folder contains no `.wav` files."""


@dataclass
class ParsedWavInfo:
    """Inferred mapping metadata parsed from a single `.wav` filename."""

    wav_path: Path
    midi_note: Optional[int] = None
    inferred_from_drum: bool = False
    is_hihat: bool = False
    vel_mode: Optional[str] = None  # "layer" | "midi" | "range" | None
    vel_value: Optional[int] = None
    vel_range: Optional[tuple[int, int]] = None
    rr_index: Optional[int] = None


@dataclass
class SfzRegion:
    """Resolved SFZ region ready for serialization."""

    wav_path: Path
    midi_note: int
    lovel: int = 0
    hivel: int = 127
    seq_length: int = 1
    seq_position: int = 1
    choke_group: int = 0


@dataclass
class WavFolderResult:
    """Output summary from `build_sfz_from_wav_folder`."""

    source_folder: Path
    output_sfz: Path
    kit_name: str
    regions: list[SfzRegion] = field(default_factory=list)
    drum_mode_detected: bool = False


def default_sfz_kits_dir() -> Path:
    """Return `coagulate/sfz_kits/` relative to this module."""
    return Path(__file__).resolve().parent.parent / "sfz_kits"


def _sanitize_kit_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name.strip()).strip("._-")
    return cleaned or "wav_kit"


def _format_sfz_sample_path(sample_path: Path, sfz_dir: Path) -> str:
    """Format sample path with POSIX forward slashes (relative when on same drive)."""
    try:
        rel = os.path.relpath(sample_path, sfz_dir)
        return Path(rel).as_posix()
    except ValueError:
        return sample_path.as_posix()


def _parse_pitch_token(token: str) -> Optional[int]:
    """Parse a scientific pitch token like `C4`, `F#1`, `Bb2`, `Ds3` into MIDI 0..127 (C4=60)."""
    m = _PITCH_NAME_RE.match(token)
    if not m:
        return None
    letter, accidental, oct_str = m.groups()
    semitone = NOTE_BASE_SEMITONES[letter.lower()]
    if accidental in ("#", "s", "S"):
        semitone += 1
    elif accidental in ("b", "B"):
        semitone -= 1
    octave = int(oct_str)
    midi = (octave + 1) * 12 + semitone
    if 0 <= midi <= 127:
        return midi
    return None


def parse_wav_filename(wav_path: Path) -> ParsedWavInfo:
    """Infer MIDI note, velocity layer/value, round-robin index, and hi-hat flag from filename."""
    stem = wav_path.stem
    info = ParsedWavInfo(wav_path=wav_path)

    # 1. Detect drum / hi-hat keywords across the full stem first
    drum_note: Optional[int] = None
    for pattern, gm_note, is_hat in DRUM_NAME_RULES:
        if pattern.search(stem):
            drum_note = gm_note
            info.is_hihat = is_hat
            break

    # Tokenize stem on underscores, spaces, and dots; keep hyphens inside vel ranges like `vel0-63`
    raw_tokens = [tok for tok in re.split(r"[_\s.]+", stem) if tok]
    tokens: list[str] = []
    for tok in raw_tokens:
        if _VEL_RANGE_RE.match(tok) or _PITCH_NAME_RE.match(tok):
            tokens.append(tok)
        elif "-" in tok:
            # Split hyphenated pieces unless it's a negative-octave pitch like C-1
            sub = [p for p in tok.split("-") if p]
            tokens.extend(sub)
        else:
            tokens.append(tok)

    explicit_midi: Optional[int] = None
    pitch_midi: Optional[int] = None
    leading_int_midi: Optional[int] = None

    for idx, tok in enumerate(tokens):
        low = tok.lower()

        # Round-robin: rr1, seq2, alt1, var2, take3
        m_rr = _RR_RE.match(tok)
        if m_rr and info.rr_index is None:
            rr_val = int(m_rr.group(1))
            if rr_val >= 1:
                info.rr_index = rr_val
                continue

        # Velocity range: vel0-63, v64-127
        m_vr = _VEL_RANGE_RE.match(tok)
        if m_vr and info.vel_mode is None:
            lo = max(0, min(127, int(m_vr.group(1))))
            hi = max(lo, min(127, int(m_vr.group(2))))
            info.vel_mode = "range"
            info.vel_range = (lo, hi)
            continue

        # Velocity layer or MIDI velocity value: v1, v2, vel64, vel127, layer3
        m_vel = _VEL_TAG_RE.match(tok)
        if m_vel and info.vel_mode is None:
            prefix, num_str = m_vel.group(1).lower(), m_vel.group(2)
            val = int(num_str)
            if prefix in ("vel", "v") and 17 <= val <= 127:
                info.vel_mode = "midi"
                info.vel_value = val
            elif 1 <= val <= 16:
                info.vel_mode = "layer"
                info.vel_value = val
            elif val == 0:
                info.vel_mode = "midi"
                info.vel_value = 0
            continue

        # Dynamic velocity words: soft/med/hard/pp/mf/ff
        if low in DYNAMIC_WORD_LAYERS and info.vel_mode is None:
            info.vel_mode = "layer"
            info.vel_value = DYNAMIC_WORD_LAYERS[low]
            continue

        # Explicit MIDI note tag: key60, gm36, midi38, note42, n46
        m_midi = _EXPLICIT_MIDI_RE.match(tok)
        if m_midi and explicit_midi is None:
            n_val = int(m_midi.group(1))
            if 0 <= n_val <= 127:
                explicit_midi = n_val
                continue

        # Pitch name: C4, F#1, Bb2
        if pitch_midi is None:
            parsed_pitch = _parse_pitch_token(tok)
            if parsed_pitch is not None:
                pitch_midi = parsed_pitch
                continue

        # Leading bare MIDI/GM integer like `36_kick.wav` or `042_hat.wav`
        if idx == 0 and leading_int_midi is None:
            m_int = _PLAIN_INT_RE.match(tok)
            if m_int:
                num = int(m_int.group(1))
                # Treat 21..127 leading numbers as MIDI note/GM numbers (avoid 01/02/03 generic track numbering)
                if 21 <= num <= 127:
                    leading_int_midi = num

    # Resolve MIDI note priority: explicit tag > pitch name > leading GM/MIDI number > drum keyword
    if explicit_midi is not None:
        info.midi_note = explicit_midi
    elif pitch_midi is not None:
        info.midi_note = pitch_midi
    elif leading_int_midi is not None:
        info.midi_note = leading_int_midi
        if drum_note is not None:
            info.inferred_from_drum = True
    elif drum_note is not None:
        info.midi_note = drum_note
        info.inferred_from_drum = True

    return info


def _compute_velocity_bands(items: list[ParsedWavInfo]) -> dict[int, tuple[int, int]]:
    """Assign (lovel, hivel) for each item index in a single MIDI-note bucket."""
    if not items:
        return {}

    # Check explicit range tags first
    if all(it.vel_mode == "range" and it.vel_range is not None for it in items):
        return {i: it.vel_range for i, it in enumerate(items) if it.vel_range is not None}

    # Explicit MIDI velocity targets (e.g. vel64, vel127)
    midi_vals = sorted({it.vel_value for it in items if it.vel_mode == "midi" and it.vel_value is not None})
    if midi_vals:
        # Build contiguous bands up to each target velocity
        bands_by_val: dict[int, tuple[int, int]] = {}
        prev_hi = -1
        for idx, target in enumerate(midi_vals):
            lo = 0 if idx == 0 else min(127, prev_hi + 1)
            hi = 127 if (idx == len(midi_vals) - 1 and target >= 100) else max(lo, min(127, target))
            bands_by_val[target] = (lo, hi)
            prev_hi = hi
        out: dict[int, tuple[int, int]] = {}
        for i, it in enumerate(items):
            if it.vel_mode == "midi" and it.vel_value in bands_by_val:
                out[i] = bands_by_val[it.vel_value]
            elif it.vel_mode == "range" and it.vel_range is not None:
                out[i] = it.vel_range
            else:
                out[i] = (0, 127)
        return out

    # Layer indices (e.g. v1, v2, v3 or soft/med/hard)
    layer_vals = sorted({it.vel_value for it in items if it.vel_mode == "layer" and it.vel_value is not None})
    if len(layer_vals) >= 2:
        k = len(layer_vals)
        bands_by_layer: dict[int, tuple[int, int]] = {}
        for idx, layer_id in enumerate(layer_vals):
            lo = 0 if idx == 0 else int(round((idx * 128) / k))
            hi = 127 if idx == k - 1 else int(round(((idx + 1) * 128) / k)) - 1
            bands_by_layer[layer_id] = (max(0, lo), min(127, max(lo, hi)))
        return {
            i: bands_by_layer.get(it.vel_value, (0, 127)) if it.vel_mode == "layer" else (0, 127)
            for i, it in enumerate(items)
        }

    # Default: full velocity range
    return {i: (0, 127) for i in range(len(items))}


def _next_available_gm_slot(used_keys: set[int]) -> int:
    for gm_key in GM_DRUM_SEQUENCE:
        if gm_key not in used_keys:
            used_keys.add(gm_key)
            return gm_key
    for fallback_key in range(36, 128):
        if fallback_key not in used_keys:
            used_keys.add(fallback_key)
            return fallback_key
    return 60


def _collect_wav_files(folder: Path, *, recursive: bool = False) -> list[Path]:
    if not folder.exists():
        raise FileNotFoundError(f"WAV folder not found: {folder}")
    if not folder.is_dir():
        raise WavFolderImportError(f"Target path is not a directory: {folder}")

    iterator = folder.rglob("*") if recursive else folder.iterdir()
    wavs = sorted(
        (p.resolve() for p in iterator if p.is_file() and p.suffix.lower() == ".wav"),
        key=lambda p: p.name.lower(),
    )
    if not wavs:
        raise EmptyWavFolderError(
            f"No .wav files found in '{folder}'. "
            "Place one-shot or sliced .wav files in the folder (or pass --recursive for subfolders)."
        )
    return wavs


def map_wav_folder(
    wav_folder: str | os.PathLike[str],
    *,
    mode: str = "auto",
    default_key: int = 60,
    choke_group: int = DEFAULT_HIHAT_CHOKE_GROUP,
    recursive: bool = False,
) -> tuple[list[SfzRegion], bool]:
    """Scan a folder of `.wav` files and return `(regions, drum_mode_detected)`."""
    folder = Path(wav_folder).resolve()
    wav_files = _collect_wav_files(folder, recursive=recursive)

    parsed = [parse_wav_filename(p) for p in wav_files]

    drum_mode_detected = (
        mode == "drum"
        or any(it.inferred_from_drum or it.is_hihat for it in parsed)
        or any(it.midi_note in GM_HIHAT_KEYS for it in parsed if it.midi_note is not None)
    )

    # Assign keys to untagged files
    used_keys: set[int] = {it.midi_note for it in parsed if it.midi_note is not None}
    untagged = [it for it in parsed if it.midi_note is None]

    if untagged:
        if mode == "single" or (len(parsed) == 1 and mode != "drum"):
            for it in untagged:
                it.midi_note = max(0, min(127, int(default_key)))
        elif mode == "chromatic":
            next_key = max(0, min(127, int(default_key)))
            for it in untagged:
                while next_key in used_keys and next_key < 127:
                    next_key += 1
                it.midi_note = next_key
                used_keys.add(next_key)
                next_key = min(127, next_key + 1)
        else:
            # Default multi-file fallback ("auto" / "drum"): sequential GM drum slots
            drum_mode_detected = True
            for it in untagged:
                it.midi_note = _next_available_gm_slot(used_keys)

    # Group by MIDI note, compute velocity bands, and assign round-robin positions
    by_note: dict[int, list[ParsedWavInfo]] = defaultdict(list)
    for it in parsed:
        assert it.midi_note is not None
        by_note[it.midi_note].append(it)

    regions: list[SfzRegion] = []
    for midi_note in sorted(by_note.keys()):
        bucket = by_note[midi_note]
        vel_bands = _compute_velocity_bands(bucket)

        # Sub-group by (lovel, hivel) to compute round-robin seq_length / seq_position
        by_vel: dict[tuple[int, int], list[ParsedWavInfo]] = defaultdict(list)
        for idx, it in enumerate(bucket):
            by_vel[vel_bands[idx]].append(it)

        for (lovel, hivel) in sorted(by_vel.keys()):
            rr_items = sorted(
                by_vel[(lovel, hivel)],
                key=lambda x: (x.rr_index if x.rr_index is not None else 10**9, x.wav_path.name.lower()),
            )
            seq_len = len(rr_items)
            for pos, it in enumerate(rr_items, start=1):
                apply_choke = (
                    choke_group > 0
                    and (
                        it.is_hihat
                        or (drum_mode_detected and midi_note in GM_HIHAT_KEYS)
                    )
                )
                regions.append(
                    SfzRegion(
                        wav_path=it.wav_path,
                        midi_note=midi_note,
                        lovel=lovel,
                        hivel=hivel,
                        seq_length=seq_len,
                        seq_position=pos,
                        choke_group=choke_group if apply_choke else 0,
                    )
                )

    return regions, drum_mode_detected


def render_sfz_text(
    regions: list[SfzRegion],
    *,
    sfz_dir: Path,
    source_folder_name: str,
    kit_name: str,
) -> str:
    """Build clean, `sfizz`-compatible SFZ text from resolved regions."""
    lines = [
        "// Generated by Strangelet Coagulate (coagulate/importers/wav_folder_to_sfz.py)",
        f"// Kit: {kit_name} (source folder: {source_folder_name})",
        "",
        "<global>",
        "loop_mode=one_shot",
        "",
        "<group>",
    ]

    for reg in regions:
        sample_str = _format_sfz_sample_path(reg.wav_path, sfz_dir)
        parts = [
            f"key={reg.midi_note}",
            f"lovel={reg.lovel}",
            f"hivel={reg.hivel}",
        ]
        if reg.seq_length > 1:
            parts.append(f"seq_length={reg.seq_length}")
            parts.append(f"seq_position={reg.seq_position}")
        if reg.choke_group > 0:
            parts.append(f"group={reg.choke_group}")
            parts.append(f"off_by={reg.choke_group}")
        parts.append(f"sample={sample_str}")
        lines.append(f"<region> {' '.join(parts)}")

    lines.append("")
    return "\n".join(lines)


def build_sfz_from_wav_folder(
    wav_folder: str | os.PathLike[str],
    output_sfz: Optional[str | os.PathLike[str]] = None,
    *,
    kit_name: Optional[str] = None,
    mode: str = "auto",
    default_key: int = 60,
    choke_group: int = DEFAULT_HIHAT_CHOKE_GROUP,
    recursive: bool = False,
) -> WavFolderResult:
    """Build a `sfizz`-compatible `.sfz` kit from a folder of `.wav` samples.

    By default, writes `coagulate/sfz_kits/<kit_name>.sfz` with relative sample paths.
    """
    source = Path(wav_folder).resolve()
    resolved_kit_name = _sanitize_kit_name(kit_name or source.name)

    if output_sfz is not None:
        out_path = Path(output_sfz).resolve()
    else:
        kits_dir = default_sfz_kits_dir()
        kits_dir.mkdir(parents=True, exist_ok=True)
        out_path = (kits_dir / f"{resolved_kit_name}.sfz").resolve()

    regions, drum_detected = map_wav_folder(
        source,
        mode=mode,
        default_key=default_key,
        choke_group=choke_group,
        recursive=recursive,
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    sfz_text = render_sfz_text(
        regions,
        sfz_dir=out_path.parent,
        source_folder_name=source.name,
        kit_name=resolved_kit_name,
    )
    out_path.write_text(sfz_text, encoding="utf-8")

    return WavFolderResult(
        source_folder=source,
        output_sfz=out_path,
        kit_name=resolved_kit_name,
        regions=regions,
        drum_mode_detected=drum_detected,
    )


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build a sfizz-compatible .sfz kit from a folder of .wav samples."
    )
    parser.add_argument("folder", type=Path, help="Folder containing .wav one-shots or stem slices")
    parser.add_argument(
        "--kit-name",
        type=str,
        default=None,
        help="Kit name for output filename (defaults to source folder name)",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Output .sfz path (defaults to coagulate/sfz_kits/<kit_name>.sfz)",
    )
    parser.add_argument(
        "--mode",
        choices=("auto", "drum", "chromatic", "single"),
        default="auto",
        help="Fallback mapping mode for untagged files (default: auto)",
    )
    parser.add_argument(
        "--default-key",
        type=int,
        default=60,
        help="Default MIDI key for single/chromatic fallback (default: 60)",
    )
    parser.add_argument(
        "--choke-group",
        type=int,
        default=DEFAULT_HIHAT_CHOKE_GROUP,
        help="Exclusive choke group for detected hi-hats (default: 10, 0 to disable)",
    )
    parser.add_argument(
        "--recursive",
        action="store_true",
        help="Also scan subdirectories for .wav files",
    )
    args = parser.parse_args(argv)

    try:
        res = build_sfz_from_wav_folder(
            args.folder,
            output_sfz=args.output,
            kit_name=args.kit_name,
            mode=args.mode,
            default_key=args.default_key,
            choke_group=args.choke_group,
            recursive=args.recursive,
        )
    except (EmptyWavFolderError, FileNotFoundError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"[ERROR] Failed to build SFZ from '{args.folder}': {exc}", file=sys.stderr)
        return 1

    print(f"[OK] Wrote SFZ kit: {res.output_sfz}")
    print(f"     Regions mapped: {len(res.regions)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
