"""Disposable loopback upload fixture. Test-only controls never enter product URLs.

No existing database, dotenv, media, accounts, worker or Docker service is used.
The explicit fixture worker control invokes the committed advance_batch service;
ordinary product GETs never advance processing.
"""
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
from unittest.mock import patch
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server
from socketserver import ThreadingMixIn
import time

ROOT = Path(__file__).resolve().parents[2]


def main():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    sys.path.insert(0, str(ROOT / 'backend'))
    sys.argv = ['manage.py', 'test']
    os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings.test_sqlite'
    os.environ['JTH_GATEWAY'] = 'false'
    from django.conf import settings
    with tempfile.TemporaryDirectory(prefix='jth-upload-browser-fixture-') as directory:
        settings.DATABASES = {'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': str(Path(directory) / 'fixture.sqlite3')}}
        settings.MEDIA_ROOT = str(Path(directory) / 'media')
        settings.ROOT_URLCONF = __name__
        settings.ALLOWED_HOSTS = ['127.0.0.1', 'localhost']
        settings.MFA_REQUIRED = False
        settings.EMAIL_SIGNUP_OPEN = False
        settings.EMAIL_SIGNIN_ENABLED = False
        settings.SESSION_COOKIE_SECURE = settings.CSRF_COOKIE_SECURE = False
        settings.SESSION_COOKIE_NAME = 'upload_fixture_session'
        settings.CSRF_COOKIE_NAME = 'upload_fixture_csrf'
        import django
        django.setup()
        from django.contrib.staticfiles.views import serve
        from django.core.management import call_command
        from django.core.wsgi import get_wsgi_application
        from django.http import JsonResponse
        from django.urls import include, path
        from django.views.decorators.http import require_POST
        from accounts.models import User, Workspace
        from applications.models import Application
        from documents.models import Document, UploadBatch
        from documents import upload_service
        call_command('migrate', verbosity=0)
        owner = User.objects.create_user('upload-demo', password='disposable-upload-fixture-only')
        other = User.objects.create_user('other-demo')
        workspace = Workspace.objects.create(owner=owner, name='Fictional document workspace')
        second = Workspace.objects.create(owner=owner, name='Independent workspace')
        foreign = Workspace.objects.create(owner=other, name='Foreign workspace')
        app = Application.objects.create(workspace=workspace, section='applications', company='Northstar Research', role_label='Fictional analyst')
        second_app = Application.objects.create(workspace=second, section='applications', company='Separate record')
        foreign_app = Application.objects.create(workspace=foreign, section='applications', company='PRIVATE FOREIGN RECORD')
        events = []
        response_fault = [False]
        transition_delay = [False]
        transition_failure = [False]

        def info(request):
            return JsonResponse({'workspace': workspace.pk, 'application': app.pk, 'second_workspace': second.pk,
                                 'second_application': second_app.pk, 'foreign_application': foreign_app.pk})

        def state(request):
            return JsonResponse({'documents': list(Document.objects.values('id', 'application_id', 'filename')),
                                 'batches': list(UploadBatch.objects.order_by('created_at').values('id', 'state', 'phase', 'revision')),
                                 'events': events})

        @require_POST
        def worker(request):
            if not request.user.is_authenticated or request.user.pk != owner.pk:
                return JsonResponse({}, status=403)
            body = json.loads(request.body)
            if body.get('fault') == 'delay-transition':
                transition_delay[0] = True
                return JsonResponse({'armed': True})
            if body.get('fault') == 'reject-transition':
                transition_failure[0] = True
                return JsonResponse({'armed': True})
            if body.get('fault') == 'bump-revision':
                from django.db.models import F
                UploadBatch.objects.filter(pk=body['id'], request_intent__actor=owner).update(revision=F('revision') + 1)
                return JsonResponse({'updated': True})
            if body.get('fault') == 'next-response':
                response_fault[0] = True
                return JsonResponse({'armed': True})
            if body.get('fault') == 'publication':
                with patch('applications.derivation._derive_locked', side_effect=ValueError('disposable fixture fault')):
                    result = upload_service.advance_batch(actor=owner, workspace=workspace, batch_id=body['id'])
            else:
                result = upload_service.advance_batch(actor=owner, workspace=workspace, batch_id=body['id'])
            return JsonResponse(result)

        globals()['urlpatterns'] = [path('__fixture/info/', info), path('__fixture/state/', state),
            path('__fixture/worker/', worker), path('static/<path:path>', lambda request, path: serve(request, path, insecure=True)),
            path('', include('config.urls'))]
        product = get_wsgi_application()

        def application(environ, start_response):
            route = environ.get('PATH_INFO', '')
            if '/uploads/' in route and route.startswith('/api/'):
                events.append({'method': environ['REQUEST_METHOD'], 'path': route})  # No headers, keys, payloads or cookies.
            transition = environ['REQUEST_METHOD'] == 'POST' and route.startswith('/api/') and route.endswith(('/cancel/', '/retry/'))
            if transition and transition_failure[0]:
                transition_failure[0] = False
                payload = b'{"detail":"Disposable transition boundary failure"}'
                start_response('503 Service Unavailable', [('Content-Type', 'application/json'), ('Content-Length', str(len(payload)))])
                return [payload]
            if transition and transition_delay[0]:
                transition_delay[0] = False
                captured = []
                response = product(environ, lambda *args: captured.append(args))
                try:
                    payload = list(response)
                finally:
                    response.close()
                time.sleep(1)
                start_response(*captured[0])
                return payload
            if response_fault[0] and environ['REQUEST_METHOD'] == 'POST' and route.endswith('/uploads/'):
                response_fault[0] = False
                # Product handles/stages the real request, but its receipt is
                # deliberately lost at this fixture-only response boundary.
                response = product(environ, lambda *args: None)
                try:
                    list(response)
                finally:
                    response.close()
                payload = b'{"detail":"Disposable response-boundary fault"}'
                start_response('503 Service Unavailable', [('Content-Type', 'application/json'), ('Content-Length', str(len(payload)))])
                return [payload]
            return product(environ, start_response)

        class Quiet(WSGIRequestHandler):
            def log_message(self, *args):
                pass

        class Server(ThreadingMixIn, WSGIServer):
            daemon_threads = True

        with make_server('127.0.0.1', 0, application, handler_class=Quiet, server_class=Server) as server:
            print('READY ' + json.dumps({'origin': f'http://127.0.0.1:{server.server_port}'}), flush=True)
            server.serve_forever()


if __name__ == '__main__':
    main()
