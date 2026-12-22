"""streetsapi.py - street planner endpoints for the route planner server.

Imported by server.py inside a try/except: if numpy or the street data is missing, the street planner is
simply off and the original planner is unaffected. Reads (never writes) /streets (tiles + driven.npz).
"""
import os, json, time, math, threading, collections
import numpy as np
import streetgraph as G
import streetplan as P
import streetvalue as V
from streets_catalog import load_catalog

ROOT = os.environ.get("STREETS_DIR", "/streets")
_lock = threading.Lock()
_graphs = collections.OrderedDict()          # bbox key -> graph
_cat = {"mtime": None, "d": {}}
_heat_cache = {"mt": None, "d": {}}
_dens_cache = {"mt": None, "d": {}}


def available():
    return os.path.isdir(ROOT)


def status():
    out = {"ok": available(), "root": ROOT, "states": [], "driven_streets": 0, "driven_updated": None}
    if not out["ok"]:
        return out
    for d in sorted(os.listdir(ROOT)):
        p = os.path.join(ROOT, d)
        if os.path.isdir(p) and not d.startswith("_"):
            out["states"].append({"name": d, "tiles": len([f for f in os.listdir(p) if f.endswith(".npz")])})
    cat = _catalog()
    out["driven_streets"] = len(cat)
    p = os.path.join(ROOT, "driven.npz")
    if os.path.exists(p):
        out["driven_updated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(os.path.getmtime(p)))
    return out


def _catalog():
    p = os.path.join(ROOT, "driven.npz")
    mt = os.path.getmtime(p) if os.path.exists(p) else None
    if _cat["mtime"] != mt:
        _cat.update(mtime=mt, d=load_catalog(ROOT) if mt else {})
    return _cat["d"]


def _graph(bbox):
    key = tuple(round(x, 2) for x in bbox)
    with _lock:
        g = _graphs.get(key)
        if g is not None:
            _graphs.move_to_end(key)
            return g
    g = G.Graph.load(ROOT, bbox)
    with _lock:
        _graphs[key] = g
        while len(_graphs) > 3:
            _graphs.popitem(last=False)
    return g


def _bbox(lat, lon, km):
    dl = km / 111.0
    return (lat - dl, lon - dl / max(0.2, math.cos(math.radians(lat))), lat + dl, lon + dl / max(0.2, math.cos(math.radians(lat))))


def plan(req, ctx):
    """ctx: dict with get_state(), heat_rows(), density_rows(), FLIPS."""
    if not available():
        raise RuntimeError("Street data is not installed on the Pi yet (the /streets folder is missing).")
    st = req["start"]
    lat, lon = float(st["lat"]), float(st["lon"])
    opts = req.get("opts") or {}
    budget = float(opts.get("budget_min", 60))
    mode = opts.get("end_mode", "round")
    # reach: a drive of this length covers at most about budget_min * 1.1 km each way; stay inside the data
    km = max(8.0, min(35.0, budget * 0.4 + 6.0))
    bb = _bbox(lat, lon, km)
    if mode == "point" and req.get("end"):
        e = req["end"]
        bb = (min(bb[0], e["lat"] - 0.05), min(bb[1], e["lon"] - 0.06), max(bb[2], e["lat"] + 0.05), max(bb[3], e["lon"] + 0.06))
    g = _graph(bb)
    stt = ctx["get_state"]()
    heat = {(r[0], r[1]): r for r in ctx["heat_rows"]()[1]}
    dens = {(r[0], r[1]): r[2] for r in ctx["density_rows"]()[1]}
    cells = V.cell_values(bb, stt["cells"], ctx["flips"], heat, dens, req.get("w"), req.get("a"), bool(req.get("new_only")), strength=P.Options(req.get("opts")).strength)
    cat = _catalog()
    # visited keys from this session (way:u:v) -> edge indexes
    visited = []
    vk = req.get("visited_keys") or []
    if vk:
        idx = {(int(g.way[k]), int(g.u[k]), int(g.v[k])): k for k in range(g.E)}
        for w, u, v in vk:
            k = idx.get((int(w), int(u), int(v)))
            if k is not None:
                visited.append(k)
    r2 = dict(req); r2["visited_edges"] = visited
    res = P.plan_cand(g, {k: (v[0], v[1], v[2], v[3]) for k, v in cells.items()}, cat, r2)
    steps = P.instructions(g, res.arcs)
    keys = [[int(g.way[a >> 1]), int(g.u[a >> 1]), int(g.v[a >> 1])] for a in res.arcs]
    # which arc each polyline point belongs to, so the page can follow progress along the route
    arc_pts, pt_arc = [], []
    for n, a in enumerate(res.arcs):
        p = g.arc_points(a)
        if arc_pts:
            p = p[1:]
        arc_pts.extend(p); pt_arc.extend([n] * len(p))
    stats = {k: (float(v) if isinstance(v, (np.floating, np.integer)) else v) for k, v in res.stats.items()}
    # presence estimate: every 0.02 degree cell the route touches counts once; chance = the engine's own new-cell chance
    crossed = set((int(math.floor(p[0] / 0.02)), int(math.floor(p[1] / 0.02))) for p in arc_pts)
    exp_new = 0.0; likely = 0; unseen = 0
    for k2 in crossed:
        c2 = cells.get(k2)
        if c2 is not None:
            exp_new += c2[3]
            likely += 1 if c2[3] >= 0.5 else 0
        if k2 not in stt["cells"]:
            unseen += 1
    ble_f = float((req.get("a") or {}).get("ble", V.DEFAULT_A["ble"]))
    stats.update(est_new_cells=round(exp_new, 1), likely_new_cells=likely, unseen_cells=unseen,
                 cells_crossed=len(crossed), est_new_ble=int(round(float(stats.get("est_new_wifi", 0)) * ble_f)))
    return {"points": [[round(a, 6), round(b, 6)] for a, b in arc_pts], "point_arc": pt_arc, "keys": keys,
            "steps": steps, "stats": stats, "start": [lat, lon],
            "drivenCoverage": {"catalog_streets": len(cat)}}


_drv_cache = {}


def driven_cells(bbox, cooldown_days):
    """Per 0.02 degree cell: [i, j, share of road km driven within the cooldown, share driven at any time, road km].
    Only roads that carry value (not motorway/trunk) count. Empty when there is no catalog or no street data."""
    if not available():
        return []
    s, w, n, e = bbox
    if not (n - s < 2.0 and e - w < 2.5):
        raise RuntimeError("Area too large")
    cat = _catalog()
    if not cat:
        return []
    key = (round(s, 2), round(w, 2), round(n, 2), round(e, 2), float(cooldown_days), _cat["mtime"])
    if key in _drv_cache:
        return _drv_cache[key]
    try:
        g = G.Graph.load(ROOT, bbox, light=True)
    except RuntimeError:
        return []
    E = g.E
    mid = np.minimum(g.off + g.npts // 2, len(g.SLAT) - 1)
    ci = np.floor(g.SLAT[mid] / 1e6 / P.CELL).astype(np.int64)
    cj = np.floor(g.SLON[mid] / 1e6 / P.CELL).astype(np.int64)
    ok = (g.cls >= 2) & ((g.fl & G.F_LINK) == 0)
    now = time.time()
    last = np.full(E, -1.0)
    for k in np.flatnonzero(ok).tolist():
        r = cat.get((int(g.way[k]), int(g.u[k]), int(g.v[k])))
        if r is not None:
            last[k] = r[0] if r[0] > 0 else 0.0
    km = g.length / 1000.0
    anyd = ok & (last >= 0)
    rec = anyd & (last > 0) & ((now - last) < cooldown_days * 86400.0)
    cells = {}
    for k in np.flatnonzero(ok).tolist():
        c = cells.setdefault((int(ci[k]), int(cj[k])), [0.0, 0.0, 0.0])
        c[2] += float(km[k])
        if anyd[k]:
            c[1] += float(km[k])
        if rec[k]:
            c[0] += float(km[k])
    rows = [[i, j, round(c[0] / c[2], 3), round(c[1] / c[2], 3), round(c[2], 2)] for (i, j), c in cells.items() if c[2] > 0 and c[1] > 0]
    if len(_drv_cache) > 20:
        _drv_cache.clear()
    _drv_cache[key] = rows
    return rows


def gpx_of(points, name="Wardrive streets route"):
    return P.gpx(points, name)
