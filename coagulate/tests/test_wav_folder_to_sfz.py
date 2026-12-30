"""Unit tests for WAV folder -> `.sfz` kit builder (`wav_folder_to_sfz.py`)."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from coagulate.importers.wav_folder_to_sfz import (
    EmptyWavFolderError,
    build_sfz_from_wav_folder,
    main as wav_folder_cli_main,
)


def _touch_wav(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")


class TestWavFolderToSfz(unittest.TestCase):
    def test_tagged_filenames_map_notes_velocity_round_robin_and_hihat_choke(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kit_dir = root / "samples" / "Porch_Kit"
            kit_dir.mkdir(parents=True)

            # Explicit GM number + velocity layers (v1/v2) + round-robin (rr1/rr2)
            _touch_wav(kit_dir / "36_kick_v1_rr1.wav")
            _touch_wav(kit_dir / "36_kick_v1_rr2.wav")
            _touch_wav(kit_dir / "36_kick_v2.wav")
            # Drum name + explicit MIDI velocity thresholds (vel64 / vel127)
            _touch_wav(kit_dir / "snare_vel64.wav")
            _touch_wav(kit_dir / "snare_vel127.wav")
            # Hi-hat names + seq round-robin -> should receive group=10 off_by=10
            _touch_wav(kit_dir / "closed_hat_seq1.wav")
            _touch_wav(kit_dir / "closed_hat_seq2.wav")
            _touch_wav(kit_dir / "open_hat.wav")
            # Musical pitch name (C4 -> MIDI 60)
            _touch_wav(kit_dir / "synth_stab_C4.wav")

            out_sfz = root / "sfz_kits" / "Porch_Kit.sfz"
            res = build_sfz_from_wav_folder(kit_dir, output_sfz=out_sfz)

            self.assertTrue(out_sfz.is_file())
            self.assertTrue(res.drum_mode_detected)
            self.assertEqual(len(res.regions), 9)

            sfz_text = out_sfz.read_text(encoding="utf-8")
            self.assertIn("<global>", sfz_text)
            self.assertIn("loop_mode=one_shot", sfz_text)

            # Kick velocity layers (0..63 & 64..127) + round-robin on v1 + relative paths
            self.assertIn(
                "<region> key=36 lovel=0 hivel=63 seq_length=2 seq_position=1 sample=../samples/Porch_Kit/36_kick_v1_rr1.wav",
                sfz_text,
            )
            self.assertIn(
                "<region> key=36 lovel=0 hivel=63 seq_length=2 seq_position=2 sample=../samples/Porch_Kit/36_kick_v1_rr2.wav",
                sfz_text,
            )
            self.assertIn(
                "<region> key=36 lovel=64 hivel=127 sample=../samples/Porch_Kit/36_kick_v2.wav",
                sfz_text,
            )

            # Snare explicit MIDI velocity bands (0..64 and 65..127)
            self.assertIn(
                "<region> key=38 lovel=0 hivel=64 sample=../samples/Porch_Kit/snare_vel64.wav",
                sfz_text,
            )
            self.assertIn(
                "<region> key=38 lovel=65 hivel=127 sample=../samples/Porch_Kit/snare_vel127.wav",
                sfz_text,
            )

            # Closed & open hi-hats receive choke defaults (group=10 off_by=10) + seq round-robin
            self.assertIn(
                "<region> key=42 lovel=0 hivel=127 seq_length=2 seq_position=1 group=10 off_by=10 sample=../samples/Porch_Kit/closed_hat_seq1.wav",
                sfz_text,
            )
            self.assertIn(
                "<region> key=42 lovel=0 hivel=127 seq_length=2 seq_position=2 group=10 off_by=10 sample=../samples/Porch_Kit/closed_hat_seq2.wav",
                sfz_text,
            )
            self.assertIn(
                "<region> key=46 lovel=0 hivel=127 group=10 off_by=10 sample=../samples/Porch_Kit/open_hat.wav",
                sfz_text,
            )

            # Pitch name C4 -> MIDI 60
            self.assertIn(
                "<region> key=60 lovel=0 hivel=127 sample=../samples/Porch_Kit/synth_stab_C4.wav",
                sfz_text,
            )

    def test_untagged_fallback_single_key60_and_multi_sequential_gm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. Single untagged WAV defaults to key=60
            single_dir = root / "one_shot"
            _touch_wav(single_dir / "mystery_hit.wav")
            single_sfz = root / "sfz_kits" / "one_shot.sfz"
            res_single = build_sfz_from_wav_folder(single_dir, output_sfz=single_sfz)
            self.assertEqual(len(res_single.regions), 1)
            self.assertEqual(res_single.regions[0].midi_note, 60)
            self.assertIn(
                "<region> key=60 lovel=0 hivel=127 sample=../one_shot/mystery_hit.wav",
                single_sfz.read_text(encoding="utf-8"),
            )

            # 2. Multiple untagged WAV slices fall back to sequential GM drum slots (36, 38, 42, 46)
            multi_dir = root / "slices"
            _touch_wav(multi_dir / "slice_a.wav")
            _touch_wav(multi_dir / "slice_b.wav")
            _touch_wav(multi_dir / "slice_c.wav")
            _touch_wav(multi_dir / "slice_d.wav")
            multi_sfz = root / "sfz_kits" / "slices.sfz"
            res_multi = build_sfz_from_wav_folder(multi_dir, output_sfz=multi_sfz)

            keys = [r.midi_note for r in res_multi.regions]
            self.assertEqual(keys, [36, 38, 42, 46])
            multi_text = multi_sfz.read_text(encoding="utf-8")
            self.assertIn("key=42 lovel=0 hivel=127 group=10 off_by=10", multi_text)
            self.assertIn("key=46 lovel=0 hivel=127 group=10 off_by=10", multi_text)

    def test_empty_and_missing_folder_error_handling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            empty_dir = root / "empty_kit"
            empty_dir.mkdir()
            (empty_dir / "readme.txt").write_text("not a wav", encoding="utf-8")
            out_sfz = root / "sfz_kits" / "empty.sfz"

            with self.assertRaises(EmptyWavFolderError) as ctx:
                build_sfz_from_wav_folder(empty_dir, output_sfz=out_sfz)
            self.assertIn("No .wav files found", str(ctx.exception))
            self.assertFalse(out_sfz.exists())

            # CLI returns exit code 2 on empty folder or missing folder
            self.assertEqual(wav_folder_cli_main([str(empty_dir), "-o", str(out_sfz)]), 2)
            self.assertEqual(wav_folder_cli_main([str(root / "does_not_exist"), "-o", str(out_sfz)]), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
