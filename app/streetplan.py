"""streetplan.py - street-level wardrive route planner.

Plans a drive over real streets (directed graph from streetgraph.py) that picks up as much value as
possible per minute inside a time budget:
  - streets you have not driven are worth the value of the cell they are in (per km of street)
  - streets driven within the cooldown are worth nothing (they are only used to get around), unless
    "allow driven roads" is on; older driven streets are worth a reduced share (repeat yield)
  - motorways and trunk roads are connectors only: they cost time but have no value
  - one-ways, rotary direction and turn restrictions are built into every move

Value comes from the page's own cell values (the same numbers the existing planner uses), so estimates are
comparable with the existing planner's tiles.
"""
import math, time, heapq
import numpy as np
import streetgraph as G

CELL = 0.02
M_PER_CELL_ROAD = 1400.0          # existing planner: about 1.4 km of road covers a cell once
# value share by road class: motorway, trunk, primary, secondary, tertiary, unclassified, residential, living_street, service, road
CLASS_WEIGHT = [0.0, 0.0, 0.5, 0.8, 1.0, 1.0, 1.0, 1.0, 0.4, 0.8]


# (strength, candidate areas, highway penalty per extra km as a share of the plain plan score)
# fields 3 and 4: extra time cost on motorway/trunk when choosing connectors (x real time), and share of the new-cell bonus a highway pays
ROADS_PRESETS = {"local": (1.0, 3, 0.06, 3.0, 0.0), "balanced": (0.5, 2, 0.03, 0.5, 0.15), "transit": (0.1, 0, 0.0, 0.0, 0.25)}


class Options:
    def __init__(self, d=None):
        d = d or {}
        self.budget_min = float(d.get("budget_min", 60))
        self.cooldown_days = float(d.get("cooldown_days", 14))
        self.allow_driven = bool(d.get("allow_driven", False))
        self.repeat_weight = float(d.get("repeat_weight", 0.7))       # worth of a driven street that is eligible again
        self.time_factor = float(d.get("time_factor", 1.15))
        self.lookahead = float(d.get("lookahead", 0.5))
        self.default_cell_value = float(d.get("default_cell_value", 0.0))
        self.end_mode = d.get("end_mode", "round")                     # round | point | open
        self.max_steps = int(d.get("max_steps", 3000))
        self.hw_pres_factor = float(d.get("hw_pres_factor", ROADS_PRESETS.get(d.get("roads"), (0, 0, 0, 0, 0.25))[4]))     # share of the new-cell bonus paid on motorway/trunk (0 = none, 1 = same as local roads)
        self.pres_scale = float(d.get("pres_scale", 1.0))              # size of the one-time bonus per new cell, in units of the presence slider
        self.nb_on = bool(d.get("nb_on", True))                       # neighborhood weighting driven by the presence slider
        roads = d.get("roads")                                         # Roads dropdown: local | balanced | transit (absent = old behaviour)
        pre = ROADS_PRESETS.get(roads, (0.0, 0, 0.0, 0.0, 0.25))
        self.strength = float(d.get("strength", pre[0]))               # 0 = engine exactly as before; 1 = full neighborhood / local-road behaviour
        self.cand_k = int(d.get("cand_k", pre[1]))                          # candidate target areas to try (0 = plain greedy plan)
        self.hw_cost = float(d.get("hw_cost", pre[3]))                  # connector routing treats motorway/trunk as (1 + hw_cost) times slower
        self.cand_split = float(d.get("cand_split", 0.5))
        self.cand_hw_pen = float(d.get("cand_hw_pen", pre[2]))           # a candidate loses this share of the plain plan's score per extra highway km              # share of the slack spent before the target area
        self.seek = bool(d.get("seek", True))                          # go to the richest area within reach before crawling
        self.seek_margin = float(d.get("seek_margin", 1.3))
        self.dead_end_m = float(d.get("dead_end_m", 250))              # dangling stubs shorter than this are worth nothing (drive-by credit only)


class Plan:
    pass


def dangling_length(g):
    """Per edge: total length (m) of the dead-end branch that hangs off it, or inf if the edge is part of the connected network.
    A leaf street is peeled away repeatedly, so a two-block stub counts as one branch. Cul-de-sac loops are not leaves."""
    d = getattr(g, "_dang", None)
    if d is not None:
        return d
    E = len(g.length)
    nu, nv = np.asarray(g.nu), np.asarray(g.nv)
    NN = int(max(nu.max(), nv.max())) + 1 if E else 0
    deg = np.bincount(nu, minlength=NN) + np.bincount(nv, minlength=NN)
    ends = np.concatenate([nu, nv]); eid = np.concatenate([np.arange(E), np.arange(E)])
    order = np.argsort(ends, kind="stable")
    inc = eid[order]; ptr = np.concatenate([[0], np.cumsum(np.bincount(ends, minlength=NN))])
    dang = np.full(E, np.inf)
    alive = np.ones(E, bool)
    acc = np.zeros(NN)
    order_e, parent_node, peeled_edge = [], [], {}
    length = np.asarray(g.length, dtype=np.float64)
    stack = [int(x) for x in np.flatnonzero(deg == 1)]
    while stack:
        x = stack.pop()
        if deg[x] != 1:
            continue
        e = -1
        for k in range(int(ptr[x]), int(ptr[x + 1])):
            c = int(inc[k])
            if alive[c]:
                e = c; break
        if e < 0:
            continue
        y = int(nv[e]) if int(nu[e]) == x else int(nu[e])
        alive[e] = False
        peeled_edge[x] = e
        dang[e] = acc[x] + length[e]
        acc[y] += dang[e]
        order_e.append((e, y))
        deg[x] = 0; deg[y] -= 1
        if deg[y] == 1:
            stack.append(y)
    # every edge of a branch gets the size of the whole branch, so a long dead-end road stays valued end to end
    root = dang.copy()
    for e, y in reversed(order_e):
        pe = peeled_edge.get(y)
        if pe is not None and pe != e:
            root[e] = root[pe]
    g._dang = root
    return root



NB_CLASS_W = {5: 0.0, 4: 0.5, 6: 1.0, 7: 1.0}      # share of a street that counts as "houses nearby": tertiary 0.5, residential, living street
NB_GRID_M = 200.0
NB_SMOOTH = 1                                      # 3x3 blocks of 200 m, about 600 m window


def neighborhood_index(g):
    """Per edge 0..1: how much residential street surrounds it (cemeteries, parking lots, airport and industrial roads score near 0,
    housing blocks near 1). Cached on the graph."""
    n = getattr(g, "_nbi", None)
    if n is not None:
        return n
    E = g.E
    mid = g.off + g.npts // 2
    mla = g.SLAT[np.minimum(mid, len(g.SLAT) - 1)] / 1e6
    mlo = g.SLON[np.minimum(mid, len(g.SLON) - 1)] / 1e6
    lat0 = float(mla.mean())
    my = NB_GRID_M / 111000.0
    mx = NB_GRID_M / (111000.0 * max(0.2, math.cos(math.radians(lat0))))
    gi = np.floor(mla / my).astype(np.int64)
    gj = np.floor(mlo / mx).astype(np.int64)
    w = np.array([NB_CLASS_W.get(int(c), 0.0) for c in g.cls]) * np.asarray(g.length, dtype=np.float64)
    bins = {}
    for k in range(E):
        if w[k] > 0:
            key = (int(gi[k]), int(gj[k]))
            bins[key] = bins.get(key, 0.0) + w[k]
    dens = np.zeros(E)
    for k in range(E):
        i, j = int(gi[k]), int(gj[k]); t = 0.0
        for di in range(-NB_SMOOTH, NB_SMOOTH + 1):
            for dj in range(-NB_SMOOTH, NB_SMOOTH + 1):
                t += bins.get((i + di, j + dj), 0.0)
        dens[k] = t
    pos = dens[dens > 0]
    ref = float(np.percentile(pos, 85)) if len(pos) else 1.0
    n = np.minimum(1.0, dens / max(ref, 1e-9))
    g._nbi = n
    return n


def neighborhood_mult(g, pres, k=1.0):
    """Presence slider 0..10 sets the preference. 5 = neutral. Below 5, housing blocks are worth up to 2x and empty roads down to 0;
    above 5, housing blocks lose up to half their value in favour of reaching new cells."""
    p = max(0.0, min(10.0, float(pres)))
    a = 2.0 * (5.0 - p) / 5.0 if p <= 5.0 else 1.0 * (5.0 - p) / 5.0
    return np.maximum(0.1, 1.0 + k * a * (neighborhood_index(g) - 0.5))


def edge_cells(g):
    """Per edge: (i, j) 0.02 degree cell of its midpoint."""
    c = getattr(g, "_ecells", None)
    if c is not None:
        return c
    mid = g.off + g.npts // 2
    mla = g.SLAT[np.minimum(mid, len(g.SLAT) - 1)] / 1e6
    mlo = g.SLON[np.minimum(mid, len(g.SLON) - 1)] / 1e6
    c = (np.floor(mla / CELL).astype(np.int64), np.floor(mlo / CELL).astype(np.int64))
    g._ecells = c
    return c


def edge_values(g, cells, catalog, opt, visited, now, pres=None):
    """Per edge: value (points), est new wifi, driven flag. cells: {(i,j): (val, nw, nb)}; catalog: {(way,u,v): [last, first, passes]}."""
    E = g.E
    mid = g.off + g.npts // 2
    mla, mlo = g.SLAT[np.minimum(mid, len(g.SLAT) - 1)] / 1e6, g.SLON[np.minimum(mid, len(g.SLON) - 1)] / 1e6
    ci = np.floor(mla / CELL).astype(np.int64); cj = np.floor(mlo / CELL).astype(np.int64)
    val = np.zeros(E); nw = np.zeros(E)
    cache = {}
    for k in range(E):
        key = (int(ci[k]), int(cj[k]))
        c = cache.get(key)
        if c is None:
            c = cells.get(key) or (opt.default_cell_value, 0.0, 0.0)
            cache[key] = c
        val[k] = c[0]; nw[k] = c[1]
    cw = np.array(G_CLASS_W(g.cls))
    # link ramps of motorways/trunks are connectors too
    link = (g.fl & G.F_LINK) > 0
    cw = np.where(link & (g.cls <= 2), 0.0, cw)
    cw = np.where(np.asarray(g.cls) == 8, cw * (1.0 - 0.625 * opt.strength), cw)      # service roads: 0.4 at strength 0 down to 0.15 at 1
    km = g.length / 1000.0
    age = np.full(E, np.inf)
    driven = np.zeros(E, bool)
    for k in range(E):
        r = catalog.get((int(g.way[k]), int(g.u[k]), int(g.v[k])))
        if r is not None:
            driven[k] = True
            age[k] = (now - r[0]) / 86400.0 if r[0] > 0 else 1e9       # unknown date counts as old
    for k in visited:
        if 0 <= k < E:
            driven[k] = True; age[k] = 0.0
    recent = driven & (age < opt.cooldown_days)
    if opt.allow_driven:
        factor = np.where(driven, opt.repeat_weight, 1.0)
        factor = np.where(age == 0.0, 0.0, factor)                     # streets driven in this very session stay at zero
    else:
        factor = np.where(driven, np.where(recent, 0.0, opt.repeat_weight), 1.0)
    per_km = val / (M_PER_CELL_ROAD / 1000.0)
    value = per_km * km * cw * factor
    if pres is not None and opt.nb_on and opt.strength > 0:
        value = value * neighborhood_mult(g, pres, opt.strength)
    est_nw = nw / (M_PER_CELL_ROAD / 1000.0) * km * cw * factor
    if opt.dead_end_m > 0:
        stub = dangling_length(g) < opt.dead_end_m
        value = np.where(stub, 0.0, value)
        est_nw = np.where(stub, 0.0, est_nw)
    return value, est_nw, driven, age


def G_CLASS_W(cls):
    return [CLASS_WEIGHT[int(c)] if int(c) < len(CLASS_WEIGHT) else 0.5 for c in cls]


def build_in_arcs(g):
    if getattr(g, "in_ptr", None) is not None:
        return
    valid = np.flatnonzero(g.head >= 0)
    order = valid[np.argsort(g.head[valid], kind="stable")]
    g.in_arcs = order
    g.in_ptr = np.concatenate([[0], np.cumsum(np.bincount(g.head[order], minlength=g.NN))])


def finish_times(g, end_nodes, tf, hwc=0.0, both=False):
    """h[arc] = seconds to reach end_nodes after traversing the arc (turn costs included). Reverse Dijkstra over arcs."""
    build_in_arcs(g)
    h = {}
    hr = {}
    hwe = np.isin(np.asarray(g.cls), (0, 1)) if hwc > 0 else None
    heap = []
    for n in end_nodes:
        for a in g.in_arcs[g.in_ptr[n]:g.in_ptr[n + 1]].tolist():
            h[a] = 0.0; hr[a] = 0.0; heapq.heappush(heap, (0.0, a))
    done = set()
    while heap:
        d, b = heapq.heappop(heap)
        if b in done:
            continue
        done.add(b)
        tn = int(g.tail[b])
        for a in g.in_arcs[g.in_ptr[tn]:g.in_ptr[tn + 1]].tolist():
            if a in done:
                continue
            tc = g.turn_cost(a, b)
            if tc is None:
                continue
            if tc >= G.UTURN_S and (g.out_ptr[int(g.head[a]) + 1] - g.out_ptr[int(g.head[a])]) > 1:
                continue
            bt = float(g.time[b]) * tf
            nd = d + tc + bt * ((1.0 + hwc) if (hwe is not None and hwe[b >> 1]) else 1.0)
            if nd < h.get(a, 1e18):
                h[a] = nd; hr[a] = hr.get(b, 0.0) + tc + bt; heapq.heappush(heap, (nd, a))
    return (h, hr) if both else h


def start_arcs_for(g, lat, lon, heading, tf):
    s = g.snap(lat, lon, 80.0)
    if s is None:
        raise RuntimeError("That start point is not within 80 m of a mapped street. Move it onto a road.")
    k, t, d = s
    out = {}
    cand = []
    if g.ow[k] >= 0:
        cand.append(2 * k)
    if g.ow[k] <= 0:
        cand.append(2 * k + 1)
    for a in cand:
        frac = (1 - t) if (a & 1) == 0 else t
        c = float(g.time[a]) * tf * frac
        if heading is not None:
            diff = abs((float(g.b_out[a]) - heading + 540) % 360 - 180)
            if diff > 100 and len(cand) > 1:
                continue
        out[a] = c
    if not out:
        out = {a: float(g.time[a]) * tf for a in cand}
    return out, k, t


def find_hub(g, value, cur, tf, budget, h, open_end, elapsed, margin=1.3):
    """Pick the best area to crawl, not just the nearest one.
    Every valued street is dropped into a ~1.5 km bin; a bin's score is the value in it and its 8 neighbours,
    scaled by how much of that area the time left after getting there and getting home can cover.
    Returns (entry arc, seconds to reach it, prev map) or None when staying local is about as good."""
    dist, prev, _ = g.dijkstra({cur: 0.0}, max_s=budget * 0.55, arc_cost=lambda b: float(g.time[b]) * tf)
    ev = np.flatnonzero(value > 0)
    if len(ev) == 0:
        return None
    mid = g.off + g.npts // 2
    mla = g.SLAT[np.minimum(mid, len(g.SLAT) - 1)] / 1e6
    mlo = g.SLON[np.minimum(mid, len(g.SLON) - 1)] / 1e6
    cosl = math.cos(math.radians(float(np.mean(mla[ev]))))
    BIN = 0.0135
    bins = {}
    for e in ev.tolist():
        c = [(dist[a], a) for a in (2 * e, 2 * e + 1) if a in dist]
        if not c:
            continue
        d, a = min(c)
        if open_end:
            tout = 0.0
        else:
            tout = h.get(a)
            if tout is None:
                continue
        if elapsed + d + tout > budget * 0.9:
            continue
        k = (int(mla[e] // BIN), int(mlo[e] * cosl // BIN))
        r = bins.get(k)
        v = float(value[e])
        t = float(g.time[a]) * tf
        if r is None:
            bins[k] = [v, t, v, a, d, tout]
        else:
            r[0] += v; r[1] += t
            if v > r[2]:
                r[2], r[3], r[4], r[5] = v, a, d, tout
    if not bins:
        return None
    best = None; best_local = 0.0
    for (bi, bj), r in bins.items():
        m = tt = 0.0
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                q = bins.get((bi + di, bj + dj))
                if q:
                    m += q[0]; tt += q[1]
        crawl = budget - elapsed - r[4] - r[5]
        if crawl < 0.15 * budget:
            continue
        gain = m * min(1.0, crawl / (1.6 * tt)) if tt > 0 else 0.0
        if r[4] < 300.0 and gain > best_local:
            best_local = gain
        if best is None or gain > best[0]:
            best = (gain, r[3], r[4])
    if best is None or best[0] <= margin * max(best_local, 1e-9):
        return None
    return best[1], best[2], prev


def plan(g, cells, catalog, req, now=None):
    now = now or time.time()
    opt = Options(req.get("opts"))
    tf = opt.time_factor
    t0 = time.time()
    visited = set(req.get("visited_edges") or [])
    value, est_nw, driven, age = edge_values(g, cells, catalog, opt, visited, now, (req.get("w") or {}).get("pres"))
    # presence: a one-time bonus the first time the route enters a cell with a chance of being new, on any road class (highways too)
    pw = float((req.get("w") or {}).get("pres", 10.0)) * float(opt.pres_scale) * opt.strength
    eci, ecj = edge_cells(g)
    ecell = [(int(eci[k]), int(ecj[k])) for k in range(g.E)]
    pbonus = np.zeros(g.E)
    for k in range(g.E):
        cc = cells.get(ecell[k])
        if cc is not None and len(cc) > 3 and int(g.cls[k]) != 8:
            pbonus[k] = pw * cc[3]
    cell_done = set(tuple(x) for x in (req.get("done_cells") or []))
    hw_done = set(tuple(x) for x in (req.get("done_hw") or []))
    score = 0.0
    is_hw = np.isin(np.asarray(g.cls), (0, 1))
    st = req["start"]
    seeds, sk, stt = start_arcs_for(g, st["lat"], st["lon"], st.get("heading"), tf)
    # end target nodes
    mode = opt.end_mode
    end_nodes = []
    if mode == "round":
        end_nodes = [int(g.nu[sk]), int(g.nv[sk])]
    elif mode == "point":
        en = req["end"]
        e = g.snap(en["lat"], en["lon"], 120.0)
        if e is None:
            raise RuntimeError("The end point is not near a mapped street.")
        end_nodes = [int(g.nu[e[0]]), int(g.nv[e[0]])]
    open_end = mode == "open"
    hwc = opt.hw_cost
    if open_end:
        h = {}; hr = h
    elif hwc > 0:
        h, hr = finish_times(g, end_nodes, tf, hwc, True)
    else:
        h = finish_times(g, end_nodes, tf); hr = h
    budget = opt.budget_min * 60.0
    credited = set()
    path = []
    elapsed = 0.0
    cur = None
    first_cost = 0.0
    EPS = 1e-9
    nxt_cache = {}

    def nexts(a):
        r = nxt_cache.get(a)
        if r is None:
            r = g.next_arcs(a); nxt_cache[a] = r
        return r

    def val_of(a):
        e = a >> 1
        if e in credited:
            return 0.0
        ck = ecell[e]
        if ck in cell_done:
            return float(value[e])
        if is_hw[e]:
            return float(value[e]) + (float(pbonus[e]) * opt.hw_pres_factor if ck not in hw_done else 0.0)
        return float(value[e]) + float(pbonus[e])

    def feasible(a, cost_to_end_of_a, e_elapsed):
        if open_end:
            return e_elapsed + cost_to_end_of_a <= budget
        hv = hr.get(a)
        return hv is not None and e_elapsed + cost_to_end_of_a + hv <= budget

    def take(a, cost):
        nonlocal elapsed, cur, score
        score += val_of(a)
        path.append(a); elapsed += cost; cur = a
        credited.add(a >> 1)
        if is_hw[a >> 1]:
            hw_done.add(ecell[a >> 1])
        else:
            cell_done.add(ecell[a >> 1])

    # ---- first move: best seed by value ratio among arcs that are feasible
    best = None
    for a, c in seeds.items():
        if feasible(a, c, 0.0):
            sc = (val_of(a) + 1e-6) / (c + 5.0)
            if best is None or sc > best[0]:
                best = (sc, a, c)
    if best is None:
        raise RuntimeError("The time budget is too short to leave and come back from that start point.")
    take(best[1], best[2])
    jumps = 0
    steps = 0
    if opt.seek and budget >= 75 * 60:
        hub = find_hub(g, value, cur, tf, budget, h, open_end, elapsed, opt.seek_margin)
        if hub is not None:
            hb, hd, hprev = hub
            a0 = cur
            for a in g.path_of(hprev, hb)[1:]:
                tc = g.turn_cost(a0, a) or 0.0
                take(a, tc + float(g.time[a]) * tf)
                a0 = a
            jumps += 1
    while steps < opt.max_steps:
        steps += 1
        # 1. continue straight into a valued street if there is one
        opts_ = []
        for b, tc in nexts(cur):
            c = tc + float(g.time[b]) * tf
            if not feasible(b, c, elapsed):
                continue
            v = val_of(b)
            if v <= EPS:
                continue
            la = 0.0
            for b2, tc2 in nexts(b):
                if (b2 >> 1) != (b >> 1):
                    la = max(la, val_of(b2))
            opts_.append(((v + opt.lookahead * la) / (c + 5.0), b, c))
        if opts_:
            opts_.sort(reverse=True)
            take(opts_[0][1], opts_[0][2])
            continue
        # 2. nothing valued next door: search outward for the best nearby valued street
        found = None
        for radius in (240.0, 600.0, 1500.0):
            if elapsed + radius > budget and radius > 240.0 and not open_end:
                radius = budget - elapsed
            dist, prev, _ = g.dijkstra({cur: 0.0}, max_s=radius, arc_cost=lambda b: float(g.time[b]) * tf * ((1.0 + hwc) if is_hw[b >> 1] else 1.0))
            bestc = None
            for b, d in dist.items():
                if b == cur:
                    continue
                v = val_of(b)
                if v <= EPS:
                    continue
                if not feasible(b, d, elapsed):
                    continue
                la = 0.0
                for b2, tc2 in nexts(b):
                    if (b2 >> 1) != (b >> 1):
                        la = max(la, val_of(b2))
                sc = (v + opt.lookahead * la) / (d + 5.0)
                if bestc is None or sc > bestc[0]:
                    bestc = (sc, b, d)
            if bestc is not None:
                found = (bestc, prev)
                break
            if radius >= budget - elapsed:
                break
        if found is None:
            break
        (sc, b, d), prev = found
        arcs = g.path_of(prev, b)[1:]
        # arcs[0] follows cur; cost of each hop is its own time plus turn
        a0 = cur
        for a in arcs:
            tc = g.turn_cost(a0, a) or 0.0
            take(a, tc + float(g.time[a]) * tf)
            a0 = a
        jumps += 1
    # ---- head for the end
    if not open_end:
        guard = 0
        while int(g.head[cur]) not in end_nodes and guard < 5000:
            guard += 1
            bestn = None
            for b, tc in nexts(cur):
                hv = h.get(b)
                if hv is None:
                    continue
                tot = tc + float(g.time[b]) * tf * ((1.0 + hwc) if is_hw[b >> 1] else 1.0) + hv
                if bestn is None or tot < bestn[0]:
                    bestn = (tot, b, tc + float(g.time[b]) * tf)
            if bestn is None:
                break
            path.append(bestn[1]); elapsed += bestn[2]; cur = bestn[1]
    res = summarize(g, path, value, est_nw, driven, age, elapsed, seeds, opt, jumps, time.time() - t0, req, stt)
    res.score = score; res.cell_done = cell_done; res.hw_done = hw_done; res.elapsed = elapsed
    return res


def plan_cand(g, cells, catalog, req, now=None):
    """Candidate-route planner: try the plain greedy plan plus K plans that are forced through a different target area, keep the best score."""
    t0 = time.time()
    now = now or time.time()
    opt = Options(req.get("opts"))
    if opt.cand_k <= 0 or opt.end_mode not in ("point", "round"):
        return plan(g, cells, catalog, req, now)
    tf = opt.time_factor
    visited = set(req.get("visited_edges") or [])
    w = req.get("w") or {}
    value, est_nw, driven, age = edge_values(g, cells, catalog, opt, visited, now, w.get("pres"))
    pw = float(w.get("pres", 10.0)) * float(opt.pres_scale) * opt.strength
    eci, ecj = edge_cells(g)
    ecell = [(int(eci[k]), int(ecj[k])) for k in range(g.E)]
    cls = np.asarray(g.cls)
    cs = {}
    best_edge = {}
    for e in range(g.E):
        if cls[e] in (0, 1, 8) or value[e] <= 0:
            continue
        c = ecell[e]
        cs[c] = cs.get(c, 0.0) + float(value[e])
        if c not in best_edge or value[e] > value[best_edge[c]]:
            best_edge[c] = e
    for c in list(cs):
        cc = cells.get(c)
        if cc is not None and len(cc) > 3:
            cs[c] += pw * cc[3]
    st = req["start"]; en = req["end"] if opt.end_mode == "point" else req["start"]
    seeds, sk, stt = start_arcs_for(g, st["lat"], st["lon"], st.get("heading"), tf)
    e_end = g.snap(en["lat"], en["lon"], 120.0)
    if e_end is None:
        raise RuntimeError("The end point is not near a mapped street.")
    h_end = finish_times(g, [int(g.nu[e_end[0]]), int(g.nv[e_end[0]])], tf)
    budget = opt.budget_min * 60.0
    direct = min([c + h_end[a] for a, c in seeds.items() if a in h_end] or [budget])
    slack = max(0.0, budget - direct)
    # choose spread-out target cells with the highest content
    chosen = []
    for c, v in sorted(cs.items(), key=lambda kv: -kv[1]):
        if all(max(abs(c[0] - o[0]), abs(c[1] - o[1])) >= 3 for o in chosen):
            chosen.append(c)
        if len(chosen) >= opt.cand_k * 3:
            break
    results = []
    base = plan(g, cells, catalog, req, now)
    results.append((base.score, base, None, None))
    tried = 0
    for c in chosen:
        if tried >= opt.cand_k:
            break
        e = best_edge[c]
        a_v = None
        for a in (2 * e, 2 * e + 1):
            if a in h_end and (a_v is None or h_end[a] < h_end[a_v]):
                a_v = a
        if a_v is None:
            continue
        nodes_v = [int(g.nu[e]), int(g.nv[e])]
        hv = finish_times(g, nodes_v, tf)
        t1 = min([cc + hv[a] for a, cc in seeds.items() if a in hv] or [None], default=None) if seeds else None
        if t1 is None or t1 + h_end[a_v] > budget * 0.97:
            continue
        spare = budget - t1 - h_end[a_v]
        b1 = t1 + spare * opt.cand_split
        vp = g.arc_points(a_v)[-1]
        vlat, vlon = float(vp[0]), float(vp[1])
        r1 = dict(req); r1["end"] = {"lat": vlat, "lon": vlon}
        r1["opts"] = dict(req.get("opts") or {}); r1["opts"]["budget_min"] = b1 / 60.0; r1["opts"]["end_mode"] = "point"
        try:
            p1 = plan(g, cells, catalog, r1, now)
        except RuntimeError:
            continue
        used = p1.elapsed
        r2 = dict(req); r2["start"] = {"lat": vlat, "lon": vlon}; r2["end"] = {"lat": en["lat"], "lon": en["lon"]}
        r2["opts"] = dict(req.get("opts") or {}); r2["opts"]["end_mode"] = "point"; r2["opts"]["budget_min"] = max(1.0, (budget - used) / 60.0)
        r2["visited_edges"] = list(visited | set(int(a >> 1) for a in p1.arcs))
        r2["done_cells"] = list(p1.cell_done); r2["done_hw"] = list(p1.hw_done)
        try:
            p2 = plan(g, cells, catalog, r2, now)
        except RuntimeError:
            continue
        tried += 1
        results.append((p1.score + p2.score, (p1, p2), c, (vlat, vlon)))
    def hwk(r):
        x = r[1]
        return (x.stats["highway_km"] if not isinstance(x, tuple) else x[0].stats["highway_km"] + x[1].stats["highway_km"])
    hw0 = hwk(results[0])
    base_score = results[0][0]
    adj = [(r[0] - opt.cand_hw_pen * abs(base_score) * max(0.0, hwk(r) - hw0), r) for r in results]
    adj.sort(key=lambda t: -t[0])
    results = [t[1] for t in adj]
    top = results[0]
    info = [dict(score=round(r[0], 1), cell=list(r[2]) if r[2] else None) for r in results[:6]]
    if top[2] is None:
        res = top[1]
        res.stats["cand"] = info; res.stats["cand_tried"] = tried
        return res
    p1, p2 = top[1]
    arcs = list(p1.arcs) + list(p2.arcs)
    res = summarize(g, arcs, value, est_nw, driven, age, p1.elapsed + p2.elapsed, seeds, opt, p1.stats["loops"] + p2.stats["loops"], time.time() - t0, req, stt)
    res.stats["cand"] = info; res.stats["cand_tried"] = tried; res.stats["cand_via"] = list(top[3])
    return res


def summarize(g, path, value, est_nw, driven, age, elapsed, seeds, opt, jumps, secs, req, stt):
    seen = set()
    km = new_km = rep_km = conn_km = hw_km = 0.0
    val = nw = 0.0
    pts = []
    for a in path:
        e = a >> 1
        L = float(g.arc_len[a]) / 1000.0
        km += L
        if int(g.cls[e]) <= 1 or ((g.fl[e] & G.F_LINK) and int(g.cls[e]) <= 2):
            hw_km += L
        if e in seen:
            rep_km += L
        else:
            seen.add(e)
            if value[e] > 0:
                if driven[e]:
                    rep_km += L
                else:
                    new_km += L
                val += float(value[e]); nw += float(est_nw[e])
            else:
                conn_km += L
        p = g.arc_points(a)
        pts.extend(p if not pts else p[1:])
    mins = elapsed / 60.0
    res = Plan()
    res.arcs = path
    res.points = pts
    res.stats = dict(minutes=round(mins, 1), km=round(km, 1), new_km=round(new_km, 1), driven_again_km=round(rep_km, 1),
                     connector_km=round(conn_km, 1), highway_km=round(hw_km, 1), value=round(val, 1),
                     est_new_wifi=int(round(nw)), est_wifi_per_min=round(nw / mins, 1) if mins > 0 else 0.0,
                     value_per_min=round(val / mins, 2) if mins > 0 else 0.0, loops=jumps, plan_seconds=round(secs, 1))
    res.edges_credited = [int(a >> 1) for a in dict.fromkeys(path) if value[a >> 1] > 0]
    return res


# ---------------------------------------------------------------------------------- turn by turn
def compass(b):
    return ["north", "northeast", "east", "southeast", "south", "southwest", "west", "northwest"][int(((b + 22.5) % 360) // 45)]


def instructions(g, path):
    steps = []
    if not path:
        return steps
    def nm(a):
        n = g.names[g.name[a >> 1]]
        return n or "the road"
    steps.append(dict(text="Head %s on %s" % (compass(float(g.b_out[path[0]])), nm(path[0])), lat=g.arc_points(path[0])[0][0],
                      lon=g.arc_points(path[0])[0][1], arc=0))
    i = 1
    inrot = bool(g.fl[path[0] >> 1] & G.F_ROUNDABOUT)
    exits = 0
    while i < len(path):
        a, b = path[i - 1], path[i]
        pa, pb = bool(g.fl[a >> 1] & G.F_ROUNDABOUT), bool(g.fl[b >> 1] & G.F_ROUNDABOUT)
        node = int(g.head[a])
        outs = [x for x in g.out_arcs[g.out_ptr[node]:g.out_ptr[node + 1]].tolist() if (x >> 1) != (a >> 1)]
        pt = g.arc_points(b)[0]
        if pb and not pa:
            inrot, exits = True, 0
            steps.append(dict(text="Enter the rotary", lat=pt[0], lon=pt[1], arc=i))
        elif pa and pb:
            if any(not (g.fl[x >> 1] & G.F_ROUNDABOUT) for x in outs):
                exits += 1
        elif pa and not pb:
            exits += 1
            steps.append(dict(text="At the rotary take exit %d onto %s" % (exits, nm(b)), lat=pt[0], lon=pt[1], arc=i))
            inrot = False
        else:
            diff = (float(g.b_out[b]) - float(g.b_in[a]) + 540.0) % 360.0 - 180.0
            same_name = g.names[g.name[a >> 1]] == g.names[g.name[b >> 1]] and g.names[g.name[a >> 1]] != ""
            if abs(diff) > 150:
                steps.append(dict(text="Make a U-turn onto %s" % nm(b), lat=pt[0], lon=pt[1], arc=i))
            elif abs(diff) > 35 or (not same_name and len(outs) > 1):
                word = "Turn sharp " if abs(diff) > 110 else ("Turn " if abs(diff) > 35 else "Bear ")
                if abs(diff) <= 35:
                    word = "Continue "
                steps.append(dict(text="%s%s onto %s" % (word, ("right" if diff > 0 else "left") if abs(diff) > 35 else "straight", nm(b)),
                                  lat=pt[0], lon=pt[1], arc=i))
        i += 1
    return steps


def gpx(points, name="Wardrive streets route", wpts=None):
    g = '<?xml version="1.0" encoding="UTF-8"?>\n<gpx version="1.1" creator="Wardrive Street Planner" xmlns="http://www.topografix.com/GPX/1/1">\n'
    for k, (la, lo, nme) in enumerate(wpts or []):
        g += '<wpt lat="%.6f" lon="%.6f"><name>%s</name></wpt>\n' % (la, lo, nme)
    g += "<trk><name>%s</name><trkseg>\n" % name
    for la, lo in points:
        g += '<trkpt lat="%.6f" lon="%.6f"/>\n' % (la, lo)
    return g + "</trkseg></trk></gpx>\n"
