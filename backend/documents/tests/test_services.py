import tempfile
import threading
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import OperationalError, close_old_connections, connection, transaction
from django.http import Http404
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError

from accounts.models import Workspace
from applications.models import Application, Override, StatusHistory
from core.lifecycle import LifecycleConflict
from ..models import Document, DocumentExtraction, DocumentOverride
from ..services import correct_document_classification, effective_doc_type, get_owned_document, rename_document

User = get_user_model()


# Files written here are throwaway test fixtures, not real dev
# uploads -- redirect MEDIA_ROOT so Document.file writes here instead
# of dev.py's backend/media/. tmp dir isn't cleaned up afterwards,
# same as any other pytest/manage.py test run's tmp artifacts.
@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class GetOwnedDocumentTests(TestCase):
    def setUp(self):
        owner = User.objects.create_user(username="alice", password="x")
        other_owner = User.objects.create_user(username="mallory", password="x")
        self.workspace = Workspace.objects.create(owner=owner, name="Alice's tracker")
        other_workspace = Workspace.objects.create(owner=other_owner, name="Mallory's tracker")

        application = Application.objects.create(
            workspace=self.workspace,
            section="applications",
            company="Acme",
            role_label="Backend Engineer",
            source_relpath="Applications/Acme/Backend Engineer",
        )
        other_application = Application.objects.create(
            workspace=other_workspace,
            section="applications",
            company="Globex",
            role_label="SRE",
            source_relpath="Applications/Globex/SRE",
        )

        upload = SimpleUploadedFile("resume.pdf", b"%PDF-1.4 fake", content_type="application/pdf")
        self.document = Document.objects.create(
            workspace=self.workspace,
            application=application,
            file=upload,
            filename="resume.pdf",
            doc_type="resume",
            ext=".pdf",
            content_hash="abc123",
            size=13,
        )
        other_upload = SimpleUploadedFile("resume.pdf", b"%PDF-1.4 fake", content_type="application/pdf")
        self.other_workspace = other_workspace
        self.other_document = Document.objects.create(
            workspace=other_workspace,
            application=other_application,
            file=other_upload,
            filename="resume.pdf",
            doc_type="resume",
            ext=".pdf",
            content_hash="def456",
            size=13,
        )

    def test_owner_can_fetch_their_document(self):
        fetched = get_owned_document(self.workspace, self.document.id)
        self.assertEqual(fetched.id, self.document.id)

    def test_wrong_workspace_gets_404_not_someone_elses_document(self):
        with self.assertRaises(Http404):
            get_owned_document(self.workspace, self.other_document.id)

    def test_nonexistent_id_gets_404(self):
        with self.assertRaises(Http404):
            get_owned_document(self.workspace, 999999)


class DocumentMutationFixture:
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory(prefix='jth-document-mutations-')
        cls.addClassCleanup(cls.directory.cleanup)
        cls.media = override_settings(MEDIA_ROOT=cls.directory.name)
        cls.media.enable()
        cls.addClassCleanup(cls.media.disable)
        super().setUpClass()

    @classmethod
    def create_data(cls):
        cls.owner = User.objects.create_user(username='mutation-owner')
        cls.other = User.objects.create_user(username='mutation-other')
        cls.workspace = Workspace.objects.create(owner=cls.owner, name='Owned mutation workspace')
        cls.second = Workspace.objects.create(owner=cls.owner, name='Second owned workspace')
        cls.foreign = Workspace.objects.create(owner=cls.other, name='Foreign workspace')
        cls.application = Application.objects.create(workspace=cls.workspace, section='applications', company='Owned', status='applied')
        cls.second_app = Application.objects.create(workspace=cls.second, company='Second', section='applications')
        cls.foreign_app = Application.objects.create(workspace=cls.foreign, company='Foreign', section='applications')
        cls.companion = Application.objects.create(workspace=cls.workspace, company='Unrelated snapshot', section='applications')
        cls.content = b'Fictional document content for isolated mutation tests.\n'
        cls.document = Document.objects.create(workspace=cls.workspace, application=cls.application,
            file=SimpleUploadedFile('resume.txt', cls.content), filename='resume.txt', doc_type='resume', ext='.txt',
            content_hash='synthetic-mutation-hash', size=len(cls.content), evidence_event_date=timezone.localdate(),
            evidence_event_provenance={'fixture':'retained fact'})
        cls.foreign_document = Document.objects.create(workspace=cls.foreign, application=cls.foreign_app,
            file='foreign/object', filename='foreign.txt', doc_type='other', size=1)

    def rename(self, data=None, **changes):
        arguments=dict(actor=self.owner, workspace=self.workspace,
            document_id=self.document.pk, data={'new_filename':'cover-letter.txt'} if data is None else data)
        arguments.update(changes)
        return rename_document(**arguments)

    def correct(self, data=None, **changes):
        arguments=dict(actor=self.owner, workspace=self.workspace,
            document_id=self.document.pk, data={'doc_type_override':'rejection_notice'} if data is None else data)
        arguments.update(changes)
        return correct_document_classification(**arguments)

    def snapshot(self):
        return {m._meta.label:list(m.objects.order_by('pk').values())
                for m in (Workspace, Application, Override, StatusHistory, Document, DocumentOverride, DocumentExtraction)}


class DocumentMutationServiceTests(DocumentMutationFixture, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.create_data()

    def test_rename_preserves_bytes_storage_identity_and_source_facts(self):
        from applications.derivation import derive_application
        stored = self.document.file.name
        before = Document.objects.values().get(pk=self.document.pk)
        companion = Application.objects.values().get(pk=self.companion.pk)
        with patch('applications.derivation.derive_application', wraps=derive_application) as derive:
            result = self.rename({'new_filename':'  cover-letter.TXT  '})
        self.assertFalse(result.unchanged)
        self.assertEqual((result.document.filename,result.document.ext,result.document.doc_type),('cover-letter.TXT','.txt','cover_letter'))
        derive.assert_called_once_with(actor=self.owner,workspace=self.workspace,application_id=self.application.pk)
        after = Document.objects.values().get(pk=self.document.pk)
        self.assertEqual({k:v for k,v in before.items() if k not in {'filename','ext','doc_type'}},
                         {k:v for k,v in after.items() if k not in {'filename','ext','doc_type'}})
        self.assertEqual(result.document.file.name,stored)
        with result.document.file.open('rb') as stream:
            self.assertEqual(stream.read(),self.content)
        self.assertEqual(companion,Application.objects.values().get(pk=self.companion.pk))
        self.assertTrue(DocumentExtraction.objects.filter(workspace=self.workspace).exists())
        self.assertTrue(StatusHistory.objects.filter(application=self.application).exists())

    def test_service_execution_never_uses_document_serializer_or_storage_url(self):
        storage=Document._meta.get_field('file').storage
        with patch('documents.serializers.DocumentSerializer.__init__',side_effect=AssertionError('No response serializer')), \
             patch.object(storage,'url',side_effect=AssertionError('No URL generation')):
            renamed=self.rename()
            corrected=self.correct()
        self.assertIsInstance(renamed.document,Document)
        self.assertEqual(effective_doc_type(corrected.document),'rejection_notice')

    def test_correction_and_clear_keep_detected_type_and_existing_override_precedence(self):
        result=self.correct()
        self.assertEqual(result.document.doc_type,'resume')
        self.assertEqual(effective_doc_type(result.document),'rejection_notice')
        self.assertFalse(result.unchanged)
        self.assertIsNotNone(DocumentOverride.objects.get(document=self.document).updated_at)
        for value in ('',None):
            self.correct()
            cleared=self.correct({'doc_type_override':value})
            self.assertFalse(cleared.unchanged)
            self.assertFalse(DocumentOverride.objects.filter(document=self.document).exists())
            self.assertEqual(effective_doc_type(cleared.document),'resume')

    def test_missing_optional_correction_still_clears_and_legacy_charfield_is_preserved(self):
        result=self.correct({'doc_type_override':'existing-legacy-value'})
        self.assertEqual(effective_doc_type(result.document),'existing-legacy-value')
        self.correct({})
        self.assertFalse(DocumentOverride.objects.filter(document=self.document).exists())

    def test_unchanged_rename_skips_derivation_and_extraction(self):
        before=self.snapshot()
        with patch('applications.derivation.derive_application') as derive, patch('documents.extraction.extract_document') as extract:
            result=self.rename({'new_filename':'resume.txt'})
        self.assertTrue(result.unchanged)
        derive.assert_not_called();extract.assert_not_called()
        self.assertEqual(before,self.snapshot())

    def test_unchanged_correction_preserves_timestamp_and_skips_derivation(self):
        self.correct()
        before=self.snapshot()
        with patch('applications.derivation.derive_application') as derive:
            result=self.correct()
        self.assertTrue(result.unchanged)
        derive.assert_not_called()
        self.assertEqual(before,self.snapshot())

    def test_existing_filename_validation_and_failure_before_any_business_write(self):
        before=self.snapshot()
        for data in ({},{'new_filename':''},{'new_filename':'  '},{'new_filename':None},
                     {'new_filename':'directory/file.txt'},{'new_filename':'directory\\file.txt'}):
            with self.subTest(data=data), self.assertRaises(ValidationError) as raised:
                self.rename(data)
            self.assertIn('new_filename',raised.exception.detail)
        with self.assertRaises(ValidationError):
            self.correct({'doc_type_override':{'unsupported':'mapping'}})
        self.assertEqual(before,self.snapshot())

    def test_actor_ownership_is_checked_from_database_not_a_supplied_workspace_owner(self):
        before=self.snapshot()
        spoofed=Workspace(pk=self.foreign.pk,owner=self.owner,name='Not trusted')
        for actor,workspace in ((self.other,self.workspace),(AnonymousUser(),self.workspace),(None,self.workspace),(self.owner,spoofed)):
            for service in (rename_document,correct_document_classification):
                with self.subTest(service=service.__name__,actor=type(actor).__name__), self.assertRaises(NotFound):
                    service(actor=actor,workspace=workspace,document_id=self.document.pk,data={})
        self.owner.is_active=False
        with self.assertRaises(NotFound):
            self.rename()
        self.assertEqual(before,self.snapshot())

    def test_missing_foreign_and_inconsistent_parent_identifiers_cannot_bypass_scope(self):
        inconsistent=Document.objects.create(workspace=self.workspace,application=self.foreign_app,
            file='never-open',filename='inconsistent.txt',size=1)
        same_owner=Document.objects.create(workspace=self.workspace,application=self.second_app,
            file='never-open',filename='inconsistent-second.txt',size=1)
        before=self.snapshot()
        for pk in (999999,self.foreign_document.pk,inconsistent.pk,same_owner.pk):
            for service in (rename_document,correct_document_classification):
                with self.subTest(pk=pk,service=service.__name__), self.assertRaises(NotFound):
                    service(actor=self.owner,workspace=self.workspace,document_id=pk,data={})
        self.assertEqual(before,self.snapshot())

    def test_document_or_parent_trash_has_the_same_existing_lifecycle_conflict(self):
        for target in (self.document,self.application):
            target.trashed_at=timezone.now();target.save(update_fields=['trashed_at'])
            before=self.snapshot()
            for service in (rename_document,correct_document_classification):
                with self.assertRaises(LifecycleConflict) as raised:
                    service(actor=self.owner,workspace=self.workspace,document_id=self.document.pk,data={})
                self.assertEqual((raised.exception.status_code,raised.exception.default_code),(409,'resource_trashed'))
            self.assertEqual(before,self.snapshot())
            target.trashed_at=None;target.save(update_fields=['trashed_at'])

    def test_parent_archive_does_not_block_existing_metadata_mutations(self):
        Override.objects.create(application=self.application,archived=True)
        self.assertFalse(self.rename().unchanged)
        self.assertFalse(self.correct().unchanged)
        self.assertTrue(Override.objects.get(application=self.application).archived)

    def test_derivation_failure_rolls_back_document_cache_application_and_history(self):
        def fail(**kwargs):
            DocumentExtraction.objects.create(workspace=self.workspace,document=self.document,
                content_hash='rollback-fixture',extractor_version='4',extracted_json={},extracted_at=timezone.now())
            Application.objects.filter(pk=self.application.pk).update(status='rejected')
            StatusHistory.objects.create(application=self.application,status='rejected',source='rollback-fixture',changed_at=timezone.now())
            raise RuntimeError('Synthetic derivation failure')
        for mutate in (self.rename,self.correct):
            before=self.snapshot()
            with patch('applications.derivation.derive_application',side_effect=fail), self.assertRaises(RuntimeError):
                mutate()
            self.assertEqual(before,self.snapshot())

    def test_cache_miss_reads_once_and_later_changes_reuse_current_cache(self):
        from applications.derivation import derive_application
        storage=Document._meta.get_field('file').storage
        with patch.object(storage,'open',wraps=storage.open) as opened, \
             patch.object(storage,'url',side_effect=AssertionError('Derivation does not need URLs')), \
             patch('applications.derivation.derive_application',wraps=derive_application) as derive:
            self.rename()
            self.assertEqual(opened.call_count,1)
            self.correct()
            self.assertEqual(opened.call_count,1)
            self.assertEqual(derive.call_count,2)
        self.assertEqual(DocumentExtraction.objects.filter(workspace=self.workspace).count(),1)

    def test_storage_writes_are_not_part_of_rename_or_correction(self):
        storage=Document._meta.get_field('file').storage
        with patch.object(storage,'save',side_effect=AssertionError('No file save')), \
             patch.object(storage,'delete',side_effect=AssertionError('No file deletion')):
            self.rename();self.correct()

    def test_native_caller_can_roll_back_service_as_part_of_its_own_transaction(self):
        before=self.snapshot()
        with self.assertRaises(RuntimeError):
            with transaction.atomic():
                self.rename()
                raise RuntimeError('Synthetic caller failure')
        self.assertEqual(before,self.snapshot())

    def test_internal_call_lock_order_and_validation_happen_under_the_same_transaction(self):
        from applications.creation import lock_workspace
        from core.lifecycle import locked_resource
        events=[]
        def workspace_lock(*args):
            self.assertTrue(connection.in_atomic_block);events.append('workspace')
            return lock_workspace(*args)
        def document_lock(*args):
            self.assertTrue(connection.in_atomic_block);events.append('parent-document')
            return locked_resource(*args)
        with patch('applications.creation.lock_workspace',side_effect=workspace_lock), \
             patch('core.lifecycle.locked_resource',side_effect=document_lock), \
             patch('applications.derivation.derive_application'):
            self.rename()
        self.assertEqual(events,['workspace','parent-document'])

    def test_unrelated_input_fields_do_not_assign_workspace_storage_or_source_facts(self):
        original=Document.objects.values().get(pk=self.document.pk)
        self.rename({'new_filename':'cover-letter.txt','workspace':self.foreign.pk,'file':'attacker/key',
                     'application':self.foreign_app.pk,'content_hash':'attacker','uploaded_at':'1900-01-01'})
        current=Document.objects.values().get(pk=self.document.pk)
        for field in ('workspace_id','application_id','file','content_hash','uploaded_at','evidence_event_provenance'):
            self.assertEqual(original[field],current[field])


@skipUnless(connection.vendor=='postgresql','Real row-lock verification requires PostgreSQL')
class DocumentMutationLockTests(DocumentMutationFixture, TransactionTestCase):
    def setUp(self):
        self.create_data()

    def test_workspace_parent_and_document_remain_locked_until_service_commit(self):
        entered=threading.Event();release=threading.Event();failures=[]
        def pause(**kwargs):
            entered.set()
            if not release.wait(10):
                raise RuntimeError('Bounded lock test timed out')
        def writer():
            close_old_connections()
            try:
                self.rename()
            except Exception as error:
                failures.append(error)
            finally:
                close_old_connections()
        with patch('applications.derivation.derive_application',side_effect=pause):
            thread=threading.Thread(target=writer)
            thread.start()
            try:
                self.assertTrue(entered.wait(10),'Writer did not acquire the expected locks')
                for model,pk in ((Workspace,self.workspace.pk),(Application,self.application.pk),(Document,self.document.pk)):
                    with self.subTest(model=model.__name__), self.assertRaises(OperationalError) as raised:
                        with transaction.atomic():
                            model.objects.select_for_update(nowait=True).get(pk=pk)
                    self.assertEqual(raised.exception.__cause__.sqlstate,'55P03')
            finally:
                release.set();thread.join(10)
            self.assertFalse(thread.is_alive())
            self.assertEqual(failures,[])
        self.document.refresh_from_db()
        self.assertEqual(self.document.filename,'cover-letter.txt')
