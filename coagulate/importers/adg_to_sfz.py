"""Ableton Live Drum Rack (`.adg`) -> `sfizz`-compatible `.sfz` converter.

Pure Python (stdlib only: `gzip` + `xml.etree.ElementTree`).
Decompresses an Ableton `.adg` Drum Rack preset (or raw uncompressed Ableton XML),
extracts each pad's MIDI note mapping and referenced `.wav` sample path, verifies
that referenced samples exist locally, and writes a clean `.sfz` kit into
`coagulate/sfz_kits/`.

Ableton Live DrumBranch note convention:
  Live stores `<ReceivingNote Value="N" />` inverted as `midi_note = 128 - N`
  (e.g., C1 = MIDI 36 is stored as `ReceivingNote Value="92"`). Value `128` means
  "All Notes". Direct `<KeyRange>` / `<MidiNote>` elements are also supported as
  clean fallbacks.
"""

from __future__ import annotations

import argparse
import gzip
import os
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

AUDIO_SAMPLE_EXTS = {".wav", ".aif", ".aiff", ".flac", ".ogg"}


class AdgImportError(RuntimeError):
    """Base error for Ableton .adg -> .sfz conversion failures."""


class MissingSamplesError(AdgImportError):
    """Raised when one or more samples referenced by an .adg file cannot be found locally."""

    def __init__(self, missing_pads: list["DrumPadMapping"], source_adg: Path) -> None:
        self.missing_pads = missing_pads
        self.source_adg = source_adg
        lines = [
            f"Cannot build SFZ from '{source_adg.name}': {len(missing_pads)} referenced sample(s) "
            "were not found locally (missing or moved):",
        ]
        for pad in missing_pads:
            lines.append(
                f"  - Pad '{pad.pad_name}' (MIDI {pad.midi_note}): expected '{pad.raw_sample_ref}'"
            )
        lines.append(
            "Fix: pass `--sample-root <folder>` pointing to your Ableton User Library / sample folder, "
            "or pass `--allow-missing` to skip missing pads."
        )
        super().__init__("\n".join(lines))


@dataclass
class DrumPadMapping:
    """Single pad mapping extracted from an Ableton DrumBranch."""

    pad_name: str
    midi_note: int
    raw_sample_ref: str
    resolved_sample: Optional[Path] = None
    choke_group: int = 0
    volume_db: Optional[float] = None


@dataclass
class ConversionResult:
    """Output summary from `convert_adg_to_sfz`."""

    source_adg: Path
    output_sfz: Path
    mapped_pads: list[DrumPadMapping] = field(default_factory=list)
    missing_pads: list[DrumPadMapping] = field(default_factory=list)


def default_sfz_kits_dir() -> Path:
    """Return `coagulate/sfz_kits/` relative to this module."""
    return Path(__file__).resolve().parent.parent / "sfz_kits"


def read_adg_xml_root(adg_path: Path) -> ET.Element:
    """Read and parse XML from a gzipped `.adg` file (or plain `.xml` fixture)."""
    if not adg_path.is_file():
        raise FileNotFoundError(f"Ableton .adg file not found: {adg_path}")

    raw_bytes = adg_path.read_bytes()
    if not raw_bytes:
        raise AdgImportError(f"Input file is empty: {adg_path}")

    # Gzip magic header is 0x1f 0x8b
    if raw_bytes[:2] == b"\x1f\x8b":
        try:
            xml_bytes = gzip.decompress(raw_bytes)
        except OSError as exc:
            raise AdgImportError(f"Failed to gzip-decompress '{adg_path.name}': {exc}") from exc
    else:
        xml_bytes = raw_bytes

    try:
        return ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise AdgImportError(f"Invalid XML inside '{adg_path.name}': {exc}") from exc


def _extract_value(elem: Optional[ET.Element]) -> Optional[str]:
    if elem is None:
        return None
    val = elem.attrib.get("Value")
    if val is not None and val.strip() != "":
        return val.strip()
    if elem.text and elem.text.strip():
        return elem.text.strip()
    return None


def _parse_midi_note(branch: ET.Element) -> Optional[int]:
    """Extract standard 0..127 MIDI note from an Ableton DrumBranch element."""
    # 1. Standard Ableton Live DrumBranch: BranchInfo/ReceivingNote (inverted: 128 - note)
    recv_elem = branch.find(".//BranchInfo/ReceivingNote")
    if recv_elem is None:
        recv_elem = branch.find("./ReceivingNote")
    recv_val = _extract_value(recv_elem)
    if recv_val is not None:
        try:
            raw_num = int(float(recv_val))
            # Ableton uses 128 for "All Notes" and (128 - note) for specific notes (1..128 -> 127..0)
            if 1 <= raw_num <= 128:
                midi_note = 128 - raw_num
                if 0 <= midi_note <= 127:
                    return midi_note
        except ValueError:
            pass

    # 2. Fallback: explicit MidiNote attribute/element (non-inverted 0..127)
    direct_note = _extract_value(branch.find(".//MidiNote"))
    if direct_note is not None:
        try:
            note = int(float(direct_note))
            if 0 <= note <= 127:
                return note
        except ValueError:
            pass

    # 3. Fallback: KeyRange/Min (0..127)
    kr_min = _extract_value(branch.find(".//KeyRange/Min"))
    if kr_min is not None:
        try:
            note = int(float(kr_min))
            if 0 <= note <= 127:
                return note
        except ValueError:
            pass

    return None


def _extract_file_ref_candidates(file_ref: ET.Element) -> tuple[str, list[str]]:
    """Extract (display_ref, candidate_paths) from an Ableton `<FileRef>` element.

    Supports Ableton Live 9/10 (`RelativePath/RelativePathElement` + `Name`) and
    Ableton Live 11/12 (`Path`, `RelativePath` string attribute).
    """
    candidates: list[str] = []

    abs_path = _extract_value(file_ref.find("./Path"))
    if abs_path:
        candidates.append(abs_path)

    rel_elem = file_ref.find("./RelativePath")
    name_val = _extract_value(file_ref.find("./Name"))

    if rel_elem is not None:
        rel_str = rel_elem.attrib.get("Value")
        if rel_str and rel_str.strip():
            candidates.append(rel_str.strip())
        else:
            # Older Live format: <RelativePath><RelativePathElement Dir="Samples" />...</RelativePath>
            dirs = [
                el.attrib.get("Dir", "").strip()
                for el in rel_elem.findall("./RelativePathElement")
                if el.attrib.get("Dir", "").strip()
            ]
            if dirs and name_val:
                candidates.append(str(Path(*dirs) / name_val))
            elif dirs:
                candidates.append(str(Path(*dirs)))

    # Legacy Ableton <Data> hex-encoded path is intentionally skipped in favor of Path/RelativePath/Name
    if name_val:
        candidates.append(name_val)

    display_ref = candidates[0] if candidates else "<unknown sample>"
    return display_ref, candidates


def _resolve_sample_path(
    candidates: list[str],
    *,
    adg_dir: Path,
    sample_root: Optional[Path] = None,
) -> Optional[Path]:
    """Attempt to locate a referenced `.wav` sample on the local filesystem."""
    search_bases: list[Path] = [adg_dir]
    if sample_root is not None:
        search_bases.insert(0, sample_root.resolve())

    # Pass 1: Direct absolute or relative path checks
    for raw in candidates:
        cleaned = raw.replace("\\", os.sep).replace("/", os.sep)
        p = Path(cleaned)
        if p.is_absolute() and p.is_file():
            return p.resolve()
        for base in search_bases:
            joined = (base / p).resolve()
            if joined.is_file():
                return joined

    # Pass 2: Fallback search by exact basename inside sample_root (or adg_dir/Samples)
    basenames = {Path(c.replace("\\", "/")).name.lower() for c in candidates if c}
    fallback_roots: list[Path] = []
    if sample_root is not None and sample_root.is_dir():
        fallback_roots.append(sample_root.resolve())
    samples_sibling = adg_dir / "Samples"
    if samples_sibling.is_dir():
        fallback_roots.append(samples_sibling.resolve())

    for root in fallback_roots:
        for dirpath, _, filenames in os.walk(root):
            for fname in filenames:
                if fname.lower() in basenames:
                    return (Path(dirpath) / fname).resolve()

    return None


def parse_adg_drum_rack(
    adg_path: str | os.PathLike[str],
    *,
    sample_root: Optional[str | os.PathLike[str]] = None,
) -> list[DrumPadMapping]:
    """Parse all DrumBranch pad mappings from an Ableton `.adg` Drum Rack file."""
    source = Path(adg_path).resolve()
    root = read_adg_xml_root(source)
    resolved_sample_root = Path(sample_root).resolve() if sample_root else None

    branches = root.findall(".//DrumBranch")
    if not branches:
        raise AdgImportError(
            f"No <DrumBranch> pads found in '{source.name}'. "
            "Make sure the .adg file is an Ableton Drum Rack preset."
        )

    mappings: list[DrumPadMapping] = []
    for idx, branch in enumerate(branches, start=1):
        midi_note = _parse_midi_note(branch)
        if midi_note is None:
            continue

        pad_name = (
            _extract_value(branch.find("./Name"))
            or _extract_value(branch.find("./UserName"))
            or f"Pad {idx}"
        )

        choke_val = _extract_value(branch.find(".//BranchInfo/ChokeGroup"))
        choke_group = 0
        if choke_val is not None:
            try:
                choke_group = max(0, int(float(choke_val)))
            except ValueError:
                choke_group = 0

        file_refs = branch.findall(".//SampleRef/FileRef")
        if not file_refs:
            file_refs = branch.findall(".//FileRef")

        if not file_refs:
            continue

        # Take the first audio sample reference inside this drum pad
        chosen_display = ""
        chosen_candidates: list[str] = []
        for fref in file_refs:
            display_ref, cand_list = _extract_file_ref_candidates(fref)
            if any(Path(c.replace("\\", "/")).suffix.lower() in AUDIO_SAMPLE_EXTS for c in cand_list):
                chosen_display = display_ref
                chosen_candidates = cand_list
                break
        if not chosen_candidates:
            chosen_display, chosen_candidates = _extract_file_ref_candidates(file_refs[0])

        resolved = _resolve_sample_path(
            chosen_candidates,
            adg_dir=source.parent,
            sample_root=resolved_sample_root,
        )

        mappings.append(
            DrumPadMapping(
                pad_name=pad_name,
                midi_note=midi_note,
                raw_sample_ref=chosen_display,
                resolved_sample=resolved,
                choke_group=choke_group,
            )
        )

    if not mappings:
        raise AdgImportError(
            f"Found {len(branches)} DrumBranch element(s) in '{source.name}', "
            "but none contained both a MIDI note mapping and a sample FileRef."
        )

    mappings.sort(key=lambda m: m.midi_note)
    return mappings


def _format_sfz_sample_path(sample_path: Path, sfz_dir: Path) -> str:
    """Format sample path with POSIX forward slashes (relative when on same drive/root)."""
    try:
        rel = os.path.relpath(sample_path, sfz_dir)
        return Path(rel).as_posix()
    except ValueError:
        # Different drive letters on Windows -> fall back to POSIX absolute path
        return sample_path.as_posix()


def render_sfz_text(
    pads: list[DrumPadMapping],
    *,
    sfz_dir: Path,
    source_name: str,
) -> str:
    """Build clean, `sfizz`-compatible SFZ text from resolved DrumPadMappings."""
    lines = [
        "// Generated by Strangelet Coagulate (coagulate/importers/adg_to_sfz.py)",
        f"// Source Ableton Drum Rack: {source_name}",
        "",
        "<global>",
        "loop_mode=one_shot",
        "",
        "<group>",
    ]

    for pad in pads:
        if pad.resolved_sample is None:
            continue
        sample_str = _format_sfz_sample_path(pad.resolved_sample, sfz_dir)
        choke_part = f" group={pad.choke_group} off_by={pad.choke_group}" if pad.choke_group > 0 else ""
        lines.append(f"// {pad.pad_name} (MIDI {pad.midi_note})")
        lines.append(f"<region> key={pad.midi_note}{choke_part} sample={sample_str}")

    lines.append("")
    return "\n".join(lines)


def convert_adg_to_sfz(
    adg_path: str | os.PathLike[str],
    output_sfz: Optional[str | os.PathLike[str]] = None,
    *,
    sample_root: Optional[str | os.PathLike[str]] = None,
    allow_missing: bool = False,
) -> ConversionResult:
    """Convert an Ableton `.adg` Drum Rack into a `sfizz`-compatible `.sfz` file.

    By default, writes `<adg_stem>.sfz` into `coagulate/sfz_kits/`.
    Raises `MissingSamplesError` if any referenced `.wav` file is missing locally
    (unless `allow_missing=True`).
    """
    source = Path(adg_path).resolve()
    if output_sfz is not None:
        out_path = Path(output_sfz).resolve()
    else:
        kits_dir = default_sfz_kits_dir()
        kits_dir.mkdir(parents=True, exist_ok=True)
        out_path = (kits_dir / f"{source.stem}.sfz").resolve()

    all_pads = parse_adg_drum_rack(source, sample_root=sample_root)
    mapped = [p for p in all_pads if p.resolved_sample is not None]
    missing = [p for p in all_pads if p.resolved_sample is None]

    if missing and not allow_missing:
        raise MissingSamplesError(missing, source)

    if not mapped:
        raise MissingSamplesError(all_pads, source)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    sfz_text = render_sfz_text(mapped, sfz_dir=out_path.parent, source_name=source.name)
    out_path.write_text(sfz_text, encoding="utf-8")

    return ConversionResult(
        source_adg=source,
        output_sfz=out_path,
        mapped_pads=mapped,
        missing_pads=missing,
    )


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Convert an Ableton Live Drum Rack (.adg) into a sfizz-compatible .sfz kit."
    )
    parser.add_argument("adg", type=Path, help="Path to Ableton .adg Drum Rack file (or .xml)")
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Output .sfz path (defaults to coagulate/sfz_kits/<name>.sfz)",
    )
    parser.add_argument(
        "--sample-root",
        type=Path,
        default=None,
        help="Optional root directory to search for referenced .wav samples",
    )
    parser.add_argument(
        "--allow-missing",
        action="store_true",
        help="Skip pads whose .wav files are missing instead of failing",
    )
    args = parser.parse_args(argv)

    try:
        result = convert_adg_to_sfz(
            args.adg,
            output_sfz=args.output,
            sample_root=args.sample_root,
            allow_missing=args.allow_missing,
        )
    except MissingSamplesError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"[ERROR] Failed to convert '{args.adg}': {exc}", file=sys.stderr)
        return 1

    print(f"[OK] Wrote SFZ kit: {result.output_sfz}")
    print(f"     Mapped pads: {len(result.mapped_pads)}")
    if result.missing_pads:
        print(f"     Skipped missing pads: {len(result.missing_pads)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
