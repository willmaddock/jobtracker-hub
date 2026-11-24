"""Loopback-only template UI fixture. No .env, existing DB, tracker or gateway process.

All users, sessions, database and media are disposable. The fixture's extra URLs
exist only in this test process; product routes/views are included unchanged.
"""
import argparse
from contextlib import ExitStack
from contextvars import ContextVar
from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path
import signal
from socketserver import ThreadingMixIn
import sys
import tempfile
import time
from unittest.mock import patch
from wsgiref.simple_server import WSGIServer, WSGIRequestHandler, make_server


ROOT = Path(__file__).resolve().parents[2]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--mfa-required", action="store_true", help="Separate disposable MFA enforcement fixture")
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    sys.path.insert(0, str(ROOT / "backend"))
    sys.argv = ["manage.py", "test"]  # prevents dev.py from loading backend/.env
    os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings.test_sqlite"
    os.environ["JTH_GATEWAY"] = "false"

    from django.conf import settings

    with tempfile.TemporaryDirectory(prefix="jth-ui01-fixture-") as directory:
        settings.DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3",
                                          "NAME": str(Path(directory) / "fixture.sqlite3")}}
        settings.MEDIA_ROOT = str(Path(directory) / "media")
        settings.ROOT_URLCONF = __name__
        settings.ALLOWED_HOSTS = ["127.0.0.1", "localhost"]
        settings.MFA_REQUIRED = args.mfa_required
        settings.EMAIL_SIGNIN_ENABLED = False
        settings.EMAIL_SIGNUP_OPEN = False
        suffix = "_mfa" if args.mfa_required else ""
        settings.SESSION_COOKIE_NAME = "jth_ui01_fixture_session" + suffix
        settings.CSRF_COOKIE_NAME = "jth_ui01_fixture_csrf" + suffix
        settings.SESSION_COOKIE_SECURE = False
        settings.CSRF_COOKIE_SECURE = False

        import django
        django.setup()
        from django.contrib import messages
        from django.contrib.auth.decorators import login_required
        from django.contrib.staticfiles.views import serve as static_serve
        from django.core.management import call_command
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.core.wsgi import get_wsgi_application
        from django.http import HttpResponse, JsonResponse
        from django.shortcuts import redirect
        from django.urls import include, path
        from django.utils import timezone
        from accounts.models import User, Workspace
        from applications.models import Application, CompanyAlias, Override, StatusHistory
        from core.models import ApplicationRequestIntent
        from documents.models import Category, CategoryMembership, Document, DocumentOverride, DocumentExtraction

        call_command("migrate", verbosity=0)  # only the new temporary fixture DB
        owner = User.objects.create_user("ui01-demo", password="disposable-ui01-password",
                                        first_name="Demo", last_name="User", email="demo@example.test")
        outsider = User.objects.create_user("ui01-private", password="disposable-ui01-password")
        empty = User.objects.create_user("ui01-empty", password="disposable-ui01-password")
        workspace = Workspace.objects.create(owner=owner, name="2026 Job Search")
        second = Workspace.objects.create(owner=owner, name="Research & product opportunities — a separate workspace")
        private = Workspace.objects.create(owner=outsider, name="PRIVATE EXCLUDED WORKSPACE")
        today = timezone.localdate()
        examples = [
            ("Northstar Analytics", "Data Analyst", "applied"),
            ("Crestline Robotics", "Operations Analyst", "interviewing"),
            ("Summit Utilities", "Junior Data Engineer", "drafted"),
            ("Vertex Labs", "Research Associate", "ghosted"),
            ("Orion Systems", "Business Analyst", "rejected"),
            ("AetherAI", "Product Operations Specialist", "unknown"),
        ]
        apps = []
        for index, (company, role, status) in enumerate(examples):
            app = Application.objects.create(workspace=workspace, section="applications", company=company,
                                             role_label=role, status="applied" if status == "ghosted" else status)
            Override.objects.create(application=app, manual_status="ghosted" if status == "ghosted" else None,
                                    date_applied_mode="manual", date_applied=today - timedelta(days=index + 3),
                                    notes="Synthetic demonstration data for the shared shell review.")
            apps.append(app)
        Application.objects.create(workspace=second, section="applications", company="SECOND WORKSPACE ONLY",
                                   role_label="Independent role", status="applied")
        private_application = Application.objects.create(
            workspace=private, section="applications", company="PRIVATE EXCLUDED COMPANY",
            role_label="Private role", status="applied")
        query_workspace = Workspace.objects.create(owner=owner, name="Query & filter regression")
        empty_workspace = Workspace.objects.create(owner=owner, name="Empty fixture workspace")
        archived_workspace = Workspace.objects.create(owner=owner, name="Archived fixture workspace")
        query_term = "R&D + C# 50% München 東京"
        query_apps = []
        for index, (role, status) in enumerate((("Data Analyst", "applied"), ("Research Engineer", "interviewing"),
                                               ("Archived Specialist", "rejected"))):
            app = Application.objects.create(workspace=query_workspace, section="applications", company=query_term,
                                             role_label=role, status=status)
            Override.objects.create(application=app, date_applied_mode="manual",
                                    date_applied=today-timedelta(days=index+5), archived=index == 2,
                                    activity_override=today if index == 0 else None)
            query_apps.append(app)
        Application.objects.create(workspace=query_workspace, section="applications", company="Plain Company",
                                   role_label="Unfiltered draft", status="drafted")
        archived_app = Application.objects.create(workspace=archived_workspace, section="applications",
                                                  company="Archived fixture company", role_label="Analyst", status="applied")
        Override.objects.create(application=archived_app, archived=True)
        detail_workspace = Workspace.objects.create(owner=owner, name="Application detail & evidence")
        detail_app = Application.objects.create(
            workspace=detail_workspace, section="applications", company=query_term,
            role_label="Senior Research Analyst — Applications Platform", status="applied")
        Override.objects.create(
            application=detail_app, manual_status="ghosted", archived=True, date_applied_mode="manual",
            date_applied=today-timedelta(days=12), activity_override=today,
            next_action="Contact the recruiter", next_action_date=today+timedelta(days=2),
            notes="Synthetic notes, line one.\n<script>Never execute detail notes</script>\nSecond line.")
        for index in range(10):
            StatusHistory.objects.create(application=detail_app, status="applied",
                                         source=f"fixture-event-{index}",
                                         changed_at=timezone.now()-timedelta(days=10-index))
        sparse_app = Application.objects.create(workspace=detail_workspace, section="applications",
                                                company="Minimal application", role_label="", status="unknown")
        trashed_app = Application.objects.create(workspace=detail_workspace, section="applications",
                                                 company="TRASHED DETAIL EXCLUDED", trashed_at=timezone.now())
        creation_workspace = Workspace.objects.create(owner=owner, name="Native creation & isolation")
        creation_category = Category.objects.create(workspace=creation_workspace, name="Research opportunities", section="leads")
        foreign_category = Category.objects.create(workspace=private, name="PRIVATE EXCLUDED CATEGORY", section="leads")
        edit_workspace = Workspace.objects.create(owner=owner, name="Native editing & concurrency")
        edit_app = Application.objects.create(workspace=edit_workspace, section="applications", company=query_term,
            role_label="Edit fixture analyst", status="applied")
        Override.objects.create(application=edit_app,notes='Saved edit fixture notes',manual_status='ghosted',
            next_action='Contact recruiter',next_action_date=today+timedelta(days=3))
        attention_workspace = Workspace.objects.create(owner=owner, name='Follow-ups & attention')
        attention_due = Application.objects.create(workspace=attention_workspace, section='applications',
            company=query_term, role_label='Follow-up analyst', status='applied', last_activity_date=today-timedelta(days=2))
        Override.objects.create(application=attention_due, next_action='Contact recruiter\n<script>window.attentionInjected=true</script>',
            next_action_date=today-timedelta(days=1))
        attention_quiet = Application.objects.create(workspace=attention_workspace, section='applications',
            company='Quiet application', role_label='', status='applied', last_activity_date=today-timedelta(days=21))
        attention_both = Application.objects.create(workspace=attention_workspace, section='applications',
            company='Both attention reasons', role_label='Research engineer', status='interviewing',
            last_activity_date=today-timedelta(days=45))
        Override.objects.create(application=attention_both, next_action='Arrange a conversation', next_action_date=today)
        for label, options in [('UPCOMING EXCLUDED', {'next_action_date': today+timedelta(days=3)}),
                               ('ARCHIVED ATTENTION EXCLUDED', {'next_action_date': today, 'archived': True}),
                               ('SNOOZED ATTENTION EXCLUDED', {'next_action_date': today, 'snoozed_until': today+timedelta(days=1)}),
                               ('TRASHED ATTENTION EXCLUDED', {'next_action_date': today})]:
            app = Application.objects.create(workspace=attention_workspace, section='applications', company=label,
                status='applied', last_activity_date=today-timedelta(days=1),
                trashed_at=timezone.now() if label.startswith('TRASHED') else None)
            Override.objects.create(application=app, **options)
        browse_workspace = Workspace.objects.create(owner=owner, name='Browse records & sections')
        browse_apps = {}
        for section, label in Application.SECTION_CHOICES:
            browse_apps[section] = Application.objects.create(workspace=browse_workspace, section=section,
                company=label + ' overview fixture', role_label='Record role')
        browse_apps['applications'].company = '<script>window.browseInjected=true</script>'
        browse_apps['applications'].save(update_fields=['company'])
        archived_browse = Application.objects.create(workspace=browse_workspace, section='credentials',
            company='ARCHIVED BROWSE FIXTURE', role_label='Archived credential')
        Override.objects.create(application=archived_browse, archived=True)
        Application.objects.create(workspace=browse_workspace, section='credentials',
            company='TRASHED BROWSE EXCLUDED', trashed_at=timezone.now())
        Application.objects.create(workspace=browse_workspace, section='custom-secret', company='UNKNOWN BROWSE EXCLUDED')
        browse_category = Category.objects.create(workspace=browse_workspace, section='network',
            name='HIDDEN CATEGORY NAME', archived=True, trashed_at=timezone.now())
        CategoryMembership.objects.create(application=browse_apps['credentials'], category=browse_category)
        Document.objects.create(workspace=browse_workspace, application=browse_apps['applications'],
            file='never-open/browse-secret.pdf', filename='PRIVATE BROWSE FILENAME.pdf', doc_type='resume', size=1)
        document_workspace = Workspace.objects.create(owner=owner, name='Document Library & metadata')
        document_second = Workspace.objects.create(owner=owner, name='Independent document workspace')
        document_app = Application.objects.create(workspace=document_workspace, section='applications',
            company='Document company', role_label='Research analyst')
        document_credential = Application.objects.create(workspace=document_workspace, section='credentials', company='Certificates')
        document_personal = Application.objects.create(workspace=document_workspace, section='personal', company='Personal records')
        document_archived = Application.objects.create(workspace=document_workspace, section='applications', company='Archived documents')
        Override.objects.create(application=document_archived, archived=True)
        document_trashed = Application.objects.create(workspace=document_workspace, section='applications',
            company='Trashed parent', trashed_at=timezone.now())
        document_other_app = Application.objects.create(workspace=document_second, section='applications', company='SECOND DOCUMENT COMPANY')

        def metadata_document(app, filename, kind='resume', **fields):
            return Document.objects.create(workspace=app.workspace, application=app,
                file='DO-NOT-RESOLVE-private-storage/internal-secret', filename=filename,
                doc_type=kind, ext='.pdf', size=2048, content_hash='e'*64, **fields)

        main_document = metadata_document(document_app, 'Résumé & references <img src=x onerror=window.documentInjected=true>.pdf',
            evidence_event_date=today)
        DocumentOverride.objects.create(document=main_document, doc_type_override='cover_letter')
        credential_document = metadata_document(document_credential, 'Certificate.pdf', 'certificate')
        personal_document = metadata_document(document_personal, 'PERSONAL LIBRARY ONLY.pdf')
        archived_document = metadata_document(document_archived, 'ARCHIVED LIBRARY ONLY.pdf')
        trashed_document = metadata_document(document_app, 'DIRECT TRASH LIBRARY ONLY.pdf', trashed_at=timezone.now())
        parent_trashed_document = metadata_document(document_trashed, 'PARENT TRASH LIBRARY ONLY.pdf')
        foreign_document = metadata_document(private_application, 'FOREIGN LIBRARY ONLY.pdf')
        inconsistent_document = Document.objects.create(workspace=document_workspace, application=private_application,
            file='DO-NOT-RESOLVE', filename='INCONSISTENT LIBRARY ONLY.pdf', doc_type='other', size=1)
        metadata_document(document_app, '/private/DO NOT DISCLOSE/Shown-name.pdf', 'other')
        metadata_document(document_other_app, 'SECOND LIBRARY ONLY.pdf')
        mutation_workspace = Workspace.objects.create(owner=owner, name='Disposable document changes')
        mutation_app = Application.objects.create(workspace=mutation_workspace, section='applications', company='Fictional document changes', status='applied')
        mutation_content = b'Harmless fictional document for native form regression.\n'
        mutation_document = Document.objects.create(workspace=mutation_workspace, application=mutation_app,
            file=SimpleUploadedFile('resume.txt', mutation_content), filename='resume.txt', ext='.txt', doc_type='resume',
            content_hash=hashlib.sha256(mutation_content).hexdigest(), size=len(mutation_content))
        mutation_key = mutation_document.file.name
        mutation_file = Path(settings.MEDIA_ROOT) / mutation_key
        deriving_mutation = ContextVar('ui07b2_derivation', default=False)
        derivation_calls = []
        derivation_storage = []
        storage_attempts = []
        category_workspace = Workspace.objects.create(owner=owner, name='Native category organization')
        category_main = Category.objects.create(workspace=category_workspace, name='Research & records', section='network')
        category_other = Category.objects.create(workspace=category_workspace, name='Other category', section='misc')
        Category.objects.create(workspace=category_workspace, name='ARCHIVED ORGANIZATION', section='misc', archived=True)
        Category.objects.create(workspace=category_workspace, name='PERSONAL ORGANIZATION', section='personal')
        Category.objects.create(workspace=category_workspace, name='TRASH ORGANIZATION', section='misc', trashed_at=timezone.now())
        category_app = Application.objects.create(workspace=category_workspace, section='applications', company='Fictional organization company', role_label='Analyst')
        category_credential = Application.objects.create(workspace=category_workspace, section='credentials', company='Fictional credential record')
        category_personal = Application.objects.create(workspace=category_workspace, section='personal', company='PERSONAL ORGANIZATION RECORD')
        category_archived = Application.objects.create(workspace=category_workspace, section='applications', company='ARCHIVED ORGANIZATION RECORD')
        Override.objects.create(application=category_archived, archived=True)
        category_trash = Application.objects.create(workspace=category_workspace, section='applications', company='TRASH ORGANIZATION RECORD', trashed_at=timezone.now())
        for app in (category_app, category_credential, category_personal, category_archived, category_trash):
            CategoryMembership.objects.create(application=app, category=category_main)
        company_workspace = Workspace.objects.create(owner=owner, name='Native company aliases')
        company_main = Application.objects.create(workspace=company_workspace, section='applications', company='Fictional Acme', role_label='Company analyst')
        Application.objects.create(workspace=company_workspace, section='applications', company='Fictional Acme', role_label='Company analyst')
        Application.objects.create(workspace=company_workspace, section='applications', company='FICTIONAL, ACME', role_label='Another attempt')
        company_credential = Application.objects.create(workspace=company_workspace, section='credentials', company='Company credential')
        company_spaced = Application.objects.create(workspace=company_workspace, section='credentials', company=' Retained company label ')
        Application.objects.create(workspace=company_workspace, section='personal', company='PERSONAL COMPANY ONLY')
        company_archived = Application.objects.create(workspace=company_workspace, section='applications', company='ARCHIVED COMPANY ONLY')
        Override.objects.create(application=company_archived, archived=True)
        Application.objects.create(workspace=company_workspace, section='applications', company='TRASH COMPANY ONLY', trashed_at=timezone.now())
        for raw, canonical in [('Fictional Acme','Fictional Acme Group'),('PERSONAL COMPANY ONLY','PERSONAL COMPANY DISPLAY'),
                               ('ARCHIVED COMPANY ONLY','ARCHIVED COMPANY DISPLAY'),('TRASH COMPANY ONLY','TRASH COMPANY DISPLAY'),
                               ('UNLINKED COMPANY ALIAS','UNLINKED COMPANY DISPLAY')]:
            CompanyAlias.objects.create(workspace=company_workspace, alias=raw, canonical=canonical)
        company_requests = []
        workspace_requests = []
        mfa_info = {}
        if args.mfa_required:
            from accounts import mfa, totp
            enrolled = User.objects.create_user("ui03-enrolled", password="disposable-ui01-password",
                                               first_name="Enrolled", last_name="Fixture", email="enrolled@example.test")
            secret, _ = mfa.begin_enrollment(enrolled)
            past = time.time() - 90
            codes = mfa.confirm_enrollment(enrolled, totp.totp_at(secret, past), now=past)
            enrolled_workspace = Workspace.objects.create(owner=enrolled, name="Verified detail workspace")
            enrolled_app = Application.objects.create(workspace=enrolled_workspace, section="applications",
                                                       company="VERIFIED DETAIL ONLY", role_label="Verified analyst")
            enrolled_document = metadata_document(enrolled_app, 'VERIFIED DOCUMENT ONLY.pdf')
            # Synthetic credentials only, consumed by the isolated browser runner.
            mfa_info = {"mfa_user": enrolled.username, "recovery_code": codes[0],
                        "mfa_detail_path": f"/app/w/{enrolled_workspace.pk}/applications/{enrolled_app.pk}/",
                        "mfa_document_path": f"/app/w/{enrolled_workspace.pk}/documents/{enrolled_document.pk}/"}

        @login_required
        def state(request):
            rows = []
            for app in Application.objects.filter(workspace__owner=request.user).select_related("override"):
                override = getattr(app, "override", None)
                rows.append({"id": app.pk, "workspace": app.workspace_id,
                             "manual_status": override.manual_status if override else None,
                             "next_action": override.next_action if override else None,
                             "activity_override": str(override.activity_override) if override else None})
            domain = {model._meta.label: list(model.objects.order_by("pk").values())
                      for model in [Application, CompanyAlias, Override, StatusHistory, Workspace, Category, CategoryMembership, Document, DocumentOverride, DocumentExtraction, ApplicationRequestIntent]}
            fingerprint = hashlib.sha256(json.dumps(domain, sort_keys=True, default=str).encode()).hexdigest()
            invariants = {key:value for key,value in domain.items() if key != CompanyAlias._meta.label}
            workspace_invariants = {key:value for key,value in domain.items() if key != Workspace._meta.label}
            return JsonResponse({"applications": rows, "domain_fingerprint": fingerprint,
                                 "company_invariants_fingerprint": hashlib.sha256(json.dumps(invariants,sort_keys=True,default=str).encode()).hexdigest(),
                                 "company_mutation_requests":len(company_requests),
                                 "workspace_invariants_fingerprint":hashlib.sha256(json.dumps(workspace_invariants,sort_keys=True,default=str).encode()).hexdigest(),
                                 "workspace_mutation_requests":len(workspace_requests),
                                 "document_derivations": len(derivation_calls), "derivation_storage": derivation_storage,
                                 "document_bytes_unchanged": mutation_file.read_bytes() == mutation_content,
                                 "document_key_unchanged": Document.objects.get(pk=mutation_document.pk).file.name == mutation_key,
                                 "document_extractions": DocumentExtraction.objects.filter(workspace=mutation_workspace).count(),
                                 "document_storage_attempts": storage_attempts})

        @login_required
        def feedback(request):
            messages.success(request, "Fixture feedback: saved successfully.")
            messages.error(request, "Fixture error: <script>never execute</script>")
            return redirect("web:pipeline", workspace_id=workspace.pk)

        def fixture_info(request):
            return JsonResponse({"workspace": workspace.pk, "second": second.pk, "private": private.pk,
                                 "applications": [a.pk for a in apps], "empty_user": empty.username,
                                 "owned_workspace_count": owner.workspaces.count(),
                                 "query_workspace": query_workspace.pk, "query_apps": [a.pk for a in query_apps],
                                 "query_term": query_term, "empty_workspace": empty_workspace.pk,
                                 "archived_workspace": archived_workspace.pk,
                                 "detail_workspace": detail_workspace.pk, "detail_app": detail_app.pk,
                                 "creation_workspace": creation_workspace.pk, "creation_category": creation_category.pk,
                                 "edit_workspace": edit_workspace.pk, "edit_app": edit_app.pk,
                                 "browse_workspace": browse_workspace.pk,
                                 "document_workspace": document_workspace.pk, "document_second": document_second.pk,
                                 "document_app": document_app.pk, "document": main_document.pk,
                                 "mutation_workspace": mutation_workspace.pk, "mutation_document": mutation_document.pk,
                                 "category_workspace": category_workspace.pk, "category_main": category_main.pk,
                                 "category_other": category_other.pk, "category_app": category_app.pk,
                                 "category_credential": category_credential.pk,
                                 "company_workspace":company_workspace.pk, "company_main":company_main.pk,
                                 "company_credential":company_credential.pk, "company_spaced":company_spaced.pk,
                                 "credential_document": credential_document.pk, "personal_document": personal_document.pk,
                                 "archived_document": archived_document.pk, "trashed_document": trashed_document.pk,
                                 "parent_trashed_document": parent_trashed_document.pk,
                                 "foreign_document": foreign_document.pk, "inconsistent_document": inconsistent_document.pk,
                                 "browse_apps": {key: app.pk for key, app in browse_apps.items()},
                                 "attention_workspace": attention_workspace.pk, "attention_due": attention_due.pk,
                                 "attention_quiet": attention_quiet.pk, "attention_both": attention_both.pk,
                                 "foreign_category": foreign_category.pk,
                                 "sparse_app": sparse_app.pk, "trashed_detail_app": trashed_app.pk,
                                 "foreign_app": private_application.pk, **mfa_info})

        # Declared after settings/setup, and exposed only by this loopback fixture.
        globals()["urlpatterns"] = [
            path("", lambda request: HttpResponse("UI-01 disposable signed-out fixture")),
            path("__fixture/info/", fixture_info),
            path("__fixture/state/", state),
            path("__fixture/feedback/", feedback),
            path("static/<path:path>", lambda request, path: static_serve(request, path, insecure=True)),
            path("", include("config.urls")),
        ]

        class Server(ThreadingMixIn, WSGIServer):
            daemon_threads = True

        class Quiet(WSGIRequestHandler):
            def log_message(self, *args):
                pass

        django_application = get_wsgi_application()

        def application(environ, start_response):
            if environ.get('REQUEST_METHOD') == 'POST' and (environ.get('PATH_INFO') == '/api/workspaces/' or
                    (environ.get('PATH_INFO','').startswith('/api/workspaces/') and environ.get('PATH_INFO','').endswith('/rename/'))):
                workspace_requests.append(environ['PATH_INFO'])
            if environ.get('REQUEST_METHOD') == 'POST' and environ.get('PATH_INFO') in {
                    f'/api/workspaces/{company_workspace.pk}/manage/merge/',
                    f'/api/workspaces/{company_workspace.pk}/manage/unmerge/'}:
                company_requests.append(environ['PATH_INFO'])
            return django_application(environ, start_response)
        with ExitStack() as storage_guards, make_server("127.0.0.1", args.port, application, server_class=Server, handler_class=Quiet) as server:
            # Read-only pages retain the strict storage sentinels. Only the existing
            # real derivation of the dedicated mutation fixture may read its bytes.
            # No URL generation or storage mutation is permitted in either case.
            from applications.derivation import derive_application

            def guarded_derivation(*, actor, workspace, application_id):
                if workspace.pk != mutation_workspace.pk or application_id != mutation_app.pk:
                    return derive_application(actor=actor, workspace=workspace, application_id=application_id)
                derivation_calls.append(application_id)
                token = deriving_mutation.set(True)
                try:
                    return derive_application(actor=actor, workspace=workspace, application_id=application_id)
                finally:
                    deriving_mutation.reset(token)

            storage_guards.enter_context(patch('applications.derivation.derive_application', side_effect=guarded_derivation))
            storage = Document._meta.get_field('file').storage
            for operation in ('url', 'open', 'exists', 'path', 'save', 'delete'):
                original = getattr(storage, operation)

                def forbidden_storage(*args, operation=operation, original=original, **kwargs):
                    if operation in ('open', 'path') and deriving_mutation.get() and args and args[0] == mutation_key:
                        derivation_storage.append(operation)
                        return original(*args, **kwargs)
                    storage_attempts.append(operation)
                    raise AssertionError('Document storage access is forbidden in metadata fixtures')
                storage_guards.enter_context(patch.object(storage, operation, side_effect=forbidden_storage))
            print("READY " + json.dumps({"origin": f"http://127.0.0.1:{server.server_port}"}), flush=True)
            server.serve_forever()


if __name__ == "__main__":
    main()
