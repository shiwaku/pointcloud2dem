"""GMT の三角形の外接円が処理範囲の外周に届く格子点を抽出する。"""

import numpy as np


def _touches_edge(triangles, width, height):
    # Work relative to vertex A. The input coordinates and frame are in cm.
    a, b, c = triangles.astype(np.float64).transpose(1, 2, 0)
    ux, uy = b - a
    vx, vy = c - a
    d = 2 * (ux * vy - uy * vx)
    if np.any(d == 0):
        raise ValueError("GMT の三角形に面積が 0 のものがあります。")
    u2 = ux * ux + uy * uy
    v2 = vx * vx + vy * vy
    dx = (u2 * vy - v2 * uy) / d
    dy = (v2 * ux - u2 * vx) / d
    cx, cy = a[0] + dx, a[1] + dy
    radius = np.hypot(dx, dy)
    distance = np.minimum(np.minimum(cx, width - cx), np.minimum(cy, height - cy))
    return distance <= radius + 1e-6


def _mark_nodes(nodes, triangle, step):
    # Integer cross products include nodes on shared edges, in either winding.
    (ax, ay), (bx, by), (cx, cy) = triangle
    x0 = (min(ax, bx, cx) + step - 1) // step
    y0 = (min(ay, by, cy) + step - 1) // step
    x1 = max(ax, bx, cx) // step + 1
    y1 = max(ay, by, cy) // step + 1
    if x1 <= x0 or y1 <= y0:
        return
    x = step * np.arange(x0, x1, dtype=np.int64)[None, :]
    y = step * np.arange(y0, y1, dtype=np.int64)[:, None]
    sign = np.sign((bx - ax) * (cy - ay) - (by - ay) * (cx - ax))
    window = nodes[y0:y1, x0:x1]
    inside = np.ones(window.shape, dtype=bool)
    for i in range(3):
        u, v = triangle[i - 1]
        p, q = triangle[i]
        inside &= sign * ((p - u) * (y - v) - (q - v) * (x - u)) >= 0
    window |= inside


def edge_nodes(indices, xy_cm, width, height, step_cm):
    """Read GMT -N -bo3I triples and mark nodes, starting at the southwest corner.

    xy_cm follows GMT file order, with the southwest corner as the origin.
    Width and height count cells, so each axis has one additional node.
    """
    extent = np.array([width, height]) * step_cm
    if np.any(xy_cm < 0) or np.any(xy_cm > extent):
        raise ValueError("処理範囲外の地盤点があります。")
    nodes = np.zeros((height + 1, width + 1), dtype=bool)
    size = indices.stat().st_size
    if not size or size % (3 * np.dtype(np.uint32).itemsize):
        raise ValueError("GMT の三角形の出力が空か、不完全です。")
    with indices.open("rb") as stream:
        while (ids := np.fromfile(stream, dtype=np.uint32, count=3 * 300_000)).size:
            if ids.max() >= len(xy_cm):
                raise ValueError("GMT の頂点番号が地盤点数の範囲を超えています。")
            triangles = xy_cm[ids.reshape(-1, 3)]
            selected = _touches_edge(triangles, *extent)
            for triangle in triangles[selected].astype(np.int64):
                _mark_nodes(nodes, triangle, step_cm)
    return nodes


def edge_cells(nodes, pad, valid):
    """Follow the four nodes used by GDAL's half-cell bilinear shift, north up."""
    padded = np.pad(nodes[::-1], pad)
    edge = padded[:-1, :-1] | padded[1:, :-1] | padded[:-1, 1:] | padded[1:, 1:]
    if edge.shape != valid.shape:
        raise ValueError("GMT の格子点と DEM の大きさが一致しません。")
    result = edge.astype("uint8")
    result[~valid] = 255
    return result
