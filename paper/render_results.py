"""Validate frozen cube experiments and generate the Typst result tables."""
import hashlib
import json
from pathlib import Path
from statistics import median

PAPER = Path(__file__).resolve().parent
PACKAGE = PAPER.parent / 'dggs_adaptive_access'
NAMES = {'landsat': 'Landsat', 'mock': 'mock'}


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load(path):
    return json.loads(path.read_text(encoding='utf-8'))


def raw(path):
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]


def require(condition, message):
    if not condition:
        raise ValueError(message)


def build_rows(name, folder, initial, updates):
    data = load(folder / 'summary.json')
    rows = raw(folder / 'build.jsonl')
    expect = {(case, mode, arm, rep) for rep in range(1, 6) for mode in ('flat', 'shared')
              for case in ('base', 'same', 'new')
              for arm in (('cold',) if case == 'base' else ('append', 'rebuild'))}
    indexed = {(r['case'], r['mode'], r['arm'], r['trial']): r for r in rows}
    # Raw round indices are zero- or one-based depending on the run script.
    offset = min(r['trial'] for r in rows) - 1
    require(len(rows) == len(indexed) == 50 and
            {(c, m, a, t-offset) for c, m, a, t in indexed} == expect, 'incomplete build matrix')
    require(data['ok'] and not data['errors'] and data['repeats'] == 5, 'unvalidated build')
    for case in ('base', 'same', 'new'):
        group = [r for r in rows if r['case'] == case]
        for field in ('plan_sha256', 'native_sha256', 'stats_sha256'):
            require(len({r[field] for r in group}) == 1, f'{name}/{case}: unequal {field}')
        for r in group:
            if case != 'base':
                require(r['oracle_ok'] and r['probe_addition_rows'] > 0, 'missing independent additions check')
        def arm(mode, how):
            return [indexed[case, mode, how, t+offset] for t in range(1, 6)]
        def ms(values):
            return median(r['build_ms'] for r in values)
        if case == 'base':
            a,b = arm('flat', 'cold'), arm('shared', 'cold')
            initial.append((name, a[0]['counts']['assets'], b[0]['counts']['layouts'],
                f"{a[0]['counts']['windows']} / {b[0]['counts']['windows']}",
                f"{median(r['db_bytes'] for r in a)/1024:.0f} / {median(r['db_bytes'] for r in b)/1024:.0f}",
                f'{ms(a):.2f} / {ms(b):.2f}',
                f"{median(x['build_ms']/y['build_ms'] for x,y in zip(a,b)):.2f}"))
        else:
            a,b = arm('shared', 'append'), arm('shared', 'rebuild')
            updates.append((name, '同布局' if case == 'same' else '新布局', a[0]['assets_delta'],
                f"{a[0]['windows_delta']} / {b[0]['windows_delta']}", f'{ms(a):.2f} / {ms(b):.2f}',
                f"{median(y['build_ms']/x['build_ms'] for x,y in zip(a,b)):.2f}"))


def stage_rows(name, folder, retrieval, computation):
    info = load(folder / 'summary.json')
    rows = raw(folder / 'stages.jsonl')
    require(info['ok'] and all(info['checks'].values()) and not info['errors'], 'unvalidated stages')
    for stage, label in (('base','基态'), ('after_same','同布局后'), ('after_new','再加新布局后')):
        def items(unit):
            return [r for r in rows if r['unit'] == unit and r['stage'] == stage]
        p,s,a,x = (items(u) for u in ('plan.paired','serialization','stats','access.mixed'))
        require(len(p)==len(s)==len(x)==5 and len(a)==25, f'{name}/{stage}: incomplete ablation')
        require(all(r['equal'] for r in p+x) and all(r['decoded_equal'] for r in s)
                and all(r['equal_to_warm'] and r['cache_counts_ok'] for r in a), 'ablation changed outputs')
        retrieval.append((name,label,
            f"{median(r['points_ms']/r['batch_ms'] for r in p):.2f}",
            f"{s[0]['plain_bytes']:,}", f"{s[0]['factored_bytes']:,}",
            f"{(1 - s[0]['factored_bytes']/s[0]['plain_bytes'])*100:.1f}%"))
        vals = {v: median(r['ms'] for r in a if r['variant']==v) for v in ('fresh','cold','warm')}
        computation.append((name,label,*(f'{t:.2f}' for t in vals.values()),
             f"{median(r['left_ms']/r['right_ms'] for r in x):.2f}", str(x[0]['requests'])))


def distributed_rows():
    cases = ('one', 'six')
    arms = ('serial', 'parallel', 'batch', 'grouped', 'factored', 'warm')
    results = []
    reference_hashes = {}
    for placement, label in (('skewed', '2 / 10'), ('balanced', '6 / 6')):
        folder = PAPER / 'evidence' / 'three-node' / placement
        manifest = load(folder / 'manifest.json')
        require(manifest['manifest_sha256'] == sha(PAPER / 'inputs/mock.json'), 'distributed input mismatch')
        for script, digest in manifest['source_sha256'].items():
            require(digest == sha(PACKAGE / 'scripts' / script), f'distributed source mismatch: {script}')
        trials = raw(folder / 'trials.jsonl')
        index = {(r['case'], r['round'], r['arm']): r for r in trials}
        expected = {(c, i, a) for c in cases for i in range(6) for a in arms}
        require(len(trials) == len(expected) and index.keys() == expected, 'incomplete distributed matrix')
        for case, facts, missing in (('one', 12, 12), ('six', 72, 96)):
            query_rows = [r for r in trials if r['case'] == case]
            hashes = {r['sha256'] for r in query_rows}
            require(len(hashes) == 1 and reference_hashes.setdefault(case, hashes) == hashes,
                    'distributed outputs differ across placements or methods')
            for r in query_rows:
                reads = sum(w['reads'] for w in r['workers'].values())
                hits = sum(w['hits'] for w in r['workers'].values())
                require((r['facts'], r['missing'], r['rows']) == (facts, missing, facts + missing), 'wrong fact coverage')
                require((reads, hits) == ((0, facts) if r['arm'] == 'warm' else (facts, 0)), 'wrong worker read/hit counts')
            medians = [median(index[case, i, arm]['wall_ms'] for i in range(6)) for arm in arms]
            results.append((label, '1 格' if case == 'one' else '6 格', *(f'{v:.2f}' for v in medians)))
    print('Verified 144 three-node trials and cross-placement output identity.')
    return results


def main():
    tables = {k: [] for k in ('initial','updates','retrieval','computation','locality')}
    tables['distributed'] = distributed_rows()
    for dataset,name in NAMES.items():
        src=PAPER/'evidence'/dataset
        manifest_sha=sha(PAPER/'inputs'/f'{dataset}.json')
        for arm,script in [('build','benchmark_cube.py'),('stages','benchmark_cube_stages.py'),
                           ('locality','benchmark_cube_locality.py')]:
            meta=load(src/arm/'summary.json')
            require(meta['manifest_sha256']==manifest_sha and meta['script_sha256']==sha(PACKAGE/'scripts'/script),
                    f'{dataset}/{arm}: source identity mismatch')
            if arm != 'locality':
                require(meta['cube_module_sha256']==sha(PACKAGE/'src/dggs_aa/cube.py'), 'cube source identity mismatch')
        build_rows(name, src/'build', tables['initial'], tables['updates'])
        stage_rows(name, src/'stages', tables['retrieval'], tables['computation'])
        loc=raw(src/'locality/trials.jsonl')
        require(len(loc)==10,'incomplete locality matrix')
        for count in (1,3):
            a=[r['methods'] for r in loc if r['cells']==count]
            require(len(a)==5 and all(r['ordered']['reads']==r['asset']['reads'] for r in a), 'different read counts')
            tables['locality'].append((name,count,
              f"{median(r['ordered']['opens'] for r in a):.0f} / {median(r['asset']['opens'] for r in a):.0f}",
              f"{median(r['asset']['reads'] for r in a):.0f}",
              f"{median(r['ordered']['ms']/r['asset']['ms'] for r in a):.2f}"))
    with (PAPER/'results.typ').open('w',encoding='utf-8') as out:
        for label,rows in tables.items():
            out.write(f'#let {label} = (\n')
            for row in rows:
                out.write('  ('+', '.join(json.dumps(str(v),ensure_ascii=False) for v in row)+'),\n')
            out.write(')\n')
    print('Verified 100 construction arms, 30 lookup/serialization/mixed pairs and 20 locality pairs.')


if __name__ == '__main__':
    main()
