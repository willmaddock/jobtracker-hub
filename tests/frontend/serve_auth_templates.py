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
import threading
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
        privacy_users, privacy_workspaces = {}, {}
        for label in ('a', 'b', 'empty'):
            actor = User.objects.create_user('privacy-' + label, password='disposable-auth-password',
                                            email='privacy-' + label + '@example.test',
                                            first_name='PRIVATE PRIVACY ' + label.upper(),
                                            is_staff=True, is_superuser=True)
            privacy_users[label] = actor.username
            if label != 'empty':
                space = Workspace.objects.create(owner=actor, name='PRIVATE PRIVACY ' + label.upper())
                privacy_workspaces[label] = space.pk
                Application.objects.create(workspace=space, section='applications',
                                           company='PRIVATE PRIVACY ' + label.upper(), role_label='Synthetic private role')
        privacy_fault, privacy_requests = {}, []
        privacy_lifecycle = {'strip': False, 'materials': False, 'disclosure_materials': False, 'confirm_delay_ms': 0}
        privacy_mutations = []
        privacy_release = threading.Event()
        privacy_release.set()
        history_events, history_phase = [], 'before-logout'

        def info(request):
            return JsonResponse({'user': user.username, 'setup_user': plain.username, 'workspace': workspace.pk,
                                 'password': 'disposable-auth-password', 'primary_email': user.email,
                                 'setup_email': plain.email, 'empty_user': empty.username,
                                 'privacy_users': privacy_users, 'privacy_workspaces': privacy_workspaces})

        @csrf_exempt
        def control(request):
            nonlocal history_phase
            if request.method != 'POST':
                return HttpResponse(status=405)
            body = json.loads(request.body or '{}')
            if 'privacy_fault' in body:
                privacy_fault.clear()
                privacy_fault.update(body['privacy_fault'])
                privacy_requests.clear()
                if privacy_fault.get('mode') in ('slow', 'hold'):
                    privacy_release.clear()
                else:
                    privacy_release.set()
            if 'privacy_lifecycle' in body:
                privacy_lifecycle['strip'] = body['privacy_lifecycle'] is True
            if 'privacy_materials' in body:
                privacy_lifecycle['materials'] = body['privacy_materials'] is True
            if 'disclosure_materials' in body:
                privacy_lifecycle['disclosure_materials'] = body['disclosure_materials'] is True
            if 'confirm_delay_ms' in body:
                value = body['confirm_delay_ms']
                privacy_lifecycle['confirm_delay_ms'] = value if type(value) is int and 0 <= value <= 17000 else 0
            if body.get('privacy_reset_device'):
                MfaDevice.objects.filter(user__username=privacy_users['a']).delete()
            if 'privacy_pending' in body:
                mode = body['privacy_pending']
                actor = User.objects.get(username=privacy_users['a'])
                if mode == 'expired':
                    request.session['mfa_pending'] = {'uid': actor.pk, 'ts': 0, 'primary_method': 'password'}
                elif mode == 'malformed':
                    request.session['mfa_pending'] = {'uid': 'bad', 'ts': 'bad'}
                elif mode == 'contradictory':
                    request.session['mfa_pending'] = {'uid': user.pk, 'ts': int(time.time()), 'primary_method': 'password'}
                    request.session['mfa_verified'] = True  # Synthetic inconsistent record only.
            if body.get('privacy_expire') or body.get('privacy_revoke'):
                from django.contrib.sessions.models import Session
                sessions = Session.objects.filter(session_key=request.session.session_key)
                if body.get('privacy_expire'):
                    sessions.update(expire_date=timezone.now() - timedelta(seconds=1))
                else:
                    sessions.delete()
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
            elif body.get('kind') in ('privacy-totp', 'privacy-next-totp'):
                value = totp.totp_at(mfa._secret_of(MfaDevice.objects.get(user__username=privacy_users['a'])), time.time() + (30 if body['kind'] == 'privacy-next-totp' else 0))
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
            return JsonResponse({'privacy_mutations': privacy_mutations,
                                 'privacy_codes': MfaRecoveryCode.objects.filter(device__user__username=privacy_users['a']).count(),
                                 'mail_count': len(getattr(mail, 'outbox', [])), 'email_codes': EmailCode.objects.count(),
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
                       path('__fixture/public/', lambda request: HttpResponse('<!doctype html><title>Public fixture</title><main>Public privacy-test landing</main>')),
                       path('__fixture/stats/', stats), path('__fixture/history/', history),
                       path('__fixture/privacylog/', lambda request: JsonResponse({'requests': privacy_requests})),
                       path('static/<path:path>', serve), path('', include('config.urls'))]

        class Server(ThreadingMixIn, WSGIServer):
            daemon_threads = True
        class Quiet(WSGIRequestHandler):
            def log_message(self, *_):
                pass
        application = get_wsgi_application()
        def diagnostic_application(environ, start_response):
            if environ['REQUEST_METHOD'] == 'POST' and environ['PATH_INFO'].startswith('/api/auth/mfa/'):
                privacy_mutations.append(environ['PATH_INFO'])
            if environ['PATH_INFO'] == privacy_fault.get('path') and environ['REQUEST_METHOD'] == 'GET':
                mode = privacy_fault.get('mode')
                privacy_requests.append({'path': environ['PATH_INFO'], 'mode': mode, 'method': 'GET'})
                if mode == 'hold':
                    privacy_release.wait(12)  # Test-only response barrier; guard keeps its existing 5s deadline.
                elif mode == 'slow':
                    privacy_release.wait(12)
                    start_response('503 Synthetic delayed failure', [('Content-Type', 'text/html'), ('Cache-Control', 'no-store')])
                    return [b'<html><body>Private page unavailable after delayed authorization.</body></html>']
                elif mode in ('401', '403', '503'):
                    start_response(mode + ' Synthetic diagnostic fault', [('Content-Type', 'text/html'), ('Cache-Control', 'no-store')])
                    return [b'<html><body>Private page unavailable.</body></html>']
            def lifecycle_response(status, headers, exc_info=None):
                # Test-only browser-mechanism isolation: permit real BFCache
                # while independently testing the concealment guard. Production
                # has no opt-out or equivalent request field.
                if privacy_lifecycle['strip'] and (environ['PATH_INFO'].startswith('/app/') or environ['PATH_INFO'] in ('/', '/auth/existing/', '/auth/disclosure/')):
                    headers = [(key, value) for key, value in headers if key.lower() not in {'cache-control', 'pragma', 'expires'}]
                return start_response(status, headers, exc_info)
            if (privacy_lifecycle['materials'] or privacy_lifecycle['disclosure_materials']) and not args.gateway and environ['PATH_INFO'] in (
                    '/api/auth/mfa/enroll/begin', '/api/auth/mfa/enroll/confirm'):
                # Replace disposable issued materials before they reach a captured UI.
                # The real endpoints still execute; no usable key/code is an artifact.
                captured = []
                def capture(status, headers, exc_info=None):
                    captured.append((status, headers, exc_info))
                response = application(environ, capture)
                try:
                    payload = b''.join(response)
                finally:
                    if hasattr(response, 'close'):
                        response.close()
                if captured[0][0].startswith('200'):
                    data = json.loads(payload)
                    if 'secret' in data:
                        if privacy_lifecycle['disclosure_materials']:
                            # Valid syntax, deliberately unrelated to the persisted seed.
                            synthetic = 'SYNTHETICENROLLMENTCANARY'
                            from accounts.views import _qr_svg
                            uri = 'otpauth://totp/Synthetic?secret=' + synthetic
                            data.update(secret=synthetic, otpauth_uri=uri, qr_svg=_qr_svg(uri))
                        else:
                            data.update(secret='SYNTHETIC-ENROLLMENT-CANARY', otpauth_uri='#synthetic-not-a-key', qr_svg='')
                    if 'recovery_codes' in data:
                        data['recovery_codes'] = ['SYNTHETIC-RECOVERY-CANARY-' + str(i) for i in range(10)]
                    payload = json.dumps(data).encode()
                status, headers, exc_info = captured[0]
                headers = [(k, v) for k, v in headers if k.lower() != 'content-length']
                if environ['PATH_INFO'] == '/api/auth/mfa/enroll/confirm':
                    # Hold the real completed response after its transaction,
                    # modeling an ambiguous network result without replaying it.
                    time.sleep(privacy_lifecycle['confirm_delay_ms'] / 1000)
                lifecycle_response(status, headers + [('Content-Length', str(len(payload)))], exc_info)
                return [payload]
            return application(environ, lifecycle_response)
        with make_server('127.0.0.1', args.port, diagnostic_application, server_class=Server, handler_class=Quiet) as server:
            print('READY ' + json.dumps({'origin': 'http://127.0.0.1:' + str(server.server_port)}), flush=True)
            server.serve_forever()


if __name__ == '__main__':
    main()
