"""Pure-Python BIFF8 .xls fixture builder (4-sided borders, merged borders, image, chart, cached formula)."""
from io import BytesIO
import struct

from PIL import Image as PillowImage


def _biff_record(rec_id, payload=b''):
    return struct.pack('<HH', rec_id, len(payload)) + payload


def _biff_unicode_8(text):
    raw = text.encode('latin1')
    return struct.pack('<BB', len(raw), 0) + raw


def _biff_unicode_16(text):
    raw = text.encode('latin1')
    return struct.pack('<HB', len(raw), 0) + raw


def _wrap_ole2_workbook(stream_bytes):
    data = stream_bytes.ljust(max(4096, ((len(stream_bytes) + 511) // 512) * 512), b'\x00')
    data_sectors = len(data) // 512

    fat = [0xFFFFFFFD, 0xFFFFFFFE]
    for i in range(data_sectors):
        fat.append(0xFFFFFFFE if i == data_sectors - 1 else 2 + i + 1)
    while len(fat) < 128:
        fat.append(0xFFFFFFFF)
    fat_sector = struct.pack('<128I', *fat[:128])

    def make_dir_entry(name, obj_type, child_id, start_sec, size):
        u_name = (name + '\x00').encode('utf-16-le')
        return struct.pack(
            '<64sHBBIII16sIQQIII',
            u_name.ljust(64, b'\x00'), len(u_name), obj_type, 1,
            0xFFFFFFFF, 0xFFFFFFFF, child_id,
            b'\x00' * 16, 0, 0, 0,
            start_sec, size, 0,
        )

    dir_sector = (
        make_dir_entry('Root Entry', 5, 1, 0xFFFFFFFE, 0)
        + make_dir_entry('Workbook', 2, 0xFFFFFFFF, 2, len(data))
        + b'\x00' * 256
    )

    difat = [0] + [0xFFFFFFFF] * 108
    header = struct.pack(
        '<8s16sHHHHH6sIIIIIIIII',
        b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1',
        b'\x00' * 16,
        0x003E, 0x0003, 0xFFFE, 9, 6, b'\x00' * 6,
        0, 1, 1, 0, 4096, 0xFFFFFFFE, 0, 0xFFFFFFFE, 0,
    ) + struct.pack('<109I', *difat)
    assert len(header) == 512
    return header + fat_sector + dir_sector + data


def build_rich_biff8_xls():
    png_buf = BytesIO()
    PillowImage.new('RGB', (16, 12), 'navy').save(png_buf, format='PNG')
    png_bytes = png_buf.getvalue()

    blip_payload = b'\x11' * 16 + b'\xff' + png_bytes
    blip_rec = struct.pack('<HHI', 0x6E00, 0xF01E, len(blip_payload)) + blip_payload
    bse_body = struct.pack('<BB16sHIIIbbbb', 6, 6, b'\x22' * 16, 0xFF, len(blip_rec), 1, 0, 0, 0, 0, 0) + blip_rec
    bse_rec = struct.pack('<HHI', 0x0062, 0xF007, len(bse_body)) + bse_body
    bstore = struct.pack('<HHI', 0x001F, 0xF001, len(bse_rec)) + bse_rec
    dgg = struct.pack('<HHI', 0x000F, 0xF000, len(bstore)) + bstore

    palette_colors = [(255, 0, 0, 0), (0, 0, 255, 0), (255, 255, 0, 0)] + [(0, 0, 0, 0)] * 53
    palette_payload = struct.pack('<H', len(palette_colors)) + b''.join(struct.pack('<BBBB', *c) for c in palette_colors)

    def xf_record(*, top=0, right=0, bottom=0, left=0, top_col=64, right_col=64, bottom_col=64, left_col=64, fill_col=64, fls=0, style_xf=False):
        grbit = 0x0004 if style_xf else 0x0000
        used = 0x7C if not style_xf else 0x00
        borders_style = (left & 0xF) | ((right & 0xF) << 4) | ((top & 0xF) << 8) | ((bottom & 0xF) << 12)
        borders_col1 = (left_col & 0x7F) | ((right_col & 0x7F) << 7)
        borders_col2 = (top_col & 0x7F) | ((bottom_col & 0x7F) << 7) | ((fls & 0x3F) << 26)
        fill_pair = (fill_col & 0x7F) | (65 << 7)
        return _biff_record(0x00E0, struct.pack(
            '<HHHBBBBHHIH',
            0, 0, grbit, 0x20, 0, 0, used,
            borders_style, borders_col1, borders_col2, fill_pair,
        ))

    def font_record(name='Arial', bold=False):
        return _biff_record(0x0031, struct.pack(
            '<HHHHHBBB',
            200, 1 if bold else 0, 0x7FFF, 700 if bold else 400, 0, 0, 0, 0,
        ) + b'\x00' + _biff_unicode_8(name))

    globals_parts = [
        _biff_record(0x0809, struct.pack('<HHHHII', 0x0600, 0x0005, 0, 0, 0, 0)),
        _biff_record(0x0042, struct.pack('<H', 1200)),
        _biff_record(0x0022, struct.pack('<H', 0)),
        font_record('Arial', False),
        font_record('Arial', True),
        font_record('Arial', False),
        font_record('Arial', False),
        font_record('Arial', False),
    ]
    for _ in range(15):
        globals_parts.append(xf_record(style_xf=True))
    globals_parts.append(xf_record(style_xf=False))
    globals_parts.append(xf_record(top=1, right=2, bottom=6, left=3, top_col=8, right_col=9, bottom_col=8, left_col=9, fill_col=10, fls=1))
    globals_parts.append(xf_record(top=5, left=5, top_col=9, left_col=9))
    globals_parts.append(xf_record(bottom=5, right=5, bottom_col=8, right_col=8))
    globals_parts.append(_biff_record(0x0092, palette_payload))
    globals_parts.append(_biff_record(0x01AE, struct.pack('<HH', 1, 0x0401)))
    globals_parts.append(_biff_record(0x0017, struct.pack('<HHHH', 1, 0, 0, 0)))
    globals_parts.append(_biff_record(0x00EB, dgg))

    prefix = b''.join(globals_parts)
    boundsheet_placeholder = _biff_record(0x0085, struct.pack('<IH', 0, 0) + _biff_unicode_8('Ficha'))
    eof_rec = _biff_record(0x000A)
    sheet_bof_offset = len(prefix) + len(boundsheet_placeholder) + len(eof_rec)
    boundsheet_rec = _biff_record(0x0085, struct.pack('<IH', sheet_bof_offset, 0) + _biff_unicode_8('Ficha'))
    globals_bytes = prefix + boundsheet_rec + eof_rec

    def msodrawing_rec(col1, row1, col2, row2, pib=None):
        anchor_data = struct.pack('<HHHHHHHHH', 0, col1, 0, row1, 0, col2, 0, row2, 0)
        atoms = struct.pack('<HHI', 0x0000, 0xF010, len(anchor_data)) + anchor_data
        if pib is not None:
            opt_data = struct.pack('<HI', 0x0104, pib)
            atoms = struct.pack('<HHI', 0x0013, 0xF00B, len(opt_data)) + opt_data + atoms
        sp_cont = struct.pack('<HHI', 0x000F, 0xF004, len(atoms)) + atoms
        return _biff_record(0x00EC, sp_cont)

    def obj_rec(ot):
        ft_cmo = struct.pack('<HHHHHH', 0x0015, 18, ot, 1, 0x6011, 0) + b'\x00' * 12
        ft_end = struct.pack('<HH', 0x0000, 0)
        return _biff_record(0x005D, ft_cmo + ft_end)

    def ai_area(link_type, ixti, r1, r2, c1, c2):
        rgce = struct.pack('<BHHHHH', 0x3B, ixti, r1, r2, c1, c2)
        return _biff_record(0x1051, struct.pack('<BBHHH', link_type, 2, 0, 0, len(rgce)) + rgce)

    chart_parts = [
        _biff_record(0x0809, struct.pack('<HHHHII', 0x0600, 0x0020, 0, 0, 0, 0)),
        _biff_record(0x1002, struct.pack('<IIII', 0, 0, 4000, 3000)),
        _biff_record(0x1033),
        _biff_record(0x1025, b'\x00' * 32),
        _biff_record(0x1033),
        _biff_record(0x1027, struct.pack('<HHH', 1, 0, 0)),
        _biff_record(0x100D, struct.pack('<H', 0) + _biff_unicode_8('Mediciones')),
        _biff_record(0x1034),
        _biff_record(0x1015, b'\x00' * 20),
        _biff_record(0x1035),
        _biff_record(0x1014, b'\x00' * 20),
        _biff_record(0x1033),
        _biff_record(0x1017, struct.pack('<hhH', 0, 150, 0)),
        _biff_record(0x1034),
        _biff_record(0x1003, struct.pack('<HHHHHH', 1, 1, 2, 2, 1, 0)),
        _biff_record(0x1033),
        _biff_record(0x100D, struct.pack('<H', 0) + _biff_unicode_8('Corriente')),
        ai_area(1, 0, 1, 2, 1, 1),
        ai_area(2, 0, 1, 2, 0, 0),
        _biff_record(0x1034),
        _biff_record(0x1034),
        _biff_record(0x000A),
    ]

    formula_payload = struct.pack('<HHHdHIH', 1, 2, 16, 30.0, 0, 0, 0)

    sheet_parts = [
        _biff_record(0x0809, struct.pack('<HHHHII', 0x0600, 0x0010, 0, 0, 0, 0)),
        _biff_record(0x0200, struct.pack('<IIHHH', 0, 6, 0, 5, 0)),
        _biff_record(0x0204, struct.pack('<HHH', 0, 0, 17) + _biff_unicode_16('ENCABEZADO')),
        _biff_record(0x0201, struct.pack('<HHH', 0, 3, 18)),
        _biff_record(0x0204, struct.pack('<HHH', 1, 0, 16) + _biff_unicode_16('M1')),
        _biff_record(0x0203, struct.pack('<HHHd', 1, 1, 16, 15.0)),
        _biff_record(0x0006, formula_payload),
        _biff_record(0x0204, struct.pack('<HHH', 2, 0, 15) + _biff_unicode_16('M2')),
        _biff_record(0x0203, struct.pack('<HHHd', 2, 1, 15, 25.0)),
        _biff_record(0x0201, struct.pack('<HHH', 2, 3, 16)),
        _biff_record(0x00E5, struct.pack('<HHHHH', 1, 0, 0, 0, 3)),
        msodrawing_rec(4, 1, 6, 5, pib=1),
        obj_rec(0x0008),
        msodrawing_rec(0, 5, 6, 16),
        obj_rec(0x0005),
        *chart_parts,
        _biff_record(0x000A),
    ]
    return _wrap_ole2_workbook(globals_bytes + b''.join(sheet_parts))
