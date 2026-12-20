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
