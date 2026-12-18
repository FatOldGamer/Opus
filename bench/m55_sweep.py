"""Cross-pool proof for registered path sweeps. No timing data."""
import argparse
import json
from math import pi
from pathlib import Path

import m55_linear as pool
from m55_linear import check, digest, WIDTHS, EPS

BINDING = dict(owner="opus.occt", name="opus.sweep", version=1)
RULE = "bench/audit/criteria/m55-sweep.md"


def inputs():
    cases = []
    for i in range(8):
        a, b = 4+i, 3+i%3
        points = zip("ABCD", [(-a/2,-b/2),(a/2,-b/2),(a/2,b/2),(-a/2,b/2)], strict=True)
        sketch = dict(points=[dict(id=k, x=x, y=y) for k,(x,y) in points],
                      lines=[], circles=[],
                      constraints=[dict(kind="fix",refs=[key],value=None) for key in "ABCD"])
        origin = [0,"shift",0]
        if i < 2:
            path = [[origin,[0,"shift","radius"]]]
        else:
            sign = "" if i%2==0 else "-"
            z = 10 if i>=6 else 0
            start = [0,"shift",z]
            offset = "10 mm + " if z else ""
            arc = [start,[sign+"radius / 5","shift",offset+"radius * 3 / 5"],
                   [sign+"radius","shift",offset+"radius"]]
            path = [[origin,start],arc] if z else [arc]
        part = dict(parameters=[["radius",f"{30+i} mm"],["shift",i]],profile=list("ABCD"),sketch=sketch,
                    features=[dict(id="rail",kind=BINDING["name"],operation_version=1,
                                   values=[["xx",2],["xy",0],["xz",0]],path=path)])
        cases.append(dict(part=part,edits=[["radius",f"{40+i} mm"],["shift",20+i]]))
    return dict(widths=WIDTHS,cases=cases)


def expected_pins():
    pins = {}
    lineage = dict(feature="rail",operation=BINDING["name"],owner=BINDING["owner"],version=1)
    for name,role,ids in [("start","cap_bottom","ABCD"),("end","cap_top","ABCD"),
                          ("start:A→B","bottom","AB"),("end:C→D","top","CD")]:
        port = dict(feature="rail",operation="profile",role=role,entities=list(ids),lineage=[lineage])
        pins[name] = [dict(name=name,expected=port)]
    return pins


def expected(part, edits):
    # The centre of mass of the input rectangle is on the path.
    args = dict(part["parameters"])
    args.update(edits)
    r, shift = float(args["radius"].removesuffix(" mm")), args["shift"]
    u = part["sketch"]["points"][2]
    a,b = 2*u["x"], 2*u["y"]
    path = part["features"][0]["path"]
    arc = len(path[-1])==3
    lead = 10 if len(path)==2 else 0
    x = (-r if path[-1][-1][0]=="-radius" else r) if arc else 0
    length = lead + (r*pi/2 if arc else r)
    return dict(operations=1,solids=1,volume=a*b*length,faces=2+4*len(path),edges=4+8*len(path),
                holes=[],anchors={"start":[[4,a*b,0,shift,0]],"end":[[4,a*b,x,shift,lead+r]],
                                   "start:A→B":[[6,a,0,shift-b/2,0]],
                                   "end:C→D":[[6,a,x,shift+b/2,lead+r]]})


def verify(record):
    return pool.verify_group(record, inputs(), BINDING, expected_pins(), expected, [0,0])


def quantify(path):
    record = json.loads(path.read_bytes())
    check(verify(record)==record["summary"], "recorded totals")
    return record


def sources():
    files = [RULE,"bench/m55_sweep.py","bench/m55_linear.rs","bench/m55_linear.py"]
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
