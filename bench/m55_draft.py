"""Cross-pool proof of a selected wall, its hinge and the moved upper edge."""
import argparse
import math
from hashlib import sha256
import json
from pathlib import Path

import m55_linear as pool
from m55_linear import check, digest, WIDTHS

BINDING = dict(owner="opus.occt", name="opus.draft", version=1)
RULE = "bench/audit/criteria/m55-draft.md"


def pin(name,role,ids):
    return dict(name=name,expected=dict(feature="block",operation="extrude",role=role,entities=list(ids)))


def inputs():
    cases = []
    for i in range(8):
        a,b = 40+i,24+i%3
        points=zip("ABCD", [(0,0),(a,0),(a,b),(0,b)], strict=True)
        sketch = dict(points=[dict(id=k, x=x, y=y) for k,(x,y) in points],
                      lines=[],circles=[],
                      constraints=[dict(kind="fix",refs=[key],value=None) for key in "ABCD"])
        angle = 2 if i%2==0 else -2
        support = (dict(neutral_edge=pin("front_bottom","bottom","AB")) if i%4<2
                   else dict(neutral_plane=pin("bottom","cap_bottom","ABCD")))
        part = dict(parameters=[["height",f"{10+i} mm"],["slope",f"{angle} deg"]],
                    profile=list("ABCD"),sketch=sketch,
                    features=[dict(id="block",kind="extrude",values=[["height","height"]]),
                              dict(id="tilt",kind=BINDING["name"],operation_version=1,
                                   faces=[pin("swept:A→B","swept","AB")],**support,
                                   values=[["dx",0],["dy",0],["dz",1+i],["angle","slope"]])])
        cases.append(dict(part=part,edits=[["slope",f"{-angle*1.5} deg"],["height",f"{20+i} mm"]]))
    return dict(widths=WIDTHS,cases=cases)


def expected_pins():
    return {key:[pin(key,role,entities)] for key,role,entities in [
        ("swept:A→B","swept","AB"), ("front_bottom","bottom","AB"),
        ("top:A→B","top","AB"), ("top","cap_top","ABCD")]}


def expected(part, edits):
    args=dict(part["parameters"])
    args.update(edits)
    h=float(args["height"].removesuffix(" mm"))
    theta=math.radians(float(args["slope"].removesuffix(" deg")))
    p=part["sketch"]["points"][2]
    a,b=p["x"],p["y"]
    d=h*math.tan(theta)
    return dict(operations=2,solids=1,volume=a*h*(b-d/2),faces=6,edges=12,holes=[],
                anchors={"top":[[4,a*(b-d),a/2,(b+d)/2,h]],
                         "front_bottom":[[6,a,a/2,0,0]],"top:A→B":[[6,a,a/2,d,h]],
                         "swept:A→B":[[4,a*math.hypot(d,h),a/2,d/2,h/2]]})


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
    files = [RULE,"bench/m55_draft.py","bench/m55_linear.rs","bench/m55_linear.py"]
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
