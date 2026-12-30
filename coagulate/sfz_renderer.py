"""Thin subprocess wrapper around the `sfizz_render` CLI binary.

Matches the official sfizz_render CLI options:
  --sfz <file>           SFZ instrument definition
  --midi <file>          Input MIDI file
  --wav <file>           Output WAV file
  --samplerate <hz>      Output sample rate (alias: -s)
  --blocksize <frames>   Render block size (alias: -b)
  --track <n>            Optional MIDI track index (alias: -t)
  --use-eot              Optional: stop at last MIDI End-of-Track event
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger("coagulate.sfz_renderer")


class SfizzError(RuntimeError):
    """Base error for sfizz_render failures."""


class SfizzNotFoundError(SfizzError, FileNotFoundError):
    """Raised when the sfizz_render CLI binary cannot be located."""


class SfizzRenderError(SfizzError):
    """Raised when sfizz_render exits non-zero or fails to produce a WAV file."""

    def __init__(
        self,
        message: str,
        *,
        returncode: int,
        command: list[str],
        stdout: str = "",
        stderr: str = "",
    ) -> None:
        super().__init__(message)
        self.returncode = returncode
        self.command = command
        self.stdout = stdout
        self.stderr = stderr


@dataclass(frozen=True)
class RenderResult:
    """Result metadata from a single sfizz_render invocation."""

    wav_path: Path
    sfz_path: Path
    midi_path: Path
    sample_rate: int
    block_size: int
    command: list[str]
    returncode: int
    stdout: str
    stderr: str


def resolve_sfizz_binary(
    sfizz_bin: str = "sfizz_render",
    search_root: Optional[Path] = None,
) -> str:
    """Resolve the `sfizz_render` binary from explicit path, local bin folder, or PATH."""
    candidates: list[str] = []

    if sfizz_bin:
        raw_path = Path(sfizz_bin)
        if raw_path.is_file():
            return str(raw_path.resolve())
        if search_root is not None:
            rel_candidate = search_root / sfizz_bin
            if rel_candidate.is_file():
                return str(rel_candidate.resolve())
        candidates.append(sfizz_bin)

    # Check common local standalone bundle locations inside coagulate/bin/
    module_dir = Path(__file__).resolve().parent
    local_bins = [
        module_dir / "bin" / "sfizz_render.exe",
        module_dir / "bin" / "sfizz_render",
        module_dir / "bin" / "sfizz-render.exe",
        module_dir / "bin" / "sfizz-render",
    ]
    if search_root is not None:
        local_bins.extend(
            [
                search_root / "bin" / "sfizz_render.exe",
                search_root / "bin" / "sfizz_render",
            ]
        )
    for local_bin in local_bins:
        if local_bin.is_file():
            return str(local_bin)

    # Check system PATH (supports both underscore and hyphen binary names)
    for name in (*candidates, "sfizz_render", "sfizz-render"):
        found = shutil.which(name)
        if found:
            return found

    raise SfizzNotFoundError(
        f"Could not find sfizz_render binary (configured: '{sfizz_bin}'). "
        "Install sfizz-tools and add `sfizz_render` to PATH, set `sfizz_bin` in "
        "coagulate/config.json, or place `sfizz_render.exe` in coagulate/bin/."
    )


def build_sfizz_command(
    *,
    sfizz_bin: str,
    sfz_path: Path,
    midi_path: Path,
    wav_path: Path,
    sample_rate: int = 48000,
    block_size: int = 512,
    use_eot: bool = False,
    track: Optional[int] = None,
    verbose: bool = False,
) -> list[str]:
    """Build the exact CLI argument list for `sfizz_render`."""
    cmd = [
        sfizz_bin,
        "--sfz",
        str(sfz_path),
        "--midi",
        str(midi_path),
        "--wav",
        str(wav_path),
        "--samplerate",
        str(int(sample_rate)),
        "--blocksize",
        str(int(block_size)),
    ]
    if track is not None:
        cmd.extend(["--track", str(int(track))])
    if use_eot:
        cmd.append("--use-eot")
    if verbose:
        cmd.append("--verbose")
    return cmd


def render_midi_to_wav(
    sfz_path: str | os.PathLike[str],
    midi_path: str | os.PathLike[str],
    wav_path: str | os.PathLike[str],
    *,
    sample_rate: int = 48000,
    block_size: int = 512,
    sfizz_bin: str = "sfizz_render",
    search_root: Optional[Path] = None,
    use_eot: bool = False,
    track: Optional[int] = None,
    verbose: bool = False,
    timeout: Optional[int] = 600,
) -> RenderResult:
    """Render a MIDI file through an SFZ instrument into a WAV file via `sfizz_render`.

    Logs the exact command, exit code, and stderr on failure before raising SfizzRenderError.
    """
    sfz = Path(sfz_path).resolve()
    midi = Path(midi_path).resolve()
    wav = Path(wav_path).resolve()

    if not sfz.is_file():
        raise FileNotFoundError(f"SFZ instrument file not found: {sfz}")
    if not midi.is_file():
        raise FileNotFoundError(f"Input MIDI file not found: {midi}")

    binary = resolve_sfizz_binary(sfizz_bin=sfizz_bin, search_root=search_root)
    wav.parent.mkdir(parents=True, exist_ok=True)

    cmd = build_sfizz_command(
        sfizz_bin=binary,
        sfz_path=sfz,
        midi_path=midi,
        wav_path=wav,
        sample_rate=sample_rate,
        block_size=block_size,
        use_eot=use_eot,
        track=track,
        verbose=verbose,
    )

    logger.info("Rendering MIDI '%s' with SFZ '%s' -> '%s'", midi.name, sfz.name, wav.name)
    logger.debug("sfizz_render command: %s", cmd)

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise SfizzNotFoundError(f"Failed to launch sfizz_render binary '{binary}': {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        stderr_text = (exc.stderr or "") if isinstance(exc.stderr, str) else ""
        logger.error(
            "sfizz_render timed out after %ss | cmd=%s | stderr=%s",
            timeout,
            cmd,
            stderr_text.strip(),
        )
        raise SfizzRenderError(
            f"sfizz_render timed out after {timeout}s while rendering {midi.name}",
            returncode=-1,
            command=cmd,
            stderr=stderr_text,
        ) from exc

    stdout = proc.stdout or ""
    stderr = proc.stderr or ""

    if proc.returncode != 0:
        logger.error(
            "sfizz_render failed (exit code %d) | cmd=%s | stderr=%s",
            proc.returncode,
            cmd,
            stderr.strip() or "<empty>",
        )
        raise SfizzRenderError(
            f"sfizz_render exited with code {proc.returncode} for '{midi.name}'. "
            f"stderr: {stderr.strip() or '<empty>'}",
            returncode=proc.returncode,
            command=cmd,
            stdout=stdout,
            stderr=stderr,
        )

    if not wav.is_file() or wav.stat().st_size == 0:
        logger.error(
            "sfizz_render returned 0 but output WAV is missing or empty: %s | stderr=%s",
            wav,
            stderr.strip() or "<empty>",
        )
        raise SfizzRenderError(
            f"sfizz_render exited 0 but did not produce a non-empty WAV at '{wav}'. "
            f"stderr: {stderr.strip() or '<empty>'}",
            returncode=proc.returncode,
            command=cmd,
            stdout=stdout,
            stderr=stderr,
        )

    return RenderResult(
        wav_path=wav,
        sfz_path=sfz,
        midi_path=midi,
        sample_rate=sample_rate,
        block_size=block_size,
        command=cmd,
        returncode=proc.returncode,
        stdout=stdout,
        stderr=stderr,
    )
