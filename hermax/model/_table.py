"""Sparse wildcard-row preprocessing."""


def remove_subsumed_rows(rows, wildcard):
    """Remove redundant rows when the number of masks is small."""
    masks = {}
    for row in rows:
        positions = tuple(i for i, value in enumerate(row) if value is not wildcard)
        masks.setdefault(positions, []).append(row)
        if len(masks) > 16:
            return rows
    kept = set()
    projections = []
    for positions in sorted(masks, key=len):
        position_set = set(positions)
        candidates = [
            (mask, values) for mask, columns, values in projections if columns <= position_set
        ]
        current = set()
        for row in masks[positions]:
            if any(tuple(row[i] for i in mask) in values for mask, values in candidates):
                continue
            kept.add(row)
            current.add(tuple(row[i] for i in positions))
        if current:
            projections.append((positions, position_set, current))
    return [row for row in rows if row in kept]
