"""
Set-of-marks: draw numbered boxes on the phone's screenshot, one per element the agent can
act on, numbered with the SAME refs the action prompt uses (#14 on the image = element 14).

Why: many apps label their screens poorly (live on Zepto the search box was "Atta & More",
product cards were unlabelled boxes), so a model reading only the element list is nearly
blind. With the boxes, a vision model can say "box 14 is the search bar" and the agent taps
element 14 — exact, no guessed coordinates.

The screenshot is a downscaled JPEG; element bounds are in screen pixels. The screen size is
taken as the largest element bounds (the root covers the screen), as the policy does.
"""
from __future__ import annotations

import base64
import io
import logging

log = logging.getLogger("agent.marks")

_COLORS = [(230, 25, 75), (0, 130, 200), (60, 180, 75), (245, 130, 48), (145, 30, 180),
           (0, 128, 128), (240, 50, 230), (128, 0, 0), (0, 0, 128), (170, 110, 40)]
MAX_BOXES = 60


def markable(e) -> bool:
    """Worth a box: something the agent could act on or read as a target."""
    if len(getattr(e, "bounds", []) or []) != 4:
        return False
    l, t, r, b = e.bounds
    if r - l < 12 or b - t < 12:
        return False
    return bool(e.clickable or e.editable or e.scrollable or e.text or e.desc)


def annotate(screenshot_b64: str, elements: list) -> str | None:
    """The screenshot with numbered boxes (base64 JPEG), or None if it can't be drawn."""
    if not screenshot_b64 or not elements:
        return None
    try:
        from PIL import Image, ImageDraw, ImageFont
        img = Image.open(io.BytesIO(base64.b64decode(screenshot_b64))).convert("RGB")
    except Exception as e:                       # no Pillow / bad image: just skip marks
        log.info("marks: no image (%s)", e)
        return None
    W = max((e.bounds[2] for e in elements if len(e.bounds or []) == 4), default=0)
    H = max((e.bounds[3] for e in elements if len(e.bounds or []) == 4), default=0)
    if W <= 0 or H <= 0:
        return None
    sx, sy = img.width / W, img.height / H
    full = W * H
    boxes = [e for e in elements if markable(e)
             and (e.bounds[2] - e.bounds[0]) * (e.bounds[3] - e.bounds[1]) < 0.85 * full]
    if not boxes:
        return None
    # Big ones first, so small buttons (drawn last) stay readable on top.
    boxes.sort(key=lambda e: -(e.bounds[2] - e.bounds[0]) * (e.bounds[3] - e.bounds[1]))
    boxes = boxes[-MAX_BOXES:]
    draw = ImageDraw.Draw(img)
    size = max(12, img.width // 40)
    try:
        font = ImageFont.load_default(size=size)
    except TypeError:                            # Pillow < 10.1
        font = ImageFont.load_default()
    for e in boxes:
        c = _COLORS[e.ref % len(_COLORS)]
        l, t, r, b = (e.bounds[0] * sx, e.bounds[1] * sy, e.bounds[2] * sx, e.bounds[3] * sy)
        draw.rectangle([l, t, r, b], outline=c, width=2)
        tag = str(e.ref)
        tw = draw.textlength(tag, font=font) + 6
        draw.rectangle([l, t, l + tw, t + size + 4], fill=c)
        draw.text((l + 3, t + 1), tag, fill=(255, 255, 255), font=font)
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=70)
    return base64.b64encode(out.getvalue()).decode()
