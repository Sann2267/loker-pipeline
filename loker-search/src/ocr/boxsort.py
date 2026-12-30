"""Reading order for RapidOCR's detected text boxes.

RapidOCR's own ``sorted_boxes()`` only compares each box to its immediate
neighbour (top-to-bottom, then left-to-right within a 10px band) — it has no
notion of a column. On a two-column flyer that zippers the columns together
line by line:

    KUALIFIKASI          SYARAT BERKAS LAMARAN
    Pria/Wanita ...   →  Surat lamaran (Cv)
    Domisili Kota ...     Foto KTP

so the parser sees ``KUALIFIKASI / SYARAT BERKAS LAMARAN / Pria/Wanita.. /
Surat lamaran..`` — two requirement lists interleaved into one.

This module clusters boxes into rows by vertical overlap, looks for a
horizontal gap that recurs across multiple rows at roughly the same x — that
recurrence is what separates a real column boundary from an incidental gap in
one line (``Nama:     Budi``) — and if one is found, reads the whole image
column-by-column instead of row-by-row. A single-column flyer has no such
recurring gap, so it falls through to plain top-to-bottom, left-to-right order,
identical in effect to what RapidOCR did before.
"""

from __future__ import annotations

from typing import NamedTuple, Sequence

#: A box's own height, scaled by this, is the vertical-overlap tolerance used
#: to decide two boxes are "the same row". Flyer text varies in size across
#: sections, so the tolerance scales with each box rather than being a fixed
#: pixel count.
ROW_OVERLAP_FRACTION = 0.5

#: A horizontal gap between two boxes in the same row wider than this, times
#: the row's median box height, is a candidate column break rather than normal
#: word spacing within one column of running text.
COLUMN_GAP_HEIGHT_RATIO = 1.8

#: How many rows must show a gap at roughly the same x before it counts as a
#: real column boundary rather than one line's incidental wide gap.
MIN_ROWS_FOR_COLUMN_SPLIT = 2

#: Two candidate gap positions are "the same boundary" when within this
#: fraction of the image width of each other.
BOUNDARY_CLUSTER_FRACTION = 0.15


class _Box(NamedTuple):
    index: int
    left: float
    right: float
    top: float
    bottom: float
    height: float
    center_x: float


def _measure(boxes: Sequence[Sequence[Sequence[float]]]) -> list[_Box]:
    out = []
    for i, box in enumerate(boxes):
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        left, right = min(xs), max(xs)
        top, bottom = min(ys), max(ys)
        out.append(_Box(i, left, right, top, bottom, max(bottom - top, 1.0),
                         (left + right) / 2))
    return out


def _cluster_rows(items: list[_Box]) -> list[list[_Box]]:
    """Group boxes into rows by vertical overlap, each row sorted left-to-right."""
    rows: list[list[_Box]] = []
    for box in sorted(items, key=lambda b: b.top):
        for row in rows:
            r_top = min(b.top for b in row)
            r_bottom = max(b.bottom for b in row)
            r_height = max(b.height for b in row)
            overlap = min(box.bottom, r_bottom) - max(box.top, r_top)
            if overlap > ROW_OVERLAP_FRACTION * min(box.height, r_height):
                row.append(box)
                break
        else:
            rows.append([box])
    for row in rows:
        row.sort(key=lambda b: b.left)
    rows.sort(key=lambda row: min(b.top for b in row))
    return rows


def _row_gap_positions(rows: list[list[_Box]]) -> list[float]:
    """The x-midpoint of every gap wide enough to be a candidate column break."""
    positions = []
    for row in rows:
        if len(row) < 2:
            continue
        heights = sorted(b.height for b in row)
        median_height = heights[len(heights) // 2]
        threshold = COLUMN_GAP_HEIGHT_RATIO * median_height
        for prev, cur in zip(row, row[1:]):
            gap = cur.left - prev.right
            if gap > threshold:
                positions.append((prev.right + cur.left) / 2)
    return positions


def _find_column_boundary(rows: list[list[_Box]], image_width: float) -> float | None:
    positions = _row_gap_positions(rows)
    if len(positions) < MIN_ROWS_FOR_COLUMN_SPLIT:
        return None

    tolerance = max(image_width * BOUNDARY_CLUSTER_FRACTION, 1.0)
    positions.sort()
    best_cluster: list[float] = []
    cluster: list[float] = [positions[0]]
    for x in positions[1:]:
        if x - cluster[-1] <= tolerance:
            cluster.append(x)
        else:
            if len(cluster) > len(best_cluster):
                best_cluster = cluster
            cluster = [x]
    if len(cluster) > len(best_cluster):
        best_cluster = cluster

    if len(best_cluster) < MIN_ROWS_FOR_COLUMN_SPLIT:
        return None
    return sum(best_cluster) / len(best_cluster)


def reading_order(boxes: Sequence[Sequence[Sequence[float]]]) -> list[int]:
    """Indices into ``boxes``, in column-aware reading order.

    A column split only fires when the same gap position recurs across
    :data:`MIN_ROWS_FOR_COLUMN_SPLIT` or more rows — a single-column flyer, or
    one wide gap on one line, is left in plain top-to-bottom order.
    """
    if len(boxes) < 2:
        return list(range(len(boxes)))

    measured = _measure(boxes)
    rows = _cluster_rows(measured)
    image_width = max(b.right for b in measured)

    boundary = _find_column_boundary(rows, image_width)
    if boundary is None:
        return [b.index for row in rows for b in row]

    left_col = sorted((b for row in rows for b in row if b.center_x < boundary),
                       key=lambda b: (b.top, b.left))
    right_col = sorted((b for row in rows for b in row if b.center_x >= boundary),
                        key=lambda b: (b.top, b.left))

    # A lopsided split (nearly everything on one side) is not really two
    # columns — fall back rather than risk scrambling a single-column flyer
    # that happened to have one matching pair of wide gaps.
    if min(len(left_col), len(right_col)) < MIN_ROWS_FOR_COLUMN_SPLIT:
        return [b.index for row in rows for b in row]

    return [b.index for b in left_col] + [b.index for b in right_col]
