"""Audit the discrepancy register and the independent corruption control."""
import json
from pathlib import Path
import sys


def cases(path):
    report=json.loads(Path(path).read_bytes())
    if report['dirty'] or report['adapter']!='legacy':
        raise ValueError('Formele toets vereist een schone legacy-run')
    return report,{c['id']:c for g in report['contracts'].values() for c in g['cases']}


def verify(normal, injected):
    clean, rows=cases(normal)
    fault, changed=cases(injected)
    if clean['injected'] or not fault['injected'] or clean['git_commit']!=fault['git_commit']:
        raise ValueError('Verkeerde uitvoer voor de controlearmen')
    known={'C02/degenerate-tangent-direction','C02/independent-edit'}
    for i in [1,2,4]:
        key='C02/drag-tangent-circle-stays-on-accepted-side'+str(i)
        known.add(key)
        diff,=rows[key]['differences']
        if diff['field']!='point' or abs(diff['actual'][0]-diff['expected'][0])>1e-6 or abs(diff['actual'][1]+2)>1e-6:
            raise ValueError(key)
    degenerate=rows['C02/degenerate-tangent-direction']['error']
    if degenerate!={'type':'ValueError','message':'Tangency requires a nonzero line in the initial sketch'}:
        raise ValueError(degenerate)
    if rows['C02/independent-edit']['differences']!=[{'field':'recomputed_islands','expected':1,'actual':2}]:
        raise ValueError('Afwijkende eilanddiagnose')
    if set(rows)!=set(changed) or any(rows[k]['case_sha256']!=changed[k]['case_sha256'] for k in rows):
        raise ValueError('Andere cases in de injectiearm')
    for records,wanted in [(rows,known),(changed,known|{'C03/plate'})]:
        failures={k for k,c in records.items() if not c['passed']}
        if failures!=wanted:
            raise ValueError(f'Gewijzigde afwijkingen: {failures ^ wanted}')
    diff,=changed['C03/plate']['differences']
    if diff['field']!='volume' or abs(diff['actual']-rows['C03/plate']['observed']['volume']-1)>1e-6:
        raise ValueError('Volumefout niet gedetecteerd')
    print(f'{len(rows)} cases, {len(known)} benoemde solverafwijkingen, extra volumefout gedetecteerd.')


if __name__=='__main__':
    verify(*sys.argv[1:])
