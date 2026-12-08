"""Measure a persistent H3 cube coordinator and two persistent SSH workers."""
from __future__ import annotations

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
from pathlib import Path
import shlex
from statistics import median
import subprocess
from time import perf_counter_ns

from benchmark_cube import freeze_sources, load_spec, package_versions, sha256_file, sha256_json
from dggs_aa.cube import Cube, expand_plan


ARMS = {
    'serial': ('points', 'plain', 'ordered', False, False),
    'parallel': ('points', 'plain', 'ordered', False, True),
    'batch': ('batch', 'plain', 'ordered', False, True),
    'grouped': ('batch', 'plain', 'asset', False, True),
    'factored': ('batch', 'factored', 'asset', False, True),
    'warm': ('batch', 'factored', 'asset', True, True),
}


def encode(obj):
    return json.dumps(obj, separators=(',', ':'), allow_nan=False).encode() + b'\n'


def ms(start):
    return (perf_counter_ns() - start) / 1e6


class Worker:
    def __init__(self, host, stage, placement):
        self.process = subprocess.Popen(
            ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', host,
             'cd ' + shlex.quote(stage) + ' && exec env OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 '
             '/usr/bin/python3 -u cube_worker.py --manifest assets-' + placement + '.json'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        )

    def close(self):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            self.process.wait(timeout=5)
        self.process.stdout.close()

    def call(self, request):
        payload = encode(request)
        t0 = perf_counter_ns()
        self.process.stdin.write(payload)
        self.process.stdin.flush()
        response = self.process.stdout.readline()
        wire_ms = ms(t0)
        if not response:
            raise RuntimeError('worker closed its response stream')
        start = perf_counter_ns()
        result = json.loads(response)
        decode_ms = ms(start)
        if 'error' in result:
            raise RuntimeError(result['error'])
        return result, dict(rpc_ms=wire_ms, decode_ms=decode_ms,
                            request_bytes=len(payload)-1, response_bytes=len(response)-1)


def key(row):
    return row['asset_id'], row['cell_id']


def requests(cube, query, placement, mode, wire):
    if wire == 'plain':
        plan = cube.plan(*query, lookup=mode)
        by_worker = defaultdict(list)
        for row in plan:
            aid = row['asset_id']
            if aid is not None:
                by_worker[placement[aid]].append([aid, row['cell_id'], *row['window']])
        return {host: {'rows': rows} for host, rows in by_worker.items()}, plan
    factored = cube.factor_plan(*query)
    windows = defaultdict(list)
    for layout, *window in factored['windows']:
        windows[layout].append(window)
    groups = defaultdict(list)
    for aid, _year, _var, _uri, layout in factored['assets']:
        groups[placement[aid], layout].append(aid)
    by_worker = defaultdict(list)
    for (host, layout), ids in groups.items():
        by_worker[host].append([ids, windows[layout]])
    return {host: {'groups': values} for host, values in by_worker.items()}, factored


def stitch(plan, facts):
    expected = {key(r) for r in plan if r['asset_id'] is not None}
    if facts.keys() != expected:
        raise ValueError('returned fact coordinates differ from the plan')
    return [[r['cell_id'], r['year'], r['variable'], r['asset_id'], r['window'],
             *facts.get(key(r), (None, None))] for r in plan]


def trial(cube, query, placement, workers, pool, arm):
    lookup, wire, access, reuse, parallel = ARMS[arm]
    started = perf_counter_ns()
    payloads, plan = requests(cube, query, placement, lookup, wire)
    if payloads.keys() != workers.keys():
        raise ValueError('query must activate both workers')
    plan_ms = ms(started)
    rpc_started = perf_counter_ns()
    if parallel:
        futures = {host: pool.submit(workers[host].call, dict(payload, access=access, reuse=reuse))
                   for host, payload in payloads.items()}
        replies = {host: future.result() for host, future in futures.items()}
    else:
        replies = {host: workers[host].call(dict(payload, access=access, reuse=reuse))
                   for host, payload in payloads.items()}
    dispatch_ms = ms(rpc_started)
    combine_started = perf_counter_ns()
    facts = {}
    measurements = {}
    for host, (response, rpc) in replies.items():
        for aid, cell, count, total in response['facts']:
            if placement[aid] != host or (aid, cell) in facts:
                raise ValueError('duplicate or misrouted fact')
            facts[aid, cell] = (count, total)
        measurements[host] = {**rpc, **{k: v for k, v in response.items() if k != 'facts'}}
    answer = stitch(expand_plan(plan) if wire == 'factored' else plan, facts)
    merge_ms = ms(combine_started)
    return dict(arm=arm, wall_ms=ms(started), plan_ms=plan_ms, dispatch_ms=dispatch_ms,
                merge_ms=merge_ms, workers=measurements, facts=len(facts)), answer


def summarize(records):
    groups = defaultdict(list)
    for r in records:
        groups[r['case'], r['arm']].append(r)
    summary = {}
    for (case, arm), rows in groups.items():
        paired = {r['round']: r for r in groups[case, 'serial']}
        summary.setdefault(case, {})[arm] = {
            'milliseconds': {key: median(r[key] for r in rows)
                             for key in ('wall_ms', 'plan_ms', 'dispatch_ms', 'merge_ms')},
            'paired_vs_serial': median(paired[r['round']]['wall_ms']/r['wall_ms'] for r in rows),
            'per_worker_median': {host: {field: median(r['workers'][host][field] for r in rows)
                for field in ('wall_ms','open_ms','read_ms','reduce_ms','rpc_ms','opens','reads','hits',
                              'request_bytes','response_bytes')} for host in rows[0]['workers']},
        }
    return summary


def run(args):
    manifest = args.manifest.resolve()
    spec = load_spec(manifest)
    spec['assets'] = [e for e in spec['assets']
                      if e['phase'] == 'base' and Path(e['path']).stem.startswith('s11_')]
    selected, entries, _ = freeze_sources(spec, manifest.parent, args.root)
    ids = {e['id'] for e in entries}
    if args.placement == 'balanced':
        placed_on_14 = {a.asset_id for a in selected if a.variable in ('Albedo', 'Desertification')}
    else:
        placed_on_14 = {a.asset_id for a in selected if a.year < 2002 or
                        a.variable in ('Albedo', 'Desertification')}
    placement = {aid: args.host14 if aid in placed_on_14 else args.host13 for aid in ids}
    if len(selected) != 12:
        raise ValueError('expected the frozen twelve-asset mock scene')
    if set(placement.values()) != {args.host13, args.host14}:
        raise ValueError('both shards must be active')
    args.out.mkdir(exist_ok=False, parents=True)
    records = []
    with ExitStack() as stack:
        cube = stack.enter_context(Cube.create(args.out / 'cube.sqlite', spec['cells']))
        cube.append(selected)
        workers = {}
        worker_versions = {}
        for host, stage in ((args.host13,args.stage13),(args.host14,args.stage14)):
            worker = workers[host] = Worker(host, stage, args.placement)
            stack.callback(worker.close)
            worker.call({'reset':True})
            worker_versions[host] = worker.call({'info': True})[0]['info']
            if worker_versions[host]['assets'] != list(placement.values()).count(host):
                raise ValueError('worker manifest differs from asset placement')
        pool = stack.enter_context(ThreadPoolExecutor(max_workers=2))
        groups = [c for c in spec['cells'] if sum(r['asset_id'] is not None for r in
                  cube.plan([c], spec['years'], spec['variables'])) == len(selected)]
        if len(groups) < 6:
            raise ValueError('need six co-located cells')
        outside = next(c for c in spec['cells'] if all(r['asset_id'] is None for r in
                        cube.plan([c], spec['years'], spec['variables'])))
        workloads = {'one': (groups[:1], spec['years'], spec['variables']),
                     'six': (groups[:6]+[outside], spec['years'], spec['variables'])}
        data = dict(manifest_sha256=sha256_file(manifest),
                    source_sha256={p.name: sha256_file(p) for p in (Path(__file__),Path(__file__).with_name('cube_worker.py'))},
                    transport='persistent SSH with newline-delimited JSON; excludes SSH setup',
                    coordinator_versions=package_versions(), worker_versions=worker_versions,
                    placement=args.placement,
                    assets=[dict(id=e['id'], sha256=e['sha256'], host=placement[e['id']]) for e in entries if e['id'] in ids],
                    workloads=workloads, repeats=args.repeats, arms=ARMS)
        (args.out / 'manifest.json').write_text(json.dumps(data,indent=2)+'\n')
        fh = stack.enter_context((args.out / 'trials.jsonl').open('x',encoding='utf-8'))
        for case, query in workloads.items():
            plan = cube.plan(*query)
            if plan != cube.plan(*query, lookup='points'):
                raise ValueError('catalog lookup changed the plan')
            expected = [[r['cell_id'],r['year'],r['variable'],r['asset_id'],r['window'],r['valid_count'],r['sum']]
                        for r in cube.stats(*query)]
            for worker in workers.values():
                worker.call({'reset':True})
            _, prime = trial(cube, query, placement, workers, pool, 'warm')
            if prime != expected:
                raise ValueError(f'{case}: worker output differs from coordinator native reference')
            arms = list(ARMS)
            for round_id in range(args.repeats):
                shift = round_id % len(arms)
                for position, arm in enumerate(arms[shift:]+arms[:shift]):
                    record, answer = trial(cube, query, placement, workers, pool, arm)
                    if answer != expected:
                        raise ValueError(f'{case}/{arm}: values or missing coordinates differ')
                    for host, worker in record['workers'].items():
                        expected_count = sum(r['asset_id'] in placement and placement[r['asset_id']] == host for r in plan)
                        if arm == 'warm':
                            if worker['opens'] or worker['reads'] or worker['hits'] != expected_count:
                                raise ValueError('invalid warm fact counts')
                        elif worker['hits'] or worker['reads'] != expected_count:
                            raise ValueError('invalid fresh fact counts')
                    record.update(case=case, round=round_id, order=position, sha256=sha256_json(answer),
                                  rows=len(answer), missing=len(answer)-record['facts'])
                    fh.write(json.dumps(record,allow_nan=False)+'\n')
                    fh.flush()
                    records.append(record)
            print(f'{case}: {len(plan)} rows, {args.repeats} paired rounds',flush=True)
    summary = summarize(records)
    (args.out / 'summary.json').write_text(json.dumps(summary,indent=2)+'\n')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for label in ('host13','host14','stage13','stage14'):
        parser.add_argument('--'+label,required=True)
    for label in ('manifest','root','out'):
        parser.add_argument('--'+label,type=Path,required=True)
    parser.add_argument('--repeats',type=int,default=6)
    parser.add_argument('--placement', choices=('skewed', 'balanced'), default='skewed')
    run(parser.parse_args())
