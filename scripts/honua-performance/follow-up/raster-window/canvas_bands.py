#!/usr/bin/env python3
"""Test one all-band metadata enumeration in the WCS frame canvas, holding the remaining SQL fixed."""
import argparse
import gzip
import hashlib
import json
from pathlib import Path

from experiment import SHAPES, WCS_PARAMETER_TYPES, sql, walk, write_json

OLD = '''FROM generate_series(1, ST_NumBands(i.rast)) AS n,
                    LATERAL ST_BandMetaData(i.rast, n) AS m
               ORDER BY n'''
NEW = '''FROM ST_BandMetaData(i.rast, ARRAY[]::integer[]) AS m
               WHERE m.bandnum IS NOT NULL
               ORDER BY m.bandnum'''


def candidate(query):
    if query.count(OLD) != 1 or query.count('OFFSET 0') != 2:
        raise ValueError('Expected one per-band canvas and the two measured export projections')
    return query.replace(OLD, NEW)


def semantics(db, queries, output):
    # Use the exact canvas projection from each real query for arbitrary test rasters.
    template = Path(__file__).with_name('canvas-semantics.sql').read_text()
    rows = {}
    for name, query in queries.items():
        start = query.index('SELECT ST_AddBand(i.grid, ARRAY(')
        end = query.index(' AS rast\n)', start)
        frame_start = query.index('WITH frame_input AS MATERIALIZED')
        frame_end = query.index('\n) AS rast\n    FROM frame_data d, frame_grid g', frame_start)
        frame = query[frame_start:frame_end].replace('SELECT d.rast AS rast, g.rast AS grid',
                                                    'SELECT source AS rast, target AS grid')
        result = sql(db, template.replace('/* CANVAS */', query[start:end]).replace('/* FRAME */', frame))
        rows[name] = [json.loads(line) for line in result.splitlines()]
    write_json(output, {'semantics': rows, 'samples': []})
    assert rows['per-band'] == rows['all-band'], rows
    assert len(rows['all-band']) == 13
    controls = {r['name']: r for r in rows['all-band']}
    for name in ('malformed-empty', 'malformed-truncated'):
        assert controls[name]['rejected'] not in (None, 'accepted')
    assert controls['mixed-types']['metadata_and_first_cell'] == [
        ['8BUI', 0, 0], ['16BSI', -7, -7], ['32BF', 'NaN', 'NaN']]
    assert controls['missing-first']['metadata_and_first_cell'] == [['64BF', 0, 0], ['8BUI', 255, 255]]
    assert controls['missing-last']['metadata_and_first_cell'] == [['16BSI', -7, -7], ['1BB', 0, 0]]
    for name in ('zero-bands', 'null-raster', 'zero-dimensions'):
        assert controls[name]['bands'] == 0 or controls[name]['rejected'] is not None, controls[name]
    for name in ('mixed-types', 'missing-first', 'missing-last', 'missing-both', 'nan-bands', 'same-nodata'):
        frame = controls[name]['padded_frame']
        assert 'wkb_md5' in frame and len(frame['wkb_md5']) == 32 and frame['size'] == [3, 3], frame
    assert controls['missing-first']['padded_frame']['nodata'] == [None, 255]
    assert controls['missing-last']['padded_frame']['nodata'] == [-7, None]
    assert controls['missing-both']['padded_frame']['nodata'] == [None, None]
    return rows


def plan_row(shape, connection, rep, arm, query, plan, digest):
    root = plan['Plan']
    nodes = list(walk(root))
    # The canvas sort exclusively consumes metadata function rows.
    sorts = [n for n in nodes if n['Node Type'] == 'Sort' and any(
        p.get('Function Name', '').lower() == 'st_bandmetadata' for p in walk(n))]
    assert len(sorts) == 1, [(n['Node Type'], n.get('Function Name')) for n in nodes]
    sort = sorts[0]
    return {'shape': shape, 'connection': connection, 'arm': arm, 'round': rep, 'warmup': rep == 0,
            'query_sha256': hashlib.sha256(query.encode()).hexdigest(), 'output': digest,
            'execution_ms': plan['Execution Time'], 'planning_ms': plan['Planning Time'],
            'plan_cost': root['Total Cost'], 'jit_functions': plan.get('JIT', {}).get('Functions', 0),
            'sort_estimated_rows': sort['Plan Rows'], 'sort_actual_rows': sort['Actual Rows'],
            'sort_actual_loops': sort['Actual Loops'], 'shared_hits': root['Shared Hit Blocks'],
            'shared_reads': root['Shared Read Blocks'], 'temp_reads': root['Temp Read Blocks'],
            'temp_writes': root['Temp Written Blocks']}


def run(args):
    session_setup = 'SET jit=off; ' if args.jit_off else ''
    records = []
    representative_plans = {}
    controls = None
    keys = 'md5(data), width, height, srid, band_count, xmin, ymin, xmax, ymax'
    if args.capture.is_file():
        inputs = json.loads(gzip.decompress(args.capture.read_bytes()))['candidate']
    else:
        inputs = {s: json.loads((args.capture / f'{s}.json').read_text()) for s in SHAPES}
    for shape in SHAPES:
        inp = inputs[shape]
        queries = {'per-band': inp['query'], 'all-band': candidate(inp['query'])}
        if controls is None:
            controls = semantics(args.db, queries, args.output)
        params = ', '.join(inp['parameters'])
        digests = {}
        pooled_script = [session_setup + 'SET plan_cache_mode=force_custom_plan;']
        schedule = []
        for name, query in queries.items():
            ident = name.replace('-', '_')
            pooled_script.append(f'PREPARE {ident}({WCS_PARAMETER_TYPES}) AS {query};')
            check = f'SELECT row_to_json(t) FROM (SELECT {keys} FROM ({query}) o) t'
            check_statement = f'PREPARE q({WCS_PARAMETER_TYPES}) AS {check}; EXECUTE q({params});'
            digests[name] = json.loads(sql(args.db, session_setup + check_statement))
        for rep in range(4):
            arms = list(queries) if rep % 2 == 0 else list(reversed(queries))
            for name in arms:
                query = queries[name]
                ident = name.replace('-', '_')
                explain = f'EXPLAIN (ANALYZE,BUFFERS,TIMING OFF,FORMAT JSON) EXECUTE {ident}({params});'
                pooled_script.append(explain)
                schedule.append((rep, name))
                statement = f'PREPARE {ident}({WCS_PARAMETER_TYPES}) AS {query}; {explain}'
                plan = json.loads(sql(args.db, session_setup + statement))[0]
                if rep == 0:
                    representative_plans[f'{shape}-{name}'] = plan
                records.append(plan_row(shape, 'fresh', rep, name, query, plan, digests[name]))
        # Keep one backend initialized across each shape's matched sequence, as a connection pool would.
        output = sql(args.db, '\n'.join(pooled_script))
        for rep, name in schedule:
            plan, end = json.JSONDecoder().raw_decode(output)
            output = output[end:].lstrip()
            records.append(plan_row(shape, 'pooled-custom', rep, name, queries[name], plan[0], digests[name]))
        assert not output
        assert digests['per-band'] == digests['all-band']
        receipt = {'semantics': controls, 'samples': records, 'representative_plans': representative_plans}
        if args.jit_off:
            assert all(row['jit_functions'] == 0 for row in records)
            receipt['session_settings'] = {'jit': 'off'}
        write_json(args.output, receipt)
        print(shape, flush=True)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--capture', required=True, type=Path)
    p.add_argument('--db', required=True)
    p.add_argument('--output', required=True, type=Path)
    p.add_argument('--jit-off', action='store_true',
                   help='Disable JIT in both timing arms and their output parity checks')
    run(p.parse_args())
