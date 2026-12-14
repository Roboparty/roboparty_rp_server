# SPDX-License-Identifier: GPL-3.0
"""Pure evdev → /joy axis mapping (no ROS imports, so it stays testable)."""

# joy_node published these signs for the same physical action; keep them.
AXIS_SIGN = {"lx": 1.0, "ly": -1.0, "rx": -1.0, "ry": -1.0}


def normalise(name: str, value: int, ranges: dict) -> float:
    """Map one raw evdev axis value to the -1..1 range /joy expects.

    Sticks are symmetric around their reported centre. Triggers on this pad
    report 0..255 and joy_node published them resting at +1 and bottoming at
    -1, which is what inference expects.
    """
    lo, hi = ranges.get(name, (-32767, 32767))
    if name in ("lt", "rt"):
        if lo >= 0:
            return max(-1.0, min(1.0, 1.0 - 2.0 * (value - lo) / (hi - lo)))
        return max(-1.0, min(1.0, -value / max(abs(hi), abs(lo), 1)))
    centre = (lo + hi) / 2.0
    half = (hi - lo) / 2.0 or 1.0
    return max(-1.0, min(1.0, AXIS_SIGN.get(name, 1.0) * (value - centre) / half))
