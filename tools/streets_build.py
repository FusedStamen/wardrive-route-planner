#!/usr/bin/env python3
"""streets_build.py - builds a directed street graph for the route planner from OpenStreetMap extracts.

Runs on the Pi HOST (not in Docker), with the same venv that explored uses (needs osmium + numpy).

What it keeps from OSM, per drivable road:
  - one-way direction (oneway tag, roundabouts, motorways), so routes never go against traffic
  - road class and speed (maxspeed tag, else a US default by class)
  - turn restrictions (no_left_turn, only_straight_on ...) between two ways at a node
  - traffic signals and stop signs (they cost time in the planner)
  - the road's own shape, name and way id

Output goes in <out>/<state>/<ti>_<tj>.npz, one file per 0.1 degree tile, plus <out>/done_<state>.json.
The planner reads these files; nothing here touches the explored map or the planner's existing road packs.

Usage:
  python streets_build.py --out ~/streets --states massachusetts maryland minnesota
  python streets_build.py --out ~/streets --all-us          (all 50 states + DC, one at a time, resumable)
  python streets_build.py --out ~/streets --pbf some.osm.pbf --name test      (one local file)
  python streets_build.py --out ~/streets --status

Each state is downloaded from Geofabrik, processed, and the big file is deleted again. A state that is
already done is skipped, so you can stop it (Ctrl+C) and start it again later.
"""
import os, sys, json, math, time, argparse, shutil, urllib.request, tempfile
import numpy as np

TILE = 0.1
GEOFABRIK = "https://download.geofabrik.de/north-america/us/%s-latest.osm.pbf"
UA = {"User-Agent": "curl/8.5.0"}

US_STATES = ["alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut", "delaware",
             "district-of-columbia", "florida", "georgia", "hawaii", "idaho", "illinois", "indiana", "iowa",
             "kansas", "kentucky", "louisiana", "maine", "maryland", "massachusetts", "michigan", "minnesota",
             "mississippi", "missouri", "montana", "nebraska", "nevada", "new-hampshire", "new-jersey",
             "new-mexico", "new-york", "north-carolina", "north-dakota", "ohio", "oklahoma", "oregon",
             "pennsylvania", "rhode-island", "south-carolina", "south-dakota", "tennessee", "texas", "utah",
             "vermont", "virginia", "washington", "west-virginia", "wisconsin", "wyoming"]

CLASSES = ["motorway", "trunk", "primary", "secondary", "tertiary", "unclassified", "residential",
           "living_street", "service", "road"]
CLS = {n: i for i, n in enumerate(CLASSES)}
DEFAULT_KPH = {0: 105, 1: 85, 2: 65, 3: 55, 4: 50, 5: 45, 6: 40, 7: 20, 8: 20, 9: 40}
LINK_KPH = 50
SKIP_SERVICE = {"driveway", "parking_aisle", "drive-through", "emergency_access", "slipway"}
OK_ACCESS = {"yes", "permissive", "designated", "destination", "delivery", "customers"}
NO_ACCESS = {"no", "private"}

# edge flag bits
F_ROUNDABOUT, F_TUNNEL, F_BRIDGE, F_LINK, F_SIG_U, F_SIG_V, F_STOP_U, F_STOP_V = 1, 2, 4, 8, 16, 32, 64, 128


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def parse_speed(v, cls):
    if v:
        s = v.strip().lower()
        try:
            if s.endswith("mph"):
                return int(round(float(s[:-3].strip()) * 1.609))
            if s.replace(".", "", 1).isdigit():
                return int(round(float(s)))
        except ValueError:
            pass
    return None


def way_attrs(tags):
    """Return (cls, oneway, speed, flags, name) or None if the way is not drivable."""
    hw = tags.get("highway")
    if hw is None:
        return None
    link = hw.endswith("_link")
    base = hw[:-5] if link else hw
    if base not in CLS:
        return None
    if tags.get("area") == "yes":
        return None
    if base == "service" and tags.get("service") in SKIP_SERVICE:
        return None
    acc, mv = tags.get("access"), tags.get("motor_vehicle")
    if mv in NO_ACCESS or (acc in NO_ACCESS and mv not in OK_ACCESS):
        return None
    cls = CLS[base]
    ow = tags.get("oneway")
    junction = tags.get("junction")
    fl = 0
    if ow in ("yes", "true", "1"):
        o = 1
    elif ow in ("-1", "reverse"):
        o = -1
    elif ow in ("no", "false", "0"):
        o = 0
    else:
        o = 0
        if junction in ("roundabout", "circular") or base == "motorway" or hw == "trunk_link" or hw == "motorway_link":
            o = 1
    if junction in ("roundabout", "circular"):
        fl |= F_ROUNDABOUT
        if ow is None:
            o = 1
    if link:
        fl |= F_LINK
    if tags.get("tunnel") in ("yes", "building_passage", "culvert") or tags.get("covered") == "yes":
        fl |= F_TUNNEL
    if tags.get("bridge") not in (None, "no"):
        fl |= F_BRIDGE
    spd = parse_speed(tags.get("maxspeed"), cls)
    if spd is None:
        spd = LINK_KPH if link else DEFAULT_KPH[cls]
    spd = max(5, min(130, spd))
    name = tags.get("name") or tags.get("ref") or ""
    return cls, o, spd, fl, name


def hav_m(la1, lo1, la2, lo2):
    p = math.pi / 180.0
    a = np.sin((la2 - la1) * p / 2) ** 2 + np.cos(la1 * p) * np.cos(la2 * p) * np.sin((lo2 - lo1) * p / 2) ** 2
    return 2 * 6371000.0 * np.arcsin(np.sqrt(a))


def read_pbf(pbf, tmpdir):
    """One pass over the file. Returns dict of numpy arrays describing all drivable ways + restrictions."""
    import osmium
    size = os.path.getsize(pbf)
    if size > 120 * 1024 * 1024:           # large file: keep the node index on disk instead of in RAM
        idx = os.path.join(tmpdir, "nodeidx")
        fp = osmium.FileProcessor(pbf).with_locations("sparse_file_array," + idx)
    else:
        fp = osmium.FileProcessor(pbf).with_locations()
    fp = fp.with_filter(osmium.filter.KeyFilter("highway", "restriction"))
    import array
    refs, lats, lons = array.array("q"), array.array("i"), array.array("i")
    wstart = array.array("q")
    wid, wcls, wow, wspd, wfl, wname = (array.array("q"), array.array("B"), array.array("b"),
                                         array.array("B"), array.array("B"), array.array("i"))
    names, name_idx = [""], {"": 0}
    sig, stop = set(), set()
    restr = []
    nways = 0
    t0 = time.time()
    for o in fp:
        if o.is_way():
            at = way_attrs(o.tags)
            if at is None:
                continue
            pts = [(n.ref, n.lat, n.lon) for n in o.nodes if n.location.valid()]
            if len(pts) < 2:
                continue
            cls, ow, spd, fl, name = at
            wstart.append(len(refs))
            for r, la, lo in pts:
                refs.append(r); lats.append(int(round(la * 1e6))); lons.append(int(round(lo * 1e6)))
            wid.append(o.id); wcls.append(cls); wow.append(ow); wspd.append(spd); wfl.append(fl)
            ni = name_idx.get(name)
            if ni is None:
                ni = len(names); names.append(name); name_idx[name] = ni
            wname.append(ni)
            nways += 1
            if nways % 300000 == 0:
                log("    read %d drivable ways (%.0f s)" % (nways, time.time() - t0))
        elif o.is_node():
            hw = o.tags.get("highway")
            if hw == "traffic_signals":
                sig.add(o.id)
            elif hw in ("stop", "give_way"):
                stop.add(o.id)
        elif o.is_relation():
            rt = o.tags.get("restriction")
            if not rt or o.tags.get("type") != "restriction":
                continue
            kind = 0 if rt.startswith("no_") else 1 if rt.startswith("only_") else None
            if kind is None:
                continue
            fr = to = via = None
            for m in o.members:
                if m.role == "from" and m.type == "w":
                    fr = m.ref
                elif m.role == "to" and m.type == "w":
                    to = m.ref
                elif m.role == "via" and m.type == "n":
                    via = m.ref
            if fr is not None and to is not None and via is not None:
                restr.append((fr, via, to, kind))
    wstart.append(len(refs))
    log("    %d drivable ways, %d restrictions, %d signals (%.0f s)" % (nways, len(restr), len(sig), time.time() - t0))
    return dict(refs=np.frombuffer(refs, dtype=np.int64) if len(refs) else np.zeros(0, np.int64),
                lat=np.frombuffer(lats, dtype=np.int32) if len(lats) else np.zeros(0, np.int32),
                lon=np.frombuffer(lons, dtype=np.int32) if len(lons) else np.zeros(0, np.int32),
                wstart=np.frombuffer(wstart, dtype=np.int64), wid=np.frombuffer(wid, dtype=np.int64),
                wcls=np.frombuffer(wcls, dtype=np.uint8), wow=np.frombuffer(wow, dtype=np.int8),
                wspd=np.frombuffer(wspd, dtype=np.uint8), wfl=np.frombuffer(wfl, dtype=np.uint8),
                wname=np.frombuffer(wname, dtype=np.int32), names=names, sig=sig, stop=stop, restr=restr)


def build_edges(d):
    """Cut ways into edges between junctions. Returns dict of per-edge arrays (all numpy)."""
    refs, la, lo, wstart = d["refs"], d["lat"], d["lon"], d["wstart"]
    nref = len(refs)
    nw = len(d["wid"])
    if nw == 0:
        return None
    way_of = np.repeat(np.arange(nw), np.diff(wstart))                    # way index of every ref position
    first = np.zeros(nref, bool); first[wstart[:-1]] = True
    last = np.zeros(nref, bool); last[wstart[1:] - 1] = True
    # a node used by 2+ ways, or twice by one way (a loop), is a junction; so is every way end
    srt = np.sort(refs)
    uniq, cnt = np.unique(srt, return_counts=True)
    multi = uniq[cnt >= 2]
    isv = first | last | np.isin(refs, multi, assume_unique=False)
    # turn restriction nodes and signals should be vertices too, so restrictions attach to an edge end
    if d["restr"]:
        rv = np.array(sorted({r[1] for r in d["restr"]}), dtype=np.int64)
        isv |= np.isin(refs, rv)
    del srt
    vi = np.flatnonzero(isv)
    same = way_of[vi[:-1]] == way_of[vi[1:]]
    p, q = vi[:-1][same], vi[1:][same]                                       # edge = shape points p..q of one way
    E = len(p)
    if E == 0:
        return None
    # segment lengths along every way (segment k joins position k and k+1)
    seg = hav_m(la[:-1] / 1e6, lo[:-1] / 1e6, la[1:] / 1e6, lo[1:] / 1e6)
    seg = np.where(way_of[:-1] == way_of[1:], seg, 0.0)
    cum = np.concatenate([[0.0], np.cumsum(seg)])
    length = (cum[q] - cum[p]).astype(np.float32)
    w = way_of[p]
    sigset = d["sig"]; stopset = d["stop"]
    ref_sig = np.isin(refs, np.fromiter(sigset, dtype=np.int64)) if sigset else np.zeros(nref, bool)
    ref_stop = np.isin(refs, np.fromiter(stopset, dtype=np.int64)) if stopset else np.zeros(nref, bool)
    csig = np.concatenate([[0], np.cumsum(ref_sig)])
    nsig_int = np.clip(csig[q] - csig[p + 1], 0, 255).astype(np.uint8)       # signals strictly between the two ends
    fl = d["wfl"][w].astype(np.uint8)
    fl = fl | np.where(ref_sig[p], F_SIG_U, 0).astype(np.uint8) | np.where(ref_sig[q], F_SIG_V, 0).astype(np.uint8)
    fl = fl | np.where(ref_stop[p], F_STOP_U, 0).astype(np.uint8) | np.where(ref_stop[q], F_STOP_V, 0).astype(np.uint8)
    ow = d["wow"][w].astype(np.int8)
    n_pts = (q - p + 1).astype(np.int64)
    off = np.concatenate([[0], np.cumsum(n_pts)]).astype(np.int64)
    flat = np.repeat(p - off[:-1], n_pts) + np.arange(off[-1])
    return dict(u=refs[p], v=refs[q], way=d["wid"][w], length=length, spd=d["wspd"][w], cls=d["wcls"][w],
                fl=fl, ow=ow, nsig=nsig_int, name=d["wname"][w], off=off, slat=la[flat], slon=lo[flat],
                names=d["names"], p0=p)


def write_tiles(e, d, outdir, region):
    os.makedirs(outdir, exist_ok=True)
    la0 = e["slat"][e["off"][:-1]] / 1e6
    lo0 = e["slon"][e["off"][:-1]] / 1e6
    ti = np.floor(la0 / TILE).astype(np.int64)
    tj = np.floor(lo0 / TILE).astype(np.int64)
    key = ti * 100000 + (tj + 50000)
    order = np.argsort(key, kind="stable")
    ks = key[order]
    bounds = np.flatnonzero(np.diff(ks)) + 1
    groups = np.split(order, bounds)
    # restrictions go to the tile of their via node
    rtile = {}
    if d["restr"]:
        pos = {}
        via = {r[1] for r in d["restr"]}
        hit = np.flatnonzero(np.isin(d["refs"], np.fromiter(via, dtype=np.int64)))
        for k in hit:
            pos.setdefault(int(d["refs"][k]), int(k))
        for fr, vn, to, kind in d["restr"]:
            k = pos.get(vn)
            if k is None:
                continue
            t = (int(math.floor(d["lat"][k] / 1e6 / TILE)), int(math.floor(d["lon"][k] / 1e6 / TILE)))
            rtile.setdefault(t, []).append((fr, vn, to, kind))
    nfiles = 0
    for g in groups:
        t = (int(ti[g[0]]), int(tj[g[0]]))
        sub = np.sort(g)
        lens = e["off"][sub + 1] - e["off"][sub]
        newoff = np.concatenate([[0], np.cumsum(lens)]).astype(np.int64)
        idx = np.repeat(e["off"][sub] - newoff[:-1], lens) + np.arange(newoff[-1])
        nm = e["name"][sub]
        un, inv = np.unique(nm, return_inverse=True)
        names = np.array([e["names"][int(x)] for x in un], dtype=object).astype("U120")
        r = rtile.get(t, [])
        np.savez_compressed(
            os.path.join(outdir, "%d_%d.npz" % t),
            u=e["u"][sub], v=e["v"][sub], way=e["way"][sub], length=e["length"][sub], spd=e["spd"][sub],
            cls=e["cls"][sub], fl=e["fl"][sub], ow=e["ow"][sub], nsig=e["nsig"][sub], name=inv.astype(np.int32),
            names=names, off=newoff, slat=e["slat"][idx], slon=e["slon"][idx],
            rfrom=np.array([x[0] for x in r], dtype=np.int64), rvia=np.array([x[1] for x in r], dtype=np.int64),
            rto=np.array([x[2] for x in r], dtype=np.int64), rkind=np.array([x[3] for x in r], dtype=np.int8))
        nfiles += 1
    return nfiles


def process(pbf, outroot, name):
    outdir = os.path.join(outroot, name)
    if os.path.isdir(outdir):
        shutil.rmtree(outdir)                                  # rebuilding a state replaces it fully
    tmp = tempfile.mkdtemp(prefix="streets_", dir=outroot)
    try:
        t0 = time.time()
        log("[%s] reading %s (%.0f MB)" % (name, os.path.basename(pbf), os.path.getsize(pbf) / 1e6))
        d = read_pbf(pbf, tmp)
        log("[%s] building edges" % name)
        e = build_edges(d)
        if e is None:
            raise RuntimeError("no drivable roads found in %s" % pbf)
        nrr = int(np.sum(d["wfl"] & F_ROUNDABOUT > 0))
        log("[%s] %d edges; one-way %d; roundabout ways %d; writing tiles" % (
            name, len(e["u"]), int(np.sum(e["ow"] != 0)), nrr))
        n = write_tiles(e, d, outdir, name)
        info = dict(name=name, edges=int(len(e["u"])), tiles=n, restrictions=len(d["restr"]),
                    oneway_edges=int(np.sum(e["ow"] != 0)), built=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    seconds=round(time.time() - t0))
        with open(os.path.join(outroot, "done_%s.json" % name), "w") as f:
            json.dump(info, f)
        log("[%s] done: %d tiles in %.0f s" % (name, n, time.time() - t0))
        return info
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def download(url, dest):
    tmp = dest + ".part"
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        got, last = 0, time.time()
        while True:
            b = r.read(1 << 20)
            if not b:
                break
            f.write(b); got += len(b)
            if time.time() - last > 30:
                log("    downloading %s: %d MB%s" % (os.path.basename(dest), got >> 20,
                                                      " of %d MB" % (total >> 20) if total else ""))
                last = time.time()
    os.replace(tmp, dest)


def status(outroot):
    done = sorted(f[5:-5] for f in os.listdir(outroot) if f.startswith("done_")) if os.path.isdir(outroot) else []
    todo = [s for s in US_STATES if s not in done]
    tot = sum(json.load(open(os.path.join(outroot, "done_%s.json" % s)))["edges"] for s in done)
    log("done %d states (%d edges): %s" % (len(done), tot, ", ".join(done) or "none"))
    log("not built yet (%d): %s" % (len(todo), ", ".join(todo)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--states", nargs="*")
    ap.add_argument("--all-us", action="store_true")
    ap.add_argument("--pbf")
    ap.add_argument("--name", default="local")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--rebuild", action="store_true", help="redo states that are already done")
    a = ap.parse_args()
    out = os.path.expanduser(a.out)
    os.makedirs(out, exist_ok=True)
    if a.status:
        status(out); return
    if a.pbf:
        process(os.path.expanduser(a.pbf), out, a.name); return
    states = US_STATES if a.all_us else (a.states or [])
    if not states:
        ap.error("give --states, --all-us or --pbf")
    work = os.path.join(out, "_pbf")
    os.makedirs(work, exist_ok=True)
    for i, s in enumerate(states, 1):
        if s not in US_STATES and s not in ("puerto-rico", "us-virgin-islands"):
            log("unknown state %s, skipped" % s); continue
        if os.path.exists(os.path.join(out, "done_%s.json" % s)) and not a.rebuild:
            log("[%d/%d] %s already done" % (i, len(states), s)); continue
        dest = os.path.join(work, s + ".osm.pbf")
        try:
            log("[%d/%d] %s: downloading" % (i, len(states), s))
            download(GEOFABRIK % s, dest)
            process(dest, out, s)
        except KeyboardInterrupt:
            log("stopped; run the same command again to continue"); sys.exit(1)
        except Exception as ex:
            log("[%s] FAILED: %s (it will be retried next time)" % (s, str(ex)[:200]))
        finally:
            try:
                os.remove(dest)
            except OSError:
                pass
    status(out)


if __name__ == "__main__":
    main()
