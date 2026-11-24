"""Company display UI and unchanged alias APIs never rewrite record identity/data."""
import json
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.db.models.fields.files import FileDescriptor
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, Workspace, MfaDevice
from applications.models import Application, CompanyAlias, Override, StatusHistory
from core.models import ApplicationRequestIntent, HubSettings
from documents.models import Category, CategoryMembership, Document, DocumentOverride, DocumentExtraction


@override_settings(JTH_GATEWAY=False, MFA_REQUIRED=False)
class CompanyPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner=User.objects.create_user('company-owner')
        cls.other=User.objects.create_user('company-other')
        cls.ws=Workspace.objects.create(owner=cls.owner,name='Company research')
        cls.second=Workspace.objects.create(owner=cls.owner,name='Second workspace')
        cls.foreign=Workspace.objects.create(owner=cls.other,name='FOREIGN WORKSPACE')
        cls.app=Application.objects.create(workspace=cls.ws,company='Acme Inc',role_label='Analyst',section='applications')
        cls.repeat=Application.objects.create(workspace=cls.ws,company='Acme Inc',role_label='Analyst',section='applications')
        cls.alternate=Application.objects.create(workspace=cls.ws,company='ACME, Inc.',role_label='Engineer',section='applications')
        cls.credential=Application.objects.create(workspace=cls.ws,company='Credential Co',section='credentials')
        cls.personal=Application.objects.create(workspace=cls.ws,company='PERSONAL COMPANY',section='personal')
        cls.archived=Application.objects.create(workspace=cls.ws,company='ARCHIVED COMPANY',section='applications')
        Override.objects.create(application=cls.archived,archived=True,notes='PRIVATE NOTES')
        cls.trashed=Application.objects.create(workspace=cls.ws,company='TRASH COMPANY',section='applications',trashed_at=timezone.now())
        cls.foreign_app=Application.objects.create(workspace=cls.foreign,company='Acme Inc',section='applications')
        cls.second_app=Application.objects.create(workspace=cls.second,company='Acme Inc',section='applications')
        cls.unknown=Application.objects.create(workspace=cls.ws,company='UNKNOWN SECTION COMPANY',section='unsupported-secret')
        cls.spaced=Application.objects.create(workspace=cls.ws,company=' Retained spaced label ',section='credentials')
        cls.blank=Application.objects.create(workspace=cls.ws,company='',section='credentials')
        for workspace,alias,canonical in [(cls.ws,'Acme Inc','Acme Group'),
            (cls.ws,'PERSONAL COMPANY','PERSONAL DISPLAY'),(cls.ws,'ARCHIVED COMPANY','ARCHIVED DISPLAY'),
            (cls.ws,'TRASH COMPANY','TRASH DISPLAY'),(cls.ws,'UNLINKED ALIAS','UNLINKED DISPLAY'),
            (cls.second,'Acme Inc','SECOND DISPLAY'),(cls.foreign,'Acme Inc','FOREIGN DISPLAY')]:
            CompanyAlias.objects.create(workspace=workspace,alias=alias,canonical=canonical)
        cls.category=Category.objects.create(workspace=cls.ws,name='Archived organization',section='network',archived=True)
        CategoryMembership.objects.create(application=cls.app,category=cls.category)
        Document.objects.create(workspace=cls.ws,application=cls.app,filename='PRIVATE FILE NAME.pdf',
                                file='private-store/DO NOT READ',content_hash='PRIVATE HASH',size=3)

    def setUp(self):
        self.client.force_login(self.owner)
        for target in ['core.views.ManageView.get','documents.serializers.DocumentSerializer.to_representation',
                       'applications.derivation.derive_application']:
            guard=patch(target,side_effect=AssertionError('Company metadata never proxies Manage, serializes files or derives'))
            guard.start();self.addCleanup(guard.stop)
        guard=patch.object(FileDescriptor,'__get__',side_effect=AssertionError('No file access'))
        guard.start();self.addCleanup(guard.stop)

    def url(self,kind='companies',app=None,workspace=None):
        args=[(workspace or self.ws).pk]
        if kind!='companies':args.append((app or self.app).pk)
        return reverse('web:'+kind,args=args)

    def snapshot(self):
        return {model._meta.label:list(model.objects.order_by('pk').values()) for model in [
            Workspace,Application,CompanyAlias,Override,StatusHistory,Category,CategoryMembership,
            Document,DocumentOverride,DocumentExtraction,MfaDevice,ApplicationRequestIntent,HubSettings]}

    def api(self,operation='merge',data=None,client=None,workspace=None):
        return (client or self.client).post(reverse('manage-'+operation,args=[(workspace or self.ws).pk]),
            json.dumps(data or {'names':['Acme Inc'],'canonical':'Corrected Group'}),content_type='application/json')

    def test_metadata_get_head_never_write_domain_or_access_documents(self):
        before=self.snapshot()
        for kind in ['companies','company-detail','company-alias']:
            page=self.client.get(self.url(kind))
            self.assertEqual(page.status_code,200)
            self.assertIn('no-store',page['Cache-Control'])
            self.assertContains(page,'data-private-actor=')
            self.assertTemplateUsed(page,'web/base.html')
            for text in ['PRIVATE NOTES','PRIVATE FILE NAME','DO NOT READ','PRIVATE HASH','FOREIGN DISPLAY']:
                self.assertNotContains(page,text)
            self.assertEqual(self.client.head(self.url(kind)).content,b'')
        self.assertEqual(before,self.snapshot())

    def test_overview_uses_existing_effective_names_and_preserves_repeated_attempts(self):
        page=self.client.get(self.url())
        row=next(c for c in page.context['companies'] if c['name']=='Acme Group')
        self.assertEqual(row['count'],2)
        self.assertEqual(row['raw_names'],['Acme Inc'])
        self.assertEqual(page.context['aliases'],[{'alias':'Acme Inc','canonical':'Acme Group',
            'href':self.url('company-alias',self.repeat)}])
        self.assertTrue(any(set(s['labels'])=={'Acme Inc','ACME, Inc.'} for s in page.context['suggestions']))
        self.assertEqual(next(n['key'] for n in page.context['nav'] if n['active']),'companies')

    def test_archive_personal_trash_unknown_sections_and_unlinked_aliases_stay_out(self):
        page=self.client.get(self.url())
        for text in ['PERSONAL COMPANY','PERSONAL DISPLAY','ARCHIVED COMPANY','ARCHIVED DISPLAY',
                     'TRASH COMPANY','TRASH DISPLAY','UNKNOWN SECTION COMPANY','UNLINKED ALIAS','UNLINKED DISPLAY']:
            self.assertNotContains(page,text)
        included=self.client.get(self.url(),{'archived':'1','personal':'1'})
        self.assertContains(included,'PERSONAL DISPLAY')
        self.assertContains(included,'ARCHIVED DISPLAY')
        self.assertNotContains(included,'TRASH DISPLAY')
        self.assertNotContains(included,'UNLINKED DISPLAY')

    def test_one_level_mapping_does_not_flatten_alias_chains(self):
        a=Application.objects.create(workspace=self.ws,company='A',section='applications')
        b=Application.objects.create(workspace=self.ws,company='B',section='applications')
        CompanyAlias.objects.create(workspace=self.ws,alias='A',canonical='B')
        CompanyAlias.objects.create(workspace=self.ws,alias='B',canonical='C')
        self.assertEqual(self.client.get(self.url('company-detail',a)).context['company_name'],'B')
        self.assertEqual(self.client.get(self.url('company-detail',b)).context['company_name'],'C')
        self.assertEqual([r['id'] for r in self.client.get(self.url('company-detail',a)).context['members']],[a.pk])

    def test_search_matches_raw_and_effective_labels_only_in_included_records(self):
        self.assertEqual([c['name'] for c in self.client.get(self.url(),{'q':'acme group'}).context['companies']],['Acme Group'])
        self.assertEqual(len(self.client.get(self.url(),{'q':'ACME'}).context['companies']),2)
        self.assertEqual(self.client.get(self.url(),{'q':'PRIVATE FILE NAME'}).context['companies'],[])
        self.assertEqual(self.client.get(self.url(),{'q':'PERSONAL'}).context['companies'],[])
        self.assertEqual(len(self.client.get(self.url(),{'q':'PERSONAL','personal':'1'}).context['companies']),1)

    def test_detail_uses_live_owned_record_anchor_and_only_supported_record_links(self):
        page=self.client.get(self.url('company-detail'))
        self.assertEqual([r['id'] for r in page.context['members']],[self.app.pk,self.repeat.pk])
        self.assertContains(page,'Original company label')
        self.assertEqual(set(page.context['members'][0]),{'id','company','effective_company','role_label','section',
            'archived','section_label','detail_href','browse_href','alias_href'})
        page=self.client.get(self.url('company-detail',self.credential))
        self.assertIsNone(page.context['members'][0]['detail_href'])
        self.assertNotContains(page,f'/applications/{self.credential.pk}/')

    def test_normalized_navigation_and_workspace_switching_never_accept_return_urls(self):
        query={'q':'Acme & Co','archived':'1','personal':'1','next':'https://evil.test','owner':str(self.other.pk)}
        page=self.client.get(self.url('company-alias'),query)
        expected={'q':['Acme & Co'],'archived':['1'],'personal':['1']}
        for key in ['group_href','form_action','companies_href']:
            self.assertEqual(parse_qs(urlsplit(page.context[key]).query),expected)
        for workspace in page.context['company_workspaces']:
            self.assertEqual(parse_qs(urlsplit(workspace['href']).query),expected)
            self.assertNotIn('/records/',workspace['href'])
        self.assertNotContains(page,'evil.test')
        self.assertEqual(self.client.get(self.url(),{'personal':'true','archived':'true'}).context['company_state'].url(),'')

    def test_unaddressable_retained_labels_are_read_only_without_normalized_wrong_target(self):
        for app in [self.spaced,self.blank]:
            page=self.client.get(self.url('company-alias',app))
            self.assertFalse(page.context['alias_supported'])
            self.assertContains(page,'cannot address this retained label exactly')
            self.assertNotContains(page,'id="company-alias-form"')
            self.assertNotContains(page,'web/company.js')

    def test_native_alias_page_has_no_parallel_post_write_path(self):
        before=self.snapshot()
        self.assertEqual(self.client.post(self.url('company-alias'),{'canonical':'Not a server form writer'}).status_code,405)
        self.assertEqual(self.client.post(self.url(),{}).status_code,405)
        self.assertEqual(before,self.snapshot())
        page=self.client.get(self.url('company-alias'))
        self.assertContains(page,'/workspace-context.js')
        self.assertContains(page,'/api-client.js')
        self.assertContains(page,'web/company.js')
        self.assertContains(page,'There is no stale-edit check')
        self.assertContains(page,'csrfmiddlewaretoken')
        self.assertContains(page,'disabled')
        self.assertEqual(page.context['form'].fields['canonical'].widget.attrs['maxlength'],255)

    def test_existing_alias_upsert_correction_and_removal_change_only_mapping(self):
        before=self.snapshot();before.pop('applications.CompanyAlias')
        original=CompanyAlias.objects.get(workspace=self.ws,alias='Acme Inc').pk
        for value in ['Corrected Group','Corrected Group','New display']:
            self.assertEqual(self.api(data={'names':['Acme Inc'],'canonical':value}).status_code,200)
            self.assertEqual(CompanyAlias.objects.get(workspace=self.ws,alias='Acme Inc').pk,original)
            self.assertEqual(self.client.get(self.url('company-detail')).context['company_name'],value)
        self.assertEqual(self.api('unmerge',{'alias':'Acme Inc'}).status_code,200)
        self.assertEqual(self.api('unmerge',{'alias':'Acme Inc'}).status_code,200)
        self.assertEqual(self.client.get(self.url('company-detail')).context['company_name'],'Acme Inc')
        after=self.snapshot();after.pop('applications.CompanyAlias')
        self.assertEqual(before,after)

    def test_existing_creation_trimming_and_source_equal_canonical_noop_are_preserved(self):
        self.assertEqual(self.api(data={'names':[' ACME, Inc. '],'canonical':' New group '}).status_code,200)
        self.assertEqual(CompanyAlias.objects.get(workspace=self.ws,alias='ACME, Inc.').canonical,'New group')
        self.assertEqual(self.api(data={'names':['Acme Inc'],'canonical':'Acme Inc'}).status_code,200)
        self.assertEqual(CompanyAlias.objects.get(workspace=self.ws,alias='Acme Inc').canonical,'Acme Group')

    def test_existing_validation_rejects_invalid_payloads_without_mapping_changes(self):
        before=self.snapshot()
        for data in [{'names':[],'canonical':'A'},{'names':['A'],'canonical':''},{'names':[''],'canonical':'A'},
                     {'names':['A'],'canonical':' \x00bad'},{'canonical':'A'}]:
            self.assertEqual(self.api(data=data).status_code,400)
        self.assertEqual(before,self.snapshot())

    def test_stale_alias_forms_follow_existing_last_successful_write_contract(self):
        page=self.client.get(self.url('company-alias'))
        self.assertNotIn('expected_revision',page.context['form'].fields)
        self.assertEqual(self.api(data={'names':['Acme Inc'],'canonical':'Another session'}).status_code,200)
        self.assertEqual(self.api(data={'names':['Acme Inc'],'canonical':'Deliberate older form save'}).status_code,200)
        self.assertEqual(CompanyAlias.objects.get(workspace=self.ws,alias='Acme Inc').canonical,'Deliberate older form save')
        self.assertEqual(Application.objects.get(pk=self.app.pk).company,'Acme Inc')

    def test_missing_foreign_archived_personal_and_trashed_anchors_are_non_disclosing(self):
        for app in [self.foreign_app,self.second_app,self.archived,self.personal,self.trashed,self.unknown]:
            for kind in ['company-detail','company-alias']:
                self.assertEqual(self.client.get(self.url(kind,app)).status_code,404)
        self.assertEqual(self.client.get(self.url(workspace=self.foreign)).status_code,404)
        for kind in ['company-detail','company-alias']:
            for ident in [0,999999]:
                self.assertEqual(self.client.get(reverse('web:'+kind,args=[self.ws.pk,ident])).status_code,404)
        self.assertEqual(self.client.get(self.url('company-detail',self.personal),{'personal':'1'}).status_code,200)
        self.assertEqual(self.client.get(self.url('company-detail',self.archived),{'archived':'1'}).status_code,200)
        self.assertEqual(self.api(workspace=self.foreign).status_code,404)
        self.assertEqual(self.api(data={'names':['Acme Inc'],'canonical':'A','workspace':self.second.pk}).status_code,400)
        self.assertEqual(CompanyAlias.objects.get(workspace=self.second,alias='Acme Inc').canonical,'SECOND DISPLAY')

    def test_anonymous_pending_mfa_and_csrf_protections(self):
        paths=[self.url(),self.url('company-detail'),self.url('company-alias')]
        anonymous=Client()
        for path in paths:self.assertEqual(anonymous.get(path).status_code,302)
        self.assertEqual(self.api(client=anonymous).status_code,401)
        with override_settings(MFA_REQUIRED=True):
            MfaDevice.objects.create(user=self.owner,confirmed_at=timezone.now(),secret_encrypted='unread-synthetic-fixture')
            for path in paths:self.assertEqual(self.client.get(path).status_code,302)
            self.assertEqual(self.api().status_code,403)
        browser=Client(enforce_csrf_checks=True);browser.force_login(self.owner)
        self.assertEqual(self.api(client=browser).status_code,403)

    def test_user_controlled_names_are_escaped_in_html_and_json_config(self):
        app=Application.objects.create(workspace=self.ws,section='applications',company='</script><img src=x onerror=alert(1)>')
        page=self.client.get(self.url('company-alias',app))
        self.assertNotContains(page,'</script><img src=x')
        self.assertContains(page,'&lt;/script&gt;')
        self.assertContains(page,'\\u003C/script\\u003E')
        page=self.client.get(self.url('company-detail',app))
        self.assertNotContains(page,'<img src=x')

    def test_empty_workspace_and_archived_category_do_not_invent_or_hide_company_records(self):
        empty=Workspace.objects.create(owner=self.owner,name='No company records')
        self.assertEqual(self.client.get(self.url(workspace=empty)).context['companies'],[])
        page=self.client.get(self.url('company-detail'))
        self.assertEqual(len(page.context['members']),2)
        self.category.trashed_at=timezone.now();self.category.save()
        self.assertEqual(len(self.client.get(self.url('company-detail')).context['members']),2)
