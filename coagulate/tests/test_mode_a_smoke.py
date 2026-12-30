"""Mode A Lite smoke test for Strangelet Coagulate (`sfz_renderer.py` + `batch_runner.py`).

Verifies:
  1. `sfz_renderer.py` builds exact `sfizz_render` CLI flags (`--sfz`, `--midi`,
     `--wav`, `--samplerate`, `--blocksize`) and surfaces exact stderr & exit code on failure.
  2. `batch_runner.py` discovers `*vocal*.wav` + `*drums*.mid`, `*bass*.mid`, `*other*.mid`,
     locks stems at 0:00.000, sample-rate aligns everything to 48000 Hz stereo, writes 24-bit
     rendered stems + summed mix, confirms non-silence, and enforces peak guarding (<= -0.3 dBFS).
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
import soundfile as sf

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from coagulate.batch_runner import run_batch
from coagulate.sfz_renderer import SfizzRenderError, build_sfizz_command, render_midi_to_wav


def _minimal_midi_bytes() -> bytes:
    """Return a valid minimal Standard MIDI File (Type 0, 1 note C1 on channel 1)."""
    header = b"MThd" + (6).to_bytes(4, "big") + (0).to_bytes(2, "big") + (1).to_bytes(2, "big") + (480).to_bytes(2, "big")
    events = bytes(
        [
            0x00, 0x90, 0x24, 0x64,  # delta 0: Note On C1 vel 100
            0x83, 0x60, 0x80, 0x24, 0x00,  # delta 480: Note Off C1
            0x00, 0xFF, 0x2F, 0x00,  # End of Track
        ]
    )
    track = b"MTrk" + len(events).to_bytes(4, "big") + events
    return header + track


def _create_mock_sfizz_cli(tmp_dir: Path) -> Path:
    """Create a cross-platform CLI shim matching exact `sfizz_render` flags for deterministic testing."""
    py_script = tmp_dir / "mock_sfizz_render.py"
    py_script.write_text(
        """
import argparse
import sys
from pathlib import Path
import numpy as np
import soundfile as sf

parser = argparse.ArgumentParser(prog="sfizz_render")
parser.add_argument("--sfz", required=True)
parser.add_argument("--midi", required=True)
parser.add_argument("--wav", required=True)
parser.add_argument("-s", "--samplerate", type=int, default=48000)
parser.add_argument("-b", "--blocksize", type=int, default=512)
parser.add_argument("-t", "--track", type=int, default=None)
parser.add_argument("--use-eot", action="store_true")
parser.add_argument("-v", "--verbose", action="store_true")
args = parser.parse_args()

sfz_path = Path(args.sfz)
if "fail_kit" in sfz_path.name:
    print("simulated sfizz parse error: missing opcode", file=sys.stderr)
    sys.exit(42)

sr = args.samplerate
n = int(sr * 1.0)
t = np.arange(n, dtype=np.float64) / float(sr)
name = Path(args.midi).name.lower()
freq = 110.0 if "bass" in name else (220.0 if "drums" in name else 440.0)
# Deliberately loud 0.65 amplitude per stem so the summed mix exceeds 0 dBFS and exercises peak guarding
wave = 0.65 * np.sin(2.0 * np.pi * freq * t)
stereo = np.column_stack((wave, wave * 0.9))
sf.write(args.wav, stereo, sr, subtype="PCM_24")
""".strip()
        + "\n",
        encoding="utf-8",
    )

    if os.name == "nt":
        wrapper = tmp_dir / "sfizz_render_mock.bat"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{py_script}" %*\r\n', encoding="utf-8")
        return wrapper

    wrapper = tmp_dir / "sfizz_render_mock.sh"
    wrapper.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{py_script}" "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    return wrapper


class TestModeALiteSmoke(unittest.TestCase):
    def test_sfizz_cli_flag_format(self) -> None:
        cmd = build_sfizz_command(
            sfizz_bin="sfizz_render",
            sfz_path=Path("drums.sfz"),
            midi_path=Path("song_drums.mid"),
            wav_path=Path("out.wav"),
            sample_rate=48000,
            block_size=512,
            use_eot=True,
        )
        self.assertEqual(
            cmd,
            [
                "sfizz_render",
                "--sfz",
                "drums.sfz",
                "--midi",
                "song_drums.mid",
                "--wav",
                "out.wav",
                "--samplerate",
                "48000",
                "--blocksize",
                "512",
                "--use-eot",
            ],
        )

    def test_sfizz_renderer_reports_exact_exit_code_and_stderr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mock_bin = _create_mock_sfizz_cli(root)
            bad_sfz = root / "fail_kit.sfz"
            bad_sfz.write_text("<region> sample=none.wav\n", encoding="utf-8")
            midi = root / "test_drums.mid"
            midi.write_bytes(_minimal_midi_bytes())
            out_wav = root / "out.wav"

            with self.assertRaises(SfizzRenderError) as ctx:
                render_midi_to_wav(
                    bad_sfz,
                    midi,
                    out_wav,
                    sample_rate=48000,
                    block_size=512,
                    sfizz_bin=str(mock_bin),
                )
            self.assertEqual(ctx.exception.returncode, 42)
            self.assertIn("simulated sfizz parse error", ctx.exception.stderr)

    def test_mode_a_end_to_end_smoke_render_align_and_peak_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mock_bin = _create_mock_sfizz_cli(root)

            # Create kits, input song folder, output dir, and temporary config.json
            kits_dir = root / "sfz_kits"
            kits_dir.mkdir()
            for stem in ("drums", "bass", "other"):
                (kits_dir / f"{stem}.sfz").write_text("<global>\n<region> key=36 sample=hit.wav\n", encoding="utf-8")

            song_dir = root / "input" / "Smoke_Test_Song"
            song_dir.mkdir(parents=True)

            # Create a 44100 Hz mono vocal WAV to verify sample-rate alignment + stereo promotion
            sr_in = 44100
            t_v = np.arange(int(sr_in * 0.8), dtype=np.float64) / float(sr_in)
            vocals_mono = 0.55 * np.sin(2.0 * np.pi * 330.0 * t_v)
            sf.write(str(song_dir / "track_vocals.wav"), vocals_mono, sr_in, subtype="PCM_16")

            for stem in ("drums", "bass", "other"):
                (song_dir / f"track_{stem}.mid").write_bytes(_minimal_midi_bytes())

            out_dir = root / "output"
            cfg_path = root / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "sample_rate": 48000,
                        "block_size": 512,
                        "sfizz_bin": str(mock_bin),
                        "peak_ceiling_db": -0.3,
                        "output_subtype": "PCM_24",
                        "sfz_kits": {
                            "drums": str(kits_dir / "drums.sfz"),
                            "bass": str(kits_dir / "bass.sfz"),
                            "other": str(kits_dir / "other.sfz"),
                        },
                        "gains": {
                            "vocals": 1.0,
                            "drums": 0.9,
                            "bass": 0.85,
                            "other": 0.75,
                        },
                        "paths": {
                            "input_dir": str(root / "input"),
                            "output_dir": str(out_dir),
                            "sfz_kits_dir": str(kits_dir),
                        },
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

            summaries = run_batch(
                config_path=cfg_path,
                input_dir=root / "input",
                output_dir=out_dir,
                strict=True,
            )
            self.assertEqual(len(summaries), 1)
            summary = summaries[0]

            # 1. Verify master mix exists, is 24-bit stereo @ 48000 Hz, non-silent, and peak-guarded
            self.assertTrue(summary.mix_path.is_file())
            info = sf.info(str(summary.mix_path))
            self.assertEqual(info.samplerate, 48000)
            self.assertEqual(info.channels, 2)
            self.assertEqual(info.subtype, "PCM_24")

            mix_data, mix_sr = sf.read(str(summary.mix_path), dtype="float64")
            self.assertEqual(mix_sr, 48000)
            rms = float(np.sqrt(np.mean(mix_data ** 2)))
            peak = float(np.max(np.abs(mix_data)))
            self.assertGreater(rms, 0.05, "Rendered master mix should be non-silent")
            self.assertLessEqual(peak, 10 ** (-0.29 / 20.0), "Peak guard must enforce <= -0.3 dBFS ceiling")
            self.assertGreater(summary.peak_before_guard_db, 0.0, "Hot summed mix should trigger peak guard")
            self.assertLess(summary.guard_gain_db, 0.0, "Guard gain reduction should be negative dB")

            # 2. Verify all 4 aligned stems exist, match sample rate & frame length, and are non-silent
            for stem in ("vocals", "drums", "bass", "other"):
                stem_wav = summary.output_dir / "stems" / f"{stem}.wav"
                self.assertTrue(stem_wav.is_file(), f"Missing stem WAV: {stem_wav}")
                s_info = sf.info(str(stem_wav))
                self.assertEqual(s_info.samplerate, 48000)
                self.assertEqual(s_info.channels, 2)
                self.assertEqual(s_info.subtype, "PCM_24")
                s_data, _ = sf.read(str(stem_wav), dtype="float64")
                self.assertEqual(s_data.shape[0], mix_data.shape[0], f"Stem '{stem}' must align in length with mix")
                self.assertGreater(float(np.max(np.abs(s_data))), 0.05, f"Stem '{stem}' must be non-silent")

            # 3. Verify manifest.json written cleanly
            manifest_path = summary.output_dir / "manifest.json"
            self.assertTrue(manifest_path.is_file())
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["sample_rate"], 48000)
            self.assertEqual(set(manifest["stems"].keys()), {"vocals", "drums", "bass", "other"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
