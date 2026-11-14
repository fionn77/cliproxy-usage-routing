"""The Usage routing cards as one PNG, for the Android Picture widget.

Home Assistant Companion widgets cannot show dashboard cards; the Picture
widget shows an image entity, refreshed hourly or on tap. home_assistant.py
publishes this image as `image.cliproxy_usage_cards`. Times are absolute (no
"in 4.2h") so the picture never claims a freshness it does not have.
"""
from __future__ import annotations

import io
from datetime import datetime

from PIL import Image, ImageDraw, ImageFont

from . import status_page

S = 2                       # pixel density (a 360dp widget gets 720 px)
WIDTH = 360
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
INK, MUTED, LINE = (240, 239, 236), (170, 168, 159), (255, 255, 255, 26)
BG, CARD, TRACK = (28, 28, 28, 255), (34, 34, 33, 255), (44, 44, 42)
BLUE, CLAUDE, CRITICAL = (57, 135, 229), (217, 119, 87), (208, 59, 59)
BEHIND = (217, 67, 67, 255)     # over-pace stripes, as on the Usage routing page


def font(size: float, bold: bool = False):
    return ImageFont.truetype(BOLD if bold else FONT, int(size * S))


def clock(iso: str | None, now: datetime) -> str:
    if not iso:
        return "unknown"
    at = datetime.fromisoformat(iso).astimezone(status_page.LOCAL)
    return f"{at:%H:%M}" if at.date() == now.astimezone(status_page.LOCAL).date() else f"{at:%a %H:%M}"


def stripes(size: tuple[int, int], color) -> Image.Image:
    tile = Image.new("RGBA", size, (0, 0, 0, 0))
    d = ImageDraw.Draw(tile)
    w, h = size
    for x in range(-h, w + h, 6 * S):
        d.line([(x, h), (x + h, 0)], fill=color, width=int(1.5 * S))
    return tile


def meter(img, d, x, y, w, label, left, reset, even, limit, fill, now) -> int:
    """One window: label, value, bar, reset; returns the height used."""
    pct = None if left is None else round(min(100, max(0, left)))
    d.text((x, y + 4 * S), label, font=font(11), fill=MUTED)
    value = "No data" if pct is None else f"{pct}%"
    vf = font(11) if pct is None else font(15, True)
    d.text((x + w, y), value, font=vf, fill=CRITICAL if pct == 0 else INK, anchor="ra")
    top = y + 22 * S
    h = 8 * S
    d.rounded_rectangle([x, top, x + w, top + h], radius=2 * S, fill=TRACK)
    if pct:
        d.rounded_rectangle([x, top, x + w * pct / 100, top + h], radius=2 * S, fill=fill)
        if limit:
            # Reserve: the fill below the limit, which the account cannot use; faded.
            veil = Image.new("RGBA", img.size, (0, 0, 0, 0))
            ImageDraw.Draw(veil).rectangle([x, top, x + w * min(pct, limit) / 100, top + h], fill=(*TRACK, 158))
            img.alpha_composite(veil)
    if pct is not None and even is not None:
        t = round(min(100, max(0, even)))
        if abs(pct - t) >= 2:
            a, b = sorted((pct, t))
            box = (int(x + w * a / 100), top, int(x + w * b / 100), top + h)
            if box[2] > box[0]:
                # Red (over pace) or bar-coloured (under pace, to spare) stripes against the track colour.
                size = (box[2] - box[0], h)
                tile = Image.new("RGBA", size, (*TRACK, 255))
                tile.alpha_composite(stripes(size, BEHIND if pct < t else (*fill, 255)))
                mask = Image.new("L", size, 0)
                ImageDraw.Draw(mask).rounded_rectangle([0, 0, size[0] - 1, h - 1], radius=2 * S, fill=255)
                img.paste(tile, box[:2], mask)   # rounded ends, like the bar
    if limit is not None:
        lx = x + w * limit / 100
        d.rectangle([lx - S, top - 4 * S, lx + S, top + h + 4 * S], fill=CRITICAL)
    d.text((x, top + h + 5 * S), f"resets {clock(reset, now)}", font=font(10), fill=MUTED)
    return 22 * S + h + 5 * S + 14 * S


def render(providers: dict, now: datetime) -> bytes:
    """providers: home_assistant.model() output."""
    pad, gap = 12 * S, 8 * S
    width = WIDTH * S
    # Generous canvas, cropped to the content at the end.
    img = Image.new("RGBA", (width, 1200 * S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    y = pad
    d.text((pad, y), "AI usage", font=font(16, True), fill=INK)
    checked = next((p["checked"] for p in providers.values() if p.get("checked")), None)
    d.text((width - pad, y + 4 * S), f"as of {clock(checked, now)}", font=font(10), fill=MUTED, anchor="ra")
    y += 28 * S
    for name, p in providers.items():
        fill = CLAUDE if name == "claude" else BLUE
        d.text((pad, y), name.capitalize(), font=font(13, True), fill=INK)
        if p["enabled"] and not p["available"]:
            note, color = f"none available · back {clock(p['next_back'], now)}", CRITICAL
        else:
            note, color = (f"→ {p['routing']}" if p["routing"] else ""), MUTED
        d.text((width - pad, y + 2 * S), note, font=font(10.5), fill=color, anchor="ra")
        y += 22 * S
        rows = sorted(p["accounts"].items(), key=lambda kv: kv[1].get("position") or 99)
        for account, a in rows:
            top = y
            inner = pad + 12 * S
            w = width - 2 * inner
            y += 10 * S
            d.text((inner, y), account, font=font(12.5, True), fill=INK)
            state = {"paused": f"Paused · back {clock(a['back_at'], now)}",
                     "used_up": f"Used up · back {clock(a['back_at'], now)}",
                     "off": "Disabled", "cooling": "Cooling down"}.get(a["status"], "")
            if a.get("access", "ok") != "ok":
                state = {"signed_out": "Signed out", "access_ended": "No access"}.get(a["access"], state)
            d.text((width - inner, y + 2 * S), state, font=font(10), fill=CRITICAL if a["status"] in ("paused", "used_up") else MUTED, anchor="ra")
            y += 22 * S
            y += meter(img, d, inner, y, w, "5-hour", a["five_left"], a["five_reset"], a.get("five_even"), a.get("five_limit"), fill, now)
            y += meter(img, d, inner, y, w, "Weekly", a["week_left"], a["week_reset"], a.get("week_even"), a.get("week_limit"), fill, now)
            y += 2 * S
            # Card outline drawn after its height is known, behind the content.
            box = Image.new("RGBA", img.size, (0, 0, 0, 0))
            ImageDraw.Draw(box).rounded_rectangle([pad, top, width - pad, y], radius=10 * S, fill=CARD,
                                                  outline=(70, 70, 66, 255), width=S)
            under = Image.alpha_composite(box, img)
            img, d = under, ImageDraw.Draw(under)
            y += gap
        y += 4 * S
    y += pad - gap
    out = Image.new("RGBA", (width, y), (0, 0, 0, 0))
    ImageDraw.Draw(out).rounded_rectangle([0, 0, width - 1, y - 1], radius=16 * S, fill=BG)
    out.alpha_composite(img.crop((0, 0, width, y)))
    buffer = io.BytesIO()
    out.save(buffer, "PNG", optimize=True)
    return buffer.getvalue()
