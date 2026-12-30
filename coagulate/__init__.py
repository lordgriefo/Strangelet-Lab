"""Strangelet Coagulate — Lightweight Mode A Lite SFZ de-AI stem renderer.

Mode A Lite depends only on Python stdlib, numpy, soundfile, and the sfizz_render CLI.
Optional Mode B hooks (hardware.py, splitter.py, trigger.py, gold_path.py) are kept
strictly decoupled so coagulate/ can be packaged standalone without PyTorch or CUDA.
"""

__version__ = "0.1.0"
