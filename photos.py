"""
Photo processing for uploads: every stored photo is decoded and saved again, so it

- has no metadata: EXIF (GPS, camera, time), XMP and comments are dropped; only the ICC colour profile
  is kept, since it identifies nothing;
- is the right way up: the EXIF orientation is applied to the pixels before the tag is dropped;
- is a JPEG a browser can show: HEIC (iPhone) becomes JPEG, via pillow-heif;
- is at most MAX_SIDE pixels on its longest side (the phone already resizes; this catches uploads it
  couldn't, e.g. a HEIC picked on a desktop browser);
- is a real image: something that only starts like one (the magic-byte check) is refused here.

PNG stays PNG and GIF stays GIF (a GIF may be animated), both with their metadata dropped.
Imports core only (never server).
"""
import hashlib
import re
import os
import warnings

import pillow_heif
from PIL import Image, ImageOps, UnidentifiedImageError

from core import ApiError

pillow_heif.register_heif_opener()

MAX_SIDE = 2048
JPEG_QUALITY = 88
MAX_PIXELS = 50_000_000  # a 12 MP phone photo is 12M; anything past this is refused, not decoded
Image.MAX_IMAGE_PIXELS = MAX_PIXELS

# extension we receive -> (Pillow format to save, extension stored, content type served)
OUTPUT = {
    '.jpg': ('JPEG', '.jpg', 'image/jpeg'),
    '.jpeg': ('JPEG', '.jpg', 'image/jpeg'),
    '.heic': ('JPEG', '.jpg', 'image/jpeg'),
    '.webp': ('JPEG', '.jpg', 'image/jpeg'),
    '.png': ('PNG', '.png', 'image/png'),
    '.gif': ('GIF', '.gif', 'image/gif'),
}


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def _flatten(img):
    """RGB for JPEG: transparent areas become white (a phone photo has none; a WEBP/PNG might)."""
    if img.mode in ('RGBA', 'LA') or (img.mode == 'P' and 'transparency' in img.info):
        rgba = img.convert('RGBA')
        out = Image.new('RGB', rgba.size, (255, 255, 255))
        out.paste(rgba, mask=rgba.getchannel('A'))
        return out
    return img.convert('RGB')


def process_image(src_path, ext, dest_path):
    """Writes the cleaned copy of the image at src_path to dest_path. Returns
    {ext, content_type, width, height, sha256, size}; ext is what the stored file should end in."""
    fmt, out_ext, content_type = OUTPUT[ext]
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(src_path) as img:
                img.load()
                if img.width * img.height > MAX_PIXELS:
                    raise ApiError(400, 'This photo is too large to process.')
                if fmt == 'GIF':
                    frames = getattr(img, 'n_frames', 1)
                    out = img.copy() if frames == 1 else None
                    if out is None:  # animated: keep the frames, drop the comments/extensions
                        img.save(dest_path, 'GIF', save_all=True, comment=b'')
                        width, height = img.size
                    else:
                        out.info = {k: v for k, v in img.info.items() if k in ('transparency', 'duration', 'loop')}
                        out.save(dest_path, 'GIF')
                        width, height = out.size
                else:
                    icc = img.info.get('icc_profile')
                    out = ImageOps.exif_transpose(img)  # orientation into the pixels
                    out = _flatten(out) if fmt == 'JPEG' else out.convert('RGBA' if 'A' in out.getbands() else 'RGB')
                    if max(out.size) > MAX_SIDE:
                        out.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
                    out.info = {}  # nothing carried over: no EXIF, XMP, comments, text chunks
                    options = {'icc_profile': icc} if icc else {}
                    if fmt == 'JPEG':
                        out.save(dest_path, 'JPEG', quality=JPEG_QUALITY, optimize=True, progressive=True, **options)
                    else:
                        out.save(dest_path, 'PNG', optimize=True, **options)
                    width, height = out.size
    except ApiError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ApiError(400, 'This photo is too large to process.')
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError):
        # A truncated or fake image. SyntaxError is what some Pillow decoders raise on garbage.
        if os.path.exists(dest_path):
            os.remove(dest_path)
        raise ApiError(400, "This photo couldn't be read. It may be damaged; take it again.")
    return {'ext': out_ext, 'content_type': content_type, 'width': width, 'height': height,
            'sha256': sha256_file(dest_path), 'size': os.path.getsize(dest_path)}


def download_name(gen, slot, date, ext):
    """A readable name for a slot photo, given only when it's downloaded (files on disk keep their random
    names): 'Generac-Guardian22kW-SN3012345678-gen_nameplate-2026-11-29.jpg'. Unknown parts read 'unknown'."""
    def part(value):
        cleaned = re.sub(r'[^A-Za-z0-9._-]+', '', (value or '').replace(' ', ''))
        return cleaned[:40] or 'unknown'
    return f"{part(gen['make'])}-{part(gen['model'])}-SN{part(gen['serial'])}-{slot}-{part(date)}{ext or '.jpg'}"
