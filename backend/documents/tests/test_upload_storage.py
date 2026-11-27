import io
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from django.core.files.storage import FileSystemStorage
from django.test import SimpleTestCase, RequestFactory
from documents.upload_storage import LocalUploadStorage, StorageUncertain
from documents.upload_validation import MAX_FILE, MAX_BATCH, MAX_REQUEST, UploadError, validate_files, validate_content
from documents.upload_limits import LimitedInput, RequestLimitExceeded, UploadLimitMiddleware
from .test_upload_contract import text_file, pdf_bytes


class UploadValidationTests(SimpleTestCase):
    def test_valid_pdf_text_and_docx(self):
        import zipfile
        docx = io.BytesIO()
        with zipfile.ZipFile(docx, 'w') as archive:
            archive.writestr('[Content_Types].xml', '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Override ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml" PartName="/word/document.xml"/></Types>')
            archive.writestr('_rels/.rels', '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>')
            archive.writestr('word/document.xml', '<document xmlns="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><body/></document>')
        for raw, ext in [(pdf_bytes(), '.pdf'), (b'\xef\xbb\xbfText', '.txt'), (docx.getvalue(), '.docx')]:
            validate_content(raw, ext)

    def test_limits_count_actual_bytes_and_names(self):
        for name, content in [('empty.txt', b''), ('bad.exe', b'text'), ('bad.pdf', b'not pdf'),
                              ('bad.txt', b'\xff'), ('binary.txt', b'\x00'), ('bad.docx', b'zip?')]:
            with self.subTest(name=name), self.assertRaises(UploadError):
                validate_files([text_file(name, content)])
        for name in ['../escape.txt', 'folder\\escape.txt', '.', 'a'*256+'.txt', 'control\x01.txt']:
            with self.subTest(name=name), self.assertRaises(UploadError):
                validate_files([SimpleNamespace(name=name, seek=lambda _: None)])
        self.assertEqual(validate_files([text_file(content=b'x'*MAX_FILE)])[0].size, MAX_FILE)
        with self.assertRaises(UploadError):
            validate_files([text_file(content=b'x'*(MAX_FILE+1))])
        self.assertEqual(sum(f.size for f in validate_files([text_file(content=b'x'*MAX_FILE) for _ in range(4)])), MAX_BATCH)
        with self.assertRaises(UploadError):
            validate_files([text_file(content=b'x'*MAX_FILE) for _ in range(5)])
        self.assertEqual(len(validate_files([text_file() for _ in range(20)])), 20)
        with self.assertRaises(UploadError):
            validate_files([text_file() for _ in range(21)])

    def test_docx_traversal_macro_duplicate_and_expansion(self):
        import zipfile
        validate_content(docx_fixture(), '.docx')
        for name, payload, code in [('../escape', b'bad', 'invalid_docx'),
                ('word/vbaProject.bin', b'macro', 'invalid_docx'),
                ('inflate', b'x' * (1024*1024), 'docx_expansion_limit')]:
            with self.subTest(name=name), self.assertRaises(UploadError) as error:
                validate_content(docx_fixture(additions={name: payload}, compression=zipfile.ZIP_DEFLATED), '.docx')
            self.assertEqual(error.exception.upload_code, code)
        duplicate = io.BytesIO(docx_fixture())
        with zipfile.ZipFile(duplicate, 'a') as archive, self.assertWarns(UserWarning):
            archive.writestr('word/document.xml', b'<document xmlns="http://schemas.openxmlformats.org/wordprocessingml/2006/main"/>')
        with self.assertRaises(UploadError) as error:
            validate_content(duplicate.getvalue(), '.docx')
        self.assertEqual(error.exception.upload_code, 'invalid_docx')

    def test_raw_body_limit_and_gateway_bypass(self):
        with patch('documents.upload_limits.MAX_REQUEST', 5):
            source = LimitedInput(io.BytesIO(b'123456'))
            self.assertEqual(source.read(5), b'12345')
            with self.assertRaises(RequestLimitExceeded):
                source.read(1)
        self.assertEqual(MAX_REQUEST, 70*1024*1024)
        from django.http import HttpResponse
        middleware = UploadLimitMiddleware(lambda request: HttpResponse('ok'))
        request = RequestFactory().post('/api/workspaces/1/applications/1/documents.json', data=b'', content_type='multipart/form-data', CONTENT_LENGTH=str(MAX_REQUEST+1))
        self.assertEqual(middleware(request).status_code, 413)
        from django.test import override_settings
        with override_settings(JTH_GATEWAY=True):
            self.assertEqual(middleware(request).status_code, 200)


class LocalStorageTests(SimpleTestCase):
    def setUp(self):
        import hashlib
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.storage = LocalUploadStorage(FileSystemStorage(location=self.directory.name))
        key = 'u/1/2/' + 'a'*32 + '.txt'
        self.attempt = SimpleNamespace(object_key=key, temporary_key=key+'.part', size=7,
            sha256=hashlib.sha256(b'fixture').hexdigest())

    def test_exact_write_verify_and_irreversible_deny_markers(self):
        receipt = self.storage.write(self.attempt, io.BytesIO(b'fixture'))
        self.assertEqual(receipt['size'], 7)
        self.assertEqual(self.storage.read(self.attempt), b'fixture')
        with self.assertRaises(StorageUncertain):
            self.storage.write(self.attempt, io.BytesIO(b'fixture'))
        self.storage.retire(self.attempt)
        self.storage.retire(self.attempt)
        self.assertEqual(self.storage.path(self.attempt.object_key).stat().st_size, 0)
        self.assertEqual(self.storage.path(self.attempt.temporary_key).stat().st_size, 0)
        with self.assertRaises(StorageUncertain):
            self.storage.write(self.attempt, io.BytesIO(b'fixture'))

    def test_symlink_and_mismatch_fail_closed(self):
        self.storage.path(self.attempt.object_key, create=True).symlink_to('/dev/null')
        with self.assertRaises(OSError):
            self.storage.inspect(self.attempt)
        with self.assertRaises(UploadError):
            self.storage.write(self.attempt, io.BytesIO(b'wrong'))

    def test_interrupted_partial_bytes_are_known_and_retired(self):
        part = self.storage.path(self.attempt.temporary_key, create=True)
        part.write_bytes(b'partial')
        self.assertIsNone(self.storage.inspect(self.attempt))
        self.storage.retire(self.attempt)
        self.assertEqual(part.read_bytes(), b'')
        self.assertEqual(list(Path(self.directory.name).rglob('*.txt'))[0].read_bytes(), b'')

    def test_late_local_writer_cannot_revive_retired_bytes(self):
        import threading
        ready, proceed = threading.Event(), threading.Event()
        errors = []
        def heartbeat():
            ready.set()
            if not proceed.wait(5):
                raise RuntimeError('test synchronization timed out')
        def writer():
            try:
                self.storage.write(self.attempt, io.BytesIO(b'fixture'), heartbeat)
            except StorageUncertain:
                errors.append('retired')
        thread = threading.Thread(target=writer)
        thread.start()
        try:
            self.assertTrue(ready.wait(5))
            self.storage.retire(self.attempt)
        finally:
            proceed.set()
            thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, ['retired'])
        self.assertEqual(self.storage.path(self.attempt.object_key).read_bytes(), b'')
        self.assertEqual(self.storage.path(self.attempt.temporary_key).read_bytes(), b'')


def docx_fixture(*, overrides=None, additions=None, omissions=(), compression=0):
    """An otherwise valid OOXML baseline, never invalid placeholder roots."""
    import zipfile
    parts = {
        '[Content_Types].xml': b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>',
        '_rels/.rels': b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>',
        'word/document.xml': b'<document xmlns="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><body><p>Fictional &amp; escaped text</p></body></document>',
    }
    parts.update(overrides or {})
    parts.update(additions or {})
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w', compression=compression) as archive:
        for name, raw in parts.items():
            if name not in omissions:
                archive.writestr(name, raw)
    return stream.getvalue()


def malformed_docx_xml_cases():
    """Bounded cases with valid surrounding members and the expected XML root."""
    roots = {
        '[Content_Types].xml': ('Types', 'http://schemas.openxmlformats.org/package/2006/content-types'),
        'word/document.xml': ('document', 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'),
        '_rels/.rels': ('Relationships', 'http://schemas.openxmlformats.org/package/2006/relationships'),
        'word/_rels/document.xml.rels': ('Relationships', 'http://schemas.openxmlformats.org/package/2006/relationships'),
    }
    for part, (root, namespace) in roots.items():
        opening = f'<{root} xmlns="{namespace}">'.encode()
        closing = f'</{root}>'.encode()
        invalid = {
            'zero bytes': b'',
            'whitespace only': b' \t\r\n',
            'UTF-8 BOM only': b'\xef\xbb\xbf',
            'UTF-16 LE BOM only': b'\xff\xfe',
            'UTF-16 BE BOM only': b'\xfe\xff',
            'XML declaration only': b'<?xml version="1.0"?>',
            'UTF-16 declaration only': '<?xml version="1.0" encoding="UTF-16"?>'.encode('utf-16'),
            'mismatched child': opening + b'<child></different>' + closing,
            'truncated document': opening + b'<child>',
        }
        for label, raw in invalid.items():
            yield part, label, docx_fixture(overrides={part: raw})
    for part in list(roots)[:3]:
        yield part, 'missing required member', docx_fixture(omissions={part})


class DocxRequiredXmlTests(SimpleTestCase):
    def test_zero_byte_required_main_and_relationship_documents_are_rejected(self):
        for part in ['word/document.xml', '_rels/.rels']:
            with self.subTest(part=part):
                with self.assertRaises(UploadError) as error:
                    validate_content(docx_fixture(overrides={part: b''}), '.docx')
                self.assertEqual(error.exception.upload_code, 'invalid_docx')

    def test_every_required_or_inspected_xml_document_is_parsed(self):
        for part, label, raw in malformed_docx_xml_cases():
            with self.subTest(part=part, case=label):
                with self.assertRaises(UploadError) as error:
                    validate_content(raw, '.docx')
                self.assertEqual(error.exception.upload_code, 'invalid_docx')

    def test_valid_empty_elements_remain_valid_xml_documents(self):
        validate_content(docx_fixture(), '.docx')
        # No full-schema validation: these empty elements have always been allowed.
        main = b'<document xmlns="http://schemas.openxmlformats.org/wordprocessingml/2006/main"/>'
        rels = b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>'
        validate_content(docx_fixture(overrides={'word/document.xml': main, '_rels/.rels': rels},
            additions={'word/_rels/document.xml.rels': rels}), '.docx')


class DocxXmlPolicyTests(SimpleTestCase):
    def xml(self, part, declaration='', encoding='utf-8', bom=b''):
        base = {
            '[Content_Types].xml': '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>',
            '_rels/.rels': '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Type="urn:fixture" Target="safe&amp;escaped"/></Relationships>',
            'word/_rels/document.xml.rels': '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>',
            'word/document.xml': '<document xmlns="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><body><p>Fictional &amp; &lt;escaped&gt; &#65; &apos;quoted&apos; &quot;text&quot;</p></body></document>',
        }
        advertised = {'utf-8-sig': 'UTF-8', 'utf-16-le': 'UTF-16', 'utf-16-be': 'UTF-16'}.get(encoding, encoding)
        body = base[part].replace('Fictional', 'Fictional ©') if encoding != 'us-ascii' else base[part]
        reference = '&harmless;' if '<!ENTITY harmless ' in declaration else '&ext;' if '<!ENTITY ext ' in declaration else ''
        if reference:
            closing = '</document>' if part == 'word/document.xml' else '</Types>' if part == '[Content_Types].xml' else '</Relationships>'
            if body.endswith(closing):
                body = body[:-len(closing)] + reference + closing
            else:
                body = body[:-2] + '>' + reference + closing
        return bom + ('<?xml version="1.0" encoding="'+advertised+'"?>'+declaration+body).encode(encoding)

    def test_encoded_entity_declarations_are_rejected(self):
        for encoding, bom in [('utf-8', b''), ('utf-8', b'\xef\xbb\xbf'),
                              ('utf-16-le', b'\xff\xfe'), ('utf-16-be', b'\xfe\xff')]:
            raw = self.xml('word/document.xml', '<!DOCTYPE document [<!ENTITY harmless "fixture">]>', encoding, bom)
            with self.subTest(encoding=encoding, bom=bom), self.assertRaises(UploadError):
                validate_content(docx_fixture(overrides={'word/document.xml': raw}), '.docx')

    def test_all_inspected_parts_reject_internal_external_and_parameter_declarations(self):
        roots = {'word/document.xml': 'document', '[Content_Types].xml': 'Types',
                 '_rels/.rels': 'Relationships', 'word/_rels/document.xml.rels': 'Relationships'}
        for part, root in roots.items():
            declarations = [f'<!DOCTYPE {root}>', f'<!DOCTYPE {root} [<!ENTITY harmless "fixture">]>',
                f'<!DOCTYPE {root} SYSTEM "https://example.invalid/no-fetch">',
                f'<!DOCTYPE {root} [<!ENTITY ext SYSTEM "file:///nonexistent-ui10cf1-fixture">]>',
                f'<!DOCTYPE {root} [<!ENTITY % param SYSTEM "https://example.invalid/no-fetch">%param;]>']
            for encoding, bom in [('utf-8', b''), ('utf-8', b'\xef\xbb\xbf'), ('utf-16-le', b'\xff\xfe'),
                                  ('utf-16-be', b'\xfe\xff'), ('iso-8859-1', b''), ('us-ascii', b'')]:
                for declaration in declarations:
                    raw = self.xml(part, declaration, encoding, bom)
                    with self.subTest(part=part, encoding=encoding, declaration=declaration), \
                         patch('socket.create_connection', side_effect=AssertionError('Network forbidden')), \
                         patch('urllib.request.urlopen', side_effect=AssertionError('Network forbidden')), \
                         patch('builtins.open', side_effect=AssertionError('External files forbidden')), \
                         self.assertRaises(UploadError):
                        validate_content(docx_fixture(overrides={part: raw}), '.docx')

    def test_valid_supported_encodings_predefined_entities_and_escaped_text(self):
        parts = ['word/document.xml', '[Content_Types].xml', '_rels/.rels', 'word/_rels/document.xml.rels']
        for part in parts:
            for encoding, bom in [('utf-8', b''), ('utf-8', b'\xef\xbb\xbf'), ('utf-16-le', b'\xff\xfe'),
                                  ('utf-16-be', b'\xfe\xff'), ('iso-8859-1', b''), ('us-ascii', b'')]:
                with self.subTest(part=part, encoding=encoding):
                    validate_content(docx_fixture(overrides={part: self.xml(part, encoding=encoding, bom=bom)}), '.docx')

    def test_malformed_inconsistent_and_unsupported_encodings(self):
        # All encoding cases use a valid root and body. A parser that ignores
        # the malformed declaration must not pass by rejecting unrelated XML.
        body = b'<document xmlns="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><body/></document>'
        cases = [b'<document>',
            b'<?xml version="1.0" encoding="NOT-A-CODEC"?>'+body,
            b'<?xml version="1.0" encoding="UTF-16"?>'+body,
            b'<?xml version="1.0" encoding="UTF-7"?>'+body,
            b'\xff\xfe'+(b'<?xml version="1.0" encoding="UTF-8"?>'+body).decode('ascii').encode('utf-16-le')]
        validate_content(docx_fixture(overrides={'word/document.xml': body}), '.docx')
        for raw in cases:
            with self.subTest(raw=raw[:50]), self.assertRaises(UploadError):
                validate_content(docx_fixture(overrides={'word/document.xml': raw}), '.docx')

    def test_depth_is_bounded_without_entity_or_dom_expansion(self):
        opening = '<document xmlns="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        for count in [255, 256]:
            raw = (opening + '<a>'*count + '</a>'*count + '</document>').encode()
            with self.subTest(depth=count+1):
                if count == 255:
                    validate_content(docx_fixture(overrides={'word/document.xml': raw}), '.docx')
                else:
                    with self.assertRaises(UploadError):
                        validate_content(docx_fixture(overrides={'word/document.xml': raw}), '.docx')
