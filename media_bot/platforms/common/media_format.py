"""Infer canonical media file extensions from magic bytes and Content-Type."""

MIME_EXTENSIONS = {
    'image/jpeg': 'jpg',
    'image/jpg': 'jpg',
    'image/pjpeg': 'jpg',
    'image/jfif': 'jpg',
    'image/png': 'png',
    'image/webp': 'webp',
    'image/gif': 'gif',
    'image/heic': 'heic',
    'image/heif': 'heif',
    'image/avif': 'avif',
    'video/mp4': 'mp4',
    'video/x-m4v': 'm4v',
    'video/quicktime': 'mov',
    'video/webm': 'webm',
    'video/x-matroska': 'mkv',
}

_AVIF_BRANDS = frozenset({b'avif', b'avis'})
_HEIC_BRANDS = frozenset({b'heic', b'heix', b'hevc', b'hevx', b'heim', b'heis', b'hevm', b'hevs'})
_HEIF_BRANDS = frozenset({b'mif1', b'msf1'})
_MP4_BRANDS = frozenset({
    b'isom', b'iso2', b'iso3', b'iso4', b'iso5', b'iso6',
    b'mp41', b'mp42', b'avc1', b'dash', b'M4V ', b'M4A ',
    b'3gp4', b'3gp5', b'3gp6', b'3g2a', b'f4v ', b'cmfc', b'mp71',
})


def normalize_extension(value):
    """Normalize a candidate extension (strip leading dot, lowercase, jfif -> jpg)."""
    ext = str(value or '').strip().lower().lstrip('.')
    if ext == 'jfif':
        return 'jpg'
    return ext


def canonical_extension(value):
    """Canonical extension used to compare equivalent aliases (e.g., jpeg == jpg)."""
    ext = normalize_extension(value)
    if ext == 'jpeg':
        return 'jpg'
    return ext


def _clean_mime(content_type):
    return str(content_type or '').partition(';')[0].strip().lower()


def sniff_extension(header, *, hint='', content_type=''):
    """Inspect magic bytes from the start of a media file and return its extension or ''."""
    if not header:
        return ''
    data = bytes(header[:128])
    norm_hint = normalize_extension(hint)
    mime = _clean_mime(content_type)

    if data.startswith(b'\xff\xd8\xff'):
        return 'jpg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'png'
    if data.startswith((b'GIF87a', b'GIF89a')):
        return 'gif'
    if len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'webp'
    if len(data) >= 12 and data[4:8] == b'ftyp':
        box_size = int.from_bytes(data[:4], 'big')
        end = min(len(data), box_size) if box_size >= 16 else len(data)
        major = data[8:12]
        compat = {data[i:i + 4] for i in range(16, max(16, end - 3), 4)}
        brands = {major, *compat}
        if major in _AVIF_BRANDS or (major in _HEIF_BRANDS and brands & _AVIF_BRANDS):
            return 'avif'
        if major in _HEIC_BRANDS or (major in _HEIF_BRANDS and brands & _HEIC_BRANDS):
            return 'heic'
        if major in _HEIF_BRANDS:
            return 'heif'
        if major == b'qt  ':
            return 'mov'
        if major in _MP4_BRANDS or (brands & _MP4_BRANDS):
            if norm_hint in ('mp4', 'm4v', 'mov'):
                return norm_hint
            if mime == 'video/quicktime':
                return 'mov'
            if mime == 'video/x-m4v':
                return 'm4v'
            return 'mp4'
    if data.startswith(b'\x1a\x45\xdf\xa3'):
        lower = data[:64].lower()
        if b'webm' in lower:
            return 'webm'
        if b'matroska' in lower:
            return 'mkv'
        if mime == 'video/webm':
            return 'webm'
        if mime == 'video/x-matroska':
            return 'mkv'
        if norm_hint in ('webm', 'mkv'):
            return norm_hint
        return 'mkv'
    return ''


def resolve_extension(url_ext='', content_type='', header=b'', *, allowed=None):
    """Choose the best extension with precedence: magic bytes > Content-Type > URL hint."""
    hint = normalize_extension(url_ext)
    mime = _clean_mime(content_type)
    detected = sniff_extension(header, hint=hint, content_type=mime)

    if detected:
        if hint and canonical_extension(hint) == canonical_extension(detected) and (allowed is None or hint in allowed):
            chosen = hint
        else:
            chosen = detected
    else:
        mime_ext = MIME_EXTENSIONS.get(mime, '')
        if mime_ext:
            if hint and canonical_extension(hint) == canonical_extension(mime_ext) and (allowed is None or hint in allowed):
                chosen = hint
            else:
                chosen = mime_ext
        else:
            chosen = hint

    if allowed is not None and chosen not in allowed:
        return ''
    return chosen
