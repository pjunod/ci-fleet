"""Synthetic raw producer fixtures for M1 replay/load qualification.

No Forgejo client, credentials or owner calls. The injected forge object
refuses every operation other than reading its static descriptor fields.
"""
from datetime import datetime, timezone

from cifleet.collector import Collector
from cifleet.runner_fleet import parse_workflow
from cifleet.store import Store


class NoNetworkForge:
    org = 'example'
    runner_scope = queue_scope = 'org'
    calls = 0

    def __getattr__(self, name):
        raise AssertionError('qualification must not call Forgejo/owner: ' + name)


def generated(path, pools=100, jobs=1000, *, online=False, start=1_800_000_000):
    now = [start]
    store = Store(str(path))
    c = Collector({'forge_url': 'https://forge.example', 'repo': 'example/qualification',
                   'token': 'synthetic-not-a-credential',
                   'hosts': {f'worker{i}': {'alias': f'physical-{i}'} for i in range(pools)}},
                  forge=NoNetworkForge(), store=store, clock=lambda: now[0])
    repo = c.home; c.repos = [repo]
    text = 'name: Qualification\non: [push]\njobs:\n' + ''.join(
        f'  task-{i}:\n    name: task-{i}\n    runs-on: [self-hosted, pool-{i}]\n' for i in range(pools))
    c.workflows = {repo: [parse_workflow('qualification.yml', text)]}
    c.runners = [{'id': i + 1, 'uuid': f'runner-{i}', 'name': f'gha-worker{i}-general',
                  'labels': ['self-hosted', f'pool-{i}'], 'scope': 'org',
                  'status': 'idle' if online else 'offline'} for i in range(pools)]
    created = datetime.fromtimestamp(now[0] - 600, timezone.utc).isoformat()
    for i in range(jobs):
        run = i // pools + 1; pool = i % pools
        c.runs.setdefault(run, {'id': run, 'repo': repo, 'index_in_repo': run, 'workflow_id': 'qualification.yml',
                               'event': 'pull_request', 'prettyref': f'#{run}', 'status': 'waiting', 'created': created})
        job = {'id': i + 1, 'run_id': run, 'name': f'task-{pool}', 'repo': repo,
               'runs_on': ['self-hosted', f'pool-{pool}'], 'needs': [], 'task_id': 0, 'status': 'waiting'}
        c.queue.append(job); c.run_jobs.setdefault(run, []).append(job)
        c.first_seen[i + 1] = now[0] - 400; c.waiting_since[i + 1] = now[0] - 400
    c.idle_since = {r['name']: now[0] - 400 for r in c.runners}
    c.forge_ok = True; c.polled_at = now[0]; c.forge_version = 'fixture'
    return c, now


def ingest(c, now, *, runner_ok=True, queue_ok=True, applied=True, workflows_ok=True):
    """Date raw replay inputs through the same tracker and full reducer as poll."""
    c.operations_sources.begin_batch(now, c.run_jobs)
    c._operations_note('forge:runners', success=runner_ok, now=now,
                       coverage={'scope': 'org', 'complete': True})
    c._operations_note('forge:queue', success=queue_ok, now=now,
                       coverage={'scope': 'org', 'complete': True})
    c._operations_note('forge:poll', success=applied, now=now)
    c._operations_note('forge:repositories', success=True, now=now, coverage={'complete': True})
    for repo in c.workflows:
        c._operations_note('forge:workflows:' + repo, success=workflows_ok, now=now, coverage={'complete': True})
    for run in c.run_jobs:
        c._operations_note(f'forge:jobs:{run}', success=True, now=now, coverage={'complete': True})
    c._reduce_operations(applied)
    if c.operations_error:
        raise AssertionError('qualification reducer failed: ' + c.operations_error)
    return c.store.operations.detector_state()
