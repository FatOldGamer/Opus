"""Run the independent circular pattern contract via OPW2 or recheck a recorded transcript."""
import argparse
from copy import deepcopy
import json
import math
from pathlib import Path
import struct
import subprocess as sp
import sys
import threading

from oracle import FOLDER, fixtures, rotate

ROOT = FOLDER.parents[2]
sys.path.insert(0, str(ROOT/"contracts"))
from opw2_examples import IMAGE, KEY, META, OWNER, check, clean, digest, frames  # noqa: E402


def descriptor(op):
    return dict(name=op["kind"], version=op["version"], lineage="pattern",
                ports=dict(x="length", y="length", z="length",
                           dx="scalar", dy="scalar", dz="scalar", angle="angle", count="scalar"))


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
    """Both the bored plate and the array use full, non-sweep topology."""
    data = bytes.fromhex(frame["topology"])
    check(data[0] in (0,2),"full topology expected")
    words = iter(v[0] for v in struct.iter_unpack("<Q" if data[0]==0 else "<H",data[1:]))
    kinds = {i:next(words) for i in range(1,next(words)+1)}
    check(kinds and all(k<=7 for k in kinds.values()) and next(words)==0,"shape types")

    def member():
        index,orientation = next(words),next(words)
        check((index in kinds and orientation<4) or (index,orientation)==(0,0),"bad member")
        return index,orientation

    changes = {}
    for i in range(1,next(words)+1):
        deleted,retained = next(words),member()
        modified = [member() for _ in range(next(words))]
        generated = [member() for _ in range(next(words))]
        check(deleted<=1 and all(k for k,_ in modified+generated),"history")
        changes[i] = (deleted,retained,modified,generated)
    check(next(words,None) is None,"trailing words")
    return kinds,changes


def observe(wire, body):
    kinds,history = topology(wire.transcript[body])
    members = [[i,0] for i,k in kinds.items() if k in (4,6)]
    data = wire.request({"Witness":members},body)["Witness"]
    witnesses = {i:row for (i,_),row in zip(members,data,strict=True)}
    planes = {}
    for i,row in witnesses.items():
        check(row[0]==kinds[i] and len(row)==5,("type",i))
        if kinds[i]==4:
            planes[i] = wire.request({"Plane":[i,0]},body)
    props,valid = wire.request({"Measure":1},body)["Measured"]
    return dict(kinds=kinds,history=history,witnesses=witnesses,planes=planes,measure=dict(**props,valid=valid))


def execute(wire, case):
    doc = case["source"]
    hello = wire.request("Describe")["Catalogue"]
    check(hello["version"] == [2,1] and hello["identity"] == KEY and hello["owner"] == OWNER, "profile")
    x, y, z = doc["size_mm"]
    base = wire.shape({"Sweep":[[[0,0],[x,0],[x,y],[0,y]],z,False]})
    parent = wire.shape({"Cut":[doc["bore_xy_mm"], doc["diameter_mm"], None, False]}, base)
    source = observe(wire, parent)
    observations = []
    for op in case["operations"]:
        spec = descriptor(op)
        declared = [d for d in hello["extensions"] if d["name"] == spec["name"]]
        check(declared == [dict(spec, version=1)], "descriptor")
        before = wire.brep(parent)
        requested = {doc["id"]:parent, None:None, "absent":2**53+1}[op["parent"]]
        result = wire.pos
        answer = wire.request({"Registered":[OWNER, spec, op["parameters"], False]}, requested)
        if answer == {"Shape":False}:
            output = dict(status="Shape", body=observe(wire, result))
        else:
            output = dict(status=answer, inaccessible=wire.request({"Measure":1}, result))
        check(wire.brep(parent) == before, "source B-rep changed")
        props, valid = wire.request({"Measure":1}, parent)["Measured"]
        prior = observations[-1]["body"] if observations else source
        check(prior["measure"] == dict(**props, valid=valid), "source measure changed")
        observations.append(output)
        parent = result
    check(len(wire.transcript) == wire.pos, "trailing messages")
    return source, observations


def close(a,b,tol):
    return type(a) in (float,int) and math.isfinite(a) and abs(a-b)<=tol


def vector(a,b,tol):
    return len(a)==len(b) and all(close(x,y,tol) for x,y in zip(a,b,strict=True))


def measurement(body,expected,tol):
    actual = body["measure"]
    for key in ("faces","edges","solids","valid"):
        check(type(actual[key]) is type(expected[key]) and actual[key]==expected[key],("measure",key))
    for k,key in [(4,"faces"),(6,"edges"),(2,"solids")]:
        check(sum(v==k for v in body["kinds"].values())==expected[key],("topology",key))
    check(close(actual["volume"],expected["volume"],tol["volume_mm3"]),"volume")
    # For exact quarter-turns, two equal ideal X values can drift to opposite
    # sides of a rounding boundary. Hole order is not a persistent identity.
    holes = expected["holes"].copy()
    for hole in actual["holes"]:
        match = next((i for i, reference in enumerate(holes)
                      if vector(hole, reference, tol["length_mm"])), None)
        check(match is not None, "cylinder positions")
        holes.pop(match)
    check(not holes, "missing cylinders")


def face_matches(body,i,face,tol):
    area,center,normal = face
    _,observed,*xyz = body["witnesses"][i]
    if not close(observed,area,tol["area_mm2"]) or not vector(xyz,center,tol["length_mm"]):
        return False
    value = body["planes"][i]
    if normal is None:
        return value=="Invalid"  # cylindrical wall
    if not isinstance(value,dict) or "Plane" not in value:
        return False
    p,n = value["Plane"]
    distance = sum((x-y)*u for x,y,u in zip(p,center,normal,strict=True))
    return vector(n,normal,tol["normal_component"]) and close(distance,0,tol["length_mm"])


def edge_labels(doc, source, tol):
    """Match the 12 straight edges and both rims of each bore analytically.
    A cylindrical seam can be anywhere on its generator circle.
    """
    size = doc["size_mm"]
    h = size[2]
    radius = doc["diameter_mm"]/2
    edges = []
    for axis, length in enumerate(size):
        u, v = (axis+1)%3, (axis+2)%3
        for i in (0, 1):
            for j in (0, 1):
                center = [0]*3
                center[axis] = length/2
                center[u], center[v] = size[u]*i, size[v]*j
                edges.append([length, *center])
    seams = [tuple(xy) for xy in doc["bore_xy_mm"]]
    for x,y in seams:
        edges.extend([[math.tau*radius, x, y, z] for z in (0, h)])
    for i, row in source["witnesses"].items():
        if row[0] != 6:
            continue
        _, length, x, y, z = row
        matches = [e for e in edges if vector(row[1:], e, tol)]
        if matches:
            check(len(matches) == 1, ("ambiguous edge", i))
            edges.remove(matches[0])
            continue
        check(close(length, h, tol) and close(z, h/2, tol), ("seam", i))
        at = [p for p in seams if close(math.dist((x,y), p), radius, tol)]
        check(len(at) == 1, ("seam axis", i))
        seams.remove(at[0])
    check(not edges and not seams, "source edges")


def drill_rims(step, body, radius, tol):
    """Check all 3D circle centres, even when a tilted bore is absent from holes."""
    circumference = math.tau * radius
    observed = [row[2:] for row in body["witnesses"].values()
                if row[0] == 6 and close(row[1], circumference, tol)]
    for bores in step["bore_ends_mm"]:
        for pair in bores:
            for center in pair:
                match = next((i for i, xyz in enumerate(observed) if vector(xyz, center, tol)), None)
                check(match is not None, ("missing rim", center))
                observed.pop(match)
    check(not observed, "additional rim")


def verify_step(source, labels, expected, body, tol):
    measurement(body, expected["measure"], tol)
    check(source["kinds"].keys() == body["history"].keys(), "history span")
    covered = set()
    rotated = {}
    for i, kind in source["kinds"].items():
        deleted, retained, modified, generated = body["history"][i]
        counts = dict(deleted=bool(deleted), retained=int(bool(retained[0])),
                      modified=len(modified), generated=len(generated))
        check(counts == expected["each_member"], ("history", i, counts))
        for slot, ((j, orientation), rotation) in enumerate(zip(
                [retained, *generated], expected["slots"], strict=True)):
            check(j not in covered and body["kinds"][j] == kind, ("mapping", i, slot, j))
            check(orientation == retained[1], ("rotation reversed occurrence", i, slot))
            covered.add(j)
            if kind == 4:
                area, center, normal = labels[i]
                face = [area, rotate(rotation, center),
                        rotate(rotation, normal, direction=True) if normal else None]
                check(face_matches(body, j, face, tol), ("face image", i, slot, j))
                rotated[j] = face
            if kind == 6:
                _, length, *center = source["witnesses"][i]
                image = [length, *rotate(rotation, center)]
                check(vector(body["witnesses"][j][1:], image, tol["length_mm"]),
                      ("edge image", i, slot, j))
    # Every old member has exactly count images. Only the new container has no ancestor.
    check([k for j,k in body["kinds"].items() if j not in covered] == [0], "history coverage")
    return rotated


def verify(case, expected, source, observations):
    tol = expected["absolute_tolerance"]
    measurement(source, expected["source"]["measure"], tol)
    edge_labels(case["source"], source, tol["length_mm"])
    # Identify source faces analytically, without relying on local shape numbers.
    labels = {}
    for i in source["planes"]:
        matches = [f for f in expected["source"]["faces"] if face_matches(source, i, f, tol)]
        check(len(matches) == 1 and matches[0] not in labels.values(), ("source face", i))
        labels[i] = matches[0]
    check(len(labels) == len(expected["source"]["faces"]), "source coverage")
    for step, out in zip(expected["steps"], observations, strict=True):
        check(out["status"] == step["status"], ("outcome", out["status"], step["status"]))
        if step["status"] != "Shape":
            if isinstance(out["status"], dict):
                check(type(out["status"]["CopyFailed"]) is int, "invalid position type")
            check(out["inaccessible"] == step["inaccessible"], "failed body accessible")
            return dict(rejected=True, diagnostic=out["status"])
        labels = verify_step(source, labels, step, out["body"], tol)
        drill_rims(step, out["body"], case["source"]["diameter_mm"]/2, tol["length_mm"])
        source = out["body"]
    return dict(face_links=len(labels), edge_links=len(source["witnesses"])-len(labels))


def controls(case, expected, source, output):
    # All mutations are applied separately and *after* verifying the unmodified transcript.
    failures = {}
    for fault in ("volume", "position", "orientation", "binding", "slot_order", "missing_copy"):
        mutated = deepcopy(output)
        value = mutated[-1]["body"]
        planes = [i for i,p in value["planes"].items() if p != "Invalid"]
        history = value["history"]
        if fault == "volume":
            value["measure"]["volume"] *= -1
        elif fault == "position":
            value["measure"]["holes"][-1][0] += 1
        elif fault == "orientation":
            n = value["planes"][planes[0]]["Plane"][1]
            n[:] = [-v for v in n]
        elif fault == "binding":
            i, j = list(source["planes"])[:2]
            history[i], history[j] = history[j], history[i]
        elif fault == "slot_order":
            edge = next(i for i,k in source["kinds"].items() if k == 6)
            copies = history[edge][3]
            copies[0], copies[1] = copies[1], copies[0]
        elif fault == "missing_copy":
            history[next(iter(source["planes"]))][3].pop()
        try:
            verify(case, expected, source, mutated)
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
    inputs = [ROOT/"bench/audit/criteria/m55-circular.md", FOLDER/"contract.md", FOLDER/"oracle.py", FOLDER/"run.py", ROOT/"contracts/opw2_examples.py"]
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
    counts = dict(shapes=0,refusals=0,face_links=0,edge_links=0)
    for path in paths:
        case = json.loads(path.read_bytes())
        expected = json.loads((FOLDER/"expected"/path.name).read_bytes())
        if args.replay:
            transcript = raw["cases"][path.stem]["transcript"]
            source,output = execute(Wire(None,transcript),case)
        else:
            transcript = []
            source,output = run_case(exe,case,transcript)
        result = verify(case,expected,source,output)
        if path.stem=="z90":
            result["injections"] = controls(case,expected,source,output)
        if output[-1]["status"]=="Shape":
            counts["shapes"] += 1
            for key in ("face_links","edge_links"):
                counts[key] += result[key]
        else:
            counts["refusals"] += 1
        if args.replay:
            check(raw["cases"][path.stem]["checks"]==result,"changed result")
        else:
            raw["cases"][path.stem] = dict(transcript=transcript,checks=result)
    check(counts["shapes"] and counts["refusals"] and "injections" in raw["cases"]["z90"]["checks"],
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
