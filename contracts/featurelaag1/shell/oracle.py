"""Analytical wall offsets for convex prisms. No production or CAD imports."""

import argparse
import json
from math import dist, fsum
from pathlib import Path


FOLDER = Path(__file__).resolve().parent
TOLERANCE = {"length_mm": 1e-7, "area_mm2": 1e-7, "volume_mm3": 1e-7,
             "normal_component": 1e-10, "default": 0}
PORTS = {"thickness":"length","outward":"scalar"}


class Refusal(Exception):
    """The input fails a schema or geometric condition."""


def require(condition):
    if not condition:
        raise Refusal


def pairs(points):
    return zip(points, points[1:]+points[:1], strict=True)


def dot(a,b):
    return fsum(x*y for x,y in zip(a,b,strict=True))


def det(a,b):
    return a[0]*b[1]-a[1]*b[0]


def midpoint(p,q):
    return [(x+y)/2 for x,y in zip(p,q,strict=True)]


def edge(p,q):
    return [dist(p,q),midpoint(p,q)]


def plane_lines(points):
    # For a CCW profile, the interior satisfies normal . x <= limit.
    lines=[]
    for p,q in pairs(points):
        length=dist(p,q)
        n=[(q[1]-p[1])/length,(p[0]-q[0])/length]
        lines.append((n,dot(n,p)))
    return lines


def offset(points,amount,openings):
    # Shift the supporting lines of retained sides, intersect each pair of
    # neighbours and test each new corner against every half-plane.
    planes=[(n,c+(0 if f"side{i}" in openings else amount))
            for i,(n,c) in enumerate(plane_lines(points))]
    poly=[]
    for i,(v,d) in enumerate(planes):
        u,c=planes[i-1]
        z=det(u,v)
        require(z>0)
        p=[(v[1]*c-u[1]*d)/z,(u[0]*d-v[0]*c)/z]
        require(all(dot(n,p) <= limit + 1e-10 for n,limit in planes))
        poly.append(p)
    require(all(dist(p,q)>1e-7 for p,q in pairs(poly)))
    return poly


def prism(points,z0,z1):
    h=z1-z0
    require(h>1e-7)
    area=fsum(det(p,q) for p,q in pairs(points))/2
    require(area>0)
    center=[fsum(det(p,q)*(p[i]+q[i]) for p,q in pairs(points))/(6*area) for i in (0,1)]
    faces={"bottom":[area,[*center,z0],[0,0,-1]],"top":[area,[*center,z1],[0,0,1]]}
    edges={}
    for i,((p,q),(n,_)) in enumerate(zip(pairs(points),plane_lines(points),strict=True)):
        side=f"side{i}"
        faces[side]=[h*dist(p,q),[*midpoint(p,q),(z0+z1)/2],[*n,0]]
        edges["bottom",side]=[[*p,z0],[*q,z0]]
        edges["top",side]=[[*p,z1],[*q,z1]]
        edges[f"side{(i-1)%len(points)}",side]=[[*p,z0],[*p,z1]]
    return dict(volume=area*h,faces=faces,edges=edges)


def solid(volume,faces,edges):
    return dict(measure=dict(volume=volume,valid=True,solids=1,faces=len(faces),edges=len(edges)),
                faces=faces,edges=edges)


def shell(stock,points,h,thickness,outward,opened):
    amount=thickness if outward else -thickness
    profile=offset(points,amount,opened)
    shifted=prism(profile,0 if "bottom" in opened else -amount,h if "top" in opened else h+amount)
    outer,inner=(shifted,stock) if outward else (stock,shifted)
    faces={}
    for key,(a,p,n) in outer["faces"].items():
        b,q,_=inner["faces"][key]
        if key in opened:
            # Remove the inner polygon from the outer one in the same plane.
            require(a>b)
            center=[(a*x-b*y)/(a-b) for x,y in zip(p,q,strict=True)]
            faces["rim:"+key]=[a-b,center,n]
        else:
            faces["outer:"+key]=[a,p,n]
            faces["inner:"+key]=[b,q,[-x for x in n]]
    edges=[]
    for key,(p,q) in outer["edges"].items():
        u,v=inner["edges"][key]
        if set(key)<=opened:
            # Two neighbouring openings only retain the end segments of
            # their common line. There is no material across the centre.
            edges.extend(edge(a,b) for a,b in [(p,u),(v,q)] if dist(a,b)>1e-7)
        else:
            edges.extend([edge(p,q),edge(u,v)])
    return solid(outer["volume"]-inner["volume"],faces,edges)


def rounded(x):
    if isinstance(x,float):
        return round(x,12) or 0.0
    if isinstance(x,list):
        return [rounded(v) for v in x]
    if isinstance(x,dict):
        return {k:rounded(v) for k,v in x.items()}
    return x


def oracle(case):
    doc,op=case["source"],case["operation"]
    points,h=doc["profile"],doc["height"]
    stock=prism(points,0,h)
    answer=dict(source=solid(stock["volume"],stock["faces"],
                             [edge(p,q) for p,q in stock["edges"].values()]),
                absolute_tolerance=TOLERANCE)
    try:
        require(op["owner"]=="opus.occt" and op["kind"]=="opus.shell")
        require(op["version"]==1 and op["parent"]==doc["id"] and op.get("ports",PORTS)==PORTS)
        args=op["parameters"]
        require(set(args)=={"thickness","outward","openings"})
        t,d,labels=args["thickness"],args["outward"],args["openings"]
        require(type(t) in (float,int) and t>0 and d in (0,1))
        require(all(isinstance(k,str) and k in stock["faces"] for k in labels))
        require(0<len(labels)<len(stock["faces"]) and len(set(labels))==len(labels))
        result=shell(stock,points,h,t,d,set(labels))
    except Refusal:
        answer.update(status="Invalid", inaccessible="Invalid")
    else:
        answer.update(status="Shape",body=result)
    return rounded(answer)


def fixtures(write=False):
    cases = sorted((FOLDER/"cases").glob("*.json"))
    if not cases:
        raise ValueError("No cases")
    if write:
        (FOLDER/"expected").mkdir(exist_ok=True)
    for path in cases:
        expected = FOLDER/"expected"/path.name
        values = oracle(json.loads(path.read_bytes()))
        if write:
            with expected.open("x", encoding="utf-8", newline="\n") as out:
                out.write(json.dumps(values, indent=2, allow_nan=False)+"\n")
        if json.loads(expected.read_bytes()) != values:
            raise ValueError(f"{path.name}: expectation differs from independent analytic oracle")
    if {p.name for p in cases} != {p.name for p in (FOLDER/"expected").glob("*.json")}:
        raise ValueError("Case and expectation sets differ")
    return cases


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--write", action="store_true", help="Only create expectations in a fresh directory")
    print("Validated", len(fixtures(cli.parse_args().write)), "analytic fixtures")
