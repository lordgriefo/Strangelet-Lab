"""Strangelet Coagulate — Standalone Mode A Lite Batch Runner.

Scans `coagulate/input/` for song folders containing vocal audio + MIDI stems:
  - *vocal*.wav  (optional; preserved cleanly as the vocal stem)
  - *drums*.mid  -> rendered via sfz_kits.drums
  - *bass*.mid   -> rendered via sfz_kits.bass
  - *other*.mid  -> rendered via sfz_kits.other

Every stem is locked to 0:00.000, matched to the target sample rate (default 48000 Hz),
aligned as stereo float64, summed with per-stem gains and peak guarding, and exported
as 24-bit WAV stems + master mix under `coagulate/output/<song_name>/`.

Mode A Lite depends ONLY on Python stdlib, numpy, soundfile, and `sfizz_render`.
Optional Mode B hooks (hardware.py, splitter.py, trigger.py, gold_path.py) can be
passed via `ModeBHooks` without coupling Mode A Lite to PyTorch, CUDA, or Demucs.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import numpy as np
import soundfile as sf

# Allow running both as `python coagulate/batch_runner.py` and `python -m coagulate.batch_runner`
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from coagulate.sfz_renderer import render_midi_to_wav

logger = logging.getLogger("coagulate.batch_runner")

MIDI_STEM_NAMES = ("drums", "bass", "other")
AUDIO_EXTS = {".wav", ".flac", ".aif", ".aiff", ".ogg"}
MIDI_EXTS = {".mid", ".midi"}


@dataclass
class ModeBHooks:
    """Optional decoupled hooks reserved for future full Strangelet Lab Mode B integration.

    Mode A Lite never imports hardware.py, splitter.py, trigger.py, or gold_path.py.
    Callers in full Strangelet Lab may pass callables here to inject stem splitting,
    MIDI transcription, or mastering post-processing.
    """

    get_device: Optional[Callable[[], str]] = None
    split_stems: Optional[Callable[[Path, Path], dict[str, Path]]] = None
    extract_midi: Optional[Callable[[Path, Path], dict[str, Path]]] = None
    postprocess_mix: Optional[Callable[[np.ndarray, int], np.ndarray]] = None


@dataclass
class SongInputs:
    """Discovered stem and MIDI files for a single song folder."""

    song_name: str
    folder: Path
    vocals_wav: Optional[Path] = None
    midi_tracks: dict[str, Path] = field(default_factory=dict)


@dataclass
class SongRenderSummary:
    """Summary metadata written to manifest.json for a processed song."""

    song_name: str
    output_dir: Path
    mix_path: Path
    sample_rate: int
    duration_seconds: float
    peak_before_guard_db: float
    peak_after_guard_db: float
    guard_gain_db: float
    stems_written: dict[str, str]
    warnings: list[str] = field(default_factory=list)


def get_project_root() -> Path:
    """Return the Strangelet-Lab / standalone coagulate root directory."""
    return Path(__file__).resolve().parent.parent


def load_config(config_path: Optional[Path] = None) -> dict:
    """Load coagulate/config.json and return parsed configuration."""
    cfg_file = Path(config_path) if config_path else (Path(__file__).resolve().parent / "config.json")
    if not cfg_file.is_file():
        raise FileNotFoundError(f"Coagulate config not found: {cfg_file}")
    with cfg_file.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def resolve_project_path(raw_path: str, project_root: Path) -> Path:
    """Resolve a path relative to project_root unless already absolute."""
    p = Path(raw_path)
    return p if p.is_absolute() else (project_root / p).resolve()


def discover_song_folders(input_dir: Path) -> list[SongInputs]:
    """Scan `input_dir` for song subdirectories containing vocal WAVs and/or MIDI stems."""
    if not input_dir.is_dir():
        return []

    songs: list[SongInputs] = []
    for entry in sorted(input_dir.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        song = scan_song_folder(entry)
        if song.vocals_wav is not None or song.midi_tracks:
            songs.append(song)
        else:
            logger.debug("Skipping folder with no vocal WAV or stem MIDIs: %s", entry)
    return songs


def scan_song_folder(folder: Path) -> SongInputs:
    """Find `*vocal*.wav` and `*drums*.mid`, `*bass*.mid`, `*other*.mid` in a folder."""
    song = SongInputs(song_name=folder.name, folder=folder)
    files = sorted(
        (p for p in folder.iterdir() if p.is_file()),
        key=lambda p: p.name.lower(),
    )

    for file_path in files:
        lower = file_path.name.lower()
        suffix = file_path.suffix.lower()

        if suffix in AUDIO_EXTS and "vocal" in lower and song.vocals_wav is None:
            song.vocals_wav = file_path
            continue

        if suffix in MIDI_EXTS:
            if ("drums" in lower or "drum" in lower) and "drums" not in song.midi_tracks:
                song.midi_tracks["drums"] = file_path
            elif "bass" in lower and "bass" not in song.midi_tracks:
                song.midi_tracks["bass"] = file_path
            elif "other" in lower and "other" not in song.midi_tracks:
                song.midi_tracks["other"] = file_path

    return song


def ensure_stereo_float64(audio: np.ndarray) -> np.ndarray:
    """Convert 1D mono or N-channel array into contiguous stereo float64 `(frames, 2)`."""
    arr = np.asarray(audio, dtype=np.float64)
    if arr.ndim == 1:
        return np.column_stack((arr, arr))
    if arr.shape[1] == 1:
        return np.repeat(arr, 2, axis=1)
    if arr.shape[1] == 2:
        return arr
    # Downmix >2 channels cleanly to stereo by averaging odd/even pairs
    left = np.mean(arr[:, 0::2], axis=1)
    right = np.mean(arr[:, 1::2], axis=1)
    return np.column_stack((left, right))


def resample_stereo_linear(audio: np.ndarray, src_sr: int, dst_sr: int) -> np.ndarray:
    """Pure-NumPy linear resampling for sample-rate alignment (zero scipy/librosa dep)."""
    if src_sr == dst_sr or len(audio) == 0:
        return audio
    src_frames = audio.shape[0]
    dst_frames = max(1, int(round(src_frames * (dst_sr / float(src_sr)))))
    src_idx = np.linspace(0.0, src_frames - 1, num=dst_frames, dtype=np.float64)
    base_idx = np.arange(src_frames, dtype=np.float64)
    left = np.interp(src_idx, base_idx, audio[:, 0])
    right = np.interp(src_idx, base_idx, audio[:, 1])
    return np.column_stack((left, right))


def load_stem_aligned(wav_path: Path, target_sr: int) -> np.ndarray:
    """Read a WAV/audio stem as stereo float64 at `target_sr`, locked at 0:00.000."""
    data, sr = sf.read(str(wav_path), dtype="float64", always_2d=True)
    stereo = ensure_stereo_float64(data)
    if sr != target_sr:
        logger.warning(
            "Resampling stem '%s' from %d Hz to %d Hz for sample-rate alignment.",
            wav_path.name,
            sr,
            target_sr,
        )
        stereo = resample_stereo_linear(stereo, sr, target_sr)
    return stereo


def linear_to_dbfs(value: float) -> float:
    """Convert linear peak amplitude to dBFS."""
    if value <= 1e-12:
        return -120.0
    return 20.0 * math.log10(value)


def dbfs_to_linear(db: float) -> float:
    """Convert dBFS value to linear amplitude."""
    return 10.0 ** (db / 20.0)


def sum_and_guard_stems(
    stems: dict[str, np.ndarray],
    gains: dict[str, float],
    *,
    peak_ceiling_db: float = -0.3,
) -> tuple[np.ndarray, dict[str, np.ndarray], float, float, float]:
    """Align all stems from sample 0 (0:00.000), apply per-stem gains, sum, and peak-guard.

    Returns:
      (guarded_mix, aligned_stems, peak_before_db, peak_after_db, guard_gain_db)
    """
    if not stems:
        raise ValueError("Cannot sum an empty stem dictionary.")

    max_frames = max(arr.shape[0] for arr in stems.values())
    if max_frames == 0:
        raise ValueError("All loaded stems are empty (0 frames).")

    aligned_stems: dict[str, np.ndarray] = {}
    mix = np.zeros((max_frames, 2), dtype=np.float64)

    for stem_name, raw_audio in stems.items():
        stereo = ensure_stereo_float64(raw_audio)
        padded = np.zeros((max_frames, 2), dtype=np.float64)
        padded[: stereo.shape[0], :] = stereo
        gain = float(gains.get(stem_name, 1.0))
        gained = padded * gain
        aligned_stems[stem_name] = gained
        mix += gained

    peak_before = float(np.max(np.abs(mix)))
    ceiling_lin = dbfs_to_linear(peak_ceiling_db)

    if peak_before > ceiling_lin and peak_before > 0.0:
        scale = ceiling_lin / peak_before
        mix = mix * scale
        guard_gain_db = linear_to_dbfs(scale)
    else:
        guard_gain_db = 0.0

    # Hard safety clamp to prevent any floating-point overshoot beyond +/-1.0
    mix = np.clip(mix, -1.0, 1.0)
    peak_after = float(np.max(np.abs(mix)))

    return (
        mix,
        aligned_stems,
        round(linear_to_dbfs(peak_before), 3),
        round(linear_to_dbfs(peak_after), 3),
        round(guard_gain_db, 3),
    )


def process_song(
    song: SongInputs,
    *,
    config: dict,
    project_root: Path,
    output_root: Path,
    sfizz_bin_override: Optional[str] = None,
    strict: bool = False,
    hooks: Optional[ModeBHooks] = None,
) -> SongRenderSummary:
    """Render MIDI stems through SFZ kits, align with vocals at 0:00.000, and export 24-bit WAVs."""
    sample_rate = int(config.get("sample_rate", 48000))
    block_size = int(config.get("block_size", 512))
    sfizz_bin = sfizz_bin_override or str(config.get("sfizz_bin", "sfizz_render"))
    peak_ceiling_db = float(config.get("peak_ceiling_db", -0.3))
    output_subtype = str(config.get("output_subtype", "PCM_24"))
    use_eot = bool(config.get("use_eot", False))
    sfz_kits_cfg: dict[str, str] = config.get("sfz_kits", {})
    gains_cfg: dict[str, float] = config.get(
        "gains",
        {"vocals": 1.0, "drums": 0.9, "bass": 0.85, "other": 0.75},
    )

    song_out_dir = output_root / song.song_name
    stems_out_dir = song_out_dir / "stems"
    stems_out_dir.mkdir(parents=True, exist_ok=True)

    loaded_stems: dict[str, np.ndarray] = {}
    stems_written: dict[str, str] = {}
    warnings: list[str] = []

    # 1. Load vocals WAV locked at 0:00.000
    if song.vocals_wav is not None:
        logger.info("[%s] Loading vocals: %s", song.song_name, song.vocals_wav.name)
        loaded_stems["vocals"] = load_stem_aligned(song.vocals_wav, sample_rate)

    # 2. Render each MIDI stem via sfizz_render
    for stem_name in MIDI_STEM_NAMES:
        midi_path = song.midi_tracks.get(stem_name)
        if midi_path is None:
            continue

        kit_raw = sfz_kits_cfg.get(stem_name)
        if not kit_raw:
            msg = f"[{song.song_name}] No SFZ kit configured for '{stem_name}'; skipping {midi_path.name}."
            if strict:
                raise FileNotFoundError(msg)
            logger.warning(msg)
            warnings.append(msg)
            continue

        kit_path = resolve_project_path(kit_raw, project_root)
        if not kit_path.is_file():
            msg = (
                f"[{song.song_name}] Configured SFZ kit for '{stem_name}' not found: {kit_path}. "
                "Drop an .sfz kit there or convert an Ableton .adg with coagulate/importers/adg_to_sfz.py."
            )
            if strict:
                raise FileNotFoundError(msg)
            logger.warning(msg)
            warnings.append(msg)
            continue

        raw_render_wav = stems_out_dir / f"{stem_name}_sfz_raw.wav"
        render_midi_to_wav(
            sfz_path=kit_path,
            midi_path=midi_path,
            wav_path=raw_render_wav,
            sample_rate=sample_rate,
            block_size=block_size,
            sfizz_bin=sfizz_bin,
            search_root=project_root,
            use_eot=use_eot,
        )
        loaded_stems[stem_name] = load_stem_aligned(raw_render_wav, sample_rate)

    if not loaded_stems:
        raise RuntimeError(
            f"[{song.song_name}] No stems were loaded or rendered. "
            "Check that your folder contains *vocal*.wav and/or *drums*/*bass*/*other*.mid "
            "with matching .sfz kits in coagulate/sfz_kits/."
        )

    # 3. Align all stems at 0:00.000, sum with per-stem gains, and peak-guard
    mix, aligned_stems, peak_before_db, peak_after_db, guard_gain_db = sum_and_guard_stems(
        loaded_stems,
        gains_cfg,
        peak_ceiling_db=peak_ceiling_db,
    )

    if hooks and hooks.postprocess_mix is not None:
        mix = hooks.postprocess_mix(mix, sample_rate)
        mix = np.clip(mix, -1.0, 1.0)

    # 4. Write aligned 24-bit WAV stems + master mix
    for stem_name, stem_audio in aligned_stems.items():
        stem_file = stems_out_dir / f"{stem_name}.wav"
        sf.write(str(stem_file), np.clip(stem_audio, -1.0, 1.0), sample_rate, subtype=output_subtype)
        stems_written[stem_name] = str(stem_file.relative_to(song_out_dir).as_posix())

    mix_path = song_out_dir / f"{song.song_name}_coagulated.wav"
    sf.write(str(mix_path), mix, sample_rate, subtype=output_subtype)

    duration_sec = round(mix.shape[0] / float(sample_rate), 3)
    summary = SongRenderSummary(
        song_name=song.song_name,
        output_dir=song_out_dir,
        mix_path=mix_path,
        sample_rate=sample_rate,
        duration_seconds=duration_sec,
        peak_before_guard_db=peak_before_db,
        peak_after_guard_db=peak_after_db,
        guard_gain_db=guard_gain_db,
        stems_written=stems_written,
        warnings=warnings,
    )

    manifest_path = song_out_dir / "manifest.json"
    manifest_payload = {
        "song_name": summary.song_name,
        "mix_file": mix_path.name,
        "sample_rate": summary.sample_rate,
        "subtype": output_subtype,
        "duration_seconds": summary.duration_seconds,
        "peak_before_guard_db": summary.peak_before_guard_db,
        "peak_after_guard_db": summary.peak_after_guard_db,
        "guard_gain_db": summary.guard_gain_db,
        "gains": {k: gains_cfg.get(k, 1.0) for k in aligned_stems},
        "stems": summary.stems_written,
        "warnings": summary.warnings,
    }
    manifest_path.write_text(json.dumps(manifest_payload, indent=2) + "\n", encoding="utf-8")

    logger.info(
        "[%s] Done -> %s (%.2fs, %d Hz, 24-bit | peak %.2f dBFS -> %.2f dBFS, guard %+.2f dB)",
        song.song_name,
        mix_path,
        duration_sec,
        sample_rate,
        peak_before_db,
        peak_after_db,
        guard_gain_db,
    )
    return summary


def run_batch(
    *,
    config_path: Optional[Path] = None,
    input_dir: Optional[Path] = None,
    output_dir: Optional[Path] = None,
    sfizz_bin: Optional[str] = None,
    strict: bool = False,
    hooks: Optional[ModeBHooks] = None,
) -> list[SongRenderSummary]:
    """Run Mode A Lite batch rendering across every song folder in `coagulate/input/`."""
    project_root = get_project_root()
    config = load_config(config_path)
    paths_cfg = config.get("paths", {})

    resolved_input = (
        Path(input_dir).resolve()
        if input_dir
        else resolve_project_path(paths_cfg.get("input_dir", "coagulate/input"), project_root)
    )
    resolved_output = (
        Path(output_dir).resolve()
        if output_dir
        else resolve_project_path(paths_cfg.get("output_dir", "coagulate/output"), project_root)
    )

    resolved_input.mkdir(parents=True, exist_ok=True)
    resolved_output.mkdir(parents=True, exist_ok=True)

    songs = discover_song_folders(resolved_input)
    if not songs:
        logger.warning(
            "No song folders found in %s. Create a subfolder like coagulate/input/MySong/ "
            "containing *vocal*.wav and *drums*.mid / *bass*.mid / *other*.mid.",
            resolved_input,
        )
        return []

    summaries: list[SongRenderSummary] = []
    for song in songs:
        summary = process_song(
            song,
            config=config,
            project_root=project_root,
            output_root=resolved_output,
            sfizz_bin_override=sfizz_bin,
            strict=strict,
            hooks=hooks,
        )
        summaries.append(summary)

    return summaries


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Strangelet Coagulate (Mode A Lite) — Batch SFZ stem renderer & mixer."
    )
    parser.add_argument("--config", type=Path, default=None, help="Path to config.json")
    parser.add_argument("--input", type=Path, default=None, help="Override input directory")
    parser.add_argument("--output", type=Path, default=None, help="Override output directory")
    parser.add_argument("--sfizz-bin", type=str, default=None, help="Override sfizz_render binary path")
    parser.add_argument("--strict", action="store_true", help="Fail if any configured SFZ kit is missing")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable verbose debug logging")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="[%(levelname)s] %(name)s: %(message)s",
    )

    try:
        summaries = run_batch(
            config_path=args.config,
            input_dir=args.input,
            output_dir=args.output,
            sfizz_bin=args.sfizz_bin,
            strict=args.strict,
        )
    except Exception as exc:
        logger.error("Coagulate batch failed: %s", exc)
        return 1

    print(f"\nStrangelet Coagulate complete: processed {len(summaries)} song(s).")
    for s in summaries:
        print(f"  - {s.song_name}: {s.mix_path} ({s.duration_seconds}s @ {s.sample_rate} Hz)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
