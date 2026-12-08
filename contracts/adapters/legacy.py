"""Translate JSON requests to the read-only Opus prototype. No expected files are read."""
import errno
import hashlib
import json
import math
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from dataclasses import asdict, replace
from time import perf_counter
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT/'legacy'), str(ROOT/'bench'), str(ROOT)]
import phase1
if (ROOT/'bench/phase1').is_dir():
    phase1.__path__.append(str(ROOT/'bench/phase1'))
from phase1 import model, features, references, storage
from phase1.sketch import Constraint, Point, Line, Circle, Sketch, solve
from OCP.BRepAdaptor import BRepAdaptor_Surface
from OCP.GeomAbs import GeomAbs_Cylinder
from OCP.TopAbs import TopAbs_FACE, TopAbs_EDGE
from OCP.TopExp import TopExp, TopExp_Explorer
from OCP.collections import IndexedMap_TopoDS_Shape_TopTools_ShapeMapHasher as TopTools_IndexedMapOfShape
from OCP.TopoDS import TopoDS


def parameters(c, tmp):
    try:
        table = model.Parameters(c['parameters'])
        return {'values':{name:asdict(value) for name,value in table.results.items()}}
    except model.ModelError as e:
        for prefix, code in [('Circulaire parameterafhankelijkheid bij ','cycle'),('Onbekende parameter ','unknown'),
                             ('Expressie combineert onverenigbare eenheden of operatoren','dimension')]:
            if str(e).startswith(prefix):
                name = str(e)[len(prefix):]
                return {'error':{'code':'parameter.'+code,'parameters':{'name':name} if name else {}}}
        raise


def sketch(c, tmp):
    if 'drag' in c:
        from phase5.sketch_solver.solver_baseline import drag
        row = drag({'source':c['source'],'pointer_offsets':[c['offset']]}, c['drag'], 0, 1e-6)
        return {'point':row['result_mm'],'anchor_ok':row['constraints_preserved']}
    constraints = [Constraint(kind,tuple(refs),tuple(v[0]) if v and isinstance(v[0],list) else v[0] if v else None,id)
                   for id,kind,refs,*v in c['constraints']]
    s = Sketch(tuple(Point(k,*v) for k,v in c['points'].items()),
               tuple(Line(k,*v) for k,v in c.get('lines',{}).items()),
               tuple(Circle(k,*v) for k,v in c.get('circles',{}).items()),tuple(constraints))
    if 'edit' in c:
        first = solve(s)
        name, val = c['edit']
        s = replace(s,points=tuple(Point(k,*v) for k,v in first.points.items()),
                    constraints=tuple(replace(x,value=val) if x.id==name else x for x in s.constraints))
    from phase1 import sketch as implementation
    with patch.object(implementation,'_solve_island',wraps=implementation._solve_island) as calls:
        answer = solve(s)
    result = {'recomputed_islands':calls.call_count,'rank':answer.rank,'dof':answer.degrees_of_freedom,'positions_mm':answer.points,
              'radii_mm':answer.radii,'redundant_rows':answer.redundant_equations,'status':answer.status,
              'conflict_ids':sorted({i for d in answer.diagnostics if d.code=='conflict' for i in d.constraint_ids}),
              'diagnostic_ids':sorted({i for d in answer.diagnostics for i in d.constraint_ids}),
              'publish':answer.status not in ('inconsistent','undefined_direction','invalid')}
    if 'measure_distance' in c:
        result['distance_mm']=math.dist(*(answer.points[k] for k in c['measure_distance']))
    return result


def plate_result(ev):
    edges=TopTools_IndexedMapOfShape()
    TopExp.MapShapes_s(ev.stage.shape,TopAbs_EDGE,edges)
    faces=TopExp_Explorer(ev.stage.shape,TopAbs_FACE)
    holes=[]
    while faces.More():
        surface=BRepAdaptor_Surface(TopoDS.Face(faces.Current()))
        if surface.GetType()==GeomAbs_Cylinder:
            cylinder=surface.Cylinder()
            holes.append([cylinder.Location().X(),cylinder.Location().Y(),cylinder.Radius()])
        faces.Next()
    return {**{k:ev.measure[k] for k in ('volume','faces','valid')},'edges':edges.Size(),'holes':sorted(holes)}


def part(c,tmp):
    if 'profile' in c:
        profile=tuple(map(tuple,c['profile']))
        op=c['operation']
        if op=='revolve':
            stage=features.revolve(profile,*c['arguments'])
        else:
            stage=getattr(features,op)(features.extrude(profile,c['height']),*c['arguments'])
        return features.measure(stage)
    doc=model.Document.from_data(c['document'])
    before=model.evaluate(doc)
    if 'parameter' not in c:
        return plate_result(before)
    edited=model.update_parameter(doc,c['parameter'],c['value'])
    inc=model.evaluate(edited,previous=before)
    full=model.evaluate(edited)
    return {'incremental':plate_result(inc),'full':plate_result(full),'same_measure':inc.measure==full.measure}


def cutoff(c,tmp):
    if 'metadata' in c:
        from phase1.verify_output_ports_a5 import _metadata
        g=_metadata(c['metadata'],c['variant'])
        return {'equal':g['decision']=='equal','independent_differences':g['independent_differences']}
    if 'transition' in c:
        from phase1.verify_output_ports_a5 import _sequence
        rows=_sequence(c['transition'],c['variant'])
        gates=[g for r in rows for g in r['gates']]
        return {'observed':bool(gates) and all(r['result_matches_rebuild'] for r in rows),
                'false_equal':sum(g['decision']=='equal' and not g['oracle_equal'] for g in gates),
                'missed':sum(g['decision']!='equal' and g['oracle_equal'] for g in gates)}
    import graafproef
    graph=getattr(graafproef,c['graph'])()
    before=graph.full(c['before'])
    full=graph.full(c['after'])
    result={}
    parity=[]
    for name in ('coarse','fine','reverse'):
        values,executed=graph.replay(before,c['after'],coarse=name=='coarse',reverse=name=='reverse')
        result[name]=len(executed)
        parity.append(values==full)
    return {**result,'parity':all(parity)}


def reference(c,tmp):
    from phase1.verify_references import mutation_corpus, _document, _sketch
    if 'stock' in c:
        doc=_document(c['stock'],'extrude',c['height'])
        base=model.evaluate(doc)
        ref=references.capture_reference(base.stage,c['anchor'],TopAbs_EDGE)
        edit=replace(doc,sketch=_sketch(doc.profile,c['edited']))
        stage=model.evaluate(edit,previous=base).stage
        if c['operation']=='hole':
            stage=features.hole(stage,*c['hole'])
        inspected=references.inspect_reference(stage,ref,TopAbs_EDGE)
        return {'status':inspected.status,'lengths':sorted(d.measure for d in inspected.descriptors)}
    if c['mutations']!=['resize','shift_alias','split_edge','close_or_open_revolution']:
        raise ValueError('Onbekende mutatiereeks')
    return mutation_corpus(4*c['series'],strict=False)


def publication(c,tmp):
    from phase0.model import Workspace, Params, evaluate
    w=Workspace()
    revisions, widths, outcomes=[],[],[]
    for action,width in c['edits']:
        p=Params(width=width)
        if action=='supersede':
            old=w.begin(p)
            prepared=evaluate(p,previous=old.base)
            w.begin(w.current.params)
            result=w.commit(old,prepared)
        elif action=='cancel':
            edit=w.begin(p)
            result=w.commit(edit,evaluate(p,previous=edit.base),cancel=lambda:True)
        else:
            result=w.apply(p)
        revisions.append(w.current.revision)
        widths.append(w.current.params.width)
        outcomes.append(result.status)
    return dict(revisions=revisions,widths=widths,outcomes=outcomes)


def persistence(c,tmp):
    path=tmp/'part.opus'
    doc=model.Document.from_data(c['document'])
    updated=model.update_parameter(doc,'breedte',c['save_width'])
    storage.save(doc,path)
    wanted=updated if c['action']=='roundtrip' else doc
    code=None
    if c['action']=='roundtrip':
        storage.save(updated,path)
    elif c['action']=='corrupt':
        broken=tmp/'corrupt.opus'
        shutil.copyfile(path,broken)
        with closing(sqlite3.connect(broken)) as db, db:
            db.execute("UPDATE part SET sha256='wrong'")
        try:
            storage.load(broken)
        except model.ModelError as e:
            if 'beschadigd' not in str(e):
                raise
            code='storage.checksum'
    else:
        failure=OSError(errno.ENOSPC,'full') if c['action']=='enospc' else InterruptedError(errno.EINTR,'interrupted')
        with patch.object(storage.os,'replace',side_effect=failure):
            try:
                storage.save(updated,path)
            except model.ModelError as e:
                code={errno.ENOSPC:'storage.full',errno.EINTR:'storage.interrupted'}[e.__cause__.errno]
    return {'preserved':storage.load(path)==wanted,'error':code}


def joints(c,tmp):
    from phase2.joints import Joint, Coupling, Pose, solve
    if 'links' in c:
        js=[Joint(k,'g',k,'slider') for k in ('a','b')]
        links=[Coupling(str(i),*v) for i,v in enumerate(c['links'])]
    else:
        js=[Joint('guide','g','shoe','slider',limits=(0,12)),Joint('stop','g','shoe',offset=tuple(c['offset']))]
        links=[]
    result=solve({'g':Pose()},tuple(js),tuple(links))
    return {'status':result.status,'values':result.values,'code':next((d.code for d in result.diagnostics),None)}


def collision(c,tmp):
    from phase2 import fixtures, storage
    from phase2.model import Assembly
    p=tmp/'contact.opusasm'
    storage.create(p,fixtures.collision_case(c['offset']),missing=(fixtures.COLLISION_B_DEFINITION,) if c['missing_second'] else ())
    with Assembly(p) as asm:
        rows=list(asm.collisions(clearance=c['clearance']))
        return {**asdict(rows[0]),'pairs':len(rows)}


def drawing(c,tmp):
    from phase2 import fixtures as af, storage as ast
    from phase2.model import Assembly
    from phase3 import fixtures as df, workbench
    from phase3.vault import Vault
    vault=Vault(tmp/'draw.vault')
    path=tmp/'a.opusasm'
    ast.create(path,af.assembly(c['assembly']))
    with Assembly(path) as a:
        plan=df.analytic_plan(a)
    out={k:[] for k in ('strokes','layers','dimensions','footprints','pinned')}
    for index,x in enumerate(c['offsets']):
        if index:
            with Assembly(path) as a:
                a.edit_joint(af.FIRST_SLED,x)
                a.save()
        revision=vault.pin(path,'drawing',expected=revision.id if index else None)
        drawn=workbench.prepare(vault,revision,plan,with_step=False).drawing
        top=drawn.views['a01-top']
        out['dimensions'].append(drawn.dimensions['a01-sled-x'].value)
        out['layers'].append(sorted({line.kind for line in top.lines}))
        xs,ys=zip(*(p for line in top.lines for p in line.points))
        out['footprints'].append([min(xs),max(xs),min(ys),max(ys)])
        # Left vertical section wall of the sled, identified by its drawing ordinate.
        walls=[sorted(line.points) for line in drawn.views['a01-section'].lines if line.kind=='section'
               and len(line.points)==2 and line.points[0][0]==line.points[1][0]
               and sorted(p[1] for p in line.points)==[142,152]]
        out['strokes'].append(min(walls,default=[]))
        out['pinned'].append(drawn.revision==revision.id)
    return out


def exchange(c,tmp):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder,BRepPrimAPI_MakeBox
    from phase3.step import StepModel,StepProduct,StepInstance,DiameterPMI,write_step,read_step
    from phase2.joints import Pose
    from phase3.verify_step import _measure
    cylinder=BRepPrimAPI_MakeCylinder(*c['cylinder']).Shape()
    faces=TopExp_Explorer(cylinder,TopAbs_FACE)
    idx=1
    while faces.More() and BRepAdaptor_Surface(TopoDS.Face(faces.Current())).GetType()!=GeomAbs_Cylinder:
        idx+=1
        faces.Next()
    products=(StepProduct('P',cylinder,'Klem é',tuple(c['color'])),
              StepProduct('B',BRepPrimAPI_MakeBox(*c['block']).Shape(),'Block'),
              StepProduct('A',name='Assembly',children=(StepInstance('I','P',Pose(tuple(c['translation']))),StepInstance('J','B'))))
    path=tmp/'exchange.step'
    write_step(path,StepModel(products,('A',),units=c['units'],pmi=(DiameterPMI('P',idx,c['pmi_diameter']),)))
    m=read_step(path)
    products={p.id:p for p in m.products}
    p=products['P']
    i=next(i for i in products['A'].children if i.id=='I')
    return {'volume':_measure(p.shape)['volume_mm3'],'block_volume':_measure(products['B'].shape)['volume_mm3'],
            'units':m.units,'name':p.name,'color':p.color,'pmi':m.pmi[0].value_mm,'pose':i.pose.translation,
            'losses':m.losses,'ap242':b'AP242_MANAGED_MODEL_BASED_3D_ENGINEERING' in path.read_bytes().split(b'DATA;',1)[0]}


def kernel(c,tmp):
    from OCP.STEPControl import STEPControl_Reader
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.BRepFilletAPI import BRepFilletAPI_MakeFillet,BRepFilletAPI_MakeChamfer
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    path=ROOT/'contracts/C13/sources'/c['source']
    if hashlib.sha256(path.read_bytes()).hexdigest()!=c['sha256']:
        raise ValueError('STEP-bronhash wijkt af')
    r=STEPControl_Reader()
    if r.ReadFile(str(path))!=IFSelect_RetDone or not r.TransferRoots():
        return {'source_faces':0,'classified_operations':list(c['operations']),
                'operations':{op:{'status':'failed','error_class':'StepTransferError' if op=='import' else 'SourceUnavailable'} for op in c['operations']}}
    shape=r.OneShape()
    faces=TopTools_IndexedMapOfShape()
    TopExp.MapShapes_s(shape,TopAbs_FACE,faces)
    edges=TopTools_IndexedMapOfShape()
    TopExp.MapShapes_s(shape,TopAbs_EDGE,edges)
    ops={}
    for op in c['operations']:
        try:
            candidate=shape
            if op=='cut':
                candidate=BRepAlgoAPI_Cut(shape,BRepPrimAPI_MakeBox(1.,1.,1.).Shape()).Shape()
            elif op in ('fillet','chamfer'):
                tool={'fillet':BRepFilletAPI_MakeFillet,'chamfer':BRepFilletAPI_MakeChamfer}[op](shape)
                tool.Add(c['radius_mm'],TopoDS.Edge(edges.FindKey(c['edge_index'])))
                tool.Build()
                candidate=tool.Shape()
            elif op!='import':
                raise ValueError(op)
            ops[op]={'status':'valid' if BRepCheck_Analyzer(candidate).IsValid() else 'invalid'}
        except Exception as e:
            ops[op]={'status':'failed','error_class':type(e).__name__}
    return {'source_faces':faces.Size(),'classified_operations':list(ops),'operations':ops}


HANDLERS=(parameters,sketch,part,part,cutoff,reference,publication,persistence,joints,collision,drawing,exchange,kernel)


def main(request,response):
    rows=[]
    for job in json.loads(Path(request).read_bytes())['jobs']:
        start=perf_counter()
        row={'id':job['id']}
        try:
            with tempfile.TemporaryDirectory() as tmp:
                row['observed']=HANDLERS[int(job['id'][1:3])-1](job['case'],Path(tmp))
        except Exception as exc:
            row['error']={'type':type(exc).__name__,'message':str(exc)}
        row['seconds']=perf_counter()-start
        rows.append(row)
    Path(response).write_text(json.dumps({'rows':rows},allow_nan=False),'utf8')


if __name__=='__main__':
    main(*sys.argv[1:])
