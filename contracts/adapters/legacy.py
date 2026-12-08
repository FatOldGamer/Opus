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
from materialized import cutoff, mutation_readout, publication, joints, collision, drawing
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
    constraints = [Constraint(kind,tuple(refs),tuple(v[0]) if v and isinstance(v[0],list) else v[0] if v else None,id)
                   for id,kind,refs,*v in c['constraints']]
    s = Sketch(tuple(Point(k,*v) for k,v in c['points'].items()),
               tuple(Line(k,*v) for k,v in c.get('lines',{}).items()),
               tuple(Circle(k,*v) for k,v in c.get('circles',{}).items()),tuple(constraints))
    if 'pointer' in c:
        pointer = c['pointer']
        key, xy = pointer['point'], pointer['target_mm']
        seeded = replace(s,points=tuple(Point(p.id,*xy) if p.id==key else p for p in s.points))
        solved = solve(seeded)
        accepted = []
        for constraint in s.constraints:
            ids, value = constraint.refs, constraint.value
            if constraint.kind=='fix':
                residual = math.dist(solved.points[ids[0]], value)
            elif constraint.kind=='distance':
                residual = abs(math.dist(*(solved.points[k] for k in ids))-value)
            elif constraint.kind=='radius':
                residual = abs(solved.radii[ids[0]]-value)
            elif constraint.kind=='tangent':
                a,b = (solved.points[n] for n in c['lines'][ids[0]])
                center = solved.points[c['circles'][ids[1]][0]]
                vx,vy = b[0]-a[0], b[1]-a[1]
                distance = abs(vx*(center[1]-a[1])-vy*(center[0]-a[0]))/math.hypot(vx,vy)
                residual = abs(distance-solved.radii[ids[1]])
            else:
                raise ValueError(constraint.kind)
            accepted.append(residual <= pointer['tolerance_mm'])
        return {'point':solved.points[key],'anchor_ok':all(accepted)}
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


def reference(c,tmp):
    from phase1.verify_references import _document, _sketch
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
    return mutation_readout(c)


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
