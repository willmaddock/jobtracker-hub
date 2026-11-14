"""Loopback fixture: disposable DB/media/accounts only; never loads .env or a tracker."""
import argparse
import json
import os
from pathlib import Path
import signal
from socketserver import ThreadingMixIn
import sys
import tempfile
import time
from wsgiref.simple_server import WSGIServer, WSGIRequestHandler, make_server

ROOT = Path(__file__).resolve().parents[2]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=0)
    parser.add_argument('--gateway', action='store_true')
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    sys.path.insert(0, str(ROOT / 'backend'))
    sys.argv = ['manage.py', 'test']
    os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings.test_sqlite'
    os.environ['JTH_GATEWAY'] = 'true' if args.gateway else 'false'
    from django.conf import settings
    with tempfile.TemporaryDirectory(prefix='jth-auth021-fixture-') as directory:
        settings.DATABASES = {'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': str(Path(directory) / 'fixture.sqlite3')}}
        settings.MEDIA_ROOT = str(Path(directory) / 'media')
        settings.ROOT_URLCONF = __name__
        settings.ALLOWED_HOSTS = ['127.0.0.1', 'localhost']
        settings.MFA_REQUIRED = True
        settings.EMAIL_SIGNIN_ENABLED = False
        settings.EMAIL_SIGNUP_OPEN = False
        settings.AUTH_THROTTLE_RATES = {}
        settings.MAILERS = {'default': {'BACKEND': 'django.core.mail.backends.locmem.EmailBackend'}}
        settings.SESSION_COOKIE_NAME = 'jth_auth021_gateway' if args.gateway else 'jth_auth021_ordinary'
        settings.CSRF_COOKIE_NAME = 'jth_auth021_csrf_gateway' if args.gateway else 'jth_auth021_csrf'
        settings.SESSION_COOKIE_SECURE = False
        settings.CSRF_COOKIE_SECURE = False
        import django
        django.setup()
        from django.core.management import call_command
        from django.core.wsgi import get_wsgi_application
        from django.http import HttpResponse, JsonResponse
        from django.urls import include, path
        from django.views.decorators.csrf import csrf_exempt
        from django.contrib.staticfiles.views import serve
        from django.utils import timezone
        from accounts import mfa, totp
        from accounts.models import User, Workspace, MfaDevice
        from applications.models import Application
        call_command('migrate', verbosity=0)
        user = User.objects.create_user('native-demo', password='disposable-auth-password', email='synthetic@example.test')
        secret, _ = mfa.begin_enrollment(user)
        past = time.time() - 90
        mfa.confirm_enrollment(user, totp.totp_at(secret, past), now=past)
        workspace = Workspace.objects.create(owner=user, name='Synthetic native workspace')
        Application.objects.create(workspace=workspace, section='applications', company='SYNTHETIC AUTH PIPELINE', role_label='Test role')
        plain = User.objects.create_user('native-setup', password='disposable-auth-password')
        Workspace.objects.create(owner=plain, name='PRIVATE ENROLLMENT WORKSPACE')

        def info(request):
            return JsonResponse({'user': user.username, 'setup_user': plain.username, 'workspace': workspace.pk,
                                 'password': 'disposable-auth-password'})

        @csrf_exempt
        def control(request):
            if request.method != 'POST':
                return HttpResponse(status=405)
            body = json.loads(request.body or '{}')
            if body.get('expire'):
                pending = request.session.get('mfa_pending')
                if isinstance(pending, dict):
                    request.session['mfa_pending'] = {**pending, 'ts': int(time.time()) - 301}
            if body.get('locked'):
                MfaDevice.objects.filter(user=user).update(locked_at=timezone.now())
            return HttpResponse(status=204)

        @csrf_exempt
        def code(request):
            if request.method != 'POST':
                return HttpResponse(status=405)
            return JsonResponse({'code': totp.totp_at(secret, time.time())})

        global urlpatterns
        urlpatterns = [path('__fixture/info/', info), path('__fixture/control/', control), path('__fixture/code/', code),
                       path('static/<path:path>', serve), path('', include('config.urls'))]

        class Server(ThreadingMixIn, WSGIServer):
            daemon_threads = True
        class Quiet(WSGIRequestHandler):
            def log_message(self, *_):
                pass
        with make_server('127.0.0.1', args.port, get_wsgi_application(), server_class=Server, handler_class=Quiet) as server:
            print('READY ' + json.dumps({'origin': 'http://127.0.0.1:' + str(server.server_port)}), flush=True)
            server.serve_forever()


if __name__ == '__main__':
    main()
