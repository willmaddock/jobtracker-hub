"""Shared revision maintenance, guarded API compatibility and real database races."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from threading import Barrier, get_ident
import traceback
from unittest import skipUnless
from unittest.mock import patch

from django.contrib import admin
from django.core.serializers.json import DjangoJSONEncoder
from django.db import OperationalError, connection, connections, close_old_connections, transaction
from django.test import RequestFactory, SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from accounts.models import User, Workspace, MfaDevice
from applications.admin import ApplicationAdmin
from applications.derivation import apply_overrides, derive_application
from applications.editing import claim_revision, edit_overrides, StaleEdit
from applications.models import Application, Override, StatusHistory
from core.lifecycle import LifecycleContentionMixin
from core.models import ApplicationRequestIntent
from documents.models import Category, CategoryMembership, Document, DocumentExtraction


@override_settings(JTH_GATEWAY=False, MFA_REQUIRED=False)
class EditRevisionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('edit-owner', password='disposable-password')
        self.ws = Workspace.objects.create(owner=self.user, name='A')
        self.other_ws = Workspace.objects.create(owner=self.user, name='B')
        self.foreign = Workspace.objects.create(owner=User.objects.create_user('other-edit-owner'), name='Foreign')
        self.app = Application.objects.create(workspace=self.ws, section='applications', company='Fixture', role_label='Engineer')
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.url = f'/api/workspaces/{self.ws.pk}/applications/{self.app.pk}/override/'

    def revision(self):
        self.app.refresh_from_db()
        return self.app.edit_revision

    def post(self, **fields):
        return self.client.post(self.url, fields, format='json')

    def snapshot(self):
        return {m._meta.label: list(m.objects.order_by('pk').values())
                for m in [Application, Override, StatusHistory, Document, DocumentExtraction, CategoryMembership]}

    def test_initial_revision_and_gets_are_read_only(self):
        self.assertEqual(self.revision(), 0)
        before = self.snapshot()
        for _ in range(2):
            r = self.client.get(self.url.removesuffix('override/'))
            self.assertEqual(r.data['edit_revision'], 0)
        self.assertEqual(before, self.snapshot())

    def test_current_update_then_stale_rejection_has_no_mutation(self):
        self.assertEqual(self.post(expected_revision=0, notes='First reader').status_code, 200)
        self.assertEqual(self.revision(), 1)
        before = self.snapshot()
        response = self.post(expected_revision=0, notes='Stale second reader', manual_status='interviewing')
        self.assertEqual((response.status_code, response.data['code']), (409, 'stale_revision'))
        self.assertEqual(before, self.snapshot())

    def test_outer_rollback_restores_material_edit_revision_and_history(self):
        before = self.snapshot()
        with self.assertRaisesRegex(RuntimeError, 'disposable rollback'):
            with transaction.atomic():
                edit_overrides(actor=self.user, workspace=self.ws, application_id=self.app.pk,
                    fields={'notes': 'Must roll back', 'manual_status': 'interviewing'}, expected_revision=0)
                self.assertGreater(self.revision(), 0)
                self.assertEqual(Override.objects.get(application=self.app).notes, 'Must roll back')
                self.assertEqual(list(StatusHistory.objects.filter(application=self.app)
                    .values_list('status', flat=True)), ['interviewing'])
                raise RuntimeError('disposable rollback')
        self.assertEqual(before, self.snapshot())

    def test_precondition_is_conditional_sql_and_noop_does_not_increment(self):
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.post(expected_revision=0).status_code, 200)
        self.assertEqual(self.revision(), 0)
        updates = [q['sql'] for q in queries if q['sql'].startswith('UPDATE "applications_application"')]
        self.assertTrue(any('"edit_revision" = 0' in q.split('WHERE')[-1] for q in updates), updates)
        self.post(notes='Same')
        revision = self.revision()
        self.assertEqual(self.post(expected_revision=revision, notes='Same').status_code, 200)
        self.assertEqual(self.revision(), revision)
        self.assertEqual(self.post(expected_revision=0, notes='Same').status_code, 409)

    def test_unversioned_writes_still_work_but_invalidate_earlier_forms(self):
        for value in ['One', 'Two']:
            self.assertEqual(self.post(notes=value).status_code, 200)
        self.assertEqual(self.revision(), 2)
        self.assertEqual(self.post(expected_revision=0, notes='Old').status_code, 409)

    def test_returning_to_old_values_does_not_make_old_revision_valid(self):
        for note in ['Original', 'Changed', 'Original']:
            self.post(notes=note)
        self.assertEqual(self.revision(),3)
        self.assertEqual(self.post(expected_revision=1,notes='Stale').status_code,409)
        self.app.edit_revision = 0
        self.app.save(update_fields=['edit_revision'])
        self.assertEqual(self.revision(),3)

    def test_explicit_invalid_revisions_never_become_unversioned(self):
        for value in [None, True, False, -1, 2**63-1, 'bad', [], {}]:
            with self.subTest(value=value):
                before = self.snapshot()
                self.assertEqual(self.post(expected_revision=value, notes='No').status_code, 400)
                self.assertEqual(before, self.snapshot())
        with self.assertRaises(ValidationError):
            edit_overrides(actor=self.user, workspace=self.ws, application_id=self.app.pk, fields={}, expected_revision=None)
        with self.assertRaises(TypeError):
            edit_overrides(actor=self.user, workspace=self.ws, application_id=self.app.pk, fields={})

    def test_partial_updates_clearing_and_followup_fields_keep_semantics(self):
        self.post(notes='Keep', next_action='Contact', next_action_date='2026-12-01', snoozed_until='2026-12-02', archived=True)
        r = self.revision()
        self.assertEqual(self.post(expected_revision=r, next_action=None, next_action_date=None, archived=None).status_code, 200)
        o = Override.objects.get(application=self.app)
        self.assertEqual(o.notes, 'Keep')
        self.assertIsNone(o.next_action)
        self.assertIsNone(o.next_action_date)
        self.assertFalse(o.archived)
        self.assertEqual(o.snoozed_until, date(2026, 12, 2))
        self.assertGreater(self.revision(), r)

    def test_status_reset_and_date_rules_are_not_replaced(self):
        self.post(manual_status='ghosted', date_applied='2026-01-01', date_applied_source='confirmation')
        r = self.revision()
        self.assertEqual(self.post(expected_revision=r, reset_status=True, manual_status='interviewing', date_applied=None).status_code, 200)
        o = Override.objects.get(application=self.app)
        self.assertIsNone(o.manual_status)
        self.assertEqual(o.date_applied_mode, 'suppressed')
        self.assertIsNone(o.date_applied_source)
        self.assertEqual(list(StatusHistory.objects.values_list('status', flat=True)), ['ghosted', 'unknown'])
        self.post(reset_date_applied=True)
        self.assertEqual(Override.objects.get(application=self.app).date_applied_mode, 'automatic')
        before = self.snapshot()
        self.post(reset_status=True, reset_date_applied=True)
        self.assertEqual(before, self.snapshot())

    def test_bulk_revisions_are_complete_atomic_and_optional(self):
        second = Application.objects.create(workspace=self.ws, section='applications', company='Second')
        url = f'/api/workspaces/{self.ws.pk}/applications/bulk-override/'
        body = {'item_ids':[self.app.pk, second.pk], 'next_action':'Bulk',
                'expected_revisions':{str(self.app.pk):0, str(second.pk):1}}
        before = self.snapshot()
        response = self.client.post(url, body, format='json')
        self.assertEqual((response.status_code,response.data['code']), (409,'stale_revision'))
        self.assertEqual(before,self.snapshot())
        body['expected_revisions'][str(second.pk)] = 0
        self.assertEqual(self.client.post(url,body,format='json').status_code,200)
        self.assertEqual(list(Application.objects.order_by('pk').values_list('edit_revision',flat=True)),[1,1])
        for bad in [{}, {str(self.app.pk):1}]:
            self.assertEqual(self.client.post(url,{**body,'expected_revisions':bad},format='json').status_code,400)
        self.assertEqual(self.client.post(url,{'item_ids':[self.app.pk], 'expected_revision':1},format='json').status_code,400)
        self.assertEqual(self.client.post(url,{'item_ids':[self.app.pk], 'next_action':'Legacy'},format='json').status_code,200)

    def test_pipeline_actions_advance_revision(self):
        self.client.force_authenticate(None)
        self.client.force_login(self.user)
        base = f'/app/w/{self.ws.pk}/applications/{self.app.pk}/'
        r = self.revision()
        for action,fields in [('status',{'status':'applied'}),('follow-up',{}),('reset-clock',{})]:
            # Use the existing action names; their behavior stays authoritative.
            if action == 'follow-up':
                self.post(next_action='Contact', next_action_date='2026-12-01')
                r = self.revision()
            response = self.client.post(base+action+'/',fields)
            self.assertEqual(response.status_code,302)
            self.assertGreater(self.revision(),r)
            r = self.revision()

    def test_direct_model_and_admin_writers_maintain_revision(self):
        model_admin = ApplicationAdmin(Application,admin.site)
        request = RequestFactory().post('/')
        request.user = self.user
        with transaction.atomic():
            form = type('Form',(),{'changed_data':[]})()
            model_admin.save_model(request,self.app,form,True)
        self.assertEqual(self.revision(),0)
        # The admin inline uses ModelForm/model saves rather than apply_overrides.
        inline = Override(application=self.app,notes='Admin inline')
        inline.save()
        self.assertEqual(self.revision(),1)
        inline.save()
        self.assertEqual(self.revision(),1)
        self.app.company = 'Existing admin rename'
        with transaction.atomic():
            model_admin.save_model(request,self.app,form,True)
        self.assertEqual(self.revision(),2)
        self.assertIn('edit_revision',model_admin.readonly_fields)
        self.assertEqual(self.post(expected_revision=0,notes='Stale').status_code,409)
        inline.delete()
        self.assertEqual(self.revision(),3)

    def test_pipeline_explicit_revision_is_not_ignored(self):
        self.client.force_authenticate(None)
        self.client.force_login(self.user)
        url = f'/app/w/{self.ws.pk}/applications/{self.app.pk}/status/'
        self.assertEqual(self.client.post(url,{'status':'applied','expected_revision':0}).status_code,302)
        before = self.snapshot()
        response = self.client.post(url,{'status':'rejected','expected_revision':0})
        self.assertEqual((response.status_code,response.json()['code']),(409,'stale_revision'))
        self.assertEqual(before,self.snapshot())
        self.assertEqual(self.client.post(url,{'status':'rejected','expected_revision':'bad'}).status_code,400)

    def test_real_admin_inline_submission_invalidates_an_open_form(self):
        staff = User.objects.create_superuser('edit-admin','fixture@example.test','disposable-password')
        browser = APIClient()
        browser.force_login(staff)
        Override.objects.create(application=self.app,notes='Before admin')
        revision = self.revision()
        url = f'/admin/applications/application/{self.app.pk}/change/'
        response = browser.get(url)
        self.assertEqual(response.status_code,200)
        data = {field.html_name: field.value() if field.value() is not None else ''
                for field in response.context['adminform'].form}
        for inline in response.context['inline_admin_formsets']:
            fs = inline.formset
            data.update({field.html_name: field.value() for field in fs.management_form})
            for form in fs.forms:
                data.update({field.html_name: field.value() if field.value() is not None else '' for field in form})
                if fs.model is Override:
                    data[form['notes'].html_name] = 'Saved through admin'
        response = browser.post(url,data)
        self.assertEqual(response.status_code,302)
        self.assertEqual(Override.objects.get(application=self.app).notes,'Saved through admin')
        self.assertGreater(self.revision(),revision)
        self.assertEqual(self.post(expected_revision=revision,notes='Old native form').status_code,409)

    def test_api_csrf_and_required_native_service_precondition(self):
        browser = APIClient(enforce_csrf_checks=True)
        browser.force_login(self.user)
        self.assertEqual(browser.post(self.url,{'notes':'No','expected_revision':0},format='json').status_code,403)
        result = edit_overrides(actor=self.user,workspace=self.ws,application_id=self.app.pk,
            fields={'notes':'Guarded service'},expected_revision=0)
        self.assertEqual(result.edit_revision,1)
        before = self.snapshot()
        with self.assertRaises(StaleEdit):
            edit_overrides(actor=self.user,workspace=self.ws,application_id=self.app.pk,
                fields={'notes':'Stale service'},expected_revision=0)
        self.assertEqual(before,self.snapshot())

    def test_automatic_changes_invalidate_but_identical_derivation_does_not(self):
        derive_application(actor=self.user,workspace=self.ws,application_id=self.app.pk)
        r = self.revision()
        derive_application(actor=self.user,workspace=self.ws,application_id=self.app.pk)
        self.assertEqual(self.revision(),r)
        doc = Document.objects.create(workspace=self.ws,application=self.app,file='fixture.txt',filename='fixture.txt',
            ext='.txt',content_hash='edit_revision_fixture',size=1,doc_type='interview_notice',evidence_event_date=date(2026,1,2))
        # Synthetic deterministic extraction; no real file, service or mail access.
        from unittest.mock import patch
        with patch('applications.derivation.get_or_extract',return_value={'extraction_ok':True}):
            derive_application(actor=self.user,workspace=self.ws,application_id=self.app.pk)
            self.assertGreater(self.revision(),r)
            r = self.revision()
            doc.filename = 'renamed.txt'
            doc.save(update_fields=['filename'])
            derive_application(actor=self.user,workspace=self.ws,application_id=self.app.pk)
            self.assertEqual(self.revision(),r)

    def test_category_and_lifecycle_revisions_remain_independent(self):
        category = Category.objects.create(workspace=self.ws,name='Category',section='leads')
        url = self.url.removesuffix('override/')+'category/'
        self.assertEqual(self.client.put(url,{'category_id':category.pk,'expected_revision':0},format='json').status_code,200)
        self.assertEqual(self.revision(),0)
        self.post(notes='Note')
        self.app.refresh_from_db()
        self.assertEqual((self.app.edit_revision,self.app.category_revision,self.app.lifecycle_revision),(1,1,0))
        self.assertEqual(self.client.put(url,{'category_id':None,'expected_revision':0},format='json').status_code,409)

    def test_foreign_missing_and_trashed_records_are_not_editable(self):
        from rest_framework.exceptions import NotFound
        for ws, pk in [(self.other_ws,self.app.pk),(self.ws,999999)]:
            with self.assertRaises(NotFound):
                edit_overrides(actor=self.user,workspace=ws,application_id=pk,
                    fields={'notes':'No'},expected_revision=0)
        for ws in [self.other_ws,self.foreign]:
            self.assertEqual(self.client.post(f'/api/workspaces/{ws.pk}/applications/{self.app.pk}/override/',
                {'notes':'No','expected_revision':0},format='json').status_code,404)
        self.app.trashed_at = timezone.now()
        self.app.save(update_fields=['trashed_at'])
        before = self.snapshot()
        self.assertEqual(self.post(expected_revision=0,notes='No').status_code,409)
        self.assertEqual(before,self.snapshot())

    @override_settings(MFA_REQUIRED=True)
    def test_pending_mfa_and_csrf_still_deny_writes(self):
        self.client.force_authenticate(None)
        self.client.force_login(self.user)
        MfaDevice.objects.create(user=self.user,secret_encrypted='unread-fixture-secret',confirmed_at=timezone.now())
        before = self.snapshot()
        self.assertEqual(self.post(expected_revision=0,notes='No').status_code,403)
        self.assertEqual(before,self.snapshot())


@override_settings(JTH_GATEWAY=False,MFA_REQUIRED=False)
class EditRevisionConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.user = User.objects.create_user('edit-race')
        self.ws = Workspace.objects.create(owner=self.user, name='Disposable race')
        self.app = Application.objects.create(workspace=self.ws, section='applications', company='Race')
        other = Workspace.objects.create(owner=self.user, name='Unchanged workspace')
        sentinel = Application.objects.create(workspace=other, section='applications', company='Unchanged')
        Override.objects.create(application=sentinel, notes='Keep unrelated notes')
        StatusHistory.objects.create(application=sentinel, status='applied', changed_at=timezone.now())
        category = Category.objects.create(workspace=other, name='Unchanged category', section='leads')
        CategoryMembership.objects.create(application=sentinel, category=category)
        Document.objects.create(workspace=other, application=sentinel, file='fixture/not-stored.txt',
            filename='not-stored.txt', ext='.txt', size=1, content_hash='unchanged-race-fixture')
        self.url = f'/api/workspaces/{self.ws.pk}/applications/{self.app.pk}/override/'

    def snapshot(self, *, exclude_target=False):
        # Digests keep failure diagnostics free of authentication fields or row payloads.
        result = {}
        for model in [User, Workspace, Application, Override, StatusHistory, Document,
                      DocumentExtraction, Category, CategoryMembership, ApplicationRequestIntent]:
            rows = model.objects.order_by('pk')
            if exclude_target and model in {Application, Override}:
                rows = rows.exclude(pk=self.app.pk)
            values = list(rows.values())
            result[model._meta.label] = (len(values), hashlib.sha256(json.dumps(
                values, cls=DjangoJSONEncoder, sort_keys=True).encode()).hexdigest())
        return result

    def run_race(self):
        before = self.snapshot()
        unrelated = self.snapshot(exclude_target=True)
        application = Application.objects.filter(pk=self.app.pk).values().get()
        self.assertEqual(application['edit_revision'], 0)
        self.assertFalse(Override.objects.filter(application=self.app).exists())
        barrier = Barrier(2)
        errors = {}
        original_handler = LifecycleContentionMixin.handle_exception

        def observe_exception(view, exc):
            # Observe the real exception without replacing, retrying or delaying it.
            cause = exc.__cause__
            frames = traceback.extract_tb(exc.__traceback__)
            errors[get_ident()] = {
                'operational': isinstance(exc, OperationalError),
                'sqlite_code': getattr(cause, 'sqlite_errorcode', None),
                'admission': any(
                    (f.filename.endswith('/applications/creation.py') and f.name == 'lock_workspace') or
                    (f.filename.endswith('/core/workspace_scope.py') and f.name == 'get_workspace')
                    for f in frames),
                'stale': isinstance(exc, StaleEdit),
            }
            return original_handler(view, exc)

        def save(value):
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(User.objects.get(pk=self.user.pk))
                barrier.wait(timeout=10)
                response = client.post(self.url,
                    {'expected_revision':0,'notes':value},format='json')
                return value, response.status_code, response.data, errors.get(get_ident())
            finally:
                connections.close_all()
        with patch.object(LifecycleContentionMixin, 'handle_exception', observe_exception):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(save, ['Reader A', 'Reader B']))
        codes = sorted(code for _, code, _, _ in results)
        if connection.vendor == 'postgresql':
            self.assertEqual(codes, [200, 409])
        else:
            self.assertEqual(connection.vendor, 'sqlite')
            self.assertIn(tuple(codes), {(200, 409), (200, 503), (503, 503)})
        for _, code, data, error in results:
            if code == 200:
                self.assertEqual(data, {'ok': True, 'id': self.app.pk})
                self.assertIsNone(error)
            elif code == 409:
                self.assertEqual(data['code'], 'stale_revision')
                self.assertTrue(error['stale'])
            else:
                self.assertEqual((connection.vendor, code, data['code']), ('sqlite', 503, 'lifecycle_busy'))
                self.assertIsInstance(error, dict)
                self.assertTrue(error['operational'])
                self.assertTrue(error['admission'])
                self.assertIsInstance(error['sqlite_code'], int)
                self.assertIn(error['sqlite_code'] & 255, {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED})
                if 'cache=shared' in str(connection.settings_dict['NAME']):
                    self.assertEqual(error['sqlite_code'], sqlite3.SQLITE_LOCKED_SHAREDCACHE)
        winners = [value for value, code, _, _ in results if code == 200]
        self.assertLessEqual(len(winners), 1)
        self.assertEqual(unrelated, self.snapshot(exclude_target=True))
        current = Application.objects.filter(pk=self.app.pk).values().get()
        if winners:
            self.assertEqual(current, {**application, 'edit_revision': 1})
            expected = {field.attname: field.get_default() for field in Override._meta.concrete_fields}
            expected.update(application_id=self.app.pk, notes=winners[0])
            self.assertEqual(Override.objects.filter(application=self.app).values().get(), expected)
        else:
            self.assertEqual(codes, [503, 503])
            self.assertEqual(before, self.snapshot())
        # After a win, retain the original stale-zero check. After two busy
        # rejections, test a mismatched revision without replaying either write.
        before_rejection = self.snapshot()
        client = APIClient(); client.force_authenticate(self.user)
        response = client.post(self.url, {'expected_revision': 0 if winners else 1,
            'notes': 'Must not save'}, format='json')
        self.assertEqual((response.status_code, response.data['code']), (409, 'stale_revision'))
        self.assertEqual(before_rejection, self.snapshot())
        return codes

    def test_two_connections_use_the_same_loaded_revision(self):
        self.run_race()

    @skipUnless(connection.vendor == 'sqlite', 'SQLite-only shared-cache admission locking')
    def test_shared_cache_rejects_both_admissions_without_mutation(self):
        self.assertIn('cache=shared', str(connection.settings_dict['NAME']))
        before = self.snapshot()
        # A real, retained SQLite read lock prevents both workspace gate updates.
        # No sleep, synthetic response, request retry or timeout change is involved.
        with transaction.atomic():
            list(Workspace.objects.filter(pk=self.ws.pk).values_list('name', flat=True))
            self.assertEqual(self.run_race(), [503, 503])
        self.assertEqual(before, self.snapshot())


class FileBackedEditRevisionTests(SimpleTestCase):
    def test_disposable_file_revision_race_stale_and_rollback(self):
        backend = Path(__file__).resolve().parents[2]
        script = r'''
import json, os, sys
from pathlib import Path
fixture = Path(sys.argv[1]).resolve()
assert fixture.name == 'fixture.sqlite3' and fixture.parent.name.startswith('jth-edit-file-')
assert not fixture.exists()
sys.argv = ['manage.py', 'test']  # Preserve the test profile's no-dotenv behavior.
import django
django.setup()
from django.conf import settings
from django.db.backends.signals import connection_created
from django.test.runner import DiscoverRunner
# Change only the new test database's name; retain every Django TEST default.
settings.DATABASES['default'].setdefault('TEST', {})['NAME'] = str(fixture)
metadata = []
def inspect(sender, connection, **kwargs):
    assert connection.vendor == 'sqlite' and Path(connection.settings_dict['NAME']).resolve() == fixture
    raw = connection.connection
    metadata.append({'journal': raw.execute('PRAGMA journal_mode').fetchone()[0],
        'busy_timeout_ms': raw.execute('PRAGMA busy_timeout').fetchone()[0],
        'transaction_mode': connection.transaction_mode})
connection_created.connect(inspect, weak=False)
prefix = 'applications.tests.test_edit_revision.'
labels = [prefix + 'EditRevisionConcurrencyTests.test_two_connections_use_the_same_loaded_revision']
labels += [prefix + 'EditRevisionTests.' + name for name in [
    'test_current_update_then_stale_rejection_has_no_mutation',
    'test_precondition_is_conditional_sql_and_noop_does_not_increment',
    'test_outer_rollback_restores_material_edit_revision_and_history',
    'test_status_reset_and_date_rules_are_not_replaced']]
failures = DiscoverRunner(verbosity=2, interactive=False).run_tests(labels)
assert metadata and all(m['journal'] != 'memory' for m in metadata)
assert not fixture.exists(), 'Owned test database must be destroyed by the test runner'
print('FILE_SQLITE_RESULT ' + json.dumps({'failures': failures, 'tests': len(labels), 'connections': metadata,
    'database_removed': not fixture.exists()}))
raise SystemExit(bool(failures))
'''
        with tempfile.TemporaryDirectory(prefix='jth-edit-file-') as directory:
            env = {**os.environ, 'DJANGO_SETTINGS_MODULE': 'config.settings.test_sqlite',
                'JTH_GATEWAY': 'false', 'MFA_REQUIRED': 'false', 'PYTHONDONTWRITEBYTECODE': '1'}
            result = subprocess.run([sys.executable, '-B', '-c', script, str(Path(directory)/'fixture.sqlite3')],
                cwd=backend, env=env, capture_output=True, text=True, timeout=90)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            line = next(line for line in result.stdout.splitlines() if line.startswith('FILE_SQLITE_RESULT '))
            data = json.loads(line.removeprefix('FILE_SQLITE_RESULT '))
            self.assertEqual((data['failures'], data['tests'], data['database_removed']), (0, 5, True))
