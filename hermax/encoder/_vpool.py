"""Reserve input IDs and remap native encoder auxiliaries in an IDPool."""


def update_vids(cnf, top, vpool):
    """Update the pool and avoid occupied ranges when remapping auxiliaries.

    ``top`` is the maximum original variable ID used as native encoder input,
    including conditionals. Every variable above it is an auxiliary variable.
    """
    occupied = vpool._occupied
    last = max(vpool.top, top)
    if last == top and not (occupied and occupied[0][0] <= max(top, cnf.nv)):
        vpool.top = max(top, cnf.nv)
        return

    # Scan reservations once. Calling IDPool._next() for every gap would
    # repeatedly shift the remaining list when it pops the first interval.
    used = 0
    while used < len(occupied) and occupied[used][0] <= last:
        last = max(last, occupied[used][1])
        used += 1

    segments = []
    var = top + 1
    while var <= cnf.nv:
        while used < len(occupied) and occupied[used][0] <= last + 1:
            last = max(last, occupied[used][1])
            used += 1
        count = cnf.nv - var + 1
        if used < len(occupied):
            count = min(count, occupied[used][0] - last - 1)
        if last + 1 != var:
            segments.append((var, last + 1 - var))
        last += count
        var += count

    if segments:
        cnf.clauses = cnf.clauses.remap(segments)
    del occupied[:used]
    cnf.nv = vpool.top = last
