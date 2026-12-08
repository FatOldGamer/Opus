"""Validate case data before handing it to any adapter (standard library only)."""
from pathlib import PurePath
import re


# Alternatives are closed at the top level. Optional keys are prefixed with '?'.
FORMS = {
    'C01': ['parameters'],
    'C02': ['points constraints ?id ?lines ?circles ?edit ?measure_distance ?pointer'],
    'C03': ['document hole_count','profile height operation arguments'],
    'C04': ['document hole_count parameter value'],
    'C05': ['source_id source_revisions nodes rules','documents ?stage_patches'],
    'C06': ['documents mutations','stock edited anchor height operation hole'],
    'C07': ['features parameters tracked_references requests'],
    'C08': ['document action save_width'],
    'C09': ['grounded joints couplings'],
    'C10': ['design missing_definitions clearance'],
    'C11': ['design drawing_plan revisions readout'],
    'C12': ['units cylinder block pmi_diameter color translation'],
    'C13': ['source sha256 operations edge_index radius_mm'],
}
REFERENCE_KEYS = {'fixture','fixture_name','generator','callable','function','module_path','import_path',
                  '$ref','script','callback'}
CODE_PATH = re.compile(r'(?:^|[/\\.])(?:graafproef|verify_output_ports_a5|verify_references|'
                       r'mutation_corpus|solver_baseline|phase\d+)(?:$|[/\\.])|\.(?:py|pyc)$')


def fields(obj, *forms):
    if isinstance(obj, dict):
        for form in forms:
            keys = form.split()
            required = {k for k in keys if not k.startswith('?')}
            if required <= obj.keys() <= {k.lstrip('?') for k in keys}:
                return
    raise ValueError(f'Onvolledige of onbekende invoervorm. Verwacht {forms}')


def records(obj, kind, nonempty=True):
    if not isinstance(obj, list) or (nonempty and not obj) or any(not isinstance(x, kind) for x in obj):
        raise ValueError('Verwacht expliciete records, geen fixturenaam')


def no_external_calls(value):
    if isinstance(value, dict):
        for key, child in value.items():
            if key.lower() in REFERENCE_KEYS:
                raise ValueError(f'Externe fixtureverwijzing {key}')
            no_external_calls(child)
    elif isinstance(value, list):
        for item in value:
            no_external_calls(item)
    elif isinstance(value, str) and CODE_PATH.search(value):
        raise ValueError(f'Codeverwijzing in gegevens: {value}')


def document(d):
    fields(d, 'title parameters sketch profile features')
    fields(d['sketch'], 'points lines circles constraints')
    records(d['sketch']['points'], dict)
    records(d['features'], dict)
    for feature in d['features']:
        fields(feature, 'id kind values anchor suppressed')


def mechanism(d):
    if not isinstance(d['grounded'], dict) or not d['grounded']:
        raise ValueError('Grondlichamen ontbreken')
    for pose in d['grounded'].values():
        fields(pose,'translation rotation')
    records(d['joints'], dict)
    for joint in d['joints']:
        fields(joint, 'id parent child kind offset axis value limits rotation')
    records(d['couplings'], dict, False)
    for link in d['couplings']:
        fields(link, 'id first second ratio offset')


def design(d):
    fields(d, 'title definitions occurrences grounded joints couplings')
    mechanism(d)
    records(d['definitions'], dict)
    records(d['occurrences'], dict)
    for body in d['definitions']:
        fields(body, 'id kind bounds bore_radius')
    for occ in d['occurrences']:
        fields(occ, 'id definition_id module pose')
        fields(occ['pose'],'translation rotation')


ARITY = {'arg':1,'parameter':0,'list':None,'append':2,'translate_interval':2,'sum':2,'product':2,
         'interval_hull':0,'tail':0}


def check_expression(expr, arity):
    if not isinstance(expr, list):
        if not isinstance(expr, (int,float,str)):
            raise ValueError('Onbekend graafliteral')
        return
    if not expr or not isinstance(expr[0],str) or expr[0] not in ARITY:
        raise ValueError('Onbekende graafoperator')
    op, *args = expr
    if ARITY[op] is not None and len(args)!=ARITY[op]:
        raise ValueError(f'Onjuiste ariteit voor {op}')
    if op=='arg' and (type(args[0]) is not int or not 0<=args[0]<arity):
        raise ValueError('Onbekende invoerpoort')
    for arg in args:
        check_expression(arg,arity)


def graph(c):
    records(c['source_revisions'],dict)
    snapshots=c['source_revisions']
    if len(snapshots)!=2 or not snapshots[0] or snapshots[0].keys()!=snapshots[1].keys():
        raise ValueError('Beide revisies moeten dezelfde bronpoorten declareren')
    if not isinstance(c['rules'],dict):
        raise ValueError('Graafregels ontbreken')
    ports={c['source_id']:set(snapshots[0])}
    records(c['nodes'],list)
    validated=set()
    for name,reads,rule,parameter in c['nodes']:
        records(reads,str)
        if name in ports or rule not in c['rules']:
            raise ValueError('Dubbele knoop of onbekende lokale regel')
        for ref in reads:
            node,port=ref.rsplit('.',1)
            if port not in ports.get(node,()):
                raise ValueError(f'Niet gedeclareerde invoer {ref}')
        outputs=c['rules'][rule]
        if not isinstance(outputs,dict) or not outputs or not isinstance(parameter,(int,float)):
            raise ValueError('Uitvoerpoorten of constante ontbreken')
        signature=(rule,len(reads))
        if signature not in validated:
            for expr in outputs.values():
                check_expression(expr,len(reads))
            validated.add(signature)
        ports[name]=set(outputs)


def validate(family, c):
    fields(c,*FORMS[family])
    no_external_calls(c)
    if 'document' in c:
        document(c['document'])
    if 'documents' in c:
        records(c['documents'],dict)
        for d in c['documents']:
            document(d)
        if len(c['documents'])<2:
            raise ValueError('Voor een overgang zijn minstens twee documenten nodig')
    if 'nodes' in c:
        graph(c)
    if 'stage_patches' in c:
        records(c['stage_patches'],dict,False)
        for change in c['stage_patches']:
            fields(change, 'op from to','op reference index flag')
    if 'mutations' in c:
        records(c['mutations'],dict)
        for event in c['mutations']:
            fields(event,'document_index edited_document references primary_reference ?cut')
            document(event['edited_document'])
            if not 0<=event['document_index']<len(c['documents']) or event['primary_reference'] not in event['references']:
                raise ValueError('Mutatie verwijst naar onbekend document of anker')
    if 'requests' in c:
        records(c['features'],dict)
        records(c['requests'],dict)
        fields(c['parameters'],'width hole_x radius split')
        for request in c['requests']:
            fields(request,'action parameters')
            fields(request['parameters'],'width hole_x radius split')
    if 'grounded' in c:
        mechanism(c)
    if 'design' in c:
        design(c['design'])
    if 'drawing_plan' in c:
        fields(c['drawing_plan'],'title sheets')
        records(c['drawing_plan']['sheets'],dict)
        for sheet in c['drawing_plan']['sheets']:
            records(sheet['views'],dict)
        records(c['revisions'],list)
        fields(c['readout'],'top_view dimension section_view wall_y_range_mm')
    if 'pointer' in c:
        fields(c['pointer'],'point target_mm tolerance_mm')
        if c['pointer']['point'] not in c['points']:
            raise ValueError('Onbekend sleeppunt')
    if family=='C13':
        if PurePath(c['source']).name!=c['source'] or not c['source'].endswith('.step') or not re.fullmatch('[a-f0-9]{64}', c['sha256']):
            raise ValueError('De bron moet een lokaal, gehasht STEP-bestand zijn')
