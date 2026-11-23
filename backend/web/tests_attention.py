"""Attention is a scoped, read-only consumer of existing projection and queue rules."""
from datetime import datetime, date, timedelta, timezone as dt_timezone
import hashlib
import json
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, Workspace, MfaDevice
from applications.models import Application, Override, StatusHistory, CompanyAlias
from core.services import load_applications, needs_attention
from documents.models import Document, CategoryMembership


NOW = datetime(2026, 11, 22, 0, 30, tzinfo=dt_timezone.utc)
TODAY = date(2026, 11, 22)


@override_settings(JTH_GATEWAY=False, MFA_REQUIRED=False)
class AttentionPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user('attention-owner', password='disposable-password')
        cls.other = User.objects.create_user('attention-other')
        cls.ws = Workspace.objects.create(owner=cls.owner, name='Research & follow-ups')
        cls.second = Workspace.objects.create(owner=cls.owner, name='Second owned workspace')
        cls.foreign = Workspace.objects.create(owner=cls.other, name='FOREIGN WORKSPACE')
        def create(company, *, status='applied', activity=None, when=None, action=None, workspace=None,
                   section='applications', **flags):
            app = Application.objects.create(workspace=workspace or cls.ws, company=company,
                role_label='Research analyst', section=section, status=status, last_activity_date=activity)
            if flags or when or action:
                Override.objects.create(application=app, next_action=action, next_action_date=when, **flags)
            return app
        cls.query = 'R&D + C# 50% München 東京'
        cls.due = create(cls.query, activity=TODAY-timedelta(days=2), when=TODAY-timedelta(days=1), action='Contact recruiter')
        cls.today = create('Zephyr', activity=TODAY-timedelta(days=1), when=TODAY,
            action='Confirm plan', manual_status='ghosted')
        cls.quiet = create('Quiet analyst', activity=TODAY-timedelta(days=21))
        cls.unknown = create('Alpha draft', status='unknown', activity=TODAY-timedelta(days=14))
        cls.both = create('Both reasons', status='interviewing', activity=TODAY-timedelta(days=52),
            when=TODAY-timedelta(days=1), action='Follow up')
        cls.expired = create('Snooze ends today', when=TODAY, snoozed_until=TODAY)
        cls.future = create('Future only', activity=TODAY-timedelta(days=1), when=TODAY+timedelta(days=1))
        cls.snoozed = create('STILL SNOOZED', when=TODAY-timedelta(days=1), snoozed_until=TODAY+timedelta(days=1))
        cls.archived = create('ARCHIVED EXCLUDED', when=TODAY-timedelta(days=1), archived=True)
        cls.trashed = create('TRASHED EXCLUDED', when=TODAY-timedelta(days=1))
        cls.trashed.trashed_at=NOW; cls.trashed.save(update_fields=['trashed_at'])
        cls.missing = create('NO ACTIVITY OR ACTION')
        cls.lead = create('OTHER SECTION EXCLUDED', when=TODAY-timedelta(days=1), section='leads')
        cls.second_app = create('SECOND WORKSPACE DATA', workspace=cls.second, when=TODAY)
        cls.foreign_app = create('FOREIGN PRIVATE DATA', workspace=cls.foreign, when=TODAY)

    def setUp(self):
        self.clock = patch('core.services.dj_timezone.now', return_value=NOW)
        self.clock.start(); self.addCleanup(self.clock.stop)
        self.client.force_login(self.owner)

    def url(self, workspace=None):
        return reverse('web:attention', args=[(workspace or self.ws).pk])

    def page(self, data=None, workspace=None):
        return self.client.get(self.url(workspace), data or {})

    def snapshot(self):
        models=[Application, Override, StatusHistory, Workspace, MfaDevice, Document, CategoryMembership]
        return {m._meta.label: hashlib.sha256(json.dumps(list(m.objects.order_by('pk').values()),
            cls=DjangoJSONEncoder,sort_keys=True).encode()).hexdigest() for m in models}

    def ids(self, response):
        return [r['id'] for r in response.context['rows']]

    def test_route_shell_and_scoped_authority_parity(self):
        response=self.page()
        self.assertEqual(self.url(), f'/app/w/{self.ws.pk}/attention/')
        expected=needs_attention(load_applications(Application.objects.live().filter(
            workspace=self.ws,section='applications').order_by('pk')))
        self.assertEqual(self.ids(response), [r['id'] for r in expected])
        self.assertTemplateUsed(response,'web/base.html')
        self.assertContains(response,'Follow-ups &amp; attention')
        self.assertContains(response,'aria-label="Needs Attention"')
        self.assertEqual(next(n for n in response.context['nav'] if n['active'])['key'],'attention')
        self.assertContains(response,'aria-label="Follow-up filters"')

    def test_exclusions_match_authority_without_changing_api_section_scope(self):
        response=self.page({'archived':'1'})
        for row in [self.future,self.snoozed,self.archived,self.trashed,self.missing,self.lead,
                    self.second_app,self.foreign_app]:
            self.assertNotIn(row.pk,self.ids(response))
            self.assertNotContains(response,row.company)
        self.assertFalse(response.context['query_state'].archived)
        api=self.client.get(f'/api/workspaces/{self.ws.pk}/attention/')
        self.assertEqual(api.status_code,200)
        self.assertIn(self.lead.pk,[r['id'] for r in api.json()])
        self.assertNotIn(self.foreign_app.pk,[r['id'] for r in api.json()])

    def test_existing_flags_are_the_only_attention_reasons(self):
        response=self.page()
        rows={r['id']:r for r in response.context['rows']}
        self.assertTrue(rows[self.both.pk]['next_action_due'] and rows[self.both.pk]['is_stale'])
        self.assertTrue(rows[self.today.pk]['next_action_due'])
        self.assertFalse(rows[self.today.pk]['is_stale'])
        self.assertEqual(rows[self.today.pk]['effective_status'],'ghosted')
        self.assertContains(response,'Quiet activity')
        self.assertNotContains(response,'Overdue')

    def test_default_sort_retains_due_then_longest_quiet_authority(self):
        rows=self.page().context['rows']
        self.assertEqual(rows[0]['id'],self.both.pk)
        flags=[r['next_action_due'] for r in rows]
        self.assertEqual(flags, sorted(flags, reverse=True))
        self.assertGreater(self.ids(self.page()).index(self.quiet.pk),self.ids(self.page()).index(self.due.pk))

    def test_company_and_role_search_preserves_unicode_and_alias_projection(self):
        response=self.page({'q':self.query})
        self.assertEqual(self.ids(response),[self.due.pk])
        self.assertEqual(response.context['query_state'].q,self.query)
        CompanyAlias.objects.create(workspace=self.ws,alias=self.query,canonical='Canonical Research')
        self.assertEqual(self.ids(self.page({'q':'canonical research'})),[self.due.pk])
        self.assertEqual(len(self.page({'q':'RESEARCH ANALYST'}).context['rows']),6)

    def test_status_and_reason_filters_only_subset_authoritative_queue(self):
        self.assertEqual(set(self.ids(self.page({'status':['ghosted','interviewing']}))),{self.today.pk,self.both.pk})
        due=self.page({'attention':'due'}).context['rows']
        quiet=self.page({'attention':'stale'}).context['rows']
        self.assertTrue(due and all(r['next_action_due'] for r in due))
        self.assertTrue(quiet and all(r['is_stale'] for r in quiet))
        self.assertIn(self.both.pk,[r['id'] for r in due])
        self.assertIn(self.both.pk,[r['id'] for r in quiet])

    def test_existing_company_quiet_and_recent_sorts(self):
        rows=self.page({'sort':'company'}).context['rows']
        names=[r['effective_company'].lower() for r in rows]
        self.assertEqual(names,sorted(names))
        rows=self.page({'sort':'quiet'}).context['rows']
        days=[r['days_since_activity'] if r['days_since_activity'] is not None else -1 for r in rows]
        self.assertEqual(days,sorted(days,reverse=True))
        o=Override.objects.get(application=self.today);o.date_applied_mode='manual';o.date_applied=TODAY;o.save()
        self.assertEqual(self.ids(self.page({'sort':'recent'}))[0],self.today.pk)

    def test_malformed_filters_and_selection_are_safely_normalized(self):
        response=self.page({'origin':'https://outside.invalid/','selected':str(self.foreign_app.pk),
            'status':['invalid','applied','applied'],'attention':'upcoming','sort':'unsafe','archived':'1'})
        state=response.context['query_state']
        self.assertEqual((state.origin,state.selected,state.status,state.attention,state.sort,state.archived),
            ('attention',None,('applied',),'','priority',False))
        self.assertNotContains(response,'outside.invalid')
        self.assertNotContains(response,'selected='+str(self.foreign_app.pk))

    def test_get_and_head_do_not_mutate_business_state_or_revisions(self):
        before=self.snapshot()
        with CaptureQueriesContext(connection) as queries:
            response=self.page()
            head=self.client.head(self.url())
        self.assertEqual(head.status_code,200);self.assertEqual(head.content,b'')
        self.assertEqual(before,self.snapshot())
        self.assertFalse(any(q['sql'].lstrip().upper().startswith(('INSERT','UPDATE','DELETE')) for q in queries))
        self.assertIn('no-store',response['Cache-Control'])
        self.assertContains(response,'data-private-actor=')

    def test_no_attention_mutations_and_csrf_contract_is_preserved(self):
        browser=Client(enforce_csrf_checks=True);browser.force_login(self.owner)
        browser.get(self.url());before=self.snapshot()
        self.assertEqual(browser.post(self.url(),{'action':'snooze'}).status_code,403)
        token=browser.cookies['csrftoken'].value
        self.assertEqual(browser.post(self.url(),{'action':'snooze'},HTTP_X_CSRFTOKEN=token).status_code,405)
        self.assertEqual(browser.put(self.url(),data='{}',content_type='application/json',HTTP_X_CSRFTOKEN=token).status_code,405)
        self.assertEqual(before,self.snapshot())

    def test_login_and_workspace_ownership_are_enforced_before_projection(self):
        with patch('web.attention_views.load_applications') as service:
            response=self.page(workspace=self.foreign)
            self.assertEqual(response.status_code,404);service.assert_not_called()
        self.assertNotContains(response,'FOREIGN PRIVATE DATA',status_code=404)
        self.assertEqual(self.client.get('/app/w/999999/attention/').status_code,404)
        self.client.logout()
        self.assertEqual(self.page().status_code,302)

    @override_settings(MFA_REQUIRED=True)
    def test_pending_mfa_and_enrollment_required_sessions_cannot_read_queue(self):
        for enrolled in [False,True]:
            if enrolled:MfaDevice.objects.create(user=self.owner,secret_encrypted='unread-fictional-secret',confirmed_at=NOW)
            self.client.logout();self.client.post('/api/auth/login',{'username':self.owner.username,'password':'disposable-password'})
            before=self.snapshot();response=self.page()
            self.assertEqual(response.status_code,302)
            self.assertNotIn(self.query,response.content.decode())
            self.assertEqual(before,self.snapshot())

    def test_workspace_calendar_controls_due_snooze_and_activity_boundaries(self):
        west=Workspace.objects.create(owner=self.owner,name='Pacific boundary',calendar_timezone='America/Los_Angeles')
        app=Application.objects.create(workspace=west,company='Not due locally',section='applications')
        Override.objects.create(application=app,next_action_date=TODAY)
        old=Application.objects.create(workspace=west,company='Not 21 locally',section='applications',
            status='applied',last_activity=datetime(2026,11,1,12,tzinfo=dt_timezone.utc))
        utc=Application.objects.create(workspace=self.ws,company='21 in UTC',section='applications',
            status='applied',last_activity=old.last_activity)
        snoozed=Application.objects.create(workspace=west,company='Tomorrow locally',section='applications')
        Override.objects.create(application=snoozed,next_action_date=TODAY-timedelta(days=1),snoozed_until=TODAY)
        with timezone.override('Asia/Tokyo'):
            self.assertEqual(self.ids(self.page(workspace=west)),[])
            response=self.page();self.assertIn(utc.pk,self.ids(response));self.assertIn(self.today.pk,self.ids(response))
        self.assertContains(response,'datetime="2026-11-22"')

    def test_snooze_ends_today_and_missing_action_text_do_not_change_membership(self):
        response=self.page()
        self.assertIn(self.expired.pk,self.ids(response))
        self.assertContains(response,'No next action set.')
        self.assertContains(response,'No next action date set.')
        self.assertContains(response,'No activity date recorded.')
        self.assertNotIn(self.missing.pk,self.ids(response))

    def test_empty_and_filtered_states_have_safe_navigation(self):
        empty=Workspace.objects.create(owner=self.owner,name='Empty')
        self.assertContains(self.page(workspace=empty),'No applications need attention')
        response=self.page({'q':'No matching company','selected':self.foreign_app.pk,'attention':'due'})
        self.assertContains(response,'No follow-ups match these filters')
        clear=self.client.get(self.url()+response.context['clear_filters_href'])
        self.assertEqual((clear.context['query_state'].q,clear.context['query_state'].attention),('',''))
        self.assertIsNone(clear.context['query_state'].selected)

    def test_detail_edit_and_back_links_round_trip_normalized_queue_context(self):
        params={'q':self.query,'status':['applied','ghosted'],'attention':'due','sort':'company','view':'kanban'}
        response=self.page(params);row=response.context['rows'][0];before=self.snapshot()
        detail=self.client.get(row['detail_href']);self.assertContains(detail,'Back to follow-ups')
        edit=self.client.get(row['edit_href']);self.assertEqual(edit.status_code,200)
        for page in [detail,edit]:
            state=page.context['query_state'];self.assertEqual((state.origin,state.attention,state.status),('attention','due',('applied','ghosted')))
            back=page.context['return_href'];self.assertEqual(urlsplit(back).path,self.url())
            self.assertNotIn('selected',parse_qs(urlsplit(back).query))
            self.assertEqual(self.ids(self.client.get(back)),[self.due.pk])
        pipeline=parse_qs(urlsplit(detail.context['kanban_href']).query)
        self.assertNotIn('origin',pipeline);self.assertNotIn('attention',pipeline)
        self.assertEqual(pipeline['view'],['kanban'])
        self.assertEqual(before,self.snapshot())

    def test_existing_edit_save_retains_attention_return_context(self):
        row=self.page({'q':self.query,'attention':'due'}).context['rows'][0]
        page=self.client.get(row['edit_href']);form=page.context['form']
        saved=self.client.post(row['edit_href'],{'expected_revision':form['expected_revision'].value(),'notes':'Existing authorized native edit'})
        self.assertEqual(saved.status_code,303)
        detail=self.client.get(saved['Location'])
        self.assertContains(detail,'Back to follow-ups')
        self.assertEqual(self.ids(self.client.get(detail.context['return_href'])),[self.due.pk])

    def test_workspace_switch_links_are_owned_and_drop_record_selection(self):
        response=self.page({'q':self.query,'selected':self.due.pk})
        self.assertContains(response,self.url(self.second))
        self.assertNotContains(response,self.url(self.foreign))
        self.assertNotContains(response,'SECOND WORKSPACE DATA')
        other=self.page(workspace=self.second)
        self.assertEqual(self.ids(other),[self.second_app.pk])
        self.assertNotIn(self.second_app.pk,self.ids(self.page()))

    def test_user_controlled_text_is_escaped_in_rows_and_filters(self):
        unsafe='<script>alert("attention")</script>'
        o=Override.objects.get(application=self.due);o.next_action=unsafe;o.save()
        response=self.page();self.assertNotContains(response,unsafe);self.assertContains(response,'&lt;script&gt;')
        response=self.page({'q':'"><script>alert(1)</script>'})
        self.assertNotContains(response,'<script>alert(1)</script>')
        self.assertContains(response,'&lt;script&gt;')

    def test_pipeline_ignores_queue_only_navigation_metadata(self):
        response=self.client.get(reverse('web:pipeline',args=[self.ws.pk]),
            {'origin':'attention','attention':'stale','sort':'priority'})
        state=response.context['query_state']
        self.assertEqual((state.origin,state.attention,state.sort),('','','recent'))
