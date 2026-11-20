"""Loopback fixture: disposable DB/media/accounts only; never loads .env or a tracker."""
import argparse
import json
import os
import re
from datetime import timedelta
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
    parser.add_argument('--no-primary-email', action='store_true')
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
        settings.EMAIL_SIGNUP_OPEN = False
        settings.ADMIN_ONLY_ACCOUNT_PROVISIONING = True  # Hosted policy, not the historical dev signup exception.
        settings.AUTH_THROTTLE_RATES = {}
        settings.MAILERS = {'default': {'BACKEND': 'django.core.mail.backends.locmem.EmailBackend'}}
        settings.MFA_EMAIL_CODES_ENABLED = True
        settings.MFA_EMAIL_FROM = 'no-reply@example.test'
        settings.EMAIL_SIGNIN_ENABLED = not args.no_primary_email
        settings.EMAIL_SIGNIN_SATISFIES_MFA = False
        settings.SESSION_COOKIE_NAME = 'jth_auth021_gateway' if args.gateway else 'jth_auth021_ordinary'
        settings.CSRF_COOKIE_NAME = 'jth_auth021_csrf_gateway' if args.gateway else 'jth_auth021_csrf'
        settings.SESSION_COOKIE_SECURE = False
        settings.CSRF_COOKIE_SECURE = False
        import django
        django.setup()
        from django.core.management import call_command
        from django.core import mail
        from django.core.wsgi import get_wsgi_application
        from django.http import HttpResponse, JsonResponse
        from django.urls import include, path
        from django.views.decorators.csrf import csrf_exempt
        from django.contrib.staticfiles.views import serve
        from django.utils import timezone
        from accounts import mfa, totp
        from accounts.models import User, Workspace, MfaDevice, EmailCode, SignInCode, MfaRecoveryCode
        from applications.models import Application
        call_command('migrate', verbosity=0)
        user = User.objects.create_user('native-demo', password='disposable-auth-password', email='synthetic@example.test')
        secret, _ = mfa.begin_enrollment(user)
        past = time.time() - 90
        recovery_codes = mfa.confirm_enrollment(user, totp.totp_at(secret, past), now=past)
        MfaDevice.objects.filter(user=user).update(email_codes_address='confirmed@example.test')
        workspace = Workspace.objects.create(owner=user, name='Synthetic native workspace')
        Application.objects.create(workspace=workspace, section='applications', company='SYNTHETIC AUTH PIPELINE', role_label='Test role')
        plain = User.objects.create_user('native-setup', password='disposable-auth-password', email='setup@example.test')
        Workspace.objects.create(owner=plain, name='PRIVATE ENROLLMENT WORKSPACE')
        empty = User.objects.create_user('native-empty', password='disposable-auth-password')
        history_events, history_phase = [], 'before-logout'

        def info(request):
            return JsonResponse({'user': user.username, 'setup_user': plain.username, 'workspace': workspace.pk,
                                 'password': 'disposable-auth-password', 'primary_email': user.email,
                                 'setup_email': plain.email, 'empty_user': empty.username})

        @csrf_exempt
        def control(request):
            nonlocal history_phase
            if request.method != 'POST':
                return HttpResponse(status=405)
            body = json.loads(request.body or '{}')
            if body.get('reset_auth'):
                from django.contrib.auth import logout
                logout(request)  # Disposable fixture reset; ordinary pending logout is not a supported API action.
            if body.get('expire'):
                pending = request.session.get('mfa_pending')
                if isinstance(pending, dict):
                    request.session['mfa_pending'] = {**pending, 'ts': int(time.time()) - 301}
            if body.get('locked'):
                MfaDevice.objects.filter(user=user).update(locked_at=timezone.now())
            if body.get('expire_email'):
                EmailCode.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
            if body.get('age_email'):
                EmailCode.objects.update(created_at=timezone.now() - timedelta(minutes=2))
            if body.get('expire_primary'):
                SignInCode.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
            if body.get('age_primary'):
                SignInCode.objects.update(created_at=timezone.now() - timedelta(hours=2))
            if type(body.get('mfa_required')) is bool:
                settings.MFA_REQUIRED = body['mfa_required']
            if type(body.get('primary_enabled')) is bool:
                settings.EMAIL_SIGNIN_ENABLED = body['primary_enabled']
            if body.get('history_phase') in {'before-logout', 'after-logout'}:
                history_phase = body['history_phase']
            return HttpResponse(status=204)

        @csrf_exempt
        def code(request):
            if request.method != 'POST':
                return HttpResponse(status=405)
            body = json.loads(request.body or '{}')
            if body.get('kind') in ('recovery', 'recovery-next', 'recovery-privacy'):
                value = recovery_codes[{'recovery': 0, 'recovery-next': 1, 'recovery-privacy': 2}[body['kind']]]
            elif body.get('kind') == 'setup-totp':
                value = totp.totp_at(mfa._secret_of(MfaDevice.objects.get(user=plain)), time.time())
            elif body.get('kind') == 'email':
                value = re.search(r'code is (\d{6})', mail.outbox[-1].body).group(1)
            else:
                value = totp.totp_at(secret, time.time())
            return JsonResponse({'code': value})

        def stats(request):
            latest = EmailCode.objects.filter(device__user=user).order_by('-pk').first()
            primary = SignInCode.objects.filter(address=user.email).order_by('-pk').first()
            return JsonResponse({'mail_count': len(getattr(mail, 'outbox', [])), 'email_codes': EmailCode.objects.count(),
                                 'user_count': User.objects.count(), 'workspace_count': Workspace.objects.count(),
                                 'setup_started': MfaDevice.objects.filter(user=plain).exists(),
                                 'setup_enrolled': mfa.is_enrolled(plain),
                                 'setup_recovery_count': MfaRecoveryCode.objects.filter(device__user=plain).count(),
                                 'empty_workspaces': Workspace.objects.filter(owner=empty).count(),
                                 'primary_attempts': primary.attempts if primary else 0,
                                 'primary_used': primary.used_at is not None if primary else False,
                                 'latest_to': mail.outbox[-1].to if getattr(mail, 'outbox', []) else [],
                                 'code_used': latest.used_at is not None if latest else False,
                                 'code_attempts': latest.attempts if latest else 0,
                                 'failed_attempts': MfaDevice.objects.get(user=user).failed_attempts})

        @csrf_exempt
        def history(request):
            if request.method == 'POST':
                body = json.loads(request.body or '{}')
                history_events.append({'phase': history_phase, 'persisted': body.get('persisted') is True,
                                       'private_visible': body.get('private_visible') is True,
                                       'path': str(body.get('path', ''))[:200],
                                       'navigation_type': str(body.get('navigation_type', ''))[:30],
                                       'authenticated': bool(request.user.is_authenticated)})
            return JsonResponse({'events': history_events})

        global urlpatterns
        urlpatterns = [path('__fixture/info/', info), path('__fixture/control/', control), path('__fixture/code/', code),
                       path('__fixture/stats/', stats), path('__fixture/history/', history),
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
