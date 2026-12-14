"""Inspect a device file without changing the project until a sheet is chosen."""

import csv
from io import BytesIO, StringIO
from pathlib import Path
import re
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile, ZIP_DEFLATED

from django.conf import settings
from django.core.exceptions import ValidationError
from openpyxl import Workbook
from openpyxl.utils.exceptions import IllegalCharacterError

MAX_CSV_CELLS = 500_000
_XML_PREFIX = r'(?:[A-Za-z_][\w.-]*:)?'
_CELL_XML = re.compile(r'<(?P<tag>' + _XML_PREFIX + r'c)\b(?P<attrs>[^>]*?)(?:\s*/>|>(?P<body>.*?)</(?P=tag)\s*>)', re.S)
_FORMULA_XML = re.compile(r'<(?P<tag>' + _XML_PREFIX + r'f)\b[^>]*?(?:\s*/>|>.*?</(?P=tag)\s*>)', re.S)
_VALUE_XML = re.compile(r'<(?P<tag>' + _XML_PREFIX + r'v)\b[^>]*?(?:\s*/>|>(?P<body>.*?)</(?P=tag)\s*>)', re.S)
_TYPE_ATTR = re.compile(r'\s+t\s*=\s*([\'"])(.*?)\1')


def _strip_sheet_formulas(payload):
    if b'<f' not in payload and b':f' not in payload:
        return payload
    try:
        xml = payload.decode('utf-8-sig')
    except UnicodeDecodeError:
        return payload

    def replace_cell(match):
        body = match['body']
        if not body or not _FORMULA_XML.search(body):
            return match[0]
        prefix = match['tag'][:-1]
        attrs = match['attrs']
        t_match = _TYPE_ATTR.search(attrs)
        cell_type = t_match.group(2) if t_match else None
        cleaned_body = _FORMULA_XML.sub('', body)
        v_match = _VALUE_XML.search(cleaned_body)
        v_body = v_match.group('body') if v_match else None

        if v_match is None or v_body is None or v_body == '':
            if v_match is not None:
                cleaned_body = cleaned_body[:v_match.start()] + cleaned_body[v_match.end():]
            attrs = _TYPE_ATTR.sub('', attrs)
        elif cell_type == 'str':
            attrs = _TYPE_ATTR.sub(' t="inlineStr"', attrs)
            inline = f'<{prefix}is><{prefix}t xml:space="preserve">{v_body}</{prefix}t></{prefix}is>'
            cleaned_body = cleaned_body[:v_match.start()] + inline + cleaned_body[v_match.end():]

        if not cleaned_body:
            return f'<{match["tag"]}{attrs}/>'
        return f'<{match["tag"]}{attrs}>{cleaned_body}</{match["tag"]}>'

    updated = _CELL_XML.sub(replace_cell, xml)
    return updated.encode('utf-8')


def flatten_xlsx_formulas(content):
    """Strip formula tags while retaining Excel's cached static values and all styles/drawings."""
    raw = bytes(content)
    try:
        with ZipFile(BytesIO(raw)) as archive:
            names = archive.namelist()
            parts = {name: archive.read(name) for name in names}
    except (BadZipFile, KeyError, OSError):
        return raw

    changed = False
    for name in list(names):
        lower = name.lower()
        if lower.startswith('xl/worksheets/') and lower.endswith('.xml'):
            stripped = _strip_sheet_formulas(parts[name])
            if stripped != parts[name]:
                parts[name] = stripped
                changed = True

    by_lower = {name.lower(): name for name in names}
    calc_chain = by_lower.get('xl/calcchain.xml')
    if calc_chain:
        parts.pop(calc_chain, None)
        names = [n for n in names if n != calc_chain]
        changed = True
        rels_path = by_lower.get('xl/_rels/workbook.xml.rels')
        if rels_path:
            try:
                rels_root = ET.fromstring(parts[rels_path])
                for rel in list(rels_root):
                    if (rel.get('Type') or '').lower().endswith('/calcchain') or 'calcchain.xml' in (rel.get('Target') or '').lower():
                        rels_root.remove(rel)
                parts[rels_path] = ET.tostring(rels_root, encoding='utf-8', xml_declaration=True)
            except ET.ParseError:
                pass
        ct_path = by_lower.get('[content_types].xml')
        if ct_path:
            try:
                ct_root = ET.fromstring(parts[ct_path])
                for item in list(ct_root):
                    if (item.get('PartName') or '').lower() == '/xl/calcchain.xml':
                        ct_root.remove(item)
                parts[ct_path] = ET.tostring(ct_root, encoding='utf-8', xml_declaration=True)
            except ET.ParseError:
                pass

    if not changed:
        return raw
    output = BytesIO()
    with ZipFile(output, 'w', compression=ZIP_DEFLATED) as out_zip:
        for name in names:
            out_zip.writestr(name, parts[name])
    return output.getvalue()


def csv_workbook(upload):
    if not 0 < upload.size <= settings.PLAN_UPLOAD_MAX_BYTES:
        raise ValidationError('El CSV debe tener contenido y pesar como máximo 20 MB.')
    payload = upload.read()
    try:
        text = payload.decode('utf-16' if payload.startswith((b'\xff\xfe', b'\xfe\xff')) else 'utf-8-sig')
    except UnicodeDecodeError:
        try:
            text = payload.decode('cp1252')
        except UnicodeDecodeError as exc:
            raise ValidationError('Guarde el CSV con codificación UTF-8 y vuelva a importarlo.') from exc
    if not text.strip() or '\x00' in text:
        raise ValidationError('El archivo no es un CSV de texto válido.')
    try:
        delimiter = csv.Sniffer().sniff(text[:8192], delimiters=',;\t').delimiter
    except csv.Error:
        delimiter = ';' if ';' in text.splitlines()[0] and ',' not in text.splitlines()[0] else ','

    name = re.sub(r'[\\/*?:\[\]]', ' ', Path(upload.name).stem).strip(" '")[:31] or 'Datos'
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = name
    rows = 0
    cells = 0
    try:
        for values in csv.reader(StringIO(text, newline=''), delimiter=delimiter, strict=True):
            rows += 1
            cells += max(1, len(values))
            if rows > 1_048_576 or len(values) > 16_384 or cells > MAX_CSV_CELLS:
                raise ValidationError('El CSV supera el límite de 500.000 celdas.')
            if any(len(value) > 32767 for value in values):
                raise ValidationError('Una celda del CSV tiene más de 32.767 caracteres.')
            for column, value in enumerate(values, 1):
                if not value:
                    continue
                cell = sheet.cell(rows, column, value)
                # CSV has no types. Preserve IDs with leading zeroes and treat
                # text that begins with an equals sign as text in the workbook.
                cell.data_type = 's'
        if not rows:
            raise ValidationError('El CSV está vacío.')
    except (csv.Error, ValueError, IllegalCharacterError) as exc:
        raise ValidationError('No se pudo leer el CSV. Revise sus separadores y comillas.') from exc
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def inspect_button_file(upload, selected=None, *, preview=False, allow_default=False, flatten_formulas=True, return_sheets=False):
    from .views import validate_excel
    from .workbook_service import load_document, sanitize_col_level

    suffix = Path(upload.name).suffix.lower()
    if suffix == '.csv':
        content = csv_workbook(upload)
    elif suffix == '.xls':
        from .xls_converter import xls_to_xlsx
        content = xls_to_xlsx(upload)
    else:
        validate_excel(upload)
        content = sanitize_col_level(upload.read())
        if flatten_formulas:
            content = flatten_xlsx_formulas(content)
    workbook = load_document(content, read_only=True, data_only=True)
    try:
        sheets = [sheet.title for sheet in workbook.worksheets if sheet.sheet_state == 'visible']
        if not sheets:
            raise ValidationError('El archivo debe tener al menos una hoja visible con celdas.')
        if selected and selected not in sheets:
            raise ValidationError('La hoja elegida no está disponible en ese archivo.')
        if not preview:
            if not selected and len(sheets) != 1 and not allow_default:
                raise ValidationError('Elija la hoja que quiere incorporar al proyecto.')
            chosen = selected or sheets[0]
            return (content, chosen, sheets) if return_sheets else (content, chosen)
        selected = selected or sheets[0]
        rows = [
            [str(value)[:120] if value is not None else '' for value in row]
            for row in workbook[selected].iter_rows(max_row=20, max_col=8, values_only=True)
        ]
        return {'sheets': sheets, 'source_sheet': selected, 'rows': rows}
    finally:
        workbook.close()
