"""Generate C11 physical-core arm placements without fixed CPU numbers."""


def placement(domains, *, slow_cpu=None, max_scale=7):
    domains = tuple(tuple(tuple(core) for core in domain) for domain in domains)
    siblings = tuple(core for domain in domains for core in domain)
    if not domains or any(not domain for domain in domains) or any(not core for core in siblings):
        raise ValueError('Every cache domain and physical core must be described')
    by_cpu = {cpu: (index, core) for index, domain in enumerate(domains) for core in domain for cpu in core}
    if len(by_cpu) != sum(map(len, siblings)) or len(siblings) < 2:
        raise ValueError('CPUs must have one physical owner and leave a worker core')
    if slow_cpu is not None and slow_cpu not in by_cpu:
        raise ValueError('The separately tested CPU is outside the topology')

    slow = by_cpu.get(slow_cpu)
    eligible_canary = (domains[slow[0]] if slow and len(domains[slow[0]]) > 1
                       else min(domains, key=lambda group: (len(group), group)))
    canary = next((core for core in reversed(eligible_canary) if not slow or core != slow[1]), None)
    if canary is None:
        canary = next(core for core in reversed(siblings) if core != slow[1])
    workers = tuple(tuple(core[0] for core in domain if core != canary) for domain in domains)
    same_reference = tuple(tuple(cpu for cpu in group if not slow or by_cpu[cpu][1] != slow[1]) for group in workers)
    order = sorted(range(len(domains)), key=lambda index: -len(same_reference[index]))
    local = same_reference[order[0]]
    remote = same_reference[order[1]] if len(order) > 1 else ()
    preferred = tuple(cpu for index in order for cpu in same_reference[index])
    remainder = tuple(cpu for group in workers for cpu in group if cpu not in preferred)
    scale_order = preferred + remainder
    arms = {}
    unavailable = {}

    def arm(name, coupled):
        seen = set()
        rows = []
        for role, cpus in coupled:
            for cpu in cpus:
                index, core = by_cpu[cpu]
                if core == canary or core in seen:
                    raise ValueError(f'Physical core shared in {name}')
                seen.add(core)
                rows.append({'role': role, 'cpu': cpu, 'l3_domain': index, 'core_siblings': core})
        arms[name] = rows

    for cpu in scale_order:
        arm(f'solo-{cpu}', [('occt', (cpu,))])
    if slow_cpu is not None and slow_cpu not in scale_order:
        arm(f'solo-{slow_cpu}', [('occt', (slow_cpu,))])
    for width in range(1, min(len(scale_order), max_scale) + 1):
        arm(f'scale-{width}', [('occt', scale_order[:width])])
    for width in (2, 3, 4):
        left, right = (width + 1) // 2, width // 2
        if len(local) >= width and len(remote) >= right:
            arm(f'c10-{width}-same', [('occt', local[:width])])
            arm(f'c10-{width}-split', [('occt', local[:left] + remote[:right])])
        else:
            unavailable[f'c10-{width}'] = 'two eligible L3 placements are required'
    for competitor in ('memory', 'compute'):
        if len(local) >= 4 and len(remote) >= 2:
            arm(f'mixed-2-2-{competitor}-same', [('occt', local[:2]), (competitor, local[2:4])])
            arm(f'mixed-2-2-{competitor}-other', [('occt', local[:2]), (competitor, remote[:2])])
        else:
            unavailable[f'mixed-2-2-{competitor}'] = 'four local cores and two remote cores are required'
        if len(scale_order) >= 7:
            arm(f'mixed-4-3-{competitor}', [('occt', scale_order[:4]), (competitor, scale_order[4:7])])
        else:
            unavailable[f'mixed-4-3-{competitor}'] = 'seven cores after reserving the canary are required'
    if len(local) >= 4:
        arm('allocator-local-4', [('occt', local[:4])])
    if len(scale_order) >= 7:
        arm('allocator-scale-7', [('occt', scale_order[:7])])
    return {'canary_core': canary, 'canary_cpu': canary[-1], 'basis_cpu': scale_order[0],
            'slow_cpu_special_measure': slow_cpu, 'arms': arms, 'unavailable': unavailable}
