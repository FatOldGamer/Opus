"""Run the independent draft contract via OPW2 or recheck a recorded transcript."""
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
    return dict(name=op["kind"], version=op["version"], lineage="draft", ports=op.get("ports",PORTS))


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
    """Decode only full topology, used for both the extrusion and its draft."""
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
    members=[[i,0] for i,k in kinds.items() if k in (4,6)]
    data=wire.request({"Witness":members},body)["Witness"]
    witnesses={i:row for (i,_),row in zip(members,data,strict=True)}
    planes={}
    for i,row in witnesses.items():
        check(row[0]==kinds[i] and len(row)==5,("type",i))
        if kinds[i]==4:
            planes[i]=wire.request({"Plane":[i,0]},body)
    measure,valid=wire.request({"Measure":1},body)["Measured"]
    return dict(kinds=kinds,names=names,history=history,witnesses=witnesses,
                planes=planes,measure=dict(**measure,valid=valid))


def execute(wire,case):
    doc,op=case["source"],case["operation"]
    hello=wire.request("Describe")["Catalogue"]
    check(hello["version"]==[2,1] and hello["identity"]==KEY and hello["owner"]==OWNER,"profile")
    declared=[d for d in hello["extensions"] if d["name"]=="opus.draft"]
    check(declared==[descriptor(dict(kind="opus.draft",version=1))],"descriptor")
    parent=wire.shape({"Sweep":[doc["profile"],doc["height"],False]})
    before=wire.brep(parent)
    source=observe(wire,parent)
    def select(k):
        if isinstance(k,str):
            return source["names"][k]
        if isinstance(k,dict):
            return [source["names"][k["selector"]][0],k["orientation"]]
        return k
    args=deepcopy(op["parameters"])
    if "faces" in args:
        args["faces"]=[select(k) for k in args["faces"]]
    if "neutral" in args:
        args["neutral"]=select(args["neutral"])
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


def geometry(body,goal,tol):
    m,kinds=body["measure"],body["kinds"]
    for key in ("faces","edges","solids","valid"):
        expected=goal["measure"][key]
        check(type(m[key]) is type(expected) and m[key]==expected,("measure",key,m[key],expected))
    for k,key in [(4,"faces"),(6,"edges"),(2,"solids")]:
        check(sum(v==k for v in kinds.values())==goal["measure"][key],("topology",key))
    check(close(m["volume"],goal["measure"]["volume"],tol["volume_mm3"]),
          ("volume",m["volume"],goal["measure"]["volume"]))
    check(m["holes"]==[],"unexpected cylinder")
    labels={}
    for name,ideal in goal["faces"].items():
        matches=[i for i in body["planes"] if match_face(body,i,ideal,tol)]
        check(len(matches)==1,("missing or ambiguous face",name,ideal))
        labels[name]=matches[0]
    check(set(labels.values())==set(body["planes"]),"face coverage")
    edges={i:row[1:] for i,row in body["witnesses"].items() if kinds[i]==6}
    for name,(size,xyz) in goal["edges"].items():
        matches=[i for i,edge in edges.items() if vector(edge,[size,*xyz],tol["length_mm"])]
        check(len(matches)==1,("missing or ambiguous edge",size,xyz))
        labels[name]=matches[0]
        del edges[matches[0]]
    check(not edges,"edge coverage")
    return labels


def verify(case, expected, out):
    tol = expected["absolute_tolerance"]
    source = out["source"]
    labels = geometry(source, expected["source"], tol)
    for name, member in source["names"].items():
        check(labels[name] == member[0], ("wrong source binding", name))
    check(out["status"] == expected["status"], ("outcome", out["status"], expected["status"]))
    if expected["status"] == "Invalid":
        check(out["inaccessible"] == expected["inaccessible"], "failed body accessible")
        return dict(rejected=True, diagnostic=out["status"])

    body = out["body"]
    final = geometry(body, expected["body"], tol)
    check(not body["names"] and body["history"].keys() == source["kinds"].keys(), "history span")
    links = {}
    for key, i in labels.items():
        deleted, same, modified, generated = body["history"][i]
        images = [same] if same else modified
        check(not deleted and not generated and not (same and modified)
              and images == [final[key]], ("wrong descendant", key))
        if key in case["operation"]["parameters"]["faces"]:
            check(not same, ("tilted wall retained", key))
        links[key] = images[0]
    fixed = 0
    for key in expected["neutral_edges"]:
        before = source["witnesses"][labels[key]]
        after = body["witnesses"][links[key]]
        check(vector(before[1:], after[1:], tol["length_mm"]), ("neutral edge moved", key))
        fixed += 1
    shifts = []
    neutral = []
    for probe in expected["probes"]:
        face = probe["face"]
        original = source["planes"][labels[face]]["Plane"][1]
        point, tilted = body["planes"][links[face]]["Plane"]
        denom = dot(tilted, original)
        check(denom > 0, ("reversed tilt", face))
        # Signed distance into the stock, along the old inward normal.
        for key, target, series in (("hinge", 0., neutral), ("far", probe["shift_mm"], shifts)):
            name = probe[key]
            p = source["witnesses"][labels[name]][2:]
            q = body["witnesses"][links[name]][2:]
            measured = dot(diff(p, q), original)
            predicted = dot(diff(p, point), tilted) / denom
            check(close(measured, target, tol["length_mm"])
                  and close(predicted, measured, tol["length_mm"]), (face, key, measured, target))
            series.append(measured)
    return dict(face_links=len(body["planes"]), edge_links=len(links)-len(body["planes"]),
                shifts_mm=shifts, neutral_shifts_mm=neutral, neutral_edges=fixed)


def controls(case, expected, out):
    failures = {}
    for fault in ("volume", "position", "orientation", "neutral", "history", "binding", "edge"):
        value = deepcopy(out)
        body, source = value["body"], value["source"]
        idx = source["names"]["side0"][0]
        hinge = source["names"]["bottom-edge0"][0]
        def mapped(i):
            _, same, modified, _ = body["history"][i]
            return same or modified[0]
        wall = mapped(idx)
        if fault == "volume":
            body["measure"]["volume"] += 1
        elif fault == "position":
            body["witnesses"][wall][3] += 1
        elif fault == "orientation":
            n = body["planes"][wall]["Plane"][1]
            n[:] = [-v for v in n]
        elif fault == "neutral":
            body["witnesses"][mapped(hinge)][4] += 1
        elif fault == "history":
            j = source["names"]["side1"][0]
            history = body["history"]
            history[idx], history[j] = history[j], history[idx]
        elif fault == "binding":
            source["names"]["side0"] = source["names"]["side2"]
        elif fault == "edge":
            j = source["names"]["top-edge0"][0]
            history = body["history"]
            history[j], history[hinge] = history[hinge], history[j]
        try:
            verify(case, expected, value)
        except ValueError as exc:
            failures[fault] = str(exc)
        else:
            raise ValueError(f"Undetected corruption: {fault}")
    return failures


def compare_order(cases):
    proofs=[]
    for k in ("adjacent","adjacent-reversed"):
        transcript=cases[k]["transcript"]
        shape=[r["topology"] for r in transcript if r["topology"]]
        images=[r["image_sha256"] for r in transcript if r["image_sha256"]]
        check(len(shape)==2 and len(images)==3 and images[0]==images[2],"adjacent evidence")
        proofs.append((shape,images))
    check(proofs[0]==proofs[1],"reordered walls changed topology or B-rep")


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
    inputs = [ROOT/"bench/audit/criteria/m55-draft.md", FOLDER/"contract.md", FOLDER/"oracle.py", FOLDER/"run.py", ROOT/"contracts/opw2_examples.py"]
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
            output = execute(Wire(None,transcript),case)
        else:
            transcript = []
            output = run_case(exe,case,transcript)
        result = verify(case,expected,output)
        if path.stem=="inside":
            result["injections"] = controls(case,expected,output)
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
    check(counts["shapes"] and counts["refusals"] and "injections" in raw["cases"]["inside"]["checks"],
          "required scenarios missing")
    compare_order(raw["cases"])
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
