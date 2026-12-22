"""streetvalue.py - per-cell wardrive value, ported from the page's computeValues so the street planner
works anywhere (no region pack needed). Uses the same settings the main planner saves (weights S.w and
estimate settings S.a), the warroom state, the WiGLE heat file and the WiGLE density file.

Returns {(i, j): (val, est_new_wifi, est_new_ble, presence_chance)} for every 0.02 degree cell in the box.
"""
import math

CELL = 0.02
DEFAULT_W = {"pres": 10.0, "wifi": 4.0, "ble": 1.0, "xp": 2.0, "flip": 1.0}
DEFAULT_A = {"pass": 0.20, "capE": 0.30, "capM": 0.10, "resc": 0.03, "ble": 2.6, "cap": 3000.0, "wcr": 0.35,
             "floorH": 0.01, "floorO": 0.05, "unk": 1.5, "dfac": 0.0, "nfrac": 0.5, "nkm": 6.0}


def _p90(a):
    b = sorted(x for x in a if x > 0)
    return b[int(len(b) * 0.9)] if b else 1.0





def cell_values(bbox, state_cells, flips, heat, dens, w=None, a=None, new_only=False, now=None, strength=0.0):
    """state_cells: {(i,j): (status, count, my_aps, gap, towers, gang)}; heat: {(i,j): [i,j,wifi,ble,nets]};
    dens: {(i,j): wifi_recent}; flips: {(i,j): [timestamps]}."""
    W = dict(DEFAULT_W); W.update(w or {})
    A = dict(DEFAULT_A); A.update(a or {})
    A["cap"] = max(A["cap"], 1000000.0)   # do not saturate dense cells (street planner)
    s, wst, n, e = bbox
    i0, i1 = int(math.floor(s / CELL)), int(math.floor(n / CELL))
    j0, j1 = int(math.floor(wst / CELL)), int(math.floor(e / CELL))
    import time as _t
    now = now or _t.time()
    # charted cells (visited by someone) and their counts, for neighbour estimates
    chart = {k: v[1] for k, v in state_cells.items() if v[0] < 2 and v[1] > 0}
    # density calibration, fitted on charted cells in a window around the box
    fac = A["dfac"]
    if not fac and dens:
        rs = []
        for i in range(i0 - 25, i1 + 26):
            for j in range(j0 - 25, j1 + 26):
                c = chart.get((i, j)); d = dens.get((i, j))
                if c and d is not None and d >= 1:
                    rs.append(math.log(c / d))
        if len(rs) >= 10:
            rs.sort()
            fac = math.exp(rs[min(len(rs) - 1, max(0, round(0.5 * (len(rs) - 1))))])
    cosl = math.cos(math.radians((s + n) / 2.0))

    def nb_mean(i, j, km):
        R = int(math.ceil(km / 2.2)); tot = 0.0; c = 0
        for di in range(-R, R + 1):
            for dj in range(-R, R + 1):
                if not di and not dj:
                    continue
                if math.hypot(di * 2.22, dj * 2.22 * cosl) > km:
                    continue
                x = chart.get((i + di, j + dj))
                if x is not None:
                    tot += x; c += 1
        return tot / c if c else 0.0

    rows = {}
    for i in range(i0, i1 + 1):
        for j in range(j0, j1 + 1):
            c = state_cells.get((i, j))
            st, cnt, my, gap = (c[0], c[1], c[2], c[3]) if c else (2, 0, 0, 0)
            h = heat.get((i, j))
            cov = max(my / A["wcr"] if A["wcr"] > 0 else my, h[2] if h else 0)
            if st == 2 or cnt <= 0:
                est = -1.0
                d = dens.get((i, j)) if (fac and dens) else None
                if d is not None:
                    est = fac * d
                else:
                    m = nb_mean(i, j, A["nkm"])
                    if m > 0:
                        est = A["nfrac"] * m
                    else:
                        m = nb_mean(i, j, A["nkm"] * 3)
                        if m > 0:
                            est = A["nfrac"] * 0.5 * m
                nw = min(A["cap"], max(0.1, A["pass"] * est)) if est >= 0 else A["unk"]
            else:
                r = min(1.0, cov / cnt)
                nw = min(A["cap"], A["pass"] * cnt * max(1 - r, A["floorH"] if st == 0 else A["floorO"]))
            nb = A["ble"] * nw
            cap_rate = A["capE"] if st == 1 else (A["capM"] if st == 0 else 0.05)
            caps = cap_rate * nw
            resc = min(800.0, A["resc"] * cov) if (my > 0 or cov > 0) else 0.0
            xpx = 10 * caps + 2 * resc
            pres = (1 - math.exp(-2 * nw)) if my == 0 else 0.0
            fl = len([t for t in flips.get((i, j), []) if now - t < 86400])
            stab = 1 - min(0.6, 0.2 * fl)
            flip = (min(1.0, nw / gap) * stab) if (st == 1 and gap > 0) else 0.0
            rows[(i, j)] = (nw, nb, xpx, pres, flip, my, h[2] if h else 0)
    sw = _p90([r[0] for r in rows.values()]) or 1.0
    sb = _p90([r[1] for r in rows.values()]) or 1.0
    sx = _p90([r[2] for r in rows.values()]) or 1.0
    out = {}
    cl = lambda x: x
    for k, (nw, nb, xpx, pres, flip, my, hc) in rows.items():
        if new_only and (my > 0 or hc > 0):
            out[k] = (0.0, 0.0, 0.0, 0.0); continue
        val = ((1.0 - strength) * W["pres"] * pres) + W["wifi"] * cl(nw / sw) + W["ble"] * cl(nb / sb) + W["xp"] * cl(xpx / sx) + W["flip"] * flip
        out[k] = (val, nw, nb, pres)
    return out
