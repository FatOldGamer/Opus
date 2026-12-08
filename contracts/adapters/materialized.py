"""Translate portable graph, feature, mutation and assembly records into legacy primitives."""
from collections import Counter
from dataclasses import asdict, replace
from unittest.mock import patch

from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE
from graafproef import Graph
from phase0 import geometry
from phase0.model import Params, Workspace, evaluate
from phase1 import model, query, references, features
from phase1.output_port_oracle import rebuild, witness
from phase2.joints import Joint, Pose, Coupling, solve
from phase2.model import Design, Definition, Occurrence, Assembly
from phase2 import storage
from phase3 import workbench
from phase3.vault import Vault


def expression(expr, args, parameter):
    if not isinstance(expr, list):
        return expr
    op, *operands = expr
    if op == 'arg':
        return args[operands[0]]
    if op == 'parameter':
        return parameter
    if op == 'tail':
        return args[1:]
    if op == 'interval_hull':
        return min(a for a, _ in args), max(b for _, b in args)
    values = tuple(expression(v, args, parameter) for v in operands)
    if op == 'list':
        return values
    if op == 'append':
        return (*values[0], values[1])
    if op == 'translate_interval':
        bounds, offset = values
        return tuple(v + offset for v in bounds)
    if op == 'product':
        return values[0] * values[1]
    if op == 'sum':
        return sum(values)
    raise ValueError(f'Onbekende graafoperator {op}')


def build_graph(c):
    if c['source_id'] != 'bron':
        raise ValueError('Dit prototype gebruikt bron als eerste knoop')
    graph = Graph(lambda revision: c['source_revisions'][revision])
    for name, inputs, rule_id, parameter in c['nodes']:
        rule = c['rules'][rule_id]

        def compute(*args, rule=rule, parameter=parameter):
            return {key: expression(expr, args, parameter) for key, expr in rule.items()}

        graph.add(name, inputs, compute)
    return graph


def graph_readout(c):
    graph = build_graph(c)
    before, after = graph.full(0), graph.full(1)
    result = {}
    parity = []
    for arm in ('coarse','fine','reverse'):
        values, executed = graph.replay(before, 1, coarse=arm=='coarse', reverse=arm=='reverse')
        result[arm] = len(executed)
        parity.append(values == after)
    return {**result, 'parity': all(parity)}


def stage_witness(stage, history):
    return witness(stage, native_history=history.get(id(stage)))


def stage_comparison(docs, patches):
    previous, old_history = rebuild(docs[0])
    current, new_history = rebuild(docs[1])
    stage = current.stage
    for change in patches:
        if change['op'] == 'copy_reference':
            stage = replace(stage, refs={**stage.refs, change['to']: stage.refs[change['from']]})
        elif change['op'] == 'invert_history_flag':
            records = dict(stage.ancestry['references'])
            key, index, field = change['reference'], change['index'], change['flag']
            values = list(records[key])
            values[index] = {**values[index], field: not values[index][field]}
            records[key] = values
            stage = replace(stage, ancestry={**stage.ancestry, 'references': records})
        else:
            raise ValueError(change['op'])
    old = stage_witness(previous.stage, old_history)
    new = witness(stage, native_history=new_history[id(current.stage)])
    decision = query.compare_output_ports(stage, previous.stage, query.OutputPortCache(), query.OutputPortCache())
    return {'equal':decision == query.PortDecision.EQUAL, 'independent_differences':{
        'reference':old.named != new.named, 'origin':old.origins != new.origins,
        'history':old.history_record != new.history_record}}


def cutoff(c, tmp):
    if 'nodes' in c:
        return graph_readout(c)
    docs = [model.Document.from_data(d) for d in c['documents']]
    if 'stage_patches' in c:
        return stage_comparison(docs, c['stage_patches'])
    prior_full, history = rebuild(docs[0])
    prior = prior_full
    gates = []
    parity = []
    compare = model.compare_output_ports
    for doc in docs[1:]:
        full, fresh_history = rebuild(doc)
        names = {id(v.stage): k for k, v in prior.features.items()}

        def observe(candidate, previous, *args, **kwargs):
            decision = compare(candidate, previous, *args, **kwargs)
            name = names[id(previous)]
            old = stage_witness(prior_full.features[name].stage, history)
            new = stage_witness(full.features[name].stage, fresh_history)
            gates.append((decision == query.PortDecision.EQUAL, old == new))
            return decision

        with patch.object(model, 'compare_output_ports', observe):
            actual = model.evaluate(doc, previous=prior)
        parity.append(actual.measure == full.measure and witness(actual.stage) == witness(full.stage))
        prior_full, history, prior = full, fresh_history, actual
    return {'observed':bool(gates) and all(parity), 'false_equal':sum(eq and not oracle for eq,oracle in gates),
            'missed':sum(oracle and not eq for eq,oracle in gates)}


def front_edge(doc):
    xy = {p.id:(p.x,p.y) for p in doc.sketch.points}
    edges = zip(doc.profile, (*doc.profile[1:], doc.profile[0]))
    horizontal = [(xy[a][1], a, b) for a,b in edges if xy[a][1] == xy[b][1]]
    _, a, b = min(horizontal)
    return (a,b), sorted([xy[a],xy[b]])


def reference_truth(key, before, edited, cut, descriptors):
    # Analytic checks use profile vertices and cutting dimensions, independent of OCCT history.
    if key == 'end':
        closed = dict(edited.features[0].values)['angle_degrees'] == 360
        return ('missing' if closed else 'resolved'), len(descriptors) == int(not closed)
    if key.startswith('swept:'):
        a,b = key.split(':')[1].split('→')
        points = {p.id:p for p in edited.sketch.points}
        cylindrical = points[a].x == points[b].x and points[a].x != 0
        return 'resolved', cylindrical and len(descriptors)==1 and descriptors[0].geometry=='GeomAbs_Cylinder'
    edge, ((left,y),(right,_)) = front_edge(edited)
    if cut is not None:
        radius = cut['diameter']/2
        lengths = sorted([cut['x']-radius-left, right-cut['x']-radius])
        if y != cut['y'] or min(lengths)<=0:
            raise ValueError('Dit randorakel vereist een doorsnede door het midden van de rand')
        return 'ambiguous', sorted(d.measure for d in descriptors)==lengths
    unchanged = set(front_edge(before)[0]) == set(edge)
    return ('resolved' if unchanged else 'provenance changed'), (
        len(descriptors)==1 and descriptors[0].bounds==(left,y,0,right,y,0))


def mutation_readout(c):
    docs = [model.Document.from_data(d) for d in c['documents']]
    bases = [model.evaluate(d) for d in docs]
    statuses, violations, checks = Counter(), [], 0
    for i, event in enumerate(c['mutations']):
        index = event['document_index']
        doc = model.Document.from_data(event['edited_document'])
        stage = model.evaluate(doc, previous=bases[index]).stage
        cut = event.get('cut')
        if cut:
            stage = features.hole(stage, cut['x'], cut['y'], cut['diameter'])
        for key in event['references']:
            kind = TopAbs_FACE if key=='end' or key.startswith('swept:') else TopAbs_EDGE
            captured = references.capture_reference(bases[index].stage, key, kind)
            actual = references.inspect_reference(stage,captured,kind)
            wanted, matches = reference_truth(key, docs[index], doc, cut, actual.descriptors)
            checks += 1
            if actual.status!=wanted or not matches:
                violations.append({'mutation':i,'reference':actual.key,'expected_status':wanted,
                                   'actual_status':actual.status,'geometry_matches_oracle':matches})
            if key == event['primary_reference']:
                statuses[actual.status] += 1
    count = len(c['mutations'])
    unresolved = count-statuses['resolved']
    return {'mutations':count,'statuses':dict(statuses),'unresolved':unresolved,
            'unresolved_fraction':unresolved/count,'reference_checks':checks,'oracle_mismatches':len(violations),
            'violations':violations,'silent_wrong_bindings':sum(v['actual_status']=='resolved' for v in violations)}


def publication(c,tmp):
    stock, hole, fillet, split = c['features']
    # The phase-0 backend supports this feature sequence and these parameter bindings.
    if (stock != {'type':'rectangular_extrusion','origin':[0,0,0],'width_parameter':'width',
                  'depth_mm':stock['depth_mm'],'height_mm':stock['height_mm']} or
        hole != {'type':'through_hole','x_parameter':'hole_x','y_mm':hole['y_mm'],'radius_mm':hole['radius_mm']} or
        fillet != {'type':'edge_fillet','edge':'rear_top','radius_parameter':'radius'} or
        split != {'type':'bisect','plane':'mid_x','enabled_parameter':'split'} or
        c['tracked_references'] != ['top_face','front_bottom_edge']):
        raise ValueError('Niet-ondersteunde geometrie voor de fase-0-publicatieroute')
    with patch.multiple(geometry, DEPTH=stock['depth_mm'], HEIGHT=stock['height_mm'],
                        HOLE_Y=hole['y_mm'], HOLE_RADIUS=hole['radius_mm']):
        w = Workspace(Params(**c['parameters']))
        result = {'outcomes':[],'revisions':[],'widths':[]}
        for request in c['requests']:
            params = Params(**request['parameters'])
            action = request['action']
            if action == 'apply':
                outcome = w.apply(params)
            else:
                pending = w.begin(params)
                candidate = evaluate(params, previous=pending.base)
                if action == 'supersede':
                    w.begin(w.current.params)
                elif action != 'cancel':
                    raise ValueError(action)
                outcome = w.commit(pending, candidate, cancel=lambda: action=='cancel')
            result['outcomes'].append(outcome.status)
            result['revisions'].append(w.current.revision)
            result['widths'].append(w.current.params.width)
        return result


def vectors(row):
    return {k:tuple(v) if isinstance(v,list) else v for k,v in row.items()}


def mechanism(data):
    return ({k:Pose(**vectors(v)) for k,v in data['grounded'].items()},
            tuple(Joint(**vectors(j)) for j in data['joints']),
            tuple(Coupling(**v) for v in data['couplings']))


def joints(c,tmp):
    result = solve(*mechanism(c))
    return {'status':result.status,'values':result.values,'code':next((d.code for d in result.diagnostics),None)}


def design(data):
    ground, js, links = mechanism(data)
    definitions = tuple(Definition(**vectors(d)) for d in data['definitions'])
    occurrences = tuple(Occurrence(**{**row,'pose':Pose(**vectors(row['pose']))}) for row in data['occurrences'])
    return Design(data['title'],definitions,occurrences,ground,js,links)


def collision(c,tmp):
    path = tmp/'contact.opusasm'
    storage.create(path, design(c['design']), missing=c['missing_definitions'])
    with Assembly(path) as a:
        pairs = list(a.collisions(clearance=c['clearance']))
        return {**asdict(pairs[0]), 'pairs':len(pairs)}


def drawing(c,tmp):
    path = tmp/'a.opusasm'
    storage.create(path,design(c['design']))
    plan = workbench.DrawingPlan.from_data(c['drawing_plan'])
    readout = c['readout']
    vault = Vault(tmp/'draw.vault')
    parent = None
    out = {k:[] for k in ('strokes','layers','dimensions','footprints','pinned')}
    for edits in c['revisions']:
        if edits:
            with Assembly(path) as a:
                for edit in edits:
                    a.edit_joint(edit['occurrence'],edit['slider_mm'])
                a.save()
        revision = vault.pin(path,'drawing',expected=parent)
        parent = revision.id
        drawn = workbench.prepare(vault,revision,plan,with_step=False).drawing
        top = drawn.views[readout['top_view']]
        out['dimensions'].append(drawn.dimensions[readout['dimension']].value)
        out['layers'].append(sorted({line.kind for line in top.lines}))
        xs,ys = zip(*(p for line in top.lines for p in line.points))
        out['footprints'].append([min(xs),max(xs),min(ys),max(ys)])
        walls = [sorted(line.points) for line in drawn.views[readout['section_view']].lines
                 if line.kind=='section' and len(line.points)==2 and line.points[0][0]==line.points[1][0]
                 and sorted(p[1] for p in line.points)==readout['wall_y_range_mm']]
        out['strokes'].append(min(walls,default=[]))
        out['pinned'].append(drawn.revision==parent)
    return out
