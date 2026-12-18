"""Test input for a private Xvfb display only."""

import ctypes
import os
import re
import sys

if (
    not re.fullmatch(r":\d+", os.environ["DISPLAY"])
    or os.environ.get("PRIVATE_XVFB_FOR_TEST") != os.environ["DISPLAY"]
):
    raise SystemExit("Expected the isolated Xvfb display")
x = ctypes.CDLL("libX11.so.6")
xt = ctypes.CDLL("libXtst.so.6")
x.XOpenDisplay.restype = ctypes.c_void_p
screen = ctypes.c_void_p(x.XOpenDisplay(None))
if not screen:
    raise SystemExit("No display")
syms = {
    "ask": [0xFFE3, 0xFFE1, ord("a")],
    "dismiss": [0xFF1B],
    "type": [ord("x")],
    "reload": [0xFFE3, ord("r")],
    "quit": [0xFFE3, ord("q")],
}
keys = [x.XKeysymToKeycode(screen, sym) for sym in syms[sys.argv[1]]]
if not all(keys):
    raise SystemExit("Missing key")
for key in keys:
    xt.XTestFakeKeyEvent(screen, key, 1, 10)
for key in reversed(keys):
    xt.XTestFakeKeyEvent(screen, key, 0, 10)
x.XSync(screen, 0)
x.XCloseDisplay(screen)
