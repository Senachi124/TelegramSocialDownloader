"""Pure-Python ISO/IEC 18004 QR Code SVG generator (Byte mode, Versions 1-10, EC Level L)."""

# Version table for Error Correction Level L (Versions 1..10):
# (total_data_codewords, ec_codewords_per_block, num_blocks_group1, data_cw_group1, num_blocks_group2, data_cw_group2, alignment_centers)
_VERSIONS_L = (
    None,
    (19, 7, 1, 19, 0, 0, ()),
    (34, 10, 1, 34, 0, 0, (6, 18)),
    (55, 15, 1, 55, 0, 0, (6, 22)),
    (80, 20, 1, 80, 0, 0, (6, 26)),
    (108, 26, 1, 108, 0, 0, (6, 30)),
    (136, 18, 2, 68, 0, 0, (6, 34)),
    (156, 20, 2, 78, 0, 0, (6, 22, 38)),
    (194, 24, 2, 97, 0, 0, (6, 24, 42)),
    (232, 30, 2, 116, 0, 0, (6, 26, 46)),
    (274, 18, 2, 68, 2, 69, (6, 28, 50)),
)

_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_val = 1
for _i in range(255):
    _GF_EXP[_i] = _val
    _GF_LOG[_val] = _i
    _val <<= 1
    if _val & 0x100:
        _val ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a, b):
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator(degree):
    poly = [1]
    for i in range(degree):
        root = _GF_EXP[i]
        nxt = [0] * (len(poly) + 1)
        for j, coeff in enumerate(poly):
            nxt[j] ^= coeff
            nxt[j + 1] ^= _gf_mul(coeff, root)
        poly = nxt
    return poly


def _rs_remainder(data, degree):
    gen = _rs_generator(degree)
    rem = [0] * degree
    for byte in data:
        factor = byte ^ rem[0]
        rem = rem[1:] + [0]
        if factor:
            for i in range(degree):
                rem[i] ^= _gf_mul(gen[i + 1], factor)
    return rem


def _select_version(payload_len):
    for ver in range(1, len(_VERSIONS_L)):
        total_data = _VERSIONS_L[ver][0]
        header_bits = 4 + (8 if ver < 10 else 16)
        if payload_len * 8 + header_bits <= total_data * 8:
            return ver
    raise ValueError('QR payload exceeds supported length')


def _encode_codewords(payload, ver):
    total_data, ec_len, g1_blocks, g1_data, g2_blocks, g2_data, _ = _VERSIONS_L[ver]
    bits = []

    def push_bits(val, count):
        for shift in range(count - 1, -1, -1):
            bits.append((val >> shift) & 1)

    # Byte mode indicator = 0b0100
    push_bits(0b0100, 4)
    push_bits(len(payload), 8 if ver < 10 else 16)
    for b in payload:
        push_bits(b, 8)

    capacity_bits = total_data * 8
    terminator = min(4, capacity_bits - len(bits))
    push_bits(0, terminator)
    while len(bits) % 8:
        bits.append(0)

    data_bytes = [
        sum(bits[idx + b] << (7 - b) for b in range(8))
        for idx in range(0, len(bits), 8)
    ]
    pads = (0xEC, 0x11)
    pad_idx = 0
    while len(data_bytes) < total_data:
        data_bytes.append(pads[pad_idx & 1])
        pad_idx += 1

    data_blocks = []
    ec_blocks = []
    offset = 0
    for _ in range(g1_blocks):
        blk = data_bytes[offset:offset + g1_data]
        offset += g1_data
        data_blocks.append(blk)
        ec_blocks.append(_rs_remainder(blk, ec_len))
    for _ in range(g2_blocks):
        blk = data_bytes[offset:offset + g2_data]
        offset += g2_data
        data_blocks.append(blk)
        ec_blocks.append(_rs_remainder(blk, ec_len))

    interleaved = []
    max_data = max(len(b) for b in data_blocks)
    for col in range(max_data):
        for blk in data_blocks:
            if col < len(blk):
                interleaved.append(blk[col])
    for col in range(ec_len):
        for blk in ec_blocks:
            interleaved.append(blk[col])
    return interleaved


def _format_bits_level_l(mask):
    # EC Level L indicator = 0b01
    data = (0b01 << 3) | mask
    rem = data << 10
    for i in range(4, -1, -1):
        if rem & (1 << (i + 10)):
            rem ^= 0x537 << i
    return ((data << 10) | rem) ^ 0x5412


def _version_bits(ver):
    rem = ver << 12
    for i in range(5, -1, -1):
        if rem & (1 << (i + 12)):
            rem ^= 0x1F25 << i
    return (ver << 12) | rem


def _build_base_matrix(ver):
    size = 17 + 4 * ver
    grid = [[0] * size for _ in range(size)]
    is_func = [[False] * size for _ in range(size)]

    def set_func(r, c, dark):
        grid[r][c] = 1 if dark else 0
        is_func[r][c] = True

    def place_finder(top, left):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if 0 <= r < size and 0 <= c < size:
                    in_outer = 0 <= dr <= 6 and 0 <= dc <= 6 and (dr in (0, 6) or dc in (0, 6))
                    in_inner = 2 <= dr <= 4 and 2 <= dc <= 4
                    set_func(r, c, in_outer or in_inner)

    place_finder(0, 0)
    place_finder(0, size - 7)
    place_finder(size - 7, 0)

    for i in range(8, size - 8):
        set_func(6, i, i % 2 == 0)
        set_func(i, 6, i % 2 == 0)

    centers = _VERSIONS_L[ver][6]
    for ar in centers:
        for ac in centers:
            if (ar == 6 and ac == 6) or (ar == 6 and ac == size - 7) or (ar == size - 7 and ac == 6):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    dist = max(abs(dr), abs(dc))
                    set_func(ar + dr, ac + dc, dist != 1)

    # Reserve format info regions + dark module
    for i in range(9):
        if i != 6:
            is_func[8][i] = True
            is_func[i][8] = True
    for i in range(8):
        is_func[8][size - 1 - i] = True
        is_func[size - 1 - i][8] = True
    set_func(size - 8, 8, True)

    if ver >= 7:
        vbits = _version_bits(ver)
        for i in range(18):
            bit = bool((vbits >> i) & 1)
            r, c = i // 3, size - 11 + (i % 3)
            set_func(r, c, bit)
            set_func(c, r, bit)

    return grid, is_func


def _write_format_bits(grid, mask):
    size = len(grid)
    fbits = _format_bits_level_l(mask)
    for i in range(6):
        grid[8][i] = (fbits >> (14 - i)) & 1
    grid[8][7] = (fbits >> 8) & 1
    grid[8][8] = (fbits >> 7) & 1
    grid[7][8] = (fbits >> 6) & 1
    for i in range(6):
        grid[5 - i][8] = (fbits >> (5 - i)) & 1

    for i in range(7):
        grid[size - 1 - i][8] = (fbits >> (14 - i)) & 1
    for i in range(8):
        grid[8][size - 8 + i] = (fbits >> (7 - i)) & 1


def _mask_bit(mask, r, c):
    if mask == 0:
        return (r + c) % 2 == 0
    if mask == 1:
        return r % 2 == 0
    if mask == 2:
        return c % 3 == 0
    if mask == 3:
        return (r + c) % 3 == 0
    if mask == 4:
        return (r // 2 + c // 3) % 2 == 0
    if mask == 5:
        return (r * c) % 2 + (r * c) % 3 == 0
    if mask == 6:
        return ((r * c) % 2 + (r * c) % 3) % 2 == 0
    return ((r + c) % 2 + (r * c) % 3) % 2 == 0


def _penalty(grid):
    size = len(grid)
    score = 0
    for row in grid:
        run_color, run_len = row[0], 1
        for val in row[1:]:
            if val == run_color:
                run_len += 1
            else:
                if run_len >= 5:
                    score += 3 + (run_len - 5)
                run_color, run_len = val, 1
        if run_len >= 5:
            score += 3 + (run_len - 5)
    for c in range(size):
        run_color, run_len = grid[0][c], 1
        for r in range(1, size):
            val = grid[r][c]
            if val == run_color:
                run_len += 1
            else:
                if run_len >= 5:
                    score += 3 + (run_len - 5)
                run_color, run_len = val, 1
        if run_len >= 5:
            score += 3 + (run_len - 5)
    for r in range(size - 1):
        for c in range(size - 1):
            v = grid[r][c]
            if v == grid[r][c + 1] == grid[r + 1][c] == grid[r + 1][c + 1]:
                score += 3
    dark = sum( sum(row) for row in grid )
    total = size * size
    k = abs(dark * 20 - total * 10) // total
    score += k * 10
    return score


def encode_matrix(text):
    if not isinstance(text, str) or not text:
        raise ValueError('QR text is required')
    payload = text.encode('utf-8')
    ver = _select_version(len(payload))
    codewords = _encode_codewords(payload, ver)
    bitstream = [(cw >> shift) & 1 for cw in codewords for shift in range(7, -1, -1)]

    base_grid, is_func = _build_base_matrix(ver)
    size = len(base_grid)

    bit_idx = 0
    upward = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not is_func[r][c]:
                    base_grid[r][c] = bitstream[bit_idx] if bit_idx < len(bitstream) else 0
                    bit_idx += 1
        upward = not upward
        col -= 2

    best_grid = None
    best_score = None
    for mask in range(8):
        candidate = [row[:] for row in base_grid]
        for r in range(size):
            for c in range(size):
                if not is_func[r][c] and _mask_bit(mask, r, c):
                    candidate[r][c] ^= 1
        _write_format_bits(candidate, mask)
        sc = _penalty(candidate)
        if best_score is None or sc < best_score:
            best_score = sc
            best_grid = candidate
    return best_grid


def render_svg(text, *, quiet_zone=4, pixel_size=240):
    """Render a self-contained inline <svg> QR code compliant with strict CSP."""
    matrix = encode_matrix(text)
    size = len(matrix)
    full = size + quiet_zone * 2
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {full} {full}" '
        f'width="{int(pixel_size)}" height="{int(pixel_size)}" '
        'role="img" aria-label="Bilibili QR sign-in code" shape-rendering="crispEdges">',
        f'<rect width="{full}" height="{full}" fill="#ffffff"/>',
        '<path fill="#0f172a" d="',
    ]
    cmds = []
    for r, row in enumerate(matrix):
        c = 0
        while c < size:
            if row[c]:
                start = c
                while c < size and row[c]:
                    c += 1
                w = c - start
                x, y = start + quiet_zone, r + quiet_zone
                cmds.append(f'M{x} {y}h{w}v1h-{w}z')
            else:
                c += 1
    parts.append(''.join(cmds))
    parts.append('"/></svg>')
    return ''.join(parts)
