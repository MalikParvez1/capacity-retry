import unittest
from unittest.mock import patch
from types import SimpleNamespace
import retry


class Tests(unittest.TestCase):
    @patch('retry.time.sleep')
    @patch('retry.probe')
    def test_gate(self, probe, sleep):
        for answers, result in [([True], False), ([False, True], False),
                                ([False] * 3, True)]:
            probe.side_effect = answers
            self.assertEqual(retry.down(), result)
        probe.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            retry.down()

    def test_job(self):
        for state in ['ACCEPTED', 'IN_PROGRESS', 'SUCCEEDED', 'FAILED']:
            job = SimpleNamespace(operation='APPLY', lifecycle_state=state)
            self.assertEqual(retry.eligible(job), state == 'FAILED')
            job.operation = 'DESTROY'
            self.assertFalse(retry.eligible(job))

    def test_state(self):
        resources = [dict(mode='managed', instances=[{}], type='oci_core_' + kind)
                     for kind in ('vcn', 'internet_gateway', 'route_table',
                                  'security_list', 'subnet', 'instance')]
        for count in range(7):
            self.assertEqual(retry.network_only(dict(resources=resources[:count])), count == 5)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        import io
        import json
        import zipfile
        from unittest.mock import MagicMock
        self.sdk = MagicMock()
        self.rm = self.sdk.resource_manager.ResourceManagerClient.return_value
        self.job = SimpleNamespace(operation='APPLY', lifecycle_state='FAILED', id='job')
        self.rm.list_jobs.return_value.data = [self.job]
        self.rm.get_job_logs_content.return_value.data = 'Out of host capacity.'
        variables = {'region': 'test', 'compartment_ocid': 'ocid1.compartment.test'}
        self.rm.get_stack.return_value.data = SimpleNamespace(
            lifecycle_state='ACTIVE', compartment_id='ocid1.compartment.test', variables=variables)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as archive:
            archive.writestr('main.tf', b'example')
        self.rm.get_stack_tf_config.return_value.data.content = buf.getvalue()
        resources = [dict(mode='managed', instances=[{}], type='oci_core_' + kind)
                     for kind in ('vcn', 'internet_gateway', 'route_table',
                                  'security_list', 'subnet')]
        self.rm.get_stack_tf_state.return_value.data.content = json.dumps(dict(resources=resources))
        self.sdk.identity.IdentityClient.return_value.list_availability_domains.return_value.data = [
            SimpleNamespace(name='zone')]
        self.inventory = self.sdk.pagination.list_call_get_all_results.return_value
        self.inventory.data = []
        self.config = json.dumps(dict(credentials=dict(tenancy='root', region='test'),
                                      stack='stack', compartment='ocid1.compartment.test', variables=variables,
                                      files={'main.tf': retry.digest(b'example')}))

    def run_check(self, healthy=False):
        with patch.dict('sys.modules', oci=self.sdk), patch.dict(
                'os.environ', OCI_CONFIG=self.config), patch('retry.probe', return_value=healthy):
            retry.apply()

    def test_only_capacity(self):
        self.rm.get_job_logs_content.return_value.data = 'Permission denied'
        self.run_check()
        self.rm.create_job.assert_not_called()

    def test_existing_volume(self):
        self.inventory.data = [SimpleNamespace(lifecycle_state='AVAILABLE')]
        self.run_check()
        self.rm.create_job.assert_not_called()

    def test_recovered(self):
        self.run_check(True)
        self.rm.create_job.assert_not_called()

    def test_changed_stack(self):
        self.rm.get_stack.return_value.data.variables['region'] = 'elsewhere'
        with self.assertRaises(ValueError):
            self.run_check()
        self.rm.create_job.assert_not_called()

    def test_single_attempt(self):
        self.run_check()
        self.rm.create_job.assert_called_once()

    def test_rate_limit_defers_without_resubmission(self):
        class ServiceError(Exception):
            status = 429
            operation_name = 'create_job'
        self.sdk.exceptions.ServiceError = ServiceError
        with patch.dict('sys.modules', oci=self.sdk), patch('sys.argv', ['retry.py', 'apply']),                 patch('retry.apply', side_effect=ServiceError) as attempt:
            with patch('builtins.print'):
                retry.main()
            attempt.assert_called_once()
