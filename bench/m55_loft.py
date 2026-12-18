"""Cross-pool proof for ordered sections. Observations only, no timing."""
import argparse
from hashlib import sha256
import json
from pathlib import Path

import m55_linear as pool
from m55_linear import check, digest, WIDTHS

BINDING = dict(owner="opus.occt", name="opus.loft", version=1)
RULE = "bench/audit/criteria/m55-loft.md"


def inputs():
    cases = []
    for i in range(8):
        a, b = 4+i, 3+i%3
        points = zip("ABCD", [(-a/2,-b/2),(a/2,-b/2),(a/2,b/2),(-a/2,b/2)], strict=True)
        sketch = dict(points=[dict(id=k, x=x, y=y) for k,(x,y) in points],
                      lines=[], circles=[],
                      constraints=[dict(kind="fix",refs=[key],value=None) for key in "ABCD"])
        def row(name, x, z, k):
            return dict(id=name, scale=k, order=list("CDAB"), start="A", origin=[x,0,z],
                        links=[] if name=="base" else [[key,key] for key in "ABCD"])
        sections = [row("base",0,0,1)]
        if i >= 4:
            sections.append(row("middle",-2,"height/2",1.25))
        sections.append(row("tip","shift","height",[2,0.5,1,1.5][i%4]))
        part = dict(parameters=[["height",f"{9+i} mm"],["shift",i]],profile=list("ABCD"),sketch=sketch,
                    features=[dict(id="skin",kind=BINDING["name"],operation_version=1,
                                   values=[],sections=sections)])
        cases.append(dict(part=part,edits=[["height",f"{20+i} mm"],["shift",-10-i]]))
    return dict(widths=WIDTHS,cases=cases)


def expected_pins():
    pins = {}
    lineage = dict(feature="skin",operation=BINDING["name"],owner=BINDING["owner"],version=1)
    for name,role,section,ids in [("start","cap_bottom","base","ABCD"),("end","cap_top","tip","ABCD"),
                                  ("start:A→B","bottom","base","AB"),("end:C→D","top","tip","CD")]:
        port = dict(feature="skin",operation="profile",role=role,entities=[section,*ids],lineage=[lineage])
        pins[name] = [dict(name=name,expected=port)]
    return pins


def expected(part, edits):
    args = dict(part["parameters"])
    args.update(edits)
    h, shift = float(args["height"].removesuffix(" mm")), args["shift"]
    u = part["sketch"]["points"][2]
    a,b = 2*u["x"], 2*u["y"]
    sections = part["features"][0]["sections"]
    scales = [s["scale"] for s in sections]
    count = len(scales)-1
    k = scales[-1]
    volume = a*b*h*sum(p*p+p*q+q*q for p,q in zip(scales,scales[1:]))/(3*count)
    return dict(operations=1,solids=1,volume=volume,faces=2+4*count,edges=4+8*count,
                holes=[],anchors={"start":[[4,a*b,0,0,0]],"end":[[4,a*b*k*k,shift,0,h]],
                                   "start:A→B":[[6,a,0,-b/2,0]],
                                   "end:C→D":[[6,a*k,shift,b*k/2,h]]})


def verify(record):
    summary = pool.verify_group(record, inputs(), BINDING, expected_pins(), expected, [0,0])
    for batch in record["batches"]:
        for item in batch["records"]:
            rows = [item["initial"]] + [e[key] for e in item["edits"] for key in ("fresh","incremental")]
            for row in rows:
                check(sha256(row["port_bytes"].encode()).hexdigest()==row["metadata_sha256"],"port bytes")
    return summary


def quantify(path):
    record = json.loads(path.read_bytes())
    check(verify(record)==record["summary"], "recorded totals")
    return record


def sources():
    files = [RULE,"bench/m55_loft.py","bench/m55_linear.rs","bench/m55_linear.py"]
    names = pool.git("ls-files","product",*files).splitlines()
    check(set(files)<=set(names), "missing input")
    return {f:digest(pool.ROOT/f) for f in names}


if __name__=="__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("out",type=Path)
    cli.add_argument("--require-local",action="store_true")
    cli.add_argument("--replay",action="store_true")
    cli.add_argument("--compare",type=Path)
    args = cli.parse_args()
    args.circular = False
    if not args.replay:
        pool.run(args,generate=lambda _: inputs(),oracle=verify,load=quantify,hashes=sources)
    result = quantify(args.out)
    check(result["worker_allocator"] is args.require_local,"allocator argument")
    if args.compare:
        cross = dict(sha256=digest(args.compare), paired_parts=pool.compare(result,quantify(args.compare)))
        if "cross_build" in result:
            check(result["cross_build"]==cross,"recorded cross-build totals")
        print("cross-build",cross)
    print(result["summary"],args.out,digest(args.out))
