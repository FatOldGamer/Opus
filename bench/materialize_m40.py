"""Reproduce the portable M4.0 inputs from the frozen prototype and original case bytes."""
from dataclasses import asdict, replace
import json
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'legacy'),str(ROOT/'bench')]
import phase1
phase1.__path__.append(str(ROOT/'bench/phase1'))
import graafproef
from phase0.model import Params
from phase0 import geometry
from phase1.verify_output_ports_a5 import _documents, _stock, _hole
from phase1.verify_references import _document, _sketch, _STOCK, _SHIFTED_EDGE
from phase2 import fixtures, storage
from phase2.model import Assembly
from phase2.joints import Joint, Pose, Coupling
from phase3.fixtures import analytic_plan

TAG='mijlpaal/contracten-adr002'


def old(family, name):
    return json.loads(subprocess.check_output(
        ['git','show',f'{TAG}:contracts/{family}/cases/{name}.json'],cwd=ROOT))


def save(family,name,data):
    path=ROOT/'contracts'/family/'cases'/(name+'.json')
    text=json.dumps(data,ensure_ascii=False,indent=2,allow_nan=False)
    if 'nodes' in data:
        # Keep each node on its own line, including in the 10,110-node graph.
        header={k:v for k,v in data.items() if k!='nodes'}
        lines=[json.dumps(n,ensure_ascii=False,separators=(',',':')) for n in data['nodes']]
        text=json.dumps(header,ensure_ascii=False,indent=2)[:-2]+',\n  "nodes": [\n    '+',\n    '.join(lines)+'\n  ]\n}'
    path.write_text(text+'\n','utf8',newline='\n')


def export_graph(name):
    graph=getattr(graafproef,name)()
    arg=['arg',0]
    param=['parameter']
    rules={
        'extend':{'body':['append',arg,param]},
        'mesh':{'data':['list','mesh',arg]},
        'datum':{'ref':['list','vlak',arg]},
        'place':{'box':['translate_interval',arg,['sum',['product',4,param],['arg',1]]]},
        'union':{'box':['interval_hull']},
        'contact':{'uitkomst':['list',param,arg,['arg',1]]},
        'project':{'lijnen':['list',param,arg],'getuige':['list',param,arg]},
        'static_witness':{'lijnen':['list',param,arg],'getuige':['list',param,0]},
        'measure':{'maat':['list','maat',arg]},
        'publish':{'set':['list',arg,['tail']]}}
    rows=[]
    for node,definition in list(graph.nodes.items())[1:]:
        prefix=node.rstrip('0123456789')
        index=int(node[len(prefix):] or 0)
        rule={'feature':'extend','mesh':'mesh','datum':'datum','occ':'place','groep':'union',
              'botsing':'contact','projectie':'project' if index<3 else 'static_witness',
              'annotatie':'measure','publicatie':'publish'}[prefix]
        rows.append([node,definition.inputs,rule,index])
    revisions=[graph.nodes['bron'].compute(i) for i in [0,1]]
    save('C05',name,{'source_id':'bron','source_revisions':revisions,
                     'rules':{k:v for k,v in rules.items() if any(n[2]==k for n in rows)},'nodes':rows})

    # Validate the exported operations, not just how many nodes ran.
    sys.path.insert(0,str(ROOT/'contracts/adapters'))
    from materialized import build_graph
    data=json.loads((ROOT/'contracts/C05/cases'/(name+'.json')).read_bytes())
    decoded=build_graph(data)
    for revision in (0,1):
        left,right=graph.full(revision),decoded.full(revision)
        if json.dumps(left,sort_keys=True)!=json.dumps(right,sort_keys=True):
            raise ValueError(f'Uitvoerpoorten verschillen in {name}, revisie {revision}')
        print(f'{name} revisie {revision}: {len(left)} uitvoerpoorten gelijk')


def ports():
    for name in ['part','assembly','drawings']:
        export_graph(name)
    for name in ['outside','parameter_return','suppressed_and_enabled']:
        save('C05',name,{'documents':[d.data() for d in _documents(name,0)]})
    stock,width=_stock(0)
    old_doc=replace(stock,features=(*stock.features,_hole('A true blind hole',width/4)))
    for name in ['reference','origin','history']:
        new=old_doc
        patches=[]
        if name=='origin':
            new=replace(old_doc,features=(replace(stock.features[0],id='Independent origin 0'),*old_doc.features[1:]))
        elif name=='reference':
            patches=[{'op':'copy_reference','from':'front_top','to':'rear_top'}]
        else:
            patches=[{'op':'invert_history_flag','reference':'face','index':0,'flag':'deleted'}]
        save('C05',name,{'documents':[old_doc.data(),new.data()],'stage_patches':patches})


def mutations():
    stock=_document(_STOCK,'extrude',10.)
    revolve=_document(((7,0),(12,0),(12,8),(7,8)),'revolve',180.)
    events=[]
    for series in range(2):
        scale=1+series/32
        for pattern in range(4):
            seed=stock if pattern<3 else revolve
            coords=_SHIFTED_EDGE if pattern==1 else [(p.x,p.y) for p in seed.sketch.points]
            points=[(x*scale,y*scale+series/16) for x,y in coords]
            edit=replace(seed,sketch=_sketch(seed.profile,points))
            if pattern<3:
                edit=replace(edit,profile=seed.profile[series:]+seed.profile[:series])
            else:
                angle=360 if series==0 else 81
                edit=replace(edit,features=(replace(seed.features[0],values=(('angle_degrees',angle),)),))
            captures=['edge'] if pattern<2 else ['bottom:A→B'] if pattern==2 else ['swept:B→C','end']
            event={'document_index':int(pattern==3),'edited_document':edit.data(),'references':captures,
                   'primary_reference':captures[-1]}
            if pattern==2:
                event['cut']={'x':15*scale,'y':series/16,'diameter':6*scale}
            events.append(event)
    save('C06','four-mutations',{'documents':[stock.data(),revolve.data()],'mutations':events})


def mechanics():
    for p in (ROOT/'contracts/C09/cases').glob('*.json'):
        c=old('C09',p.stem)
        if 'links' in c:
            joints=[Joint(k,'g',k,'slider') for k in ('a','b')]
            links=[Coupling(str(i),*v) for i,v in enumerate(c['links'])]
        else:
            joints=[Joint('guide','g','shoe','slider',limits=(0,12)),Joint('stop','g','shoe',offset=tuple(c['offset']))]
            links=[]
        save('C09',p.stem,{'grounded':{'g':asdict(Pose())},'joints':list(map(asdict,joints)),
                           'couplings':list(map(asdict,links))})
    for p in (ROOT/'contracts/C10/cases').glob('*.json'):
        c=old('C10',p.stem)
        save('C10',p.stem,{'design':asdict(fixtures.collision_case(c['offset'])),'clearance':c['clearance'],
                           'missing_definitions':[fixtures.COLLISION_B_DEFINITION] if c['missing_second'] else []})
    design=fixtures.assembly('small')
    with tempfile.TemporaryDirectory() as tmp:
        path=Path(tmp)/'source.opusasm'
        storage.create(path,design)
        with Assembly(path) as a:
            plan=analytic_plan(a).data()
    save('C11','slide',{'design':asdict(design),'drawing_plan':plan,'revisions':[[],[
        {'occurrence':fixtures.FIRST_SLED,'slider_mm':7}]],
        'readout':{'top_view':'a01-top','dimension':'a01-sled-x','section_view':'a01-section',
                   'wall_y_range_mm':[142,152]}})


def publication():
    stock={'type':'rectangular_extrusion','origin':[0,0,0],'width_parameter':'width',
           'depth_mm':geometry.DEPTH,'height_mm':geometry.HEIGHT}
    hole={'type':'through_hole','x_parameter':'hole_x','y_mm':geometry.HOLE_Y,'radius_mm':geometry.HOLE_RADIUS}
    fillet={'type':'edge_fillet','edge':'rear_top','radius_parameter':'radius'}
    split={'type':'bisect','plane':'mid_x','enabled_parameter':'split'}
    requests=[{'action':op,'parameters':asdict(Params(width=value))} for op,value in old('C07','publication')['edits']]
    save('C07','publication',{'parameters':asdict(Params()),'features':[stock,hole,fillet,split],
                              'tracked_references':['top_face','front_bottom_edge'],'requests':requests})


def drags():
    from phase5.sketch_solver import solver_baseline
    from unittest.mock import patch
    for p in (ROOT/'contracts/C02/cases').glob('drag-*.json'):
        previous=old('C02',p.stem)
        source, offset = previous['source'], previous['offset']
        key='O' if 'O' in source else 'B'
        with patch.object(solver_baseline,'solve',wraps=solver_baseline.solve) as call:
            solver_baseline.drag({'source':source,'pointer_offsets':[offset]},previous['drag'],0,1e-6)
        seeded,=call.call_args.args
        save('C02',p.stem,{'points':{p.id:source[p.id] for p in seeded.points},
             'lines':{l.id:[l.start,l.end] for l in seeded.lines},
             'circles':{c.id:[c.center,c.radius] for c in seeded.circles},
             'constraints':[[v.id,v.kind,v.refs,v.value] for v in seeded.constraints],
             'pointer':{'point':key,'target_mm':[x+y for x,y in zip(source[key],offset)],'tolerance_mm':1e-6}})


if __name__=='__main__':
    ports()
    mutations()
    mechanics()
    publication()
    drags()
