"""Cross-pool proof of selected original faces and separately derived wall faces."""
import argparse
from hashlib import sha256
import json
from pathlib import Path

import m55_linear as pool
from m55_linear import check, digest, WIDTHS

BINDING = dict(owner="opus.occt", name="opus.shell", version=1)
RULE = "bench/audit/criteria/m55-shell.md"


def inputs():
    cases = []
    top = dict(name="top", expected=dict(feature="block",operation="extrude",
                                         role="cap_top",entities=list("ABCD")))
    for i in range(8):
        a,b = 40+i,24+i%3
        points=zip("ABCD", [(0,0),(a,0),(a,b),(0,b)], strict=True)
        sketch = dict(points=[dict(id=k, x=x, y=y) for k,(x,y) in points],
                      lines=[],circles=[],
                      constraints=[dict(kind="fix",refs=[key],value=None) for key in "ABCD"])
        part = dict(parameters=[["height",f"{10+i} mm"],["wall_size","2 mm"]],
                    profile=list("ABCD"),sketch=sketch,
                    features=[dict(id="block",kind="extrude",values=[["height","height"]]),
                              dict(id="wall",kind=BINDING["name"],operation_version=1,
                                   open_faces=[top],values=[["thickness","wall_size"],["outward",i%2]])])
        cases.append(dict(part=part,edits=[["wall_size","1.5 mm"],["height",f"{20+i} mm"]]))
    return dict(widths=WIDTHS,cases=cases)


def expected_pins():
    pins = {}
    lineage = dict(feature="wall",operation=BINDING["name"],owner=BINDING["owner"],version=1)
    for name,role,ids in [("bottom","cap_bottom","ABCD"),("swept:A→B","swept","AB")]:
        port = dict(feature="block",operation="extrude",role=role,entities=list(ids))
        pins[name] = [dict(name=name,expected=port),
                      dict(name="derived:4:wall:"+name,expected=dict(port,lineage=[lineage]))]
    return pins


def expected(part, edits):
    args=dict(part["parameters"])
    args.update(edits)
    h,t=(float(args[k].removesuffix(" mm")) for k in ("height","wall_size"))
    p=part["sketch"]["points"][2]
    a,b=p["x"],p["y"]
    d=-t if dict(part["features"][1]["values"])["outward"] else t
    w,l,r=a-2*d,b-2*d,h-d
    return dict(operations=2,solids=1,volume=abs(a*b*h-w*l*r),faces=11,edges=24,holes=[],
                anchors={"bottom":[[4,a*b,a/2,b/2,0],[4,w*l,a/2,b/2,d]],
                         "swept:A→B":[[4,a*h,a/2,0,h/2],[4,w*r,a/2,d,(h+d)/2]]})


def verify(record):
    summary = pool.verify_group(record, inputs(), BINDING, expected_pins(), expected, [1,0])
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
    files = [RULE,"bench/m55_shell.py","bench/m55_linear.rs","bench/m55_linear.py"]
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
