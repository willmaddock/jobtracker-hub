"""Native organization contracts: revision/review authority without file or business writes."""
import secrets
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.db import OperationalError
from django.db.models.fields.files import FileDescriptor
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, Workspace, MfaDevice
from applications.models import Application, Override, StatusHistory
from core.models import ApplicationRequestIntent
from documents import category_services
from documents.models import Category, CategoryMembership, Document, DocumentExtraction, DocumentOverride


@override_settings(JTH_GATEWAY=False, MFA_REQUIRED=False)
class CategoryPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user('organization-owner')
        cls.other = User.objects.create_user('organization-other')
        cls.ws = Workspace.objects.create(owner=cls.owner, name='Organized research')
        cls.second = Workspace.objects.create(owner=cls.owner, name='Second workspace')
        cls.foreign = Workspace.objects.create(owner=cls.other, name='FOREIGN WORKSPACE')
        cls.category = Category.objects.create(workspace=cls.ws, name='Research & roles', section='network', provenance={'private':'NEVER RENDER PROVENANCE'})
        cls.archived = Category.objects.create(workspace=cls.ws, name='ARCHIVED CATEGORY', section='misc', archived=True)
        cls.personal = Category.objects.create(workspace=cls.ws, name='PERSONAL CATEGORY', section='personal')
        cls.trashed = Category.objects.create(workspace=cls.ws, name='TRASH CATEGORY', section='misc', trashed_at=timezone.now())
        cls.second_category = Category.objects.create(workspace=cls.second, name='SECOND CATEGORY', section='misc')
        cls.foreign_category = Category.objects.create(workspace=cls.foreign, name='FOREIGN CATEGORY', section='misc')
        cls.app = Application.objects.create(workspace=cls.ws, company='Fictional Co', role_label='Analyst', section='applications')
        cls.credential = Application.objects.create(workspace=cls.ws, company='Certificate record', section='credentials')
        cls.personal_app = Application.objects.create(workspace=cls.ws, company='PERSONAL RECORD', section='personal')
        cls.archived_app = Application.objects.create(workspace=cls.ws, company='ARCHIVED RECORD', section='applications')
        Override.objects.create(application=cls.archived_app, archived=True)
        cls.trashed_app = Application.objects.create(workspace=cls.ws, company='TRASH RECORD', section='applications', trashed_at=timezone.now())
        cls.foreign_app = Application.objects.create(workspace=cls.foreign, company='FOREIGN RECORD', section='applications')
        for app in (cls.app, cls.credential, cls.personal_app, cls.archived_app, cls.trashed_app):
            CategoryMembership.objects.create(application=app, category=cls.category)
        Document.objects.create(workspace=cls.ws, application=cls.app, filename='PRIVATE DOCUMENT NAME.txt',
            file='private-storage/NEVER OPEN', content_hash='PRIVATE HASH', size=1)

    def setUp(self):
        self.client.force_login(self.owner)
        for target in ('applications.derivation.derive_application', 'documents.serializers.DocumentSerializer.to_representation'):
            guard = patch(target, side_effect=AssertionError('Organization never derives or serializes files'))
            guard.start()
            self.addCleanup(guard.stop)
        guard = patch.object(FileDescriptor, '__get__', side_effect=AssertionError('No file access'))
        guard.start()
        self.addCleanup(guard.stop)

    def url(self, kind='categories', category=None, ws=None):
        args = [(ws or self.ws).pk]
        if category:
            args.append(category.pk)
        return reverse('web:'+kind, args=args)

    def membership(self, app=None, ws=None):
        return reverse('web:application-category', args=[(ws or self.ws).pk, (app or self.app).pk])

    def snapshot(self):
        return {m._meta.label:list(m.objects.order_by('pk').values()) for m in
            (Workspace, Category, CategoryMembership, Application, Override, StatusHistory, Document,
             DocumentOverride, DocumentExtraction, MfaDevice, ApplicationRequestIntent)}

    def save(self, category=None, key=None, query='', **values):
        payload = {'name':category.name if category else 'New category', 'section':category.section if category else 'misc',
                   'request_key':key or secrets.token_urlsafe(24)}
        if category:
            payload.update(expected_revision=category.revision, archived=category.archived)
        payload.update(values)
        return self.client.post(self.url('category-edit' if category else 'category-create', category)+query, payload)

    def move(self, category='clear', revision=0, query='', **values):
        return self.client.post(self.membership()+query, {'category_id':str(category.pk) if isinstance(category,Category) else category,
            'expected_revision':str(revision), 'confirmed':'on', **values})

    def test_read_pages_and_forms_are_safe_metadata_with_no_domain_writes(self):
        before = self.snapshot()
        paths = [self.url(), self.url('category-detail', self.category), self.url('category-create'),
                 self.url('category-edit', self.category), self.membership()]
        for path in paths:
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertIn('no-store', response['Cache-Control'])
            self.assertContains(response, 'data-private-actor=')
            self.assertNotContains(response, 'PRIVATE DOCUMENT NAME')
            self.assertNotContains(response, 'NEVER OPEN')
            self.assertNotContains(response, 'NEVER RENDER PROVENANCE')
            self.assertEqual(self.client.head(path).content, b'')
        self.assertEqual(before, self.snapshot())
        self.assertEqual(next(n['key'] for n in response.context['nav'] if n['active']), 'categories')

    def test_overview_visibility_order_filter_and_empty_categories(self):
        empty = Category.objects.create(workspace=self.ws, name='A credential', section='credentials')
        response = self.client.get(self.url())
        self.assertContains(response, 'aria-current="page"><span class="breadcrumb-current">Categories')
        self.assertEqual([c['id'] for c in response.context['categories']], [empty.pk,self.category.pk])
        for text in ('ARCHIVED CATEGORY','PERSONAL CATEGORY','TRASH CATEGORY','FOREIGN CATEGORY','SECOND CATEGORY'):
            self.assertNotContains(response, text)
        included = self.client.get(self.url(), {'archived':'1','personal':'1'})
        self.assertEqual(len(included.context['categories']),4)
        filtered = self.client.get(self.url(), {'section':'personal'})
        self.assertEqual(filtered.context['categories'], [])
        self.assertContains(self.client.get(self.url('category-detail',empty)), 'No associated records in this view')

    def test_detail_filters_records_and_shows_category_record_section_mismatch(self):
        response = self.client.get(self.url('category-detail', self.category))
        self.assertEqual([r['id'] for r in response.context['members']], [self.credential.pk, self.app.pk])
        self.assertContains(response, 'Record section: Credentials')
        self.assertContains(response, 'Organization section: Network')
        for text in ('PERSONAL RECORD','ARCHIVED RECORD','TRASH RECORD','FOREIGN RECORD'):
            self.assertNotContains(response, text)
        rows = self.client.get(self.url('category-detail',self.category), {'archived':'1','personal':'1'}).context['members']
        self.assertEqual(len(rows),4)
        self.assertIsNone(next(r for r in rows if r['id']==self.credential.pk)['detail_href'])
        self.assertEqual(self.client.get(self.url('category-detail', self.personal)).status_code,404)

    def test_archived_category_context_does_not_hide_records_from_browse(self):
        CategoryMembership.objects.filter(application=self.app).update(category=self.archived)
        page = self.client.get(self.url('category-detail',self.archived))
        self.assertEqual(page.context['members'], [])
        self.assertContains(page,'Include archived content')
        page = self.client.get(self.url('category-detail',self.archived),{'archived':'1'})
        self.assertEqual([r['id'] for r in page.context['members']],[self.app.pk])
        self.assertContains(self.client.get(reverse('web:browse',args=[self.ws.pk])),self.app.company)

    def test_create_preserves_spelling_empty_identity_and_exact_service_replay(self):
        key = secrets.token_urlsafe(24)
        before_apps = list(Application.objects.values())
        with patch('web.category_views.category_services.mutate_category',wraps=category_services.mutate_category) as service:
            response = self.save(key=key,name='  Résumé / ideas  ',section='credentials')
            self.assertEqual(response.status_code,303)
            self.assertEqual(service.call_count,1)
        saved = Category.objects.get(name='  Résumé / ideas  ')
        self.assertFalse(saved.memberships.exists())
        self.assertEqual(list(Application.objects.values()),before_apps)
        self.assertEqual(self.save(key=key,name=saved.name,section='credentials').status_code,303)
        self.assertEqual(Category.objects.filter(name=saved.name).count(),1)
        self.assertEqual(self.save(key=key,name='Different',section='credentials').status_code,409)
        self.assertContains(self.client.get(response['Location']),'Résumé / ideas')

    def test_duplicate_creation_requires_explicit_bound_confirmation_and_hides_excluded_candidates(self):
        key=secrets.token_urlsafe(24)
        response=self.save(key=key,name=self.category.name)
        self.assertEqual(response.status_code,409)
        challenge=response.context['challenge']
        self.assertTrue(response.context['duplicate_review'])
        self.assertEqual(Category.objects.filter(name=self.category.name).count(),1)
        self.assertEqual(self.save(key=key,name=self.category.name,action='confirm',challenge=challenge).status_code,303)
        self.assertEqual(Category.objects.filter(name=self.category.name).count(),2)
        self.assertEqual(self.save(key=key,name=self.category.name,action='confirm',challenge=challenge).status_code,303)
        response=self.save(name=self.personal.name)
        self.assertEqual(response.status_code,409)
        self.assertEqual(response.context['candidates'],[])
        self.assertNotContains(response,'<a href="'+self.url('category-detail',self.personal),status_code=409)

    def test_rename_section_archive_noop_and_membership_identity_are_preserved(self):
        identity=self.category.portable_id
        members=list(CategoryMembership.objects.values())
        before_apps=list(Application.objects.values())
        response=self.save(self.category,name='Renamed',section='credentials',archived='on')
        self.assertEqual(response.status_code,303)
        self.category.refresh_from_db()
        self.assertEqual((self.category.name,self.category.section,self.category.archived,self.category.revision),('Renamed','credentials',True,1))
        self.assertEqual(self.category.portable_id,identity)
        self.assertEqual(list(CategoryMembership.objects.values()),members)
        self.assertEqual(list(Application.objects.values()),before_apps)
        self.assertEqual(self.save(self.category).status_code,303)
        self.category.refresh_from_db()
        self.assertEqual(self.category.revision,1)

    def test_stale_edit_rejected_with_draft_retention_and_no_new_save_control(self):
        self.category.revision=1
        self.category.name='Newer saved name'
        self.category.save()
        response=self.save(self.category,expected_revision=0,name='Retained draft')
        self.assertEqual(response.status_code,409)
        self.assertEqual(response.context['form']['name'].value(),'Retained draft')
        self.assertContains(response,'changed after the form',status_code=409)
        self.assertTrue(response.context['frozen'])
        self.category.refresh_from_db()
        self.assertEqual(self.category.name,'Newer saved name')

    def test_duplicate_rename_challenge_stales_and_expires_without_replay(self):
        target=Category.objects.create(workspace=self.ws,name='Target',section='misc')
        key=secrets.token_urlsafe(24)
        warning=self.save(target,key=key,name=self.category.name)
        self.assertEqual(warning.status_code,409)
        self.category.revision+=1
        self.category.save()
        stale=self.save(target,key=key,name=self.category.name,action='confirm',challenge=warning.context['challenge'])
        self.assertEqual(stale.status_code,409)
        self.assertFalse(stale.context.get('duplicate_review'))
        key=secrets.token_urlsafe(24)
        warning=self.save(target,key=key,name=self.category.name)
        ApplicationRequestIntent.objects.filter(key=key).update(challenge_expires_at=timezone.now()-timedelta(seconds=1))
        expired=self.save(target,key=key,name=self.category.name,action='confirm',challenge=warning.context['challenge'])
        self.assertEqual(expired.status_code,409)
        target.refresh_from_db()
        self.assertEqual(target.name,'Target')

    def test_backend_validation_retention_safe_escaping_and_field_associations(self):
        for name in ('','   ','Applications','a\nb','x'*256):
            response=self.save(name=name)
            self.assertEqual(response.status_code,400)
            self.assertEqual(response.context['form']['name'].value(),name)
            self.assertContains(response,'aria-invalid="true"',status_code=400)
            self.assertContains(response,'aria-describedby="id_name_help id_name_errors"',status_code=400)
        self.assertEqual(self.save(section='applications').status_code,400)
        self.assertEqual(self.save(section='personal').status_code,400)
        response=self.save(name='<img src=x onerror=alert(1)>')
        self.assertEqual(response.status_code,303)
        page=self.client.get(response['Location'])
        self.assertNotContains(page,'<img src=x')
        self.assertContains(page,'&lt;img src=x')

    def test_assignment_move_clear_and_noop_use_revision_without_business_or_file_effects(self):
        before=self.snapshot()
        self.assertEqual(self.move(self.category).status_code,303)
        self.assertEqual(Application.objects.get(pk=self.app.pk).category_revision,0)
        self.assertEqual(self.move(self.archived,query='?archived=1').status_code,303)
        self.assertEqual(self.move('clear',revision=1).status_code,303)
        self.assertFalse(CategoryMembership.objects.filter(application=self.app).exists())
        after=self.snapshot()
        for label in ('applications.Application','documents.CategoryMembership'):
            before.pop(label);after.pop(label)
        self.assertEqual(before,after)
        self.assertEqual(Application.objects.get(pk=self.app.pk).category_revision,2)

    def test_membership_requires_confirmation_and_visible_destination(self):
        before=self.snapshot()
        self.assertEqual(self.move(self.category,confirmed='').status_code,400)
        for category in (self.personal,self.archived,self.trashed,self.foreign_category,self.second_category):
            self.assertEqual(self.move(category).status_code,400)
        self.assertEqual(before,self.snapshot())
        self.assertEqual(self.move(self.personal,query='?personal=1').status_code,303)

    def test_stale_membership_is_frozen_without_replay_or_new_revision(self):
        category_services.assign_category(actor=self.owner,workspace=self.ws,application_id=self.app.pk,
            category_id=None,expected_revision=0)
        response=self.move(self.category,revision=0)
        self.assertEqual(response.status_code,409)
        self.assertTrue(response.context['frozen'])
        self.assertEqual(Application.objects.get(pk=self.app.pk).category_revision,1)
        self.assertFalse(CategoryMembership.objects.filter(application=self.app).exists())
        self.assertEqual(response.context['form']['expected_revision'].value(),'0')

    def test_trashed_current_category_can_be_left_but_not_entered(self):
        CategoryMembership.objects.filter(application=self.app).update(category=self.trashed)
        page=self.client.get(self.membership())
        self.assertNotContains(page,self.trashed.name)
        self.assertEqual(self.move('clear').status_code,303)
        self.assertEqual(self.move(self.trashed,revision=1).status_code,400)

    def test_non_application_record_organization_preserves_section_and_browse_context(self):
        path=reverse('web:record-category',args=[self.ws.pk,self.credential.pk])+'?origin=browse&section=credentials&archived=1&personal=1&next=https://evil.test'
        response=self.client.get(path)
        self.assertNotContains(response,'evil.test')
        self.assertEqual(urlsplit(response.context['return_href']).path,reverse('web:browse',args=[self.ws.pk]))
        response=self.client.post(path,{'category_id':'clear','confirmed':'on','expected_revision':'0'})
        self.assertEqual(response.status_code,303)
        self.assertEqual(parse_qs(urlsplit(response['Location']).query),{'section':['credentials'],'archived':['1'],'personal':['1']})
        self.assertEqual(Application.objects.get(pk=self.credential.pk).section,'credentials')

    def test_navigation_preserves_application_attention_browse_and_category_context(self):
        for query, expected in [('?view=kanban&q=Fictional&status=applied&archived=1','kanban'),
                                ('?origin=attention&attention=due&sort=priority','attention'),
                                ('?origin=browse&section=applications&archived=1&personal=1','browse')]:
            page=self.client.get(self.membership()+query+'&next=https://evil.test')
            values=parse_qs(urlsplit(page.context['return_href']).query)
            self.assertNotContains(page,'evil.test')
            self.assertEqual(values.get('origin',[''])[0],expected if expected!='kanban' else '')
            if expected=='kanban':self.assertEqual(values['view'],['kanban'])
        path=reverse('web:category-member',args=[self.ws.pk,self.category.pk,self.app.pk])+'?section=network&archived=1&personal=1'
        response=self.client.get(path)
        self.assertEqual(response.context['return_href'],self.url('category-detail',self.category)+'?section=network&archived=1&personal=1')
        self.assertEqual(self.client.post(path,{'category_id':'clear','expected_revision':0,'confirmed':'on'}).status_code,303)

    def test_ownership_personal_trash_missing_and_unsupported_methods(self):
        missing_edit=reverse('web:category-edit',args=[self.ws.pk,0])
        missing_source=reverse('web:category-member',args=[self.ws.pk,0,self.app.pk])
        for path in (missing_edit,missing_source):
            self.assertEqual(self.client.get(path).status_code,404)
            self.assertEqual(self.client.post(path,{}).status_code,404)
        for category in (self.foreign_category,self.second_category,self.trashed,self.personal):
            for kind in ('category-detail','category-edit'):
                path=self.url(kind,category)
                self.assertEqual(self.client.get(path).status_code,404)
                if kind=='category-edit':self.assertEqual(self.client.post(path,{}).status_code,404)
        self.assertEqual(self.client.get(self.url(ws=self.foreign)).status_code,404)
        for app in (self.foreign_app,self.trashed_app,self.personal_app):
            self.assertEqual(self.client.get(self.membership(app)).status_code,404)
            self.assertEqual(self.client.post(self.membership(app),{}).status_code,404)
        self.assertEqual(self.client.get(reverse('web:category-detail',args=[self.ws.pk,999999])).status_code,404)
        self.assertEqual(self.client.delete(self.url('category-detail',self.category)).status_code,405)
        self.assertEqual(self.client.post(self.url(),{}).status_code,405)

    def test_anonymous_pending_mfa_and_csrf_denial(self):
        paths=[self.url(),self.url('category-detail',self.category),self.url('category-create'),
               self.url('category-edit',self.category),self.membership()]
        anonymous=Client()
        for path in paths:self.assertEqual(anonymous.get(path).status_code,302)
        with override_settings(MFA_REQUIRED=True):
            MfaDevice.objects.create(user=self.owner,secret_encrypted='unread-synthetic-fixture',confirmed_at=timezone.now())
            for path in paths:
                self.assertEqual(self.client.get(path).status_code,302)
                self.assertEqual(self.client.post(path,{}).status_code,302)
        browser=Client(enforce_csrf_checks=True);browser.force_login(self.owner)
        for path in paths[2:]:self.assertEqual(browser.post(path,{}).status_code,403)

    def test_ambiguous_post_never_invokes_a_mutation(self):
        before=self.snapshot()
        with patch('web.category_views.category_services.mutate_category') as service:
            for body in ('name=a&name=b','name=a&workspace=999','name=a&provenance=private'):
                self.assertEqual(self.client.post(self.url('category-create'),body,content_type='application/x-www-form-urlencoded').status_code,400)
            service.assert_not_called()
        self.assertEqual(before,self.snapshot())

    def test_uncertain_mutations_retain_values_but_disable_replay(self):
        with patch('web.category_views.category_services.mutate_category',side_effect=OperationalError('PRIVATE DATABASE PATH')) as service:
            response=self.save(name='Retained uncertain draft')
            self.assertEqual(response.status_code,503)
            self.assertTrue(response.context['frozen'])
            self.assertEqual(response.context['form']['name'].value(),'Retained uncertain draft')
            self.assertNotContains(response,'PRIVATE DATABASE PATH',status_code=503)
            self.assertNotIn('type="submit"',response.content.decode().split('class="card creation-form category-form"')[1].split('</form>')[0])
            service.assert_called_once()
        with patch('web.category_views.category_services.assign_category',side_effect=OperationalError('PRIVATE PATH')) as service:
            response=self.move('clear')
            self.assertEqual(response.status_code,503)
            self.assertTrue(response.context['frozen'])
            service.assert_called_once()

    def test_normalized_queries_and_existing_eight_sections_remain_independent(self):
        page=self.client.get(self.url(),{'section':'applications','personal':'true','archived':'true','next':'https://evil.test'})
        self.assertEqual(page.context['category_state'].url(),'')
        self.assertNotContains(page,'evil.test')
        self.assertEqual(len(self.client.get(reverse('web:browse',args=[self.ws.pk])).context['sections']),8)
