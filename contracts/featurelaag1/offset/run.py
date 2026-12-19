"""Run the independent offset contract via OPW2 or recheck a recorded transcript."""
import argparse
from copy import deepcopy
import json
import math
from pathlib import Path
import struct
import subprocess as sp
import sys
import threading

from oracle import FOLDER, fixtures, PORTS, diff, dot

ROOT = FOLDER.parents[2]
sys.path.insert(0, str(ROOT/"contracts"))
from opw2_examples import IMAGE, KEY, META, OWNER, check, clean, digest, frames  # noqa: E402


def descriptor(op):
    return dict(name=op["kind"], version=op["version"], lineage="offset", ports=op.get("ports",PORTS))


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
    """Decode only full topology, used for both the extrusion and its offset."""
    data=bytes.fromhex(frame["topology"])
    check(data[0] in (0,2),"full topology expected")
    words=iter(v[0] for v in struct.iter_unpack("<Q" if data[0]==0 else "<H",data[1:]))
    kinds={i:next(words) for i in range(1,next(words)+1)}
    check(kinds and all(k<=7 for k in kinds.values()),"shape types")

    def member(optional=False):
        i,o=next(words),next(words)
        check((i in kinds and o<4) or (optional and (i,o)==(0,0)),"member")
        return [i,o]

    def members():
        return [member() for _ in range(next(words))]

    ends=[[member(),member()] for _ in range(next(words))]
    walls=[members() for _ in ends[1:]]
    history={}
    for i in range(1,next(words)+1):
        deleted=next(words)
        check(deleted<=1,"history")
        history[i]=[deleted,member(True)[0],[p[0] for p in members()],[p[0] for p in members()]]
    check(next(words,None) is None,"trailing words")
    return kinds,ends,walls,history


def observe(wire,body):
    kinds,ends,walls,history=topology(wire.transcript[body])
    names={}
    if ends:
        names["bottom"],names["top"]=ends[0]
        for j,(end,row) in enumerate(zip(ends[1:],walls,strict=True)):
            check(len(row)==1,"one plane per original side")
            names[f"side{j}"]=row[0]
            names[f"bottom-edge{j}"],names[f"top-edge{j}"]=end
    # Identify source vertices by position, never by enumeration order.
    include = (4, 6, 7) if ends else (4, 6)
    members = [[i, 0] for i, k in kinds.items() if k in include]
    data=wire.request({"Witness":members},body)["Witness"]
    witnesses={i:row for (i,_),row in zip(members,data,strict=True)}
    planes, curvature = {}, {}
    for i,row in witnesses.items():
        check(row[0]==kinds[i] and len(row)==5,("type",i))
        if kinds[i]==4:
            probe = wire.request({"Plane":[i,0]},body)
            if probe == "Invalid":
                curvature[i] = wire.request({"Curvature":[i,0]},body)["Curvature"]
            else:
                planes[i] = probe
    measure,valid=wire.request({"Measure":1},body)["Measured"]
    return dict(kinds=kinds,names=names,history=history,witnesses=witnesses,
                planes=planes,curvature=curvature,measure=dict(**measure,valid=valid))


def execute(wire,case):
    doc,op=case["source"],case["operation"]
    hello=wire.request("Describe")["Catalogue"]
    check(hello["version"]==[2,1] and hello["identity"]==KEY and hello["owner"]==OWNER,"profile")
    declared=[d for d in hello["extensions"] if d["name"]=="opus.offset"]
    check(declared==[descriptor(dict(kind="opus.offset",version=1))],"descriptor")
    parent=wire.shape({"Sweep":[doc["profile"],doc["height"],False]})
    before=wire.brep(parent)
    source=observe(wire,parent)
    args = op["parameters"]
    request={doc["id"]:parent,None:None}[op["parent"]]
    handle=wire.pos
    answer=wire.request({"Registered":[op["owner"],descriptor(op),args,False]},request)
    if answer=={"Shape":False}:
        output=dict(status="Shape",body=observe(wire,handle),digest=wire.brep(handle))
    else:
        output=dict(status=answer,inaccessible=wire.request({"Measure":1},handle))
    check(before==wire.brep(parent),"source B-rep changed")
    props,valid=wire.request({"Measure":1},parent)["Measured"]
    check(source["measure"]==dict(**props,valid=valid),"source measure changed")
    check(len(wire.transcript)==wire.pos,"trailing messages")
    return dict(source=source,**output)


def close(x,y,tol):
    return type(x) in (float,int) and math.isfinite(x) and abs(x-y)<=tol


def vector(x,y,tol):
    return len(x)==len(y) and all(close(a,b,tol) for a,b in zip(x,y,strict=True))


def match_face(body,i,ideal,tol):
    area,center,normal=ideal
    _,observed,*xyz=body["witnesses"][i]
    if not close(observed,area,tol["area_mm2"]) or not vector(xyz,center,tol["length_mm"]):
        return False
    plane=body["planes"][i]
    if not isinstance(plane,dict) or "Plane" not in plane:
        return False
    p,n=plane["Plane"]
    signed=sum((x-y)*t for x,y,t in zip(p,center,normal,strict=True))
    return vector(n,normal,tol["normal_component"]) and close(signed,0,tol["length_mm"])


def match_curve(body, i, ideal, tol):
    area, center, radius, axis = ideal
    _, observed, *xyz = body["witnesses"][i]
    r, *direction = body["curvature"][i]
    # The cylinder axis is unoriented. The sign of the radius gives the side.
    direction_ok = (vector(direction, axis, tol["normal_component"]) or
                    vector(direction, [-v for v in axis], tol["normal_component"]))
    return (close(observed, area, tol["area_mm2"]) and vector(xyz, center, tol["length_mm"])
            and close(r, radius, tol["length_mm"]) and direction_ok)


def geometry(body, goal, tol):
    observed, kinds = body["measure"], body["kinds"]
    for key in ("faces", "solids", "valid"):
        expected = goal["measure"][key]
        check(type(observed[key]) is type(expected) and observed[key] == expected,
              ("measure", key, observed[key], expected))
    for k, key in [(4, "faces"), (6, "edges"), (2, "solids")]:
        check(sum(v == k for v in kinds.values()) == observed[key], ("topology", key))
    check(close(observed["volume"], goal["measure"]["volume"], tol["volume_mm3"]),
          ("volume", observed["volume"], goal["measure"]["volume"]))
    check(observed["holes"] == [], "unexpected bore")
    labels = {}
    for family, probes, compare in (("faces", "planes", match_face), ("curved", "curvature", match_curve)):
        for name, ideal in goal.get(family, {}).items():
            matches = [i for i in body[probes] if compare(body, i, ideal, tol)]
            check(len(matches) == 1, ("missing or ambiguous face", name, ideal))
            labels[name] = matches[0]
    check(len(labels) == len(set(labels.values())) == observed["faces"], "face coverage")
    edges = {i: row[1:] for i, row in body["witnesses"].items() if kinds[i] == 6}
    for name, (size, xyz) in goal["edges"].items():
        matches = [i for i, edge in edges.items() if vector(edge, [size, *xyz], tol["length_mm"])]
        check(len(matches) == 1, ("missing or ambiguous edge", name, size, xyz))
        labels[name] = matches[0]
        del edges[matches[0]]
    # Degenerate parameter edges at sphere poles have no geometric length.
    check(not edges or ("curved" in goal and all(row[0] == 0 for row in edges.values())),
          ("unexpected edges", edges))
    check(observed["edges"] - len(edges) == goal["measure"]["edges"], "edge coverage")
    if "points" in goal:
        vertices = {i: row[1:] for i, row in body["witnesses"].items() if kinds[i] == 7}
        for j, p in enumerate(goal["points"]):
            matches = [i for i, v in vertices.items() if vector(v, [0, *p], tol["length_mm"])]
            check(len(matches) == 1, ("source vertex", j, p))
            labels[f"corner:{j}"] = matches[0]
            del vertices[matches[0]]
        check(not vertices, "vertex coverage")
    return labels, len(edges)


def verify(case, expected, out):
    tol = expected["absolute_tolerance"]
    source = out["source"]
    labels, _ = geometry(source, expected["source"], tol)
    for name, member in source["names"].items():
        check(labels[name] == member[0], ("wrong source binding", name))
    check(out["status"] == expected["status"], ("outcome", out["status"], expected["status"]))
    if expected["status"] == "Invalid":
        check(out["inaccessible"] == expected["inaccessible"], "failed body accessible")
        return dict(rejected=True, diagnostic=out["status"])

    body = out["body"]
    final, poles = geometry(body, expected["body"], tol)
    check(not body["names"] and body["history"].keys() == source["kinds"].keys(), "history span")
    rounded = "curved" in expected["body"]
    distances, spans, cylinders, spheres = [], [], [], []
    edge_links = 0
    for name, i in labels.items():
        kind = source["kinds"][i]
        entry = body["history"][i]
        if kind == 4 or (kind == 6 and not rounded):
            check(entry == [0, 0, [final[name]], []], ("wrong modified descendant", name, entry))
        if kind == 4:
            p, normal = source["planes"][i]["Plane"]
            q, _ = body["planes"][final[name]]["Plane"]
            distance = dot(diff(q, p), normal)
            check(close(distance, expected["distance_mm"], tol["length_mm"]), ("distance", name, distance))
            distances.append(distance)
        if kind == 6:
            edge_links += 1
        if rounded and kind in (6, 7):
            successor = final["round:"+name if kind == 6 else name]
            check(entry == [1, 0, [], [successor]], ("wrong generated descendant", name, entry))
            radius = body["curvature"][successor][0]
            (cylinders if kind == 6 else spheres).append(radius)
    for key, width in expected["spans_mm"].items():
        a, b = key.split("/")
        p, normal = body["planes"][final[a]]["Plane"]
        q, _ = body["planes"][final[b]]["Plane"]
        span = dot(diff(p, q), normal)
        check(close(span, width, tol["length_mm"]), ("span", key, span, width))
        spans.append(span)
    return dict(face_links=len(distances), edge_links=edge_links, vertex_links=len(spheres),
                distances_mm=distances, spans_mm=spans, cylinder_radii_mm=cylinders,
                sphere_radii_mm=spheres, degenerate_edges=poles)


def controls(case, expected, out):
    failures = {}
    for fault in ("volume", "position", "orientation", "binding", "face", "edge", "rebound",
                  "vertex", "cylinder_radius", "sphere_radius", "axis", "curve_position"):
        value = deepcopy(out)
        body, source = value["body"], value["source"]
        history, names = body["history"], source["names"]
        idx = names["side0"][0]
        wall = history[idx][2][0]
        edge = names["bottom-edge0"][0]
        cylinder = history[edge][3][0]
        v, w = [i for i, k in source["kinds"].items() if k == 7][:2]
        sphere = history[v][3][0]
        if fault == "volume":
            body["measure"]["volume"] += 1
        elif fault == "position":
            body["planes"][wall]["Plane"][0][1] += 1
        elif fault == "orientation":
            n = body["planes"][wall]["Plane"][1]
            n[:] = [-v for v in n]
        elif fault == "binding":
            names["side0"] = names["side2"]
        elif fault == "face":
            j = names["side1"][0]
            history[idx], history[j] = history[j], history[idx]
        elif fault == "edge":
            j = names["top-edge0"][0]
            history[j], history[edge] = history[edge], history[j]
        elif fault == "rebound":
            j = next(i for i, k in body["kinds"].items() if k == 6)
            history[edge] = [0, 0, [j], [cylinder]]
        elif fault == "vertex":
            history[v], history[w] = history[w], history[v]
        elif fault == "cylinder_radius":
            body["curvature"][cylinder][0] += .1
        elif fault == "sphere_radius":
            body["curvature"][sphere][0] *= -1
        elif fault == "axis":
            body["curvature"][cylinder][1:] = [0, 0, 1]
        elif fault == "curve_position":
            body["witnesses"][sphere][2] += 1
        try:
            verify(case, expected, value)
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
    inputs = [ROOT/"bench/audit/criteria/m55-offset.md", FOLDER/"contract.md", FOLDER/"oracle.py", FOLDER/"run.py", ROOT/"contracts/opw2_examples.py"]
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
    counts = dict(shapes=0,refusals=0,face_links=0,edge_links=0,vertex_links=0)
    for path in paths:
        case = json.loads(path.read_bytes())
        expected = json.loads((FOLDER/"expected"/path.name).read_bytes())
        if args.replay:
            transcript = raw["cases"][path.stem]["transcript"]
            output = execute(Wire(None,transcript),case)
        else:
            transcript = []
            output = run_case(exe,case,transcript)
        result = verify(case,expected,output)
        if path.stem=="round":
            result["injections"] = controls(case,expected,output)
        if output["status"]=="Shape":
            counts["shapes"] += 1
            for key in ("face_links","edge_links","vertex_links"):
                counts[key] += result[key]
        else:
            counts["refusals"] += 1
        if args.replay:
            check(raw["cases"][path.stem]["checks"]==result,"changed result")
        else:
            raw["cases"][path.stem] = dict(transcript=transcript,checks=result)
    check(counts["shapes"] and counts["refusals"] and "injections" in raw["cases"]["round"]["checks"],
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
