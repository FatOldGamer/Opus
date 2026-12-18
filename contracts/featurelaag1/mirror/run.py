"""Run the independent mirror contract via OPW2 or recheck a recorded transcript."""
import argparse
from copy import deepcopy
import json
import math
from pathlib import Path
import struct
import subprocess as sp
import sys
import threading

from oracle import FOLDER, fixtures, reflect

ROOT = FOLDER.parents[2]
sys.path.insert(0, str(ROOT/"contracts"))
from opw2_examples import IMAGE, KEY, META, check, clean, digest, frames  # noqa: E402


def descriptor(op):
    return dict(name=op["kind"], version=op["version"], lineage="replica",
                ports={k: "length" if k in ("x","y","z") else "scalar"
                       for k in ("x","y","z","nx","ny","nz","keep")})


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
    """Both the bored plate and the reflection use full, non-sweep topology."""
    data = bytes.fromhex(frame["topology"])
    check(data[0] in (0,2),"full topology expected")
    words = iter(v[0] for v in struct.iter_unpack("<Q" if data[0]==0 else "<H",data[1:]))
    kinds = {i:next(words) for i in range(1,next(words)+1)}
    check(kinds and all(k<=7 for k in kinds.values()) and next(words)==0,"shape types")

    def member():
        index,orientation = next(words),next(words)
        check((index in kinds and orientation<4) or (index,orientation)==(0,0),"bad member")
        return index

    changes = {}
    for i in range(1,next(words)+1):
        deleted,retained = next(words),member()
        modified = [member() for _ in range(next(words))]
        generated = [member() for _ in range(next(words))]
        check(deleted<=1 and all(modified+generated),"history")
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
    doc,op = case["source"],case["operation"]
    spec = descriptor(op)
    hello = wire.request("Describe")["Catalogue"]
    check(hello["version"]==[2,1] and hello["identity"]==KEY and hello["owner"].strip(),"profile")
    check([d for d in hello["extensions"] if d["name"]==spec["name"]]==[spec],"descriptor")
    x,y,z = doc["size_mm"]
    base = wire.shape({"Sweep":[[[0,0],[x,0],[x,y],[0,y]],z,False]})
    parent = wire.shape({"Cut":[doc["bore_xy_mm"],doc["diameter_mm"],None,False]},base)
    source = observe(wire,parent)
    before = wire.brep(parent)
    requested = {doc["id"]:parent, None:None, "absent":2**53+1}[op["parent"]]
    result = wire.pos
    answer = wire.request({"Registered":[hello["owner"],spec,op["parameters"],False]},requested)
    if answer=={"Shape":False}:
        output = dict(status="Shape",body=observe(wire,result))
    else:
        output = dict(status=answer,inaccessible=wire.request({"Measure":1},result))
    check(wire.brep(parent)==before,"source B-rep changed")
    props,valid = wire.request({"Measure":1},parent)["Measured"]
    check(source["measure"]==dict(**props,valid=valid),"source measure changed")
    check(len(wire.transcript)==wire.pos,"trailing messages")
    return source,output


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
    check(len(actual["holes"])==len(expected["holes"]) and
          all(vector(a,b,tol["length_mm"]) for a,b in zip(actual["holes"],expected["holes"],strict=True)),
          "cylinder positions")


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


def verify(case, expected, source, out):
    tol = expected["absolute_tolerance"]
    measurement(source,expected["source"]["measure"],tol)
    # Bind input faces from analytic centroids and normals, never worker order.
    labels = {}
    for i in source["planes"]:
        matches = [j for j,f in enumerate(expected["source"]["faces"]) if face_matches(source,i,f,tol)]
        check(len(matches)==1,("source face",i,matches))
        labels[i] = matches[0]
    check(len(set(labels.values()))==len(expected["source"]["faces"]),"source coverage")
    check(out["status"]==expected["status"],("outcome",out["status"],expected["status"]))
    if expected["status"]=="Invalid":
        check(out["inaccessible"]==expected["inaccessible"],"failed body accessible")
        return {"rejected":True}
    body = out["body"]
    measurement(body,expected["measure"],tol)
    check(source["kinds"].keys()==body["history"].keys(),"history span")
    covered = set()
    for i,record in source["witnesses"].items():
        deleted,retained,modified,generated = body["history"][i]
        counts = dict(deleted=bool(deleted),retained=int(bool(retained)),
                      modified=len(modified),generated=len(generated))
        check(counts==expected["each_member"],("history",i,counts))
        for j in ([retained] if retained else [])+modified+generated:
            check(j not in covered and body["kinds"][j]==source["kinds"][i],("mapping",i,j))
            if i in labels:
                faces = expected["source"]["faces"] if retained==j else expected["image_faces"]
                check(face_matches(body,j,faces[labels[i]],tol),("face image",i,j))
            else:
                # The seam angle of a cylinder is a writer choice. Apply the
                # analytical map to the actual edge centre, also for seams.
                center = record[2:] if retained==j else reflect(case["operation"]["parameters"],record[2:])
                check(vector(body["witnesses"][j][1:],[record[1],*center],tol["length_mm"]),
                      ("edge image",i,j))
            covered.add(j)
    check(covered==set(body["witnesses"]),"history coverage")
    return dict(face_links=len(body["planes"]),edge_links=len(covered)-len(body["planes"]))


def controls(case, expected, source, output):
    # Mutate in memory *after* verifying signed volume, geometry and history.
    failures = {}
    for fault in ("volume","position","orientation","binding"):
        body = deepcopy(output)
        value = body["body"]
        planes = [i for i,p in value["planes"].items() if p!="Invalid"]
        if fault=="volume":
            value["measure"]["volume"] *= -1
        if fault=="position":
            value["measure"]["holes"][-1][0] += 1
        if fault=="orientation":
            n = value["planes"][planes[0]]["Plane"][1]
            n[:] = [-v for v in n]
        if fault=="binding":
            i,j = list(source["planes"])[:2]
            history = value["history"]
            history[i],history[j] = history[j],history[i]
        try:
            verify(case,expected,source,body)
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
    inputs = [ROOT/"bench/audit/criteria/m55-mirror.md", FOLDER/"contract.md", FOLDER/"oracle.py", FOLDER/"run.py", ROOT/"contracts/opw2_examples.py"]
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
        if path.stem=="x17":
            result["injections"] = controls(case,expected,source,output)
        if output["status"]=="Shape":
            counts["shapes"] += 1
            for key in ("face_links","edge_links"):
                counts[key] += result[key]
        else:
            counts["refusals"] += 1
        if args.replay:
            check(raw["cases"][path.stem]["checks"]==result,"changed result")
        else:
            raw["cases"][path.stem] = dict(transcript=transcript,checks=result)
    check(counts["shapes"] and counts["refusals"] and "injections" in raw["cases"]["x17"]["checks"],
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
