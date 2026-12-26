"""Validate and re-encode chart images without retaining EXIF or upload metadata."""

import base64
from io import BytesIO
from PIL import Image
from db import JournalImage


def save_image(db, row, encoded):
    if encoded is None:
        return
    prefix = "data:image/jpeg;base64,"
    try:
        if not encoded.startswith(prefix):
            raise ValueError
        raw = base64.b64decode(encoded[len(prefix) :], validate=True)
        with Image.open(BytesIO(raw), formats=["JPEG"]) as im:
            if max(im.size) > 1920:
                raise ValueError
            out = BytesIO()
            im.convert("RGB").save(out, "JPEG", quality=92)
    except (OSError, ValueError, Image.DecompressionBombError):
        raise ValueError("Invalid screenshot. Use a JPEG up to 1920 pixels.") from None
    row.data = {**row.data, "has_screenshot": True}
    db.flush()
    db.merge(JournalImage(id=row.id, jpeg=out.getvalue()))
