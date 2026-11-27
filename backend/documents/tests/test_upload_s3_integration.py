"""SDK fault fixtures plus explicit opt-in dedicated-provider acceptance."""
import hashlib
import io
import os
from types import SimpleNamespace
from unittest import skipUnless
from django.test import SimpleTestCase
from botocore.stub import Stubber
from botocore.exceptions import ClientError
from storages.backends.s3 import S3Storage
from documents.upload_storage import S3UploadStorage, StorageUncertain


class S3ConditionalFixtures(SimpleTestCase):
    def setUp(self):
        self.adapter = S3UploadStorage(S3Storage(access_key='fictional', secret_key='fictional',
            bucket_name='fictional-upload-fixtures', region_name='us-east-1'))
        key = 'u/1/2/'+'a'*32+'.txt'
        self.attempt = SimpleNamespace(object_key=key, temporary_key=key+'.part', size=7,
            sha256=hashlib.sha256(b'fixture').hexdigest())
        self.stub = Stubber(self.adapter.client)
        self.stub.activate()
        self.addCleanup(self.stub.deactivate)
        self.addCleanup(self.stub.assert_no_pending_responses)

    def test_write_requires_conditional_create_and_actual_hash_verification(self):
        import base64
        params = {'Bucket': self.adapter.bucket, 'Key': self.attempt.object_key, 'Body': b'fixture',
                  'IfNoneMatch': '*', 'ChecksumSHA256': base64.b64encode(bytes.fromhex(self.attempt.sha256)).decode()}
        self.stub.add_response('put_object', {'ETag': 'etag'}, params)
        self.stub.add_response('get_object', {'Body': io.BytesIO(b'fixture'), 'ETag': 'etag'},
                               {'Bucket': self.adapter.bucket, 'Key': self.attempt.object_key})
        self.assertEqual(self.adapter.write(self.attempt, io.BytesIO(b'fixture')), {'ETag': 'etag'})

    def test_cleanup_conditional_delete_and_deny_marker(self):
        params = {'Bucket': self.adapter.bucket, 'Key': self.attempt.object_key}
        self.stub.add_response('head_object', {'ContentLength': 7, 'ETag': 'old'}, params)
        self.stub.add_response('delete_object', {}, {**params, 'IfMatch': 'old'})
        self.stub.add_response('put_object', {}, {**params, 'Body': b'', 'IfNoneMatch': '*'})
        self.stub.add_response('head_object', {'ContentLength': 0, 'ETag': 'marker'}, params)
        self.adapter.retire(self.attempt)

    def test_stale_cleanup_cannot_delete_changed_marker(self):
        params = {'Bucket': self.adapter.bucket, 'Key': self.attempt.object_key}
        self.stub.add_response('head_object', {'ContentLength': 7, 'ETag': 'old'}, params)
        self.stub.add_client_error('delete_object', 'PreconditionFailed', http_status_code=412,
                                   expected_params={**params, 'IfMatch': 'old'})
        with self.assertRaises(ClientError):
            self.adapter.retire(self.attempt)

    def test_wrong_bytes_cannot_be_verified_by_etag(self):
        self.stub.add_response('get_object', {'Body': io.BytesIO(b'changed'), 'ETag': 'plausible'},
                               {'Bucket': self.adapter.bucket, 'Key': self.attempt.object_key})
        with self.assertRaises(StorageUncertain):
            self.adapter.inspect(self.attempt)

    def test_versioned_cleanup_stays_unresolved_until_provider_qualification(self):
        params = {'Bucket': self.adapter.bucket, 'Key': self.attempt.object_key}
        self.stub.add_response('head_object', {'ContentLength': 0, 'ETag': 'marker', 'VersionId': 'v1'}, params)
        self.stub.add_client_error('put_object', 'PreconditionFailed', http_status_code=412,
                                   expected_params={**params, 'Body': b'', 'IfNoneMatch': '*'})
        self.stub.add_response('head_object', {'ContentLength': 0, 'ETag': 'marker', 'VersionId': 'v1'}, params)
        with self.assertRaises(StorageUncertain):
            self.adapter.retire(self.attempt)


@skipUnless(os.environ.get('JTH_UPLOAD_S3_ACCEPTANCE') == 'I_AUTHORIZE_DISPOSABLE_PRIVATE_TEST_OBJECTS',
            'Dedicated private production-equivalent S3 acceptance not authorized/configured')
class ProviderAcceptance(SimpleTestCase):
    def test_exact_conditional_write_read_and_retirement(self):
        import uuid
        bucket = os.environ['JTH_UPLOAD_S3_TEST_BUCKET']
        self.assertTrue(bucket.startswith('jth-upload-validation-'))
        prefix = 'ui10c-validation/' + uuid.uuid4().hex
        adapter = S3UploadStorage(S3Storage(bucket_name=bucket, location=prefix))
        key = 'u/1/1/'+uuid.uuid4().hex+'.txt'
        attempt = SimpleNamespace(object_key=key, temporary_key=key+'.part', size=7,
            sha256=hashlib.sha256(b'fixture').hexdigest())
        adapter.write(attempt, io.BytesIO(b'fixture'))
        self.assertEqual(adapter.read(attempt), b'fixture')
        with self.assertRaises(ClientError):
            adapter.write(attempt, io.BytesIO(b'fixture'))
        adapter.retire(attempt)
        # Empty deny markers are intentionally retained; this test is not a
        # bucket/privacy/load or full version-history-erasure certification.
