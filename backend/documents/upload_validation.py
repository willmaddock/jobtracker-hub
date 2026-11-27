"""Bounded validation of accepted Django filenames and actual uploaded bytes."""
import hashlib
import io
import unicodedata
import zipfile
import zlib
from xml.parsers import expat
from dataclasses import dataclass
from pathlib import PurePosixPath
from rest_framework.exceptions import APIException

MiB = 1024 * 1024
MAX_FILES, MAX_FILE, MAX_BATCH, MAX_REQUEST = 20, 16 * MiB, 64 * MiB, 70 * MiB
TEXT_EXTENSIONS = {'.txt', '.md', '.markdown', '.tex'}


class UploadError(APIException):
    def __init__(self, code, status=400):
        self.status_code = status
        self.upload_code = code
        super().__init__({'code': code, 'detail': 'Upload could not complete. Read its status before retrying.'})


@dataclass
class ValidatedFile:
    filename: str
    ext: str
    size: int
    sha256: str
    stream: object


def validate_docx_xml(payload, part):
    """One encoding-aware streaming parser; no DOM, resolver or entity expansion.

    Expat's declaration callbacks run after decoding and before DTD contents or
    entity expansion. Reject the declaration itself, for every supported encoding.
    """
    roots = {
        '[Content_Types].xml': 'http://schemas.openxmlformats.org/package/2006/content-types}Types',
        'word/document.xml': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main}document',
        '_rels/.rels': 'http://schemas.openxmlformats.org/package/2006/relationships}Relationships',
    }
    parser = expat.ParserCreate(namespace_separator='}')
    depth, main_type = 0, False
    def prohibited(*args):
        raise UploadError('invalid_docx')
    def start(name, attrs):
        nonlocal depth, main_type
        if depth == 0 and name != roots.get(part, roots['_rels/.rels']):
            raise UploadError('invalid_docx')
        depth += 1
        if depth > 256:
            raise UploadError('invalid_docx')
        if part == '[Content_Types].xml':
            content_type = attrs.get('ContentType', '').lower()
            if 'macroenabled' in content_type or 'vbaproject' in content_type:
                raise UploadError('invalid_docx')
            main_type |= (attrs.get('PartName') == '/word/document.xml' and
                content_type == 'application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml')
        if part.endswith('.rels') and 'vbaproject' in attrs.get('Type', '').lower():
            raise UploadError('invalid_docx')
    def end(name):
        nonlocal depth
        depth -= 1
    parser.StartDoctypeDeclHandler = prohibited
    parser.EntityDeclHandler = prohibited
    parser.ExternalEntityRefHandler = prohibited
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    parser.StartElementHandler, parser.EndElementHandler = start, end
    try:
        for offset in range(0, len(payload), 65536):
            parser.Parse(payload[offset:offset+65536], False)
        parser.Parse(b'', True)
    except (expat.ExpatError, LookupError, ValueError):
        raise UploadError('invalid_docx') from None
    return main_type


def validate_content(raw, ext):
    if ext == '.pdf':
        # Structural parsing belongs to bounded extraction; encrypted/unreadable
        # PDFs retain the established extraction-warning semantics.
        if not raw.startswith(b'%PDF-'):
            raise UploadError('invalid_pdf')
    elif ext in TEXT_EXTENSIONS:
        try:
            text = raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            raise UploadError('invalid_utf8') from None
        if '\x00' in text or any(ord(c) < 32 and c not in '\t\r\n\f' for c in text):
            raise UploadError('binary_text')
    elif ext == '.docx':
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                entries = archive.infolist()
                if len(entries) > 2048 or len({e.filename for e in entries}) != len(entries):
                    raise UploadError('invalid_docx')
                if sum(e.file_size for e in entries) > 64 * MiB:
                    raise UploadError('docx_expansion_limit', 413)
                names = {e.filename for e in entries}
                if not {'[Content_Types].xml', 'word/document.xml', '_rels/.rels'} <= names:
                    raise UploadError('invalid_docx')
                total = 0
                xml_parts = {}
                for item in entries:
                    name = item.filename
                    inspect_xml = name in {'[Content_Types].xml', 'word/document.xml'} or name.endswith('.rels')
                    if (name.startswith(('/', '\\')) or '\\' in name or '..' in PurePosixPath(name).parts
                            or item.flag_bits & 1 or 'vbaproject' in name.casefold()
                            or (item.external_attr >> 16) & 0o170000 == 0o120000):
                        raise UploadError('invalid_docx')
                    if item.file_size > 64 * MiB or item.file_size > 100 * max(item.compress_size, 1):
                        raise UploadError('docx_expansion_limit', 413)
                    with archive.open(item) as source:
                        item_total = 0
                        xml_chunks = []
                        while chunk := source.read(65536):
                            total += len(chunk)
                            item_total += len(chunk)
                            if total > 64 * MiB or item_total > 100 * max(item.compress_size, 1):
                                raise UploadError('docx_expansion_limit', 413)
                            if inspect_xml:
                                xml_chunks.append(chunk)
                        # Member presence is not XML validity. Empty inspected
                        # parts must reach the parser and fail for no root element.
                        if inspect_xml:
                            xml_parts[name] = b''.join(xml_chunks)
                main_type = False
                for name, payload in xml_parts.items():
                    main_type |= validate_docx_xml(payload, name)
                if not main_type:
                    raise UploadError('invalid_docx')

        except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError, KeyError, UnicodeError, ValueError, EOFError, zlib.error, OverflowError):
            raise UploadError('invalid_docx') from None
    else:
        raise UploadError('unsupported_file_type')


def validate_files(files):
    files = list(files)
    if not 1 <= len(files) <= MAX_FILES:
        raise UploadError('file_count_limit', 413)
    validated, total = [], 0
    for file in files:
        name = file.name
        if (not isinstance(name, str) or not 1 <= len(name) <= 255 or name in {'.', '..'}
                or '/' in name or '\\' in name or any(unicodedata.category(c).startswith('C') for c in name)):
            raise UploadError('invalid_filename')
        ext = '.' + name.rsplit('.', 1)[-1].lower() if '.' in name else ''
        file.seek(0)
        raw = file.read(MAX_FILE + 1)
        if not raw or len(raw) > MAX_FILE:
            raise UploadError('file_size_limit', 413)
        total += len(raw)
        if total > MAX_BATCH:
            raise UploadError('batch_size_limit', 413)
        validate_content(raw, ext)
        file.seek(0)
        validated.append(ValidatedFile(name, ext, len(raw), hashlib.sha256(raw).hexdigest(), file))
    return validated
