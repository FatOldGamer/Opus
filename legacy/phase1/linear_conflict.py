"""Certify an inclusion-minimal conflict among exact linear difference constraints."""

from fractions import Fraction


_GROUND = -1


def _difference_edges(equations, tolerance):
    allowance = Fraction(tolerance)
    for equation in equations:
        if equation.relation[0] != 'linear':
            continue
        terms = equation.relation[1]
        if not terms:
            source = target = _GROUND
        elif len(terms) == 1 and terms[0][1] == 1:
            source, target = _GROUND, terms[0][0]
        elif len(terms) == 2 and (terms[0][1], terms[1][1]) == (1, -1):
            source, target = terms[1][0], terms[0][0]
        else:
            continue
        value = Fraction(equation.target)
        yield source, target, value + allowance, equation.constraint_id
        yield target, source, -value + allowance, equation.constraint_id


def _negative_cycle(edges):
    vertices = {vertex for edge in edges for vertex in edge[:2]}
    if not vertices:
        return frozenset()
    distances = dict.fromkeys(vertices, Fraction())
    incoming = {}
    last = None
    # A virtual source reaches every variable. Continued strict improvement
    # on the nth pass certifies an infeasible cycle of upper bounds.
    for _ in vertices:
        last = None
        for edge in edges:
            start, end, allowance, _ = edge
            proposed = distances[start] + allowance
            if proposed < distances[end]:
                distances[end] = proposed
                incoming[end] = edge
                last = end
        if last is None:
            return frozenset()
    current = last
    for _ in vertices:
        current = incoming[current][0]
    loop_start = current
    labels = set()
    total = Fraction()
    while True:
        current, _, allowance, label = incoming[current]
        total += allowance
        labels.add(label)
        if current == loop_start:
            break
    if total >= 0:
        raise ArithmeticError('A negative cycle certificate must have negative weight')
    return frozenset(labels)


def find_linear_conflict(equations, tolerance):
    """Return one incompatible set whose every single-label removal is feasible.

    Counts and removal are per user constraint, even if it supplies two scalar
    equations. The bounds are exact for the stored numeric targets and tolerance.
    A local nonlinear residual alone never supplies a certificate.
    """
    edges = tuple(_difference_edges(equations, tolerance))
    labels = _negative_cycle(edges)
    for label in sorted(labels):
        without = labels - {label}
        cycle = _negative_cycle(tuple(edge for edge in edges if edge[3] in without))
        if cycle:
            labels = cycle
    return tuple(sorted(labels))
