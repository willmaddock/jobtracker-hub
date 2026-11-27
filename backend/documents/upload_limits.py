"""Ordinary WSGI uploads: count actual request bytes before any body parser."""
import re
import tempfile
from django.conf import settings
from django.core.exceptions import RequestDataTooBig, TooManyFilesSent
from django.core.files.uploadedfile import UploadedFile
from django.core.files.uploadhandler import FileUploadHandler
from django.http import JsonResponse
from django.utils.cache import add_never_cache_headers
from .upload_validation import MAX_FILE, MAX_REQUEST

UPLOAD_PATH = re.compile(r'^/api/workspaces/[0-9]+/applications/[0-9]+/(?:documents|uploads)(?:\.[a-z0-9]+)?/?$')


class RequestLimitExceeded(Exception):
    pass


class LimitedInput:
    def __init__(self, source):
        self.source, self.count = source, 0

    def _count(self, result):
        self.count += len(result)
        if self.count > MAX_REQUEST:
            raise RequestLimitExceeded()
        return result

    def read(self, size=-1):
        remaining = MAX_REQUEST + 1 - self.count
        return self._count(self.source.read(min(size, remaining) if size >= 0 else remaining))

    def readline(self, size=-1):
        remaining = MAX_REQUEST + 1 - self.count
        return self._count(self.source.readline(min(size, remaining) if size >= 0 else remaining))


class PrivateUploadHandler(FileUploadHandler):
    """Descriptor-only spool; close on parser failure/request completion/process death."""
    def __init__(self, request):
        super().__init__(request)
        self.files_started = 0
        self.total = 0
        self.open_files = []

    def new_file(self, *args, **kwargs):
        super().new_file(*args, **kwargs)
        self.files_started += 1
        if self.files_started > 20:
            raise RequestLimitExceeded()
        self.file = tempfile.TemporaryFile(mode='w+b')
        self.open_files.append(self.file)
        self.count = 0

    def receive_data_chunk(self, raw_data, start):
        self.count += len(raw_data)
        self.total += len(raw_data)
        if self.count > MAX_FILE or self.total > 64 * 1024 * 1024:
            raise RequestLimitExceeded()
        self.file.write(raw_data)

    def file_complete(self, file_size):
        self.file.seek(0)
        return UploadedFile(self.file, self.file_name, self.content_type, file_size, self.charset)

    def upload_interrupted(self):
        if hasattr(self, 'file'):
            self.file.close()


def rejection(code):
    response = JsonResponse({'code': code}, status=503 if code == 'upload_wsgi_required' else 413)
    add_never_cache_headers(response)
    response['Pragma'] = 'no-cache'
    return response


class UploadLimitMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if settings.JTH_GATEWAY or request.method != 'POST' or not UPLOAD_PATH.fullmatch(request.path_info):
            return self.get_response(request)
        if hasattr(request, 'scope'):
            return rejection('upload_wsgi_required')
        try:
            length = request.META.get('CONTENT_LENGTH', '')
            if length and (not length.isdecimal() or int(length) > MAX_REQUEST):
                return rejection('request_size_limit')
            request._stream = LimitedInput(request._stream)
            request.upload_handlers = [PrivateUploadHandler(request)]
            # Parse here so parser/CSRF middleware failures remain within this
            # bounded boundary. This allocates only anonymous request spools,
            # never business rows/storage objects or authentication authority.
            if request.content_type == 'multipart/form-data':
                request._load_post_and_files()
                if sum(len(k.encode()) + len(v.encode()) for k, values in request.POST.lists() for v in values) > 65536:
                    raise RequestLimitExceeded()
            return self.get_response(request)
        except (RequestLimitExceeded, RequestDataTooBig, TooManyFilesSent):
            return rejection('request_size_limit')
        finally:
            for handler in request.upload_handlers:
                for file in getattr(handler, 'open_files', []):
                    file.close()
            if hasattr(request, '_files'):
                for _, files in request._files.lists():
                    for file in files:
                        file.close()

    def process_exception(self, request, exception):
        if isinstance(exception, RequestLimitExceeded):
            return rejection('request_size_limit')
