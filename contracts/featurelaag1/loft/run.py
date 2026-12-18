"""Run the independent loft contract via OPW2 or recheck a recorded transcript."""
import argparse
from copy import deepcopy
import json
import math
from pathlib import Path
import struct
import subprocess as sp
import sys
import threading

from oracle import FOLDER, fixtures, section

ROOT = FOLDER.parents[2]
sys.path.insert(0, str(ROOT/"contracts"))
from opw2_examples import IMAGE, KEY, META, OWNER, check, clean, digest, frames  # noqa: E402


def descriptor(op):
    return dict(name=op["kind"], version=op["version"], lineage="sections", ports=op.get("ports",{}))


class Wire:
    """Archive observations, not the reference answers. Only hashes for B-rep bytes."""
    def __init__(self, process, transcript):
        self.process = process
        self.transcript = transcript
        self.pos = 0

    def request(self, task, parent=None):
        seq = self.pos
        payload = frames(seq,task,parent)
        if self.process is not None:
            self.process.stdin.write(payload)
            self.process.stdin.flush()
            chunks = []
            for limit in (META,IMAGE,IMAGE):
                magic,n = struct.unpack("<4sQ",self.process.stdout.read(12))
                check(magic==b"OPW2" and n<=limit, "frame header")
                chunk = self.process.stdout.read(n)
                check(len(chunk)==n, "truncated frame")
                chunks.append(chunk)
            header,image,topology = chunks
            self.transcript.append(dict(request_sha256=digest(payload),reply=json.loads(header),
                                        image_sha256=digest(image) if image else None,topology=topology.hex()))
        row = self.transcript[seq]
        self.pos += 1
        number,result = row["reply"]
        check(seq==number and row["request_sha256"]==digest(payload), ("sequence",seq))
        check((result=="Bytes")==bool(row["image_sha256"]), ("image",seq))
        check((isinstance(result,dict) and "Shape" in result)==bool(row["topology"]), ("topology",seq))
        return result

    def shape(self, task, parent=None):
        seq = self.pos
        check(self.request(task,parent)=={"Shape":False},("shape",seq))
        return seq

    def brep(self, body):
        check(self.request("Brep",body)=="Bytes","missing B-rep")
        return self.transcript[self.pos-1]["image_sha256"]


def topology(frame):
    """Read the public loft topology and the per-source operation history."""
    data = bytes.fromhex(frame["topology"])
    check(data[0] in (0,2),"full topology expected")
    words = iter(v[0] for v in struct.iter_unpack("<Q" if data[0]==0 else "<H",data[1:]))
    kinds = {i:next(words) for i in range(1,next(words)+1)}
    check(kinds and all(k<=7 for k in kinds.values()),"shape types")

    def member(optional=False):
        index, orientation = next(words), next(words)
        check((index in kinds and orientation<4) or (optional and (index,orientation)==(0,0)),
              "invalid member")
        return index

    def members():
        return [member() for _ in range(next(words))]

    ends = [[member(),member()] for _ in range(next(words))]
    walls = [members() for _ in ends[1:]]
    history = []
    for _ in range(next(words)):
        history.append([next(words),member(optional=True),members(),members()])
    check(next(words,None) is None,"trailing words")
    return kinds,ends,walls,history


def observe(wire, body):
    kinds,ends,walls,history = topology(wire.transcript[body])
    members = [[i,0] for i,k in kinds.items() if k in (4,6)]
    data = wire.request({"Witness":members},body)["Witness"]
    witnesses = {i:row for (i,_),row in zip(members,data,strict=True)}
    for i,row in witnesses.items():
        check(row[0]==kinds[i] and len(row)==5,("type",i))
    planes = {i:wire.request({"Plane":[i,0]},body) for i in ends[0]}
    props,valid = wire.request({"Measure":1},body)["Measured"]
    return dict(status="Shape",kinds=kinds,ends=ends,walls=walls,history=history,
                witnesses=witnesses,planes=planes,measure=dict(**props,valid=valid))


def execute(wire, case):
    op = case["operation"]
    hello = wire.request("Describe")["Catalogue"]
    check(hello["version"] == [2,1] and hello["identity"] == KEY and hello["owner"] == OWNER, "profile")
    declared = [d for d in hello["extensions"] if d["name"] == "opus.loft"]
    check(declared == [descriptor(dict(kind="opus.loft",version=1))], "descriptor")

    # Retain an unrelated valid body at all times. A failed operation must not
    # produce a live shape or damage the existing one.
    prior = wire.shape({"Sweep":[[[0,0],[4,0],[4,3],[0,3]],2,False]})
    before = wire.brep(prior)
    parent = {None:None, "control":prior}[op["parent"]]

    task = {"Registered":[op["owner"],descriptor(op),op["parameters"],False]}
    handle = wire.pos
    answer = wire.request(task,parent)
    if answer == {"Shape":False}:
        output = observe(wire,handle)
        output["digest"] = wire.brep(handle)
    else:
        output = dict(status=answer,inaccessible=wire.request({"Measure":1},handle))
    check(before==wire.brep(prior), "prior shape changed")
    check(len(wire.transcript)==wire.pos, "trailing messages")
    return output


def close(a,b,tol):
    return type(a) in (float,int) and math.isfinite(a) and abs(a-b)<=tol


def vector(a,b,tol):
    return len(a)==len(b) and all(close(x,y,tol) for x,y in zip(a,b,strict=True))


def verify_body(body, goal, tol):
    check(body["status"]=="Shape", ("shape expected",body["status"]))
    m, kinds = body["measure"],body["kinds"]
    for key in ("faces","edges","solids","valid"):
        expected = goal["measure"][key]
        check(type(m[key]) is type(expected) and m[key]==expected,("measure",key,m[key],expected))
    for k,key in [(4,"faces"),(6,"edges"),(2,"solids"),(7,"vertices")]:
        check(sum(v==k for v in kinds.values())==goal["measure"][key],("topology",key))
    check(close(m["volume"],goal["measure"]["volume"],tol["volume_mm3"]),
          ("volume",m["volume"],goal["measure"]["volume"]))
    check(m["holes"]==[], "unexpected through hole")
    lengths = tol["length_mm"]
    ends, walls = body["ends"],body["walls"]
    n = len(goal["walls"])
    check(len(ends)==n+1 and len(walls)==n, "profile span")
    covered = set()

    def compare(i,kind,ideal):
        k, size, *center = body["witnesses"][i]
        return (k==kind and close(size,ideal[0],tol["area_mm2"] if k==4 else lengths)
                and vector(center,ideal[1],lengths))

    def identify(i,kind,ideal,context):
        check(i not in covered and compare(i,kind,ideal),
              (context,i,body["witnesses"][i],ideal))
        covered.add(i)

    def match(indices,kind,targets,context):
        remaining = list(indices)
        for label in targets:
            matches = [i for i in remaining if compare(i,kind,label)]
            check(len(matches)==1, (context,label,[body["witnesses"][i] for i in remaining]))
            i = matches[0]
            identify(i,kind,label,context)
            remaining.remove(i)
        check(not remaining,(context,"too many images"))

    for slot, cap_data in enumerate((goal["sections"][0],goal["sections"][-1])):
        cap = ends[0][slot]
        identify(cap,4,[cap_data["area"],cap_data["center"]],"cap")
        check(isinstance(body["planes"][cap],dict),"cap is not planar")
        p, normal = body["planes"][cap]["Plane"]
        check(vector(normal,cap_data["normal"],tol["normal_component"]),("orientation",slot,normal))
        d = sum((x-y)*u for x,y,u in zip(p,cap_data["center"],normal,strict=True))
        check(close(d,0,lengths),("plane",slot))
        for edge, ideal in zip(ends[1:],cap_data["edges"],strict=True):
            identify(edge[slot],6,ideal,"section boundary")
    for links, labels in zip(walls,goal["walls"],strict=True):
        check(len(links)==len(labels),"wall count")
        for i, label in zip(links, labels, strict=True):
            identify(i, 4, label, "wall")

    # Use retained input members as keys. No assumption about transient shape numbers
    # or the traversal order of the CAD kernel.
    history = body["history"]
    check(len(history)==2*n+2,"profile history length")
    made = {}
    for deleted,retained,modified,generated in history:
        check(not deleted and retained and not modified and retained not in made,"retained input")
        made[retained] = generated
    solids = [i for i,k in kinds.items() if k==2]
    check(made.get(ends[0][0])==solids,"profile face to solid")
    for edge, links in zip(ends[1:],walls,strict=True):
        check(made.get(edge[0])==links,"profile edge to walls")
    wires = [made[i] for i in made if kinds[i]==5]
    check(wires==[[]],"profile wire")
    vertex_links = [links for i,links in made.items() if kinds[i]==7]
    check(len(vertex_links)==n,"profile vertex count")
    # Ordered connecting edges are straight. Their measured line centroids are
    # midpoint vertices on the full solid. Verify lengths, positions, generated
    # links and the polygon through those vertices on every span.
    stations = [[] for _ in goal["midpoints"]]
    for path in goal["trajectories"]:
        candidates = [i for i, links in enumerate(vertex_links)
                      if links and compare(links[0],6,path[0])]
        check(len(candidates)==1, ("missing or ambiguous rail",path[0]))
        links = vertex_links.pop(candidates[0])
        for station, i, label in zip(stations, links, path, strict=True):
            identify(i, 6, label, "connecting edge")
            station.append(body["witnesses"][i][2:])
    for points, expected in zip(stations, goal["midpoints"], strict=True):
        # The edge centroids can differ below the linear tolerance in Z.
        z = expected["center"][2]
        check(all(close(p[2],z,lengths) for p in points), "middle Z")
        measured = section([[x,y,z] for x,y,_ in points])
        check(close(measured["area"],expected["area"],tol["area_mm2"]), "middle area")
        check(vector(measured["center"],expected["center"],lengths), "middle center")
        for (size,center), (length,target) in zip(measured["edges"], expected["edges"], strict=True):
            check(close(size,length,lengths) and vector(center,target,lengths), "middle edge")
    internal = [e for cap_data in goal["sections"][1:-1] for e in cap_data["edges"]]
    match([i for i in body["witnesses"] if i not in covered],6,internal,"internal section")
    check(covered == set(body["witnesses"]),"coverage")
    return dict(face_links=sum(kinds[i]==4 for i in covered),edge_links=sum(kinds[i]==6 for i in covered),
                midpoints=len(stations))


def verify(expected, output):
    check(output["status"]==expected["status"], ("outcome",output["status"],expected["status"]))
    if expected["status"]=="Invalid":
        check(output["inaccessible"]==expected["inaccessible"], "failed body accessible")
        return dict(rejected=True,diagnostic=output["status"])
    return verify_body(output,expected["full"],expected["absolute_tolerance"])


def controls(expected, output):
    failures = {}
    for fault in ("volume","position","orientation","binding","missing_wall","midpoint","history"):
        value = deepcopy(output)
        start, end = value["ends"][0]
        if fault=="volume":
            value["measure"]["volume"] *= -1
        elif fault=="position":
            value["witnesses"][end][2] += 1
        elif fault=="orientation":
            n = value["planes"][start]["Plane"][1]
            n[:] = [-v for v in n]
        elif fault=="binding":
            a,b = value["ends"][1:3]
            a[1],b[1] = b[1],a[1]
        elif fault=="missing_wall":
            value["walls"][0].pop()
        elif fault=="midpoint":
            rail = next(row[3][0] for row in value["history"] if value["kinds"][row[1]]==7)
            value["witnesses"][rail][2] += 1
        elif fault=="history":
            edge = next(row for row in value["history"] if value["kinds"][row[1]]==6)
            edge[3] = []
        try:
            verify(expected,value)
        except ValueError as exc:
            failures[fault] = str(exc)
        else:
            raise ValueError(f"Undetected corruption: {fault}")
    return failures


def run_case(exe,case,transcript):
    with sp.Popen([str(exe)],stdin=sp.PIPE,stdout=sp.PIPE) as proc:
        watchdog = threading.Timer(180,proc.kill)
        watchdog.start()
        try:
            result = execute(Wire(proc,transcript),case)
            proc.stdin.close()
            check(proc.stdout.read()==b"" and proc.wait()==0,"unexpected output or process failure")
            return result
        finally:
            watchdog.cancel()
            if proc.poll() is None:
                proc.kill()


def inputs(paths):
    inputs = [ROOT/"bench/audit/criteria/m55-loft.md", FOLDER/"contract.md", FOLDER/"oracle.py", FOLDER/"run.py", ROOT/"contracts/opw2_examples.py"]
    inputs += paths+[FOLDER/"expected"/p.name for p in paths]
    return {p.relative_to(ROOT).as_posix():digest(p.read_bytes()) for p in inputs}


def programs(exe):
    return {p.name:digest(p.read_bytes()) for p in [exe,*sorted(exe.parent.glob("*.dll"))]}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("worker",type=Path,nargs="?")
    cli.add_argument("--out",type=Path)
    cli.add_argument("--replay",type=Path)
    args = cli.parse_args()
    paths = fixtures()
    hashes = inputs(paths)
    if args.replay:
        check(not args.out and not args.worker,"--replay alone")
        raw = json.loads(args.replay.read_bytes())
        check(not raw["dirty"] and raw["seed"]==1729 and raw["sha256"]==hashes,"replay metadata")
        check(list(raw["cases"])==[p.stem for p in paths],"replay cases")
    else:
        check(args.worker and args.out and not args.out.exists(),"worker and fresh --out required")
        exe = args.worker.resolve()
        raw = dict(git_commit=clean(),dirty=False,seed=1729,run_id=args.out.stem,
                   sha256=hashes,programs=programs(exe),cases={})
    counts = dict(shapes=0,refusals=0,face_links=0,edge_links=0,midpoints=0)
    for path in paths:
        case = json.loads(path.read_bytes())
        expected = json.loads((FOLDER/"expected"/path.name).read_bytes())
        if args.replay:
            transcript = raw["cases"][path.stem]["transcript"]
            output = execute(Wire(None,transcript),case)
        else:
            transcript = []
            output = run_case(exe,case,transcript)
        result = verify(expected,output)
        if path.stem=="shifted":
            result["injections"] = controls(expected,output)
        if output["status"]=="Shape":
            counts["shapes"] += 1
            for key in ("face_links","edge_links","midpoints"):
                counts[key] += result[key]
        else:
            counts["refusals"] += 1
        if args.replay:
            check(raw["cases"][path.stem]["checks"]==result,"changed result")
        else:
            raw["cases"][path.stem] = dict(transcript=transcript,checks=result)
    check(counts["shapes"] and counts["refusals"] and "injections" in raw["cases"]["shifted"]["checks"],
          "required scenarios missing")
    if args.replay:
        check(raw["counts"]==counts,"replay difference")
    else:
        check(raw["git_commit"]==clean() and hashes==inputs(paths)
              and programs(exe)==raw["programs"],"inputs changed")
        with args.out.open("x",encoding="utf8",newline="\n") as out:
            json.dump(dict(**raw,counts=counts),out,allow_nan=False,separators=(",",":"))
            out.write("\n")
    print(counts,digest((args.replay or args.out).read_bytes()))


if __name__=="__main__":
    main()
