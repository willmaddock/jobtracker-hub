"""Ordinary response privacy only. Existing views/middleware remain the authority."""
from django.conf import settings
from django.utils.cache import add_never_cache_headers


class PrivateHistoryMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # No client field, header or query parameter can opt out of this policy.
        path = request.path_info
        protected = (not settings.JTH_GATEWAY
                     and (path in {'/app', '/admin'} or path.startswith(('/app/', '/admin/', '/api/')))
                     and path not in {'/api/health', '/api/auth/options'})
        request.private_history_policy = protected
        self._actor(request)
        response = self.get_response(request)
        if protected:
            # Preserve already established exact no-store contracts (including
            # evidence APIs). Harden responses that lacked storage prohibition.
            directives = {item.strip().lower() for item in response.get('Cache-Control', '').split(',')}
            if 'no-store' not in directives:
                add_never_cache_headers(response)
            response['Pragma'] = 'no-cache'
            if (getattr(request, 'private_history_actor', None)
                    and response.get('Content-Type', '').split(';')[0] == 'text/html'):
                # A rejection-only identity comparison for fresh GET checks, not
                # an authentication token, session identifier or access grant.
                response['X-JTH-Private-Actor'] = request.private_history_actor
        return response

    @staticmethod
    def _actor(request):
        if request.private_history_policy and request.user.is_authenticated:
            request.private_history_actor = str(request.user.pk)
        else:
            request.__dict__.pop('private_history_actor', None)

    def process_template_response(self, request, response):
        # A login/logout view can change the principal before DRF renders HTML.
        # Observe that existing result; never carry a previous actor into it.
        self._actor(request)
        return response
