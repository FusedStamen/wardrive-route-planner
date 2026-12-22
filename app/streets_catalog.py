#!/usr/bin/env python3
"""streets_catalog.py - builds the driven-roads catalog for the route planner from your GPS history.

Runs on the Pi HOST (venv with numpy + scipy). It only READS the explored map's GPS cache; nothing in
~/explored is changed. For every street it records the last time you drove it and on how many separate
drives (files) it was covered. Streets are keyed by OSM ids (way:startnode:endnode), so the catalog stays
valid when the street tiles are rebuilt.

Usage:
  python streets_catalog.py --streets ~/streets --cache ~/explored/data/gps_cache
  python streets_catalog.py --streets ~/streets --cache ... --rebuild      (start over)
  python streets_catalog.py --streets ~/streets --report                   (print what is in the catalog)

Output: <streets>/driven.npz and <streets>/driven_meta.json (which cache files are already included).
Run it again after new drives are processed by explored; only new files are added.
"""
import os, sys, glob, json, time, argparse, math
import numpy as np
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import streetgraph as G

ORD_1970 = 719163 * 86400.0
SNAP_M = 30.0            # a GPS point counts as on a street if it is within this many metres
GAP_SNAP_M = 20.0        # stricter for points filled in between two far apart fixes
TILE = 0.1


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def to_unix(t):
    t = np.asarray(t, dtype=np.float64)
    return np.where(t >= 1e10, t - ORD_1970, t)


def load_catalog(root):
    p = os.path.join(root, "driven.npz")
    d = {}
    if os.path.exists(p):
        z = np.load(p)
        for w, u, v, last, first, n in zip(z["way"].tolist(), z["u"].tolist(), z["v"].tolist(),
                                           z["last"].tolist(), z["first"].tolist(), z["passes"].tolist()):
            d[(w, u, v)] = [last, first, n]
    return d


def save_catalog(root, d):
    keys = list(d.keys())
    arr = lambda i, dt: np.array([d[k][i] for k in keys], dtype=dt)
    tmp = os.path.join(root, "driven.tmp.npz")
    np.savez_compressed(tmp, way=np.array([k[0] for k in keys], dtype=np.int64),
                        u=np.array([k[1] for k in keys], dtype=np.int64), v=np.array([k[2] for k in keys], dtype=np.int64),
                        last=arr(0, np.float64), first=arr(1, np.float64), passes=arr(2, np.int32))
    os.replace(tmp, os.path.join(root, "driven.npz"))


def edge_samples(g, step_m=10.0):
    """Points along every edge: (lat, lon, edge index, metres from the edge start) arrays."""
    la, lo, ed, pos = [], [], [], []
    for k in range(g.E):
        o, n = int(g.off[k]), int(g.npts[k])
        a = g.SLAT[o:o + n] / 1e6; b = g.SLON[o:o + n] / 1e6
        off_m = 0.0
        for q in range(n - 1):
            m = G.hav(a[q], b[q], a[q + 1], b[q + 1])
            c = max(1, int(math.ceil(m / step_m)))
            t = np.arange(c + 1) / c
            la.append(a[q] + (a[q + 1] - a[q]) * t); lo.append(b[q] + (b[q + 1] - b[q]) * t)
            ed.append(np.full(c + 1, k, dtype=np.int64))
            pos.append(np.arange(c + 1) * (m / c) + off_m)
            off_m += m
    return np.concatenate(la), np.concatenate(lo), np.concatenate(ed), np.concatenate(pos)


def fill_gaps(t0, t1, lat, lon):
    """Extra points between consecutive fixes that are far apart but close in time (sparse logging)."""
    if len(lat) < 2:
        return np.zeros(0), np.zeros(0), np.zeros(0)
    cy = math.cos(math.radians(float(np.median(lat)))) * 111320.0
    dy = np.diff(lat) * 111320.0; dx = np.diff(lon) * cy
    d = np.hypot(dx, dy); dt = t0[1:] - t1[:-1]
    ok = (d > 60) & (d < 1000) & (dt >= 0) & (dt <= 180) & (d / np.maximum(dt, 1) < 45)
    idx = np.flatnonzero(ok)
    la, lo, tt = [], [], []
    for i in idx:
        c = int(d[i] // 20)
        f = (np.arange(1, c) / c)
        la.append(lat[i] + (lat[i + 1] - lat[i]) * f); lo.append(lon[i] + (lon[i + 1] - lon[i]) * f)
        tt.append(t1[i] + (t0[i + 1] - t1[i]) * f)
    if not la:
        return np.zeros(0), np.zeros(0), np.zeros(0)
    return np.concatenate(la), np.concatenate(lo), np.concatenate(tt)


def main():
    from scipy.spatial import cKDTree
    ap = argparse.ArgumentParser()
    ap.add_argument("--streets", required=True)
    ap.add_argument("--cache", default="~/explored/data/gps_cache")
    ap.add_argument("--rebuild", action="store_true")
    ap.add_argument("--report", action="store_true")
    a = ap.parse_args()
    root = os.path.expanduser(a.streets)
    cache = os.path.expanduser(a.cache)
    if a.report:
        d = load_catalog(root)
        if not d:
            log("catalog is empty"); return
        last = np.array([v[0] for v in d.values()]); n = np.array([v[2] for v in d.values()])
        log("%d streets in the catalog; %d driven more than once" % (len(d), int((n > 1).sum())))
        known = last[last > 0]
        if len(known):
            log("last driven: oldest %s, newest %s" % (time.strftime("%Y-%m-%d", time.gmtime(known.min())),
                                                     time.strftime("%Y-%m-%d", time.gmtime(known.max()))))
        return
    meta_p = os.path.join(root, "driven_meta.json")
    meta = {} if a.rebuild or not os.path.exists(meta_p) else json.load(open(meta_p))
    cat = {} if a.rebuild else load_catalog(root)
    files = sorted(glob.glob(os.path.join(cache, "*.npz")))
    todo = [f for f in files if "%s|%d" % (os.path.basename(f), os.path.getsize(f)) not in meta]
    log("%d cache files, %d new" % (len(files), len(todo)))
    if not todo:
        return
    # read all new files: per point file id, first time, last time, lat, lon
    F, T0, T1, LA, LO = [], [], [], [], []
    for fi, f in enumerate(todo):
        try:
            z = np.load(f)
            tf, tl, la, lo = to_unix(z["tf"]), to_unix(z["tl"]), z["lat"].astype(np.float64), z["lon"].astype(np.float64)
        except Exception as ex:
            log("skipped %s: %s" % (os.path.basename(f), str(ex)[:80])); continue
        ok = np.isfinite(la) & np.isfinite(lo)
        tl = np.where(np.isfinite(tl), tl, tf)
        F.append(np.full(int(ok.sum()), fi, dtype=np.int32)); T0.append(tf[ok]); T1.append(tl[ok]); LA.append(la[ok]); LO.append(lo[ok])
    F, T0, T1, LA, LO = (np.concatenate(x) for x in (F, T0, T1, LA, LO))
    log("%d GPS points in the new files" % len(F))
    # fill gaps within each file (points are in time order inside a cache file)
    xF, xT, xLA, xLO = [], [], [], []
    for fi in np.unique(F):
        m = F == fi
        t0, t1, la, lo = T0[m], T1[m], LA[m], LO[m]
        o = np.argsort(np.where(np.isfinite(t0), t0, 0), kind="stable")
        gl, go, gt = fill_gaps(t0[o], t1[o], la[o], lo[o])
        if len(gl):
            xF.append(np.full(len(gl), fi, dtype=np.int32)); xT.append(gt); xLA.append(gl); xLO.append(go)
    gapF = np.concatenate(xF) if xF else np.zeros(0, np.int32)
    gapT = np.concatenate(xT) if xT else np.zeros(0)
    gapLA = np.concatenate(xLA) if xLA else np.zeros(0); gapLO = np.concatenate(xLO) if xLO else np.zeros(0)
    # group by 0.1 degree tile, process each tile that has street data
    ti = np.floor(LA / TILE).astype(np.int64); tj = np.floor(LO / TILE).astype(np.int64)
    gti = np.floor(gapLA / TILE).astype(np.int64); gtj = np.floor(gapLO / TILE).astype(np.int64)
    key = ti * 100000 + tj + 50000; gkey = gti * 100000 + gtj + 50000
    added = 0
    for kk in np.unique(key):
        mi = int(kk // 100000); mj = int(kk % 100000) - 50000
        bbox = (mi * TILE - 0.003, mj * TILE - 0.003, (mi + 1) * TILE + 0.003, (mj + 1) * TILE + 0.003)
        try:
            g = G.Graph.load(root, bbox, light=True)
        except Exception:
            continue                                         # no street data for this tile (not built yet)
        s_la, s_lo, s_ed, s_pos = edge_samples(g)
        cy = math.cos(math.radians(mi * TILE + TILE / 2)) * 111320.0
        tree = cKDTree(np.column_stack([s_la * 111320.0, s_lo * cy]))
        sel = key == kk; gsel = gkey == kk
        qla = np.concatenate([LA[sel], gapLA[gsel]]); qlo = np.concatenate([LO[sel], gapLO[gsel]])
        qf = np.concatenate([F[sel], gapF[gsel]]); qt = np.concatenate([T1[sel], gapT[gsel]])
        lim = np.concatenate([np.full(int(sel.sum()), SNAP_M), np.full(int(gsel.sum()), GAP_SNAP_M)])
        dd, ii = tree.query(np.column_stack([qla * 111320.0, qlo * cy]))
        good = dd <= lim
        eid = s_ed[ii[good]]; fid = qf[good]; tt = qt[good]; ep = s_pos[ii[good]]
        if not len(eid):
            continue
        pair = fid.astype(np.int64) * (g.E + 1) + eid           # one pass per (file, edge)
        up, first_idx = np.unique(pair, return_index=True)
        # newest and oldest time per (file, edge)
        order = np.argsort(pair, kind="stable")
        ps, ts, pp = pair[order], np.where(np.isfinite(tt[order]), tt[order], 0.0), ep[order]
        starts = np.concatenate([[0], np.flatnonzero(np.diff(ps)) + 1])
        tmax = np.maximum.reduceat(ts, starts); tmin = np.minimum.reduceat(ts, starts)
        span = np.maximum.reduceat(pp, starts) - np.minimum.reduceat(pp, starts)
        e_of = ps[starts] % (g.E + 1)
        # a street only counts as driven when the track follows a real stretch of it, not just touching its end
        need = np.minimum(35.0, 0.5 * g.length[e_of])
        keep = span >= need
        e_of, tmax, tmin = e_of[keep], tmax[keep], tmin[keep]
        for e, hi, lo_ in zip(e_of.tolist(), tmax.tolist(), tmin.tolist()):
            k = (int(g.way[e]), int(g.u[e]), int(g.v[e]))
            r = cat.get(k)
            if r is None:
                cat[k] = [hi, lo_ if lo_ > 0 else hi, 1]
            else:
                r[0] = max(r[0], hi); r[1] = min(r[1], lo_) if lo_ > 0 else r[1]; r[2] += 1
            added += 1
    save_catalog(root, cat)
    for f in todo:
        meta["%s|%d" % (os.path.basename(f), os.path.getsize(f))] = 1
    json.dump(meta, open(meta_p, "w"))
    log("catalog now has %d streets (%d street passes added from %d files)" % (len(cat), added, len(todo)))


if __name__ == "__main__":
    main()
