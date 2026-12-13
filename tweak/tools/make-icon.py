"""Draws the Settings icon (a red rounded square with a white play triangle)."""
import struct, sys, zlib

def png(size, path):
    r = size * 0.22
    rows = []
    for y in range(size):
        row = bytearray([0])
        for x in range(size):
            cx, cy = x + 0.5, y + 0.5
            # rounded-rect coverage (2x2 supersampling for soft edges)
            cover = 0
            for sx in (0.25, 0.75):
                for sy in (0.25, 0.75):
                    px, py = x + sx, y + sy
                    dx = max(r - px, 0, px - (size - r))
                    dy = max(r - py, 0, py - (size - r))
                    cover += (dx * dx + dy * dy) <= r * r
            a = int(255 * cover / 4)
            # play triangle
            tx0, tx1 = size * 0.38, size * 0.70
            inside = tx0 <= cx <= tx1 and abs(cy - size / 2) <= (tx1 - cx) * 0.62
            rgb = (255, 255, 255) if inside else (204, 24, 30)
            row += bytes([*rgb, a])
        rows.append(bytes(row))
    raw = zlib.compress(b"".join(rows), 9)
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    data = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)) \
        + chunk(b"IDAT", raw) + chunk(b"IEND", b"")
    open(path, "wb").write(data)

out = sys.argv[1]
png(29, f"{out}/ClassicTube.png")
png(58, f"{out}/ClassicTube@2x.png")
