"""Native workspace presentation and existing sole-writer ownership contracts."""
import json
from unittest.mock import patch

from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.db.models.fields.files import FileDescriptor

from accounts.models import User, Workspace
from applications.models import Application, CompanyAlias, Override
from documents.models import Category, CategoryMembership, Document


@override_settings(JTH_GATEWAY=False, MFA_REQUIRED=False)
class WorkspacePageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner=User.objects.create_user('workspace-native-owner')
        cls.other=User.objects.create_user('workspace-native-other')
        cls.empty=User.objects.create_user('workspace-native-empty')
        cls.first=Workspace.objects.create(owner=cls.owner,name='Research workspace')
        cls.second=Workspace.objects.create(owner=cls.owner,name='Second workspace')
        cls.foreign=Workspace.objects.create(owner=cls.other,name='FOREIGN PRIVATE WORKSPACE')
        cls.app=Application.objects.create(workspace=cls.first,company='PRIVATE APPLICATION')
        Override.objects.create(application=cls.app,notes='PRIVATE NOTES')
        cls.category=Category.objects.create(workspace=cls.first,name='PRIVATE CATEGORY',section='network')
        CategoryMembership.objects.create(application=cls.app,category=cls.category)
        CompanyAlias.objects.create(workspace=cls.first,alias='PRIVATE RAW',canonical='PRIVATE DISPLAY')
        Document.objects.create(workspace=cls.first,application=cls.app,filename='PRIVATE FILE.pdf',file='PRIVATE STORE',size=1)

    def setUp(self):
        self.client.force_login(self.owner)
        guard=patch.object(FileDescriptor,'__get__',side_effect=AssertionError('Workspace UI never touches storage'))
        guard.start();self.addCleanup(guard.stop)

    def url(self,workspace=None):
        return reverse('web:workspace-rename',args=[workspace.pk]) if workspace else reverse('web:workspaces')

    def post(self,data,workspace=None,client=None,**extra):
        path=reverse('workspace-rename',args=[workspace.pk]) if workspace else reverse('workspace-list')
        return (client or self.client).post(path,json.dumps(data),content_type='application/json',**extra)

    def child_snapshot(self):
        return {model._meta.label:list(model.objects.order_by('pk').values()) for model in
            [Application,CompanyAlias,Override,Category,CategoryMembership,Document]}

    def test_read_only_metadata_and_head_have_no_domain_or_selection_writes(self):
        before=list(Workspace.objects.order_by('pk').values());children=self.child_snapshot();session=dict(self.client.session)
        for path in [self.url(),self.url(self.first),self.url()+f'?workspace={self.first.pk}']:
            response=self.client.get(path)
            self.assertEqual(response.status_code,200);self.assertIn('no-store',response['Cache-Control'])
            self.assertTemplateUsed(response,'web/base.html');self.assertEqual(self.client.head(path).content,b'')
            for text in ['PRIVATE APPLICATION','PRIVATE NOTES','PRIVATE CATEGORY','PRIVATE FILE','PRIVATE STORE','FOREIGN PRIVATE']:
                self.assertNotContains(response,text)
            self.assertNotContains(response,'input type="file"')
        self.assertEqual(list(Workspace.objects.order_by('pk').values()),before)
        self.assertEqual(self.child_snapshot(),children);self.assertEqual(dict(self.client.session),session)

    def test_list_reuses_read_metadata_and_server_owned_selection(self):
        page=self.client.get(self.url(),{'workspace':self.first.pk,'next':'https://evil.test','owner':self.other.pk})
        self.assertEqual({r['id'] for r in page.context['workspace_records']},{self.first.pk,self.second.pk})
        self.assertEqual([r['id'] for r in page.context['workspace_records'] if r['selected']],[self.first.pk])
        for row in page.context['workspace_records']:
            self.assertEqual(set(row),{'id','name','created_at','calendar_timezone','selected','select_href','rename_href'})
            self.assertEqual(row['select_href'],reverse('web:pipeline',args=[row['id']]))
            self.assertEqual(row['rename_href'],reverse('web:workspace-rename',args=[row['id']])+f'?workspace={self.first.pk}')
        self.assertNotContains(page,'evil.test')

    def test_no_implicit_selection_and_independent_tabs(self):
        self.assertIsNone(self.client.get(self.url()).context['workspace'])
        other=Client();other.force_login(self.owner)
        self.assertEqual(self.client.get(self.url(),{'workspace':self.first.pk}).context['workspace'],self.first)
        self.assertEqual(other.get(self.url(),{'workspace':self.second.pk}).context['workspace'],self.second)
        self.assertEqual(self.client.get(self.url(),{'workspace':self.first.pk}).context['workspace'],self.first)
        self.assertNotIn('workspace',self.client.session)

    def test_create_form_uses_name_only_existing_transport_and_explicit_confirmation(self):
        page=self.client.get(self.url())
        self.assertEqual(set(page.context['form'].fields),{'name','confirmed'})
        self.assertEqual(page.context['form'].fields['name'].widget.attrs['maxlength'],255)
        self.assertEqual(page.context['workspace_config'],{'actor':str(self.owner.pk),'selected':None,'target':None,'overview_href':self.url(),'available':True})
        for text in ['csrfmiddlewaretoken','/workspace-context.js','/api-client.js','web/workspace.js','Names may repeat','Submitting again can create another workspace','disabled']:
            self.assertContains(page,text)

    def test_rename_target_is_distinct_from_selected_navigation_context(self):
        page=self.client.get(self.url(self.second),{'workspace':self.first.pk})
        self.assertEqual(page.context['target_workspace'],self.second)
        self.assertEqual(page.context['workspace'],self.first)
        self.assertEqual(page.context['form']['name'].value(),self.second.name)
        self.assertEqual(page.context['workspace_config']['target'],str(self.second.pk))
        self.assertEqual(page.context['workspace_config']['selected'],str(self.first.pk))
        self.assertContains(page,'saving replaces its current name')

    def test_missing_foreign_and_malformed_scope_are_non_disclosing(self):
        for ident in [0,999999,self.foreign.pk]:
            self.assertEqual(self.client.get(reverse('web:workspace-rename',args=[ident])).status_code,404)
        for value in ['', '0','-1','1.0','01','１２','9'*25,str(self.foreign.pk),'999999']:
            for path in [self.url(),self.url(self.first)]:
                response=self.client.get(path,{'workspace':value})
                self.assertEqual(response.status_code,404)
                self.assertNotContains(response,'FOREIGN PRIVATE',status_code=404)
        self.assertEqual(self.post({'name':'Hijack'},self.foreign).status_code,404)
        self.assertEqual(self.client.post('/api/workspaces/999999/rename/',{'name':'Missing'}).status_code,404)

    def test_native_routes_never_provide_parallel_mutations(self):
        before=list(Workspace.objects.order_by('pk').values())
        for path in [self.url(),self.url(self.first)]:
            self.assertEqual(self.client.post(path,{'name':'Not a native POST writer'}).status_code,405)
        self.assertEqual(list(Workspace.objects.order_by('pk').values()),before)

    def test_existing_creation_assigns_owner_trims_and_returns_navigation_identity(self):
        children=self.child_snapshot()
        response=self.post({'name':'  New workspace  ','owner':self.other.pk,'calendar_timezone':'Pacific/Auckland'})
        self.assertEqual(response.status_code,201)
        self.assertEqual(set(response.json()),{'id','name','created_at','calendar_timezone'})
        row=Workspace.objects.get(pk=response.json()['id']);self.assertEqual(row.owner,self.owner)
        self.assertEqual(row.name,'New workspace');self.assertEqual(row.calendar_timezone,'UTC')
        self.assertEqual(self.client.get(reverse('web:pipeline',args=[row.pk])).status_code,200)
        self.assertEqual(self.child_snapshot(),children)

    def test_existing_duplicate_names_are_distinct_not_idempotent_request_replays(self):
        ids=[self.post({'name':self.first.name},HTTP_IDEMPOTENCY_KEY='synthetic-same-key').json()['id'] for _ in range(2)]
        self.assertEqual(len(set(ids+[self.first.pk])),3)
        self.assertEqual(Workspace.objects.filter(owner=self.owner,name=self.first.name).count(),3)

    def test_existing_invalid_inputs_return_field_errors_without_writes(self):
        before=list(Workspace.objects.order_by('pk').values())
        for name in ['', '   ',None,True,[],{},'x'*256,'bad\x00name']:
            for target in [None,self.first]:
                response=self.post({'name':name},target)
                self.assertEqual(response.status_code,400);self.assertIn('name',response.json())
        self.assertEqual(list(Workspace.objects.order_by('pk').values()),before)

    def test_rename_only_changes_name_preserves_owner_dates_children_and_last_write_behavior(self):
        before=list(Workspace.objects.order_by('pk').values());children=self.child_snapshot()
        for name in [self.second.name,'Another tab','Final deliberate rename']:
            response=self.post({'name':name,'owner':self.other.pk},self.first)
            self.assertEqual(response.status_code,200);self.assertEqual(response.json()['id'],self.first.pk)
        after=list(Workspace.objects.order_by('pk').values());after[0]['name']=before[0]['name']
        self.assertEqual(after,before);self.assertEqual(self.child_snapshot(),children)
        self.assertEqual(self.post({},self.first).status_code,200)  # existing partial-update no-op

    def test_anonymous_pending_mfa_and_completed_mfa_boundaries(self):
        anonymous=Client()
        for path in [self.url(),self.url(self.first)]:self.assertEqual(anonymous.get(path).status_code,302)
        self.assertEqual(self.post({'name':'Anonymous'},client=anonymous).status_code,401)
        with override_settings(MFA_REQUIRED=True):
            for path in [self.url(),self.url(self.first)]:self.assertEqual(self.client.get(path).status_code,302)
            self.assertEqual(self.post({'name':'Pending'}).status_code,403)
            self.assertEqual(self.post({'name':'Pending'},self.first).status_code,403)
            session=self.client.session;session['mfa_verified']=True;session.save()  # disposable completed-MFA fixture
            self.assertEqual(self.client.get(self.url()).status_code,200)
            self.assertEqual(self.post({'name':'Verified'}).status_code,201)

    def test_csrf_is_required_for_both_existing_api_writers(self):
        browser=Client(enforce_csrf_checks=True);browser.force_login(self.owner)
        self.assertEqual(self.post({'name':'No CSRF'},client=browser).status_code,403)
        self.assertEqual(self.post({'name':'No CSRF'},self.first,client=browser).status_code,403)
        token=browser.get('/api/auth/csrf').json()['csrfToken']
        self.assertEqual(self.post({'name':'Valid CSRF'},client=browser,HTTP_X_CSRFTOKEN=token).status_code,201)
        self.assertEqual(self.post({'name':'Valid rename'},self.first,client=browser,HTTP_X_CSRFTOKEN=token).status_code,200)

    def test_labels_and_config_are_safely_escaped(self):
        self.first.name='</script><img src=x onerror=alert(1)>';self.first.save(update_fields=['name'])
        for path in [self.url(),self.url(self.first)]:
            page=self.client.get(path);self.assertNotContains(page,'<img src=x');self.assertContains(page,'&lt;')

    def test_no_workspace_home_has_native_creation_and_preserved_fallback_without_creating(self):
        self.client.force_login(self.empty)
        page=self.client.get(reverse('web:home'))
        self.assertContains(page,'No tracker yet');self.assertContains(page,self.url())
        self.assertNotContains(page,'/app/w/');self.assertFalse(self.empty.workspaces.exists())
        page=self.client.get(self.url());self.assertContains(page,'No workspaces yet')
        self.assertEqual(page.context['workspace_records'],[]);self.assertFalse(self.empty.workspaces.exists())

    def test_management_integration_preserves_existing_switch_links_and_reserved_controls(self):
        page=self.client.get(reverse('web:pipeline',args=[self.first.pk]))
        self.assertContains(page,self.url()+f'?workspace={self.first.pk}')
        self.assertContains(page,reverse('web:pipeline',args=[self.second.pk]))
        self.assertNotContains(page,'/app/workspaces/new/')
        self.assertContains(page,'aria-disabled="true" title="Coming soon">+ Start Fresh')
        self.assertNotContains(page,'Delete workspace');self.assertNotContains(page,'Transfer ownership')

    def test_empty_account_can_deliberately_create_its_first_workspace(self):
        self.client.force_login(self.empty)
        before=self.child_snapshot()
        created=self.post({'name':'First workspace'})
        self.assertEqual(created.status_code,201)
        workspace=Workspace.objects.get(pk=created.json()['id'])
        self.assertEqual(workspace.owner,self.empty)
        self.assertEqual(self.client.get(reverse('web:pipeline',args=[workspace.pk])).status_code,200)
        self.assertEqual(self.child_snapshot(),before)


from gateway.tests_forms import FormHelpers, TEMPLATES  # noqa: E402


@override_settings(JTH_GATEWAY=True, ROOT_URLCONF='gateway.tests_forms', MFA_REQUIRED=False, TEMPLATES=TEMPLATES)
class GatewayWorkspacePageTests(FormHelpers, TestCase):
    def test_existing_gateway_binding_supports_creation_without_legacy_rename_fallback(self):
        fields=self.fields('/app/workspaces/',ident='workspace-name-form')
        self.binding=fields['_jth_context']
        original_binding=self.binding
        created=self.api('/api/workspaces/',{'name':'Gateway native workspace'})
        self.assertEqual(created.status_code,201,created.content)
        target=Workspace.objects.get(pk=created.json()['id']);self.assertEqual(target.owner,self.a)
        self.assertEqual(self.binding,original_binding)
        from django.urls import resolve
        from gateway.views import proxy
        self.assertEqual(resolve(f'/api/workspaces/{target.pk}/rename/').func,proxy)
        with patch('gateway.views._connect',side_effect=AssertionError('Native workspace pages never enter the legacy writer')):
            page=self.client.get(f'/app/workspaces/{target.pk}/rename/?workspace={self.workspace.pk}')
            self.assertEqual(page.status_code,200);self.assertNotContains(page,'formB')
            self.assertContains(page,'Rename unavailable');self.assertNotContains(page,'id="workspace-name-form"')
            self.assertNotContains(page,'web/workspace.js');self.assertFalse(page.context['workspace_write_available'])
            page=self.client.get('/app/workspaces/')
            self.assertTrue(page.context['workspace_write_available'])
            self.assertTrue(all(row['rename_href'] is None for row in page.context['workspace_records']))
        self.assertEqual(Application.objects.get(pk=self.application.pk).workspace_id,self.workspace.pk)

    def test_missing_or_stale_gateway_binding_and_csrf_cannot_mutate_workspaces(self):
        before=list(Workspace.objects.order_by('pk').values())
        unbound=self.client.post('/api/workspaces/',json.dumps({'name':'Unbound'}),content_type='application/json',HTTP_X_CSRFTOKEN=self.csrf())
        self.assertEqual(unbound.status_code,409)
        no_csrf=self.client.post('/api/workspaces/',json.dumps({'name':'No CSRF'}),content_type='application/json',HTTP_X_JTH_CONTEXT=self.binding)
        self.assertEqual(no_csrf.status_code,403)
        stale=self.binding;self.login('formB')
        response=self.client.post('/api/workspaces/',json.dumps({'name':'Stale'}),
            content_type='application/json',HTTP_X_CSRFTOKEN=self.csrf(),HTTP_X_JTH_CONTEXT=stale)
        self.assertEqual(response.status_code,409)
        self.assertEqual(list(Workspace.objects.order_by('pk').values()),before)
