"""Circle pattern observations on the same perforated plates as the linear probe."""
from math import cos, sin, hypot, radians

BINDING = dict(owner="opus.occt", name="opus.circular-pattern", version=1)


def circle_cases(request):
    for i, case in enumerate(request["cases"]):
        part = case["part"]
        spec = part["features"][-1]
        args = dict(spec["values"])
        # Keep the source away from the axis. Include offset, reversed and skew axes.
        direction = [(0, 0, 1), (0, 0, -2), (1, 0, 0), (0, 1, 0),
                     (3, 1, 2), (-2, 3, 1), (4, -1, 0), (1, 2, -3)][i]
        degrees = [90, 90, 90, -90, 78, -88, 82, 83][i]
        spec.update(id="circle", kind=BINDING["name"], values=[
            ["x", -63-i], ["y", -36], ["z", -18], *map(list,zip(("dx","dy","dz"),direction)),
            ["angle","angle"], ["count",args["count"]]])
        part["parameters"][0] = ["angle", f"{degrees} deg"]
        case["edits"][0] = ["angle", f"{degrees-9} deg"]
    return request


def rotate_targets(base, part, parameters, row, count):
    """Rotate centroids and normals using a unit quaternion independent of OCCT."""
    origin = [row[k] for k in ("x", "y", "z")]
    direction = [row[k] for k in ("dx", "dy", "dz")]
    axis = [a/hypot(*direction) for a in direction]
    step = radians(float(parameters[row["angle"]].removesuffix(" deg")))
    def apply(i, p):
        angle = step*i/2
        w = cos(angle)
        a,b,c = (sin(angle)*u for u in axis)
        x,y,z = [v-o for v,o in zip(p, origin, strict=True)]
        u,v,t = 2*(b*z-c*y),2*(c*x-a*z),2*(a*y-b*x)
        return [p[0]+w*u+b*t-c*v, p[1]+w*v+c*u-a*t, p[2]+w*t+a*v-b*u]
    def anchors(row):
        return [row[:2]+apply(i,row[2:]) for i in range(count)]
    # The existing XY measurement exposes vertical cylinders only. Other
    # directions are checked by the full OPW2 oracle and the anchor witnesses.
    hole = dict(part["features"][1]["values"])
    holes = []
    for i in range(count):
        normal_z = 1 - 2*sin(step*i/2)**2*(axis[0]**2+axis[1]**2)
        if abs(normal_z) >= 1-1e-12:
            xy = apply(i, [hole["x"],hole["y"],0.])[:2]
            holes.append(xy+[parameters["diameter"]/2])
    return {key:anchors(values) for key, values in base.items()}, sorted(holes)
