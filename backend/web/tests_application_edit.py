"""Native edit presentation uses the unchanged required-revision authority."""
from datetime import date
from unittest.mock import patch
from unittest import skipUnless
from urllib.parse import parse_qs, urlsplit, urlencode

from django.db import OperationalError, connection
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, Workspace, MfaDevice
from applications.derivation import apply_overrides, derive_application
from applications.models import Application, Override, StatusHistory
from core.models import ApplicationRequestIntent
from documents.models import Category, CategoryMembership, Document


@override_settings(JTH_GATEWAY=False, MFA_REQUIRED=False)
class ApplicationEditPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user('edit-page-owner',password='disposable-password')
        cls.other = User.objects.create_user('edit-page-other')
        cls.workspace = Workspace.objects.create(owner=cls.owner,name='Research & development')
        cls.second = Workspace.objects.create(owner=cls.owner,name='Second owned workspace')
        cls.foreign = Workspace.objects.create(owner=cls.other,name='FOREIGN WORKSPACE')
        cls.app = Application.objects.create(workspace=cls.workspace,company='R&D + C#',role_label='Analyst',section='applications',status='applied')
        Override.objects.create(application=cls.app,notes='Original notes',manual_status='ghosted',next_action='Contact',next_action_date=date(2026,12,1))
        cls.second_app = Application.objects.create(workspace=cls.second,company='SECOND PRIVATE RECORD',section='applications')
        cls.foreign_app = Application.objects.create(workspace=cls.foreign,company='FOREIGN PRIVATE RECORD',section='applications')
        category = Category.objects.create(workspace=cls.workspace,name='Research',section='leads')
        CategoryMembership.objects.create(application=cls.app,category=category)

    def setUp(self):
        self.client.force_login(self.owner)
        self.url = reverse('web:application-edit',args=[self.workspace.pk,self.app.pk])
        self.app.refresh_from_db()
        self.revision = self.app.edit_revision

    def post(self, **fields):
        return self.client.post(self.url,{'expected_revision':str(self.revision),**fields})

    def snapshot(self):
        return {m._meta.label:list(m.objects.order_by('pk').values()) for m in
            [Application,Override,StatusHistory,CategoryMembership,Document,MfaDevice,ApplicationRequestIntent]}

    def test_named_get_head_and_detail_entry_use_projection_without_writes(self):
        before = self.snapshot()
        r = self.client.get(self.url)
        self.assertEqual(self.url,f'/app/w/{self.workspace.pk}/applications/{self.app.pk}/edit/')
        self.assertContains(r,'Original notes')
        self.assertContains(r,'Contact')
        self.assertTemplateUsed(r,'web/base.html')
        self.assertEqual(int(r.context['form']['expected_revision'].value()),self.revision)
        self.assertIn('no-store',r['Cache-Control'])
        self.assertContains(r,'data-private-actor=')
        self.assertEqual(self.client.head(self.url).content,b'')
        self.assertContains(self.client.get(reverse('web:application-detail',args=[self.workspace.pk,self.app.pk])),'Edit application')
        self.assertEqual(before,self.snapshot())

    def test_notes_and_followup_changes_redirect_to_existing_detail(self):
        r = self.post(notes='Updated notes',next_action='Call recruiter',next_action_date='2026-12-03')
        self.assertEqual(r.status_code,303)
        self.assertTrue(r['Location'].startswith(reverse('web:application-detail',args=[self.workspace.pk,self.app.pk])))
        o = Override.objects.get(application=self.app)
        self.assertEqual((o.notes,o.next_action,o.next_action_date),('Updated notes','Call recruiter',date(2026,12,3)))
        self.assertEqual(o.manual_status,'ghosted')
        self.assertEqual(o.date_applied_mode,'automatic')
        self.assertFalse(StatusHistory.objects.exists())
        self.assertEqual(ApplicationRequestIntent.objects.count(),0)

    def test_partial_update_and_explicit_field_clearing(self):
        self.post(notes='')
        o = Override.objects.get(application=self.app)
        self.assertEqual(o.notes,'')
        self.assertEqual(o.next_action,'Contact')
        self.app.refresh_from_db();self.revision=self.app.edit_revision
        self.post(next_action='',next_action_date='')
        o.refresh_from_db()
        self.assertEqual(o.next_action,'')
        self.assertIsNone(o.next_action_date)
        self.assertEqual(o.date_applied_mode,'automatic')

    def test_unchanged_browser_values_and_blank_kept_date_are_true_noop(self):
        before = self.snapshot()
        r = self.post(notes='Original notes',next_action='Contact',next_action_date='2026-12-01',
            status_action='keep',manual_status='ghosted',date_action='keep',date_applied='')
        self.assertEqual(r.status_code,303)
        self.assertEqual(before,self.snapshot())

    def test_html_textarea_line_endings_do_not_rewrite_unchanged_notes(self):
        for stored,posted in [('Line one\nLine two','Line one\r\nLine two'),
                              ('Line one\r\nLine two','Line one\nLine two')]:
            apply_overrides(actor=self.owner,workspace=self.workspace,application_id=self.app.pk,fields={'notes':stored})
            self.app.refresh_from_db();self.revision=self.app.edit_revision
            before=self.snapshot()
            self.assertEqual(self.post(notes=posted).status_code,303)
            self.assertEqual(before,self.snapshot())

    def test_manual_date_clear_and_automatic_controls_reuse_backend_semantics(self):
        for action,expected in [('manual','manual'),('clear','suppressed'),('automatic','automatic')]:
            self.app.refresh_from_db();self.revision=self.app.edit_revision
            r = self.post(date_action=action,date_applied='2026-01-02')
            self.assertEqual(r.status_code,303)
            o = Override.objects.get(application=self.app)
            self.assertEqual(o.date_applied_mode,expected)
            self.assertEqual(o.date_applied,date(2026,1,2) if action=='manual' else None)
            self.assertIsNone(o.date_applied_source)

    def test_manual_status_and_reset_keep_existing_history_authority(self):
        self.assertEqual(self.post(status_action='manual',manual_status='interviewing').status_code,303)
        self.assertEqual(StatusHistory.objects.get().status,'interviewing')
        self.app.refresh_from_db();self.revision=self.app.edit_revision
        self.assertEqual(self.post(status_action='automatic').status_code,303)
        self.assertIsNone(Override.objects.get(application=self.app).manual_status)
        self.assertEqual(list(StatusHistory.objects.order_by('id').values_list('status',flat=True)),['interviewing','unknown'])

    def test_unknown_existing_manual_status_can_be_kept_without_new_policy(self):
        apply_overrides(actor=self.owner,workspace=self.workspace,application_id=self.app.pk,fields={'manual_status':'legacy-value'})
        self.app.refresh_from_db();self.revision=self.app.edit_revision
        self.assertContains(self.client.get(self.url),'legacy-value')
        self.assertEqual(self.post(status_action='keep',manual_status='legacy-value',notes='Keep status').status_code,303)
        self.assertEqual(Override.objects.get(application=self.app).manual_status,'legacy-value')

    def test_missing_or_malformed_revision_never_falls_back(self):
        before = self.snapshot()
        self.assertEqual(self.client.post(self.url,{'notes':'No version'}).status_code,400)
        for value in ['',-1,'invalid',2**63-1]:self.assertEqual(self.post(expected_revision=value,notes='No').status_code,400)
        self.assertEqual(before,self.snapshot())

    def test_validation_retains_values_and_exposes_accessible_field_errors(self):
        before = self.snapshot()
        r = self.post(notes='Keep this draft',next_action='x'*256,next_action_date='invalid',date_action='manual',date_applied='')
        self.assertEqual(r.status_code,400)
        self.assertEqual(r.context['form']['notes'].value(),'Keep this draft')
        self.assertEqual(r.context['form']['expected_revision'].value(),str(self.revision))
        self.assertContains(r,'aria-invalid="true"',status_code=400)
        self.assertContains(r,'id="id_next_action_errors"',status_code=400)
        self.assertContains(r,'href="#id_next_action"',status_code=400)
        self.assertEqual(before,self.snapshot())

    def test_stale_draft_retention_review_and_deliberate_new_save(self):
        self.client.get(self.url)
        apply_overrides(actor=self.owner,workspace=self.workspace,application_id=self.app.pk,fields={'notes':'Saved in another tab'})
        before = self.snapshot()
        r = self.post(notes='My unsaved draft')
        self.assertEqual((r.status_code,r['X-JTH-Error-Code']),(409,'stale_revision'))
        self.assertEqual(r.context['form']['notes'].value(),'My unsaved draft')
        self.assertEqual(r.context['form']['expected_revision'].value(),str(self.revision))
        self.assertContains(r,'Saved in another tab',status_code=409)
        self.assertNotContains(r,'value="save"',status_code=409)
        self.assertEqual(before,self.snapshot())
        r = self.post(notes='My unsaved draft',action='review')
        self.assertEqual(r.status_code,409)
        self.assertEqual(before,self.snapshot())
        r = self.post(notes='My unsaved draft',action='prepare')
        self.assertEqual(r.status_code,400)
        self.assertEqual(before,self.snapshot())
        r = self.post(notes='My unsaved draft',action='prepare',review_confirmed='on')
        self.assertEqual(r.status_code,200)
        fresh = r.context['form']['expected_revision'].value()
        self.assertNotEqual(int(fresh),self.revision)
        self.assertEqual(r.context['form']['notes'].value(),'My unsaved draft')
        self.assertEqual(before,self.snapshot())
        self.assertEqual(self.post(notes='My unsaved draft',expected_revision=fresh).status_code,303)
        self.assertEqual(Override.objects.get(application=self.app).notes,'My unsaved draft')

    def test_newer_write_after_preparation_still_conflicts(self):
        r = self.post(notes='Draft',action='prepare',review_confirmed='on')
        fresh = r.context['form']['expected_revision'].value()
        apply_overrides(actor=self.owner,workspace=self.workspace,application_id=self.app.pk,fields={'next_action':'Even newer'})
        before = self.snapshot()
        self.assertEqual(self.post(notes='Draft',expected_revision=fresh).status_code,409)
        self.assertEqual(before,self.snapshot())

    def test_automatic_derivation_invalidates_form_without_overwriting_draft(self):
        derive_application(actor=self.owner,workspace=self.workspace,application_id=self.app.pk)
        before = self.snapshot()
        r = self.post(notes='Draft before derivation')
        self.assertEqual(r.status_code,409)
        self.assertEqual(before,self.snapshot())
        self.assertEqual(r.context['form']['notes'].value(),'Draft before derivation')

    @skipUnless(connection.vendor == 'sqlite', 'SQLite-only lock fault injection')
    def test_uncertain_save_is_not_automatically_replayed(self):
        with patch('web.application_edit_views.edit_overrides',side_effect=OperationalError('database is locked')) as write:
            r = self.post(notes='Uncertain draft')
        self.assertEqual(write.call_count,1)
        self.assertEqual(r.status_code,503)
        self.assertTrue(r.context['uncertain'])
        self.assertNotContains(r,'value="save"',status_code=503)
        self.assertEqual(r.context['form']['notes'].value(),'Uncertain draft')

    def test_excluded_unknown_repeated_and_foreign_fields_are_rejected(self):
        before = self.snapshot()
        for name in ['company','role_label','workspace','application_id','archived','snoozed_until','activity_override','category_id','date_applied_source']:
            self.assertEqual(self.post(**{name:'unsupported'}).status_code,400)
        self.assertEqual(self.post(notes=['one','two']).status_code,400)
        self.assertEqual(before,self.snapshot())

    def test_non_disclosing_foreign_missing_other_section_and_trash(self):
        trashed = Application.objects.create(workspace=self.workspace,company='TRASH PRIVATE',section='applications',trashed_at=timezone.now())
        other = Application.objects.create(workspace=self.workspace,company='OTHER SECTION',section='credentials')
        for ws,pk in [(self.workspace,self.foreign_app.pk),(self.workspace,self.second_app.pk),
            (self.foreign,self.foreign_app.pk),(self.workspace,999999),(self.workspace,trashed.pk),(self.workspace,other.pk)]:
            url = reverse('web:application-edit',args=[ws.pk,pk])
            for r in [self.client.get(url),self.client.post(url,{'expected_revision':0,'notes':'No'})]:
                self.assertEqual(r.status_code,404)
                for private in ['TRASH PRIVATE','FOREIGN PRIVATE RECORD','SECOND PRIVATE RECORD','OTHER SECTION']:
                    self.assertNotContains(r,private,status_code=404)

    def test_csrf_and_unauthenticated_access_are_enforced(self):
        browser = Client(enforce_csrf_checks=True);browser.force_login(self.owner)
        self.assertEqual(browser.post(self.url,{'notes':'No','expected_revision':self.revision}).status_code,403)
        browser.get(self.url)
        self.assertEqual(browser.post(self.url,{'notes':'Yes','expected_revision':self.revision},HTTP_X_CSRFTOKEN=browser.cookies['csrftoken'].value).status_code,303)
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code,302)
        self.assertEqual(self.client.post(self.url,{'notes':'No','expected_revision':self.revision}).status_code,302)

    @override_settings(MFA_REQUIRED=True)
    def test_pending_mfa_and_enrollment_cannot_read_or_edit(self):
        for enrolled in [False,True]:
            if enrolled:MfaDevice.objects.create(user=self.owner,secret_encrypted='unread-fictional-secret',confirmed_at=timezone.now())
            self.client.logout()
            self.client.post('/api/auth/login',{'username':self.owner.username,'password':'disposable-password'})
            before = self.snapshot()
            self.assertEqual(self.client.get(self.url).status_code,302)
            self.assertEqual(self.post(notes='No').status_code,302)
            self.assertEqual(before,self.snapshot())

    def test_query_context_is_encoded_and_owned_route_remains_authoritative(self):
        params={'view':'kanban','sort':'quiet','q':'R&D + C# 50% München 東京','status':['applied','ghosted'],'archived':'1','selected':self.foreign_app.pk}
        url=self.url+'?'+urlencode(params,doseq=True)
        r=self.client.post(url,{'expected_revision':self.revision,'notes':'Encoded context'})
        self.assertEqual(r.status_code,303)
        query=parse_qs(urlsplit(r['Location']).query)
        self.assertEqual(query['selected'],[str(self.app.pk)])
        self.assertEqual(query['q'],[params['q']])
        self.assertEqual(query['status'],params['status'])
        self.assertEqual(query['view'],['kanban'])
        self.assertContains(self.client.get(r['Location']),'Back to Kanban')

    def test_safe_escaping_in_form_and_saved_conflict_snapshot(self):
        unsafe='</textarea><script>alert(1)</script>'
        apply_overrides(actor=self.owner,workspace=self.workspace,application_id=self.app.pk,fields={'notes':unsafe})
        r=self.post(notes=unsafe)
        self.assertEqual(r.status_code,409)
        self.assertNotContains(r,unsafe,status_code=409)
        self.assertContains(r,'&lt;script&gt;',status_code=409)
        self.assertEqual(r.context['form']['notes'].value(),unsafe)
