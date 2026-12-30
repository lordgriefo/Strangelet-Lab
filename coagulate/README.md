# Strangelet Coagulate (Mode A Lite)

Lightweight, standalone-ready SFZ stem renderer and mixer for de-AI'ing tracks using real `.sfz` sample instruments — **zero PyTorch, zero CUDA, zero Demucs required**.

## Requirements (Mode A Lite)
- Python 3.10+
- `pip install -r coagulate/requirements-lite.txt` (`numpy`, `soundfile`)
- [`sfizz_render`](https://sfz.tools/sfizz/) CLI binary on `PATH`, configured via `sfizz_bin` in `coagulate/config.json`, or dropped in `coagulate/bin/sfizz_render.exe`.

## Quick Start
1. Put your `.sfz` kits in `coagulate/sfz_kits/` (`drums.sfz`, `bass.sfz`, `other.sfz`) — or convert an Ableton Drum Rack `.adg` directly:
   ```bash
   python coagulate/importers/adg_to_sfz.py "path/to/MyKit.adg" --sample-root "path/to/Samples" -o coagulate/sfz_kits/drums.sfz
   ```
2. Drop a song folder into `coagulate/input/<SongName>/` containing:
   - `*vocal*.wav` (preserved cleanly at `0:00.000`)
   - `*drums*.mid`, `*bass*.mid`, `*other*.mid`
3. Double-click **`run_coagulate_batch.bat`** (Windows) or run:
   ```bash
   python coagulate/batch_runner.py
   ```
4. Grab your 24-bit WAV mix (`<SongName>_coagulated.wav`), aligned stems (`stems/*.wav`), and `manifest.json` from `coagulate/output/<SongName>/`.
