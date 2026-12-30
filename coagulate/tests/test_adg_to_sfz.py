"""Unit tests for Ableton `.adg` Drum Rack -> `.sfz` importer (`adg_to_sfz.py`)."""

from __future__ import annotations

import gzip
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from coagulate.importers.adg_to_sfz import (
    MissingSamplesError,
    convert_adg_to_sfz,
    main as adg_cli_main,
)


def _sample_drum_rack_xml(kick_abs: Path, snare_name: str, hat_rel: str) -> str:
    """Build a realistic Ableton Live Drum Rack XML covering Live 9/10 & 11/12 FileRef styles."""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<Ableton MajorVersion="5" MinorVersion="11.0_433">
  <GroupDevicePreset>
    <Device>
      <DrumGroupDevice>
        <Branches>
          <!-- Pad 1: Kick on MIDI 36 (Ableton inverted ReceivingNote = 128 - 36 = 92) -->
          <DrumBranch>
            <Name Value="Porch Kick" />
            <BranchInfo>
              <ReceivingNote Value="92" />
              <ChokeGroup Value="0" />
            </BranchInfo>
            <DeviceChain>
              <Devices>
                <OriginalSimpler>
                  <Player>
                    <MultiSampleMap>
                      <SampleParts>
                        <MultiSamplePart>
                          <SampleRef>
                            <FileRef>
                              <Path Value="{kick_abs.as_posix()}" />
                              <Name Value="{kick_abs.name}" />
                            </FileRef>
                          </SampleRef>
                        </MultiSamplePart>
                      </SampleParts>
                    </MultiSampleMap>
                  </Player>
                </OriginalSimpler>
              </Devices>
            </DeviceChain>
          </DrumBranch>

          <!-- Pad 2: Snare on MIDI 38 (ReceivingNote = 128 - 38 = 90), Live 9/10 RelativePathElement format -->
          <DrumBranch>
            <Name Value="Dusty Snare" />
            <BranchInfo>
              <ReceivingNote Value="90" />
              <ChokeGroup Value="0" />
            </BranchInfo>
            <DeviceChain>
              <Devices>
                <OriginalSimpler>
                  <SampleRef>
                    <FileRef>
                      <RelativePath>
                        <RelativePathElement Dir="Samples" />
                        <RelativePathElement Dir="Drums" />
                      </RelativePath>
                      <Name Value="{snare_name}" />
                    </FileRef>
                  </SampleRef>
                </OriginalSimpler>
              </Devices>
            </DeviceChain>
          </DrumBranch>

          <!-- Pad 3: Closed Hat on MIDI 42 (ReceivingNote = 128 - 42 = 86) with ChokeGroup 1 -->
          <DrumBranch>
            <Name Value="Tape Hat" />
            <BranchInfo>
              <ReceivingNote Value="86" />
              <ChokeGroup Value="1" />
            </BranchInfo>
            <DeviceChain>
              <Devices>
                <OriginalSimpler>
                  <SampleRef>
                    <FileRef>
                      <RelativePath Value="{hat_rel}" />
                      <Name Value="hat_closed.wav" />
                    </FileRef>
                  </SampleRef>
                </OriginalSimpler>
              </Devices>
            </DeviceChain>
          </DrumBranch>
        </Branches>
      </DrumGroupDevice>
    </Device>
  </GroupDevicePreset>
</Ableton>
"""


class TestAdgToSfz(unittest.TestCase):
    def test_gzipped_adg_converts_to_valid_sfz_regions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            samples_dir = root / "Samples" / "Drums"
            samples_dir.mkdir(parents=True)

            kick_wav = samples_dir / "kick_01.wav"
            snare_wav = samples_dir / "snare_01.wav"
            hat_wav = samples_dir / "hat_closed.wav"
            for wav in (kick_wav, snare_wav, hat_wav):
                wav.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")

            xml_str = _sample_drum_rack_xml(
                kick_abs=kick_wav,
                snare_name=snare_wav.name,
                hat_rel="Samples/Drums/hat_closed.wav",
            )
            adg_path = root / "Strangelet_Kit.adg"
            adg_path.write_bytes(gzip.compress(xml_str.encode("utf-8")))

            out_sfz = root / "sfz_kits" / "Strangelet_Kit.sfz"
            res = convert_adg_to_sfz(adg_path, output_sfz=out_sfz)

            self.assertTrue(out_sfz.is_file())
            self.assertEqual(len(res.mapped_pads), 3)
            self.assertEqual(len(res.missing_pads), 0)

            sfz_text = out_sfz.read_text(encoding="utf-8")
            self.assertIn("<global>", sfz_text)
            self.assertIn("loop_mode=one_shot", sfz_text)
            self.assertIn("<region> key=36 sample=../Samples/Drums/kick_01.wav", sfz_text)
            self.assertIn("<region> key=38 sample=../Samples/Drums/snare_01.wav", sfz_text)
            self.assertIn("<region> key=42 group=1 off_by=1 sample=../Samples/Drums/hat_closed.wav", sfz_text)

    def test_missing_sample_fails_gracefully_with_clear_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            samples_dir = root / "Samples" / "Drums"
            samples_dir.mkdir(parents=True)

            # Only create kick; snare & hat are deliberately missing/moved
            kick_wav = samples_dir / "kick_01.wav"
            kick_wav.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")

            xml_str = _sample_drum_rack_xml(
                kick_abs=kick_wav,
                snare_name="missing_snare.wav",
                hat_rel="Samples/Drums/moved_hat.wav",
            )
            adg_path = root / "Broken_Kit.adg"
            adg_path.write_bytes(gzip.compress(xml_str.encode("utf-8")))
            out_sfz = root / "sfz_kits" / "Broken_Kit.sfz"

            with self.assertRaises(MissingSamplesError) as ctx:
                convert_adg_to_sfz(adg_path, output_sfz=out_sfz)

            msg = str(ctx.exception)
            self.assertIn("Dusty Snare", msg)
            self.assertIn("MIDI 38", msg)
            self.assertIn("Tape Hat", msg)
            self.assertIn("MIDI 42", msg)
            self.assertFalse(out_sfz.exists(), "Should not write partial SFZ when samples are missing")

            # CLI should return exit code 2 (graceful missing-samples error)
            exit_code = adg_cli_main([str(adg_path), "-o", str(out_sfz)])
            self.assertEqual(exit_code, 2)

            # With --allow-missing, should succeed and map the 1 available pad
            exit_ok = adg_cli_main([str(adg_path), "-o", str(out_sfz), "--allow-missing"])
            self.assertEqual(exit_ok, 0)
            sfz_text = out_sfz.read_text(encoding="utf-8")
            self.assertIn("<region> key=36 sample=../Samples/Drums/kick_01.wav", sfz_text)
            self.assertNotIn("key=38", sfz_text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
