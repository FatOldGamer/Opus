"""Qualify the part cutoff and publication routes against frozen contract oracles and full legacy builds."""
import copy
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest.mock import patch

from qualify_m43 import geometry, main, prototype
from qualify_m41 import ROOT, require
from materialized import model, rebuild, stage_witness

PARTS = ('part','outside','parameter_return','suppressed_and_enabled','reference','origin','history')


def fixture(family, name):
    return json.loads((ROOT/'contracts'/family/'cases'/f'{name}.json').read_bytes())


def extra_observation(executable, key, case):
    with TemporaryDirectory() as tmp:
        request, response = (Path(tmp)/s for s in ('input.json','output.json'))
        request.write_text(json.dumps({'schema':1,'seed':1729,'jobs':[{'id':key,'case':case}]}), 'utf8')
        subprocess.run([executable,request,response], check=True)
        row, = json.loads(response.read_bytes())['rows']
        require(row['id'] == key and 'observed' in row, str(row))
        return row['observed']


def independent_transitions(case, observed):
    docs = [model.Document.from_data(d) for d in case['documents']]
    prior, history = rebuild(docs[0])
    incremental = prior
    results = []
    for doc, trace in zip(docs[1:],observed['transitions'], strict=True):
        fresh, fresh_history = rebuild(doc)
        with patch.object(model,'_run_feature',wraps=model._run_feature) as calls:
            incremental = model.evaluate(doc, previous=incremental)
        actual_calls = [c.args[0].id for c in calls.call_args_list]
        rust_calls = [trace['steps'][i] for i in trace['rebuilt']]
        require(rust_calls == actual_calls and trace['parity'] and incremental.measure == fresh.measure,
                f'Changed evaluation count or result: {rust_calls} / {actual_calls}')
        comparisons = []
        for decision in trace['decisions']:
            node = decision['node']
            old_stage, new_stage = (s.features[node].stage for s in (prior,fresh))
            oracle = stage_witness(old_stage,history) == stage_witness(new_stage,fresh_history)
            require(oracle == decision['equal'] == decision['oracle_equal'], f'{node}: native witness mismatch')
            comparisons.append({'node':node,'rust_equal':decision['equal'],'independent_legacy_equal':oracle})
        results.append({'rust_calls':rust_calls, 'legacy_calls':actual_calls,'full_calls':len(trace['full']),
                        'parity':trace['parity'],'comparisons':comparisons})
        prior, history = fresh, fresh_history
    return results


def qualify(executable, out, commit):
    extra = geometry(executable,out,commit)
    rows = json.loads((out/'rust.json').read_bytes())['contracts']
    by_name = {r['id'].split('/')[1]:r['observed'] for r in rows['C05']['cases'] if r['passed']}
    require(set(by_name) == set(PARTS),'Wrong C05 part scope')
    transitions = {name:independent_transitions(fixture('C05',name),by_name[name])
                   for name in ('outside','parameter_return','suppressed_and_enabled')}
    decisions = [d for cases in transitions.values() for case in cases for d in case['comparisons']]
    require(len(decisions)==5 and all(d['independent_legacy_equal'] for d in decisions),'Lost geometry cutoff')
    # A moved blind hole retains volume and topology counts. Its new position must invalidate the consumer.
    changed = fixture('C05','outside')
    for doc,x in zip(changed['documents'],(20.,32.),strict=True):
        pairs = doc['features'][1]['values']
        next(p for p in pairs if p[0]=='x')[1]=x
    near_miss = independent_transitions(changed,extra_observation(executable,'C05/moved-hole',changed))
    require(any(not d['rust_equal'] for d in near_miss[0]['comparisons']),'Material change was cut off')

    graph = by_name['part']
    require((graph['coarse'],graph['fine'],graph['reverse'])==(18,14,14) and graph['parity'],'Part graph regression')
    graph_change = fixture('C05','part')
    graph_change['source_revisions'][1]['datum']=1
    reverse = extra_observation(executable,'C05/changed-datum',graph_change)
    require(reverse['fine']==reverse['reverse']==18 and reverse['parity']
            and reverse['executed']['fine'] != reverse['executed']['reverse'], 'Reverse order not exercised')

    publication = rows['C07']['cases'][0]['observed']
    trace = publication['trace']
    require([r['same_snapshot'] for r in trace]==[False,True,True,True,False]
            and len({r['published_sha256'] for r in trace[:4]})==1
            and trace[4]['published_sha256'] != trace[0]['published_sha256'], 'Non-atomic publication')
    require(all(trace[i]['candidate_sha256'] and trace[i]['candidate_sha256']!=trace[i]['published_sha256']
                for i in (1,3)) and trace[2]['candidate_sha256'] is None,'Candidate evidence missing')
    split = fixture('C07','publication')
    split['requests'] = [copy.deepcopy(split['requests'][0])]
    split['requests'][0]['parameters']['split']=True
    rejected = extra_observation(executable,'C07/bisect',split)
    legacy = prototype.publication(split,out)
    require(rejected['outcomes']==legacy['outcomes']==['ambiguous'] and rejected['trace'][0]['same_snapshot'],
            'A split with ambiguous tracked references must preserve the previous part')
    result={'git_commit':commit,'dirty':False,'publication':publication,'ambiguous_split':rejected,
            'part_graph':graph,'changed_datum':reverse,'real_transitions':transitions,'moved_hole':near_miss,
            'metadata_controls':{key:by_name[key] for key in ('reference','history','origin')}}
    (out/'publication-cutoff.json').write_text(json.dumps(result, indent=2)+'\n', encoding='utf8', newline='\n')
    print(f"C05 parts {len(by_name)}/7; C07 1/1; part replay {graph['coarse']}/{graph['fine']}/{graph['reverse']}; "
          f"{len(decisions)} independent geometric cutoffs; publication {publication['outcomes']}")
    return {**extra,'publication_cutoff':'publication-cutoff.json'}


if __name__ == '__main__':
    main(supported=('C01','C03','C04','C07','C08',*(f'C05/{k}' for k in PARTS)), extra_check=qualify)
