"""streetgraph.py - loads the street tiles written by streets_build.py and routes on them.

Python 3 + numpy. Used by the route planner server (inside Docker) and by test scripts.

A graph is built for one bounding box (the planner loads roughly the area it needs for one drive).
Arcs are directed: a two-way street has two arcs, a one-way street has one, and routing uses
(arc -> next arc) transitions, so turn restrictions and u-turn rules are exact.
"""
import os, math, glob, heapq, time
import numpy as np

TILE = 0.1
F_ROUNDABOUT, F_TUNNEL, F_BRIDGE, F_LINK, F_SIG_U, F_SIG_V, F_STOP_U, F_STOP_V = 1, 2, 4, 8, 16, 32, 64, 128
CLASS_NAMES = ["motorway", "trunk", "primary", "secondary", "tertiary", "unclassified", "residential",
               "living_street", "service", "road"]
# classes used only to get somewhere (no wardriving value): motorway, trunk, primary and ramps
CONNECTOR_CLASSES = {0, 1, 2}

SIGNAL_S = 22.0          # seconds lost at a traffic signal
STOP_S = 6.0
LEFT_S = 9.0             # extra seconds for a left turn across traffic
RIGHT_S = 3.0
UTURN_S = 45.0
INTERSECTION_S = 2.0


def tiles_in_bbox(root, bbox):
    """Files for every 0.1 degree tile in (south, west, north, east), across all state folders."""
    s, w, n, e = bbox
    out = []
    states = [d for d in glob.glob(os.path.join(root, "*")) if os.path.isdir(d) and not os.path.basename(d).startswith("_")]
    for ti in range(int(math.floor(s / TILE)), int(math.floor(n / TILE)) + 1):
        for tj in range(int(math.floor(w / TILE)), int(math.floor(e / TILE)) + 1):
            for d in states:
                p = os.path.join(d, "%d_%d.npz" % (ti, tj))
                if os.path.exists(p):
                    out.append(p)
    return out


def bearing(la1, lo1, la2, lo2):
    y = math.sin(math.radians(lo2 - lo1)) * math.cos(math.radians(la2))
    x = math.cos(math.radians(la1)) * math.sin(math.radians(la2)) - math.sin(math.radians(la1)) * math.cos(math.radians(la2)) * math.cos(math.radians(lo2 - lo1))
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def hav(la1, lo1, la2, lo2):
    p = math.pi / 180.0
    a = math.sin((la2 - la1) * p / 2) ** 2 + math.cos(la1 * p) * math.cos(la2 * p) * math.sin((lo2 - lo1) * p / 2) ** 2
    return 2 * 6371000.0 * math.asin(math.sqrt(a))


class Graph:
    def __init__(self):
        self.ready = False

    # ------------------------------------------------------------------ loading
    @classmethod
    def load(cls, root, bbox, light=False):
        files = tiles_in_bbox(root, bbox)
        if not files:
            raise RuntimeError("No street tiles for that area. Build the states you need with streets_build.py.")
        parts = [np.load(f, allow_pickle=False) for f in files]
        g = cls()
        names_all, name_off = [], 0
        cols = {k: [] for k in ("u", "v", "way", "length", "spd", "cls", "fl", "ow", "nsig", "name")}
        slat, slon, offs, base = [], [], [], 0
        rf, rv, rt, rk = [], [], [], []
        for z in parts:
            for k in cols:
                a = z[k]
                cols[k].append(a + name_off if k == "name" else a)
            names_all.extend([str(x) for x in z["names"]])
            name_off += len(z["names"])
            o = z["off"]
            offs.append(o[:-1] + base)
            base += int(o[-1])
            slat.append(z["slat"]); slon.append(z["slon"])
            rf.append(z["rfrom"]); rv.append(z["rvia"]); rt.append(z["rto"]); rk.append(z["rkind"])
        c = {k: np.concatenate(v) for k, v in cols.items()}
        off = np.concatenate(offs)
        SLAT, SLON = np.concatenate(slat), np.concatenate(slon)
        npts = np.concatenate([np.diff(z["off"]) for z in parts])
        # a road that crosses a state line is in both extracts: keep one copy
        order = np.lexsort((c["v"], c["u"], c["way"]))
        keep = np.ones(len(order), bool)
        if len(order) > 1:
            a = np.stack([c["way"][order], c["u"][order], c["v"][order]], axis=1)
            keep[1:] = np.any(a[1:] != a[:-1], axis=1)
        sel = np.sort(order[keep])
        for k in c:
            c[k] = c[k][sel]
        off, npts = off[sel], npts[sel]
        # inside the box only (tiles are bigger than the box)
        s, w, n, e = bbox
        first = SLAT[off] / 1e6, SLON[off] / 1e6
        inb = (first[0] >= s) & (first[0] <= n) & (first[1] >= w) & (first[1] <= e)
        sel2 = np.flatnonzero(inb)
        for k in c:
            c[k] = c[k][sel2]
        off, npts = off[sel2], npts[sel2]
        E = len(c["u"])
        if E == 0:
            raise RuntimeError("No roads inside that area.")
        # shapes as python lists of (lat, lon) floats, built lazily per edge
        g.names = names_all
        g.E = E
        g.u, g.v, g.way = c["u"], c["v"], c["way"]
        g.length = c["length"].astype(np.float64)
        g.spd = c["spd"].astype(np.float64)
        g.cls, g.fl, g.ow, g.nsig, g.name = c["cls"], c["fl"], c["ow"], c["nsig"], c["name"]
        g.off, g.npts, g.SLAT, g.SLON = off, npts, SLAT, SLON
        g.restr = (np.concatenate(rf), np.concatenate(rv), np.concatenate(rt), np.concatenate(rk))
        g.bbox = bbox
        if not light:             # light: edges and shapes only (used by the driven-roads catalog)
            g._build()
        return g

    def shape(self, edge):
        o, n = int(self.off[edge]), int(self.npts[edge])
        return [(float(self.SLAT[o + k]) / 1e6, float(self.SLON[o + k]) / 1e6) for k in range(n)]

    # ------------------------------------------------------------------ arcs
    def _build(self):
        E = self.E
        ids, inv = np.unique(np.concatenate([self.u, self.v]), return_inverse=True)
        self.node_id = ids
        self.nu, self.nv = inv[:E], inv[E:]
        self.NN = len(ids)
        fw = self.ow >= 0                  # u -> v allowed
        bw = self.ow <= 0                  # v -> u allowed
        e_idx = np.arange(E)
        # arc ids: 2*edge for u->v, 2*edge+1 for v->u. Arrays are indexed by arc id; unused arcs have tail=-1.
        A = 2 * E
        tail = np.full(A, -1, np.int64); head = np.full(A, -1, np.int64)
        tail[0::2] = np.where(fw, self.nu, -1); head[0::2] = np.where(fw, self.nv, -1)
        tail[1::2] = np.where(bw, self.nv, -1); head[1::2] = np.where(bw, self.nu, -1)
        self.tail, self.head, self.A = tail, head, A
        base_s = self.length / np.maximum(self.spd, 5.0) * 3.6
        sig_int = self.nsig.astype(np.float64) * SIGNAL_S
        t = np.zeros(A)
        sigU = ((self.fl & F_SIG_U) > 0).astype(np.float64)
        sigV = ((self.fl & F_SIG_V) > 0).astype(np.float64)
        stopU = ((self.fl & F_STOP_U) > 0).astype(np.float64)
        stopV = ((self.fl & F_STOP_V) > 0).astype(np.float64)
        t[0::2] = base_s + sig_int + sigV * SIGNAL_S + stopV * STOP_S + INTERSECTION_S
        t[1::2] = base_s + sig_int + sigU * SIGNAL_S + stopU * STOP_S + INTERSECTION_S
        self.time = t
        self.arc_len = np.repeat(self.length, 2)
        # out-arc lists (CSR)
        valid = np.flatnonzero(tail >= 0)
        order = valid[np.argsort(tail[valid], kind="stable")]
        self.out_arcs = order
        counts = np.bincount(tail[order], minlength=self.NN)
        self.out_ptr = np.concatenate([[0], np.cumsum(counts)])
        # bearings at both ends of every arc (direction of travel)
        self.b_out = np.zeros(A, np.float32); self.b_in = np.zeros(A, np.float32)
        o = self.off.astype(np.int64); n = self.npts.astype(np.int64)
        ok = n >= 2
        oo = np.where(ok, o, 0); nn = np.where(ok, n, 2)
        def brg_v(la1, lo1, la2, lo2):
            la1, lo1, la2, lo2 = (np.radians(x) for x in (la1, lo1, la2, lo2))
            y = np.sin(lo2 - lo1) * np.cos(la2)
            x = np.cos(la1) * np.sin(la2) - np.sin(la1) * np.cos(la2) * np.cos(lo2 - lo1)
            return (np.degrees(np.arctan2(y, x)) + 360.0) % 360.0
        L = lambda arr, i: arr[i].astype(np.float64) / 1e6
        f0 = brg_v(L(self.SLAT, oo), L(self.SLON, oo), L(self.SLAT, oo + 1), L(self.SLON, oo + 1))
        f1 = brg_v(L(self.SLAT, oo + nn - 2), L(self.SLON, oo + nn - 2), L(self.SLAT, oo + nn - 1), L(self.SLON, oo + nn - 1))
        f0 = np.where(ok, f0, 0.0); f1 = np.where(ok, f1, 0.0)
        self.b_out[0::2] = f0; self.b_in[0::2] = f1
        self.b_out[1::2] = (f1 + 180) % 360; self.b_in[1::2] = (f0 + 180) % 360
        self._restrictions()
        self._index = None
        self.ready = True

    def _restrictions(self):
        rf, rv, rt, rk = self.restr
        self.banned = set()                 # (from_arc, to_arc)
        self.only = {}                       # from_arc -> set of allowed to_arcs
        if not len(rf):
            return
        by_way = {}
        valid = np.flatnonzero(self.tail >= 0)
        wy = self.way[valid // 2]
        for a, w in zip(valid.tolist(), wy.tolist()):
            by_way.setdefault(w, []).append(a)
        nid = {int(x): i for i, x in enumerate(self.node_id)}
        for fr, via, to, kind in zip(rf.tolist(), rv.tolist(), rt.tolist(), rk.tolist()):
            vi = nid.get(via)
            if vi is None:
                continue
            fa = [a for a in by_way.get(fr, ()) if self.head[a] == vi]
            ta = [a for a in by_way.get(to, ()) if self.tail[a] == vi]
            for a in fa:
                if kind == 0:
                    for b in ta:
                        self.banned.add((a, b))
                else:
                    self.only.setdefault(a, set()).update(ta)

    # ------------------------------------------------------------------ turns
    def turn_cost(self, a, b):
        """Extra seconds for going from arc a straight into arc b, or None if it is not allowed."""
        if (a, b) in self.banned:
            return None
        ol = self.only.get(a)
        if ol is not None and b not in ol:
            return None
        diff = (float(self.b_out[b]) - float(self.b_in[a]) + 540.0) % 360.0 - 180.0     # -180..180, positive = right
        if a ^ 1 == b and (a >> 1) == (b >> 1):                                          # straight back along the same street
            return UTURN_S
        if abs(diff) > 150:
            return UTURN_S
        if diff < -35:
            return LEFT_S
        if diff > 35:
            return RIGHT_S
        return 0.0

    def next_arcs(self, a):
        h = int(self.head[a])
        lo, hi = int(self.out_ptr[h]), int(self.out_ptr[h + 1])
        outs = self.out_arcs[lo:hi]
        res = []
        for b in outs.tolist():
            tc = self.turn_cost(a, b)
            if tc is None:
                continue
            if tc >= UTURN_S and len(outs) > 1:
                continue                     # u-turns only where there is nothing else (dead end)
            res.append((b, tc))
        return res

    # ------------------------------------------------------------------ routing
    def dijkstra(self, start_arcs, targets=None, max_s=None, avoid=None, arc_cost=None):
        """Shortest paths over arcs. start_arcs: {arc: initial seconds}. Returns (dist, prev) dicts keyed by arc.
        targets: stop when one of these arcs is settled (returned arc), None for the whole reachable area.
        arc_cost(arc) -> seconds to use for the arc instead of its drive time (used by the planner to add penalties)."""
        dist, prev = {}, {}
        h = []
        for a, c in start_arcs.items():
            dist[a] = c; prev[a] = -1; heapq.heappush(h, (c, a))
        done = set()
        tg = set(targets) if targets else None
        while h:
            d, a = heapq.heappop(h)
            if a in done:
                continue
            done.add(a)
            if tg is not None and a in tg:
                return dist, prev, a
            if max_s is not None and d > max_s:
                break
            for b, tc in self.next_arcs(a):
                if b in done:
                    continue
                w = float(self.time[b]) if arc_cost is None else arc_cost(b)
                nd = d + tc + w
                if nd < dist.get(b, 1e18):
                    dist[b] = nd; prev[b] = a
                    heapq.heappush(h, (nd, b))
        return dist, prev, None

    @staticmethod
    def path_of(prev, end):
        out = []
        a = end
        while a != -1:
            out.append(a); a = prev[a]
        return out[::-1]

    # ------------------------------------------------------------------ geometry helpers
    def arc_points(self, a):
        pts = self.shape(a >> 1)
        return pts if (a & 1) == 0 else pts[::-1]

    def _make_index(self):
        cell = 0.002
        idx = {}
        for k in range(self.E):
            o, n = int(self.off[k]), int(self.npts[k])
            for q in range(n - 1):
                la = (self.SLAT[o + q] + self.SLAT[o + q + 1]) / 2e6
                lo = (self.SLON[o + q] + self.SLON[o + q + 1]) / 2e6
                idx.setdefault((int(la / cell), int(lo / cell)), []).append((k, q))
        self._index = (cell, idx)

    def snap(self, lat, lon, max_m=60.0):
        """Nearest street piece to a point. Returns (edge, t, dist_m) with t = position along the edge from u (0..1), or None."""
        if self._index is None:
            self._make_index()
        cell, idx = self._index
        ci, cj = int(lat / cell), int(lon / cell)
        r = max(1, int(math.ceil(max_m / 111000.0 / cell)) + 1)
        cy = math.cos(math.radians(lat)) * 111320.0
        best = None
        for di in range(-r, r + 1):
            for dj in range(-r, r + 1):
                for k, q in idx.get((ci + di, cj + dj), ()):
                    o = int(self.off[k])
                    ay, ax = self.SLAT[o + q] / 1e6 * 111320.0, self.SLON[o + q] / 1e6 * cy
                    by, bx = self.SLAT[o + q + 1] / 1e6 * 111320.0, self.SLON[o + q + 1] / 1e6 * cy
                    py, px = lat * 111320.0, lon * cy
                    dx, dy = bx - ax, by - ay
                    L = dx * dx + dy * dy
                    tt = 0.0 if L == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L))
                    d = math.hypot(px - ax - tt * dx, py - ay - tt * dy)
                    if best is None or d < best[2]:
                        n = int(self.npts[k])
                        # position along the edge as a fraction of its length (by shape point index, close enough for starts)
                        best = (k, (q + tt) / max(1, n - 1), d)
        if best is None or best[2] > max_m:
            return None
        return best
