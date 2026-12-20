import hashlib
import http.client
import io
import json
import os
import socket
import sys
import time
import zipfile
from urllib.parse import urlsplit


def probe():
    url = urlsplit(os.environ['HEALTH_URL'])
    if url.scheme != 'https' or not url.hostname or url.username:
        raise ValueError()
    conn = http.client.HTTPSConnection(url.hostname, url.port, timeout=10)
    try:
        conn.request('GET', url.path or '/', headers={'Cache-Control': 'no-cache'})
        response = conn.getresponse()
        if response.status in (502, 503, 504):
            return False
        if response.status == 200 and json.loads(response.read(4096)).get('ok') == 1:
            return True
        raise ValueError()
    except socket.gaierror as err:
        if err.errno != socket.EAI_NONAME:
            raise
        return False
    except ConnectionRefusedError:
        return False
    finally:
        conn.close()


def down():
    for index in range(3):
        if index:
            time.sleep(10)
        if probe():
            return False
    return True


def digest(data):
    return hashlib.sha256(data).hexdigest()


def latest(client, stack):
    return client.list_jobs(stack_id=stack, sort_by='TIMECREATED',
                            sort_order='DESC', limit=1).data[0]


def eligible(job):
    return job.operation == 'APPLY' and job.lifecycle_state == 'FAILED'


def network_only(state):
    expected = {'oci_core_' + kind for kind in
                ('vcn', 'internet_gateway', 'route_table', 'security_list', 'subnet')}
    resources = [r for r in state['resources'] if r['mode'] == 'managed']
    return (len(resources) == len(expected) and
            {r['type'] for r in resources} == expected and
            all(len(r['instances']) == 1 for r in resources))


def apply():
    import oci
    settings = json.loads(os.environ.pop('OCI_CONFIG'))
    cfg = settings['credentials']
    stack = settings['stack']
    tenant = cfg['tenancy']
    compartment = settings['compartment']
    if compartment == tenant or not compartment.startswith('ocid1.compartment.'):
        raise ValueError()
    rm = oci.resource_manager.ResourceManagerClient(cfg, retry_strategy=oci.retry.NoneRetryStrategy())
    job = latest(rm, stack)
    if not eligible(job):
        return 'No failed apply to retry.'
    if 'out of host capacity' not in rm.get_job_logs_content(job.id).data.lower():
        return 'Other failure. Inspect manually.'
    current = rm.get_stack(stack).data
    if (current.lifecycle_state != 'ACTIVE' or current.compartment_id != compartment or
            current.variables != settings['variables'] or
            current.variables['region'] != cfg['region'] or
            current.variables['compartment_ocid'] != compartment):
        raise ValueError()
    with zipfile.ZipFile(io.BytesIO(rm.get_stack_tf_config(stack).data.content)) as archive:
        files = archive.infolist()
        if len(files) != len(settings['files']) or any(
                f.file_size > 65536 or digest(archive.read(f)) != settings['files'][f.filename]
                for f in files):
            raise ValueError()
    if not network_only(json.loads(rm.get_stack_tf_state(stack).data.content)):
        return 'State contains other resources. Inspect manually.'
    compute = oci.core.ComputeClient(cfg)
    storage = oci.core.BlockstorageClient(cfg)
    def occupied(method, **kwargs):
        rows = oci.pagination.list_call_get_all_results(
            method, compartment_id=compartment, **kwargs).data
        return any(row.lifecycle_state != 'TERMINATED' for row in rows)
    domains = oci.identity.IdentityClient(cfg).list_availability_domains(tenant).data
    if (not domains or occupied(compute.list_instances) or occupied(storage.list_volumes)
            or any(occupied(storage.list_boot_volumes, availability_domain=d.name)
                   for d in domains)):
        return 'Inventory occupied. No new instance.'
    if probe() or latest(rm, stack).id != job.id:
        return 'Service or job changed. Skipping.'
    models = oci.resource_manager.models
    details = models.CreateApplyJobOperationDetails(execution_plan_strategy='AUTO_APPROVED')
    rm.create_job(models.CreateJobDetails(stack_id=stack, operation='APPLY',
                  job_operation_details=details), opc_retry_token=digest(job.id.encode()))
    return 'Submitted one capacity retry.'


def main():
    if sys.argv[1:] == ['apply']:
        import oci
        config = os.environ['OCI_CONFIG']
        for attempt in range(3):
            try:
                os.environ['OCI_CONFIG'] = config
                print(apply())
                break
            except oci.exceptions.ServiceError as err:
                print('API status', err.status, err.operation_name)
                if attempt == 2 or err.status not in (429, 500, 502, 503, 504):
                    raise
                time.sleep(8 * (attempt + 1))
    elif not down():
        print('Healthy.')
    elif os.getenv('READY') != 'true':
        print('::warning::Endpoint unavailable. Monitoring only until recovery is configured.')
    else:
        with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
            print('retry=true', file=output)


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print('::error::Stopped safely.', type(error).__name__)
        sys.exit(1)
