"""Paired, local release benchmark for the M4.6 feature graph. Use a new output directory."""
import argparse
from collections import Counter
import ctypes
import json
import math
import os
from pathlib import Path
import platform
import random
from statistics import median
import subprocess
import sys
import sysconfig
from threading import Timer
import winreg

from qualify_m41 import ROOT, digest, require
from phase1.fixtures import plate
from phase1.model import Document, Feature, rectangle

SEED = 1729
BLOCKS = {'batch8': 24, 'plate150': 12}
BINARY = ROOT/'product/target/release/examples/opus-scale.exe'


def inputs():
    batch = []
    for width in range(41, 49):
        params = (('breedte', width), ('diepte', 24), ('hoogte', 10))
        features = (Feature('Extrusion', 'extrude', (('height', 'hoogte'),)),
                    Feature('Hole', 'hole', (('x', 10), ('y', 8), ('diameter', 4), ('depth', None)), 'face'),
                    Feature('Fillet', 'fillet', (('radius', 2),), 'rear_top'))
        batch.append(Document(str(width), params, rectangle(width, 24), ('A','B','C','D'), features).data())
    return {'batch8': batch, 'plate150': [plate(150).data()]}


def inspect(row, case, workers, reference):
    size = 8 if case == 'batch8' else 1
    require(row['elapsed_ms'] > 0 and row['workers'] == workers and row['active_lanes'] == min(size,workers),
            'Wrong worker budget or clock')
    require([r['index'] for r in row['records']] == list(range(size)), 'Incomplete or unordered workload')
    witnesses = []
    for r in row['records']:
        i, m = r['index'], r['measure']
        require(r['lane'] == i % min(size,workers) and m['valid'] and m['solids']==1, 'Lane or validity changed')
        if case == 'batch8':
            volume = (41+i)*(240-4*(1-math.pi/4))-40*math.pi
            holes, faces, features = [(10,8,2)], 8, 3
        else:
            volume = 1200*80*12-150*math.pi*1.5**2*12
            holes = [(24*(n//3+0.5), 20*(1+n%3), 1.5) for n in range(150)]
            faces, features = 156, 151
        require(m['faces']==faces and abs(m['volume']-volume)<=1e-6 and r['features']==features
                and r['reused']==0, f'{case}/{i}: topology, volume or cold graph changed: {m["volume"]}')
        require(all(math.dist(a,b)<=1e-7 for a,b in zip(m['holes'],holes,strict=True)), 'Cylinder geometry changed')
        witnesses.append((r['brep_sha256'],r['bytes'],r['metadata_sha256']))
    if reference is not None:
        require(witnesses == reference, f'{case}: B-rep or ports changed at {workers} workers')
    return witnesses


def percentile(values, p):
    s=sorted(values)
    i=(len(s)-1)*p
    return s[int(i)] + (i-int(i))*(s[math.ceil(i)]-s[int(i)])


def summarize(blocks, arms):
    # Resample whole paired blocks, using the same indices for adjacent-arm efficiency.
    ratios = {a:[b['1A']/b[a] for b in blocks] for a in arms}
    rng=random.Random(SEED)
    boot={a:[] for a in arms}
    for _ in range(5000):
        indices=rng.choices(range(len(blocks)),k=len(blocks))
        for a in arms:
            boot[a].append(median(ratios[a][i] for i in indices))
    def interval(vals):
        return [percentile(vals,.025),percentile(vals,.975)]
    result={}
    previous=None
    for a in arms:
        speed=median(ratios[a])
        n=1 if a in ('1A','1B') else int(a)
        item={'median_ms':median(b[a] for b in blocks),'speedup':speed,'ci95':interval(boot[a]),
              'efficiency':speed/n,'efficiency_ci95':interval([x/n for x in boot[a]])}
        if a!='1B':
            if previous:
                key,old=previous
                item['incremental_efficiency']=(speed-median(ratios[key]))/(n-old)
                item['incremental_ci95']=interval([(v-u)/(n-old) for u,v in zip(boot[key],boot[a],strict=True)])
            previous=a,n
        result[a]=item
    return result


def topology():
    # Windows variable-sized SYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX, RelationProcessorCore.
    api=ctypes.windll.kernel32.GetLogicalProcessorInformationEx
    n=ctypes.c_ulong()
    api(0,None,ctypes.byref(n))
    buf=ctypes.create_string_buffer(n.value)
    require(api(0,buf,ctypes.byref(n)), 'CPU topology unavailable')
    offset=count=0
    while offset<n.value:
        size=int.from_bytes(buf.raw[offset+4:offset+8],'little')
        require(size>=8,'Invalid processor record')
        offset+=size
        count+=1
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,r'HARDWARE\DESCRIPTION\System\CentralProcessor\0') as k:
        name=winreg.QueryValueEx(k,'ProcessorNameString')[0].strip()
    return {'cpu':name,'physical_cores':count,'logical_processors':os.cpu_count(),
            'available_logical_processors':os.process_cpu_count(),'os':platform.platform()}


def write_json(path, value):
    with path.open('x',encoding='utf8',newline='\n') as f:
        json.dump(value,f,indent=2,allow_nan=False)
        f.write('\n')


def measure(out, metadata):
    host=topology()
    workers=[1,2,4,8]+([16] if host['available_logical_processors']>=16 else [])
    arms=['1A','1B',*(str(n) for n in workers[1:])]
    def budget(a):
        return 1 if a in ('1A','1B') else int(a)
    rng=random.Random(SEED)
    write_json(out/'fixtures.json',inputs())
    dll_path=Path(sysconfig.get_paths()['purelib'])/'cadquery_ocp_novtk.libs'
    sources=subprocess.check_output(['git','ls-files','product','bench/m46_scale.rs','bench/qualify_m46.py',
        'bench/qualify_m41.py','bench/phase0/native_threads/main.cpp','legacy/phase1/fixtures.py','legacy/phase1/model.py',
        'legacy/phase1/sketch.py','rust-toolchain.toml'],cwd=ROOT,text=True).splitlines()
    write_json(out/'environment.json',{**metadata,**host,'rustc':subprocess.check_output(['rustc','--version'],text=True).strip(),
        'adapter_sha256':digest(BINARY.read_bytes()),'sdk':os.environ.get('OPUS_OCCT_SDK'),
        'dlls':{p.name:digest(p.read_bytes()) for p in sorted(dll_path.glob('TK*.dll'))},
        'source_sha256':{s:digest((ROOT/s).read_bytes()) for s in sources}})
    timings={}
    baselines={}
    comparisons=Counter()
    with (out/'samples.jsonl').open('x',encoding='utf8',newline='\n') as trace, subprocess.Popen(
            [BINARY,out],stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True,encoding='utf8') as proc:
        def run(case, arm, block, position, save=False):
            # Keep each individual action bounded, including untimed geometry verification.
            watchdog=Timer(180,proc.kill)
            watchdog.start()
            try:
                proc.stdin.write(json.dumps({'fixture':case,'workers':budget(arm),'save':save})+'\n')
                proc.stdin.flush()
                row=json.loads(proc.stdout.readline())
            finally:
                watchdog.cancel()
            trace.write(json.dumps({**metadata,'fixture':case,'arm':arm,'block':block,'position':position,**row},
                                   separators=(',',':'),allow_nan=False)+'\n')
            trace.flush()
            observed=inspect(row,case,budget(arm),baselines.get(case))
            if save:
                baselines[case]=observed
                for i,(sha,_,_) in enumerate(observed):
                    require(digest((out/f'{case}-{i}.brep').read_bytes())==sha,'Saved witness mismatch')
            if block>=0:
                comparisons[case]+=len(observed)
            return row['elapsed_ms']

        try:
            for case, count in BLOCKS.items():
                for j,arm in enumerate(arms):
                    run(case,arm,-1,j,save=j==0)
                blocks=[]
                while len(blocks)<count:
                    order=arms.copy()
                    rng.shuffle(order)
                    # Cyclic rotations balance each arm across measurement positions.
                    for shift in range(len(order)):
                        if len(blocks)>=count:
                            break
                        perm=order[shift:]+order[:shift]
                        b={a:run(case,a,len(blocks),j) for j,a in enumerate(perm)}
                        blocks.append(b)
                        print(f'{case} {len(blocks)}/{count}',flush=True)
                timings[case]=summarize(blocks,arms)
        finally:
            proc.stdin.close()
        require(proc.wait()==0,'Rust measurement failed')
    return {**metadata,'host':host,'seed':SEED,'bootstrap_resamples':5000,'blocks':BLOCKS,
            'control':'1A compared to independent repetition 1B','workers':workers,
            'timings':timings,'timed_digest_checks':dict(comparisons),'serial_witnesses':baselines}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('out',type=Path)
    out=parser.parse_args().out.resolve()
    git=lambda *a:subprocess.check_output(['git',*a],cwd=ROOT,text=True).strip()
    require(not git('status','--porcelain'),'Clean source required')
    commit=git('rev-parse','HEAD')
    out.mkdir(parents=True,exist_ok=False)
    result=measure(out,{'git_commit':commit,'dirty':False})
    require(not git('status','--porcelain') and git('rev-parse','HEAD')==commit,'Source changed')
    write_json(out/'scaling.json',result)
    (out/'SHA256SUMS').write_text(''.join(f'{digest(p.read_bytes())}  {p.name}\n' for p in sorted(out.iterdir())),
                                  encoding='ascii',newline='\n')


if __name__=='__main__':
    main()
