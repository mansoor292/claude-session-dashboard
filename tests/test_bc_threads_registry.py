"""Registry safety: bc-threads must never turn a registry it cannot read into an empty one.
Run: python3 tests/test_bc_threads_registry.py bin/bc-threads"""
import json, os, sys, subprocess, tempfile, importlib.machinery, types, multiprocessing as mp

BIN = sys.argv[1]
def mod(store):
    os.environ["BC_THREADS_FILE"] = store
    src = open(BIN).read().split("\nif __name__")[0]
    # stop before argparse wiring: exec only up to the CLI section
    src = src.split("\nsub = ")[0] if "\nsub = " in src else src
    m = types.ModuleType("bct"); m.__file__ = BIN
    exec(compile(src, BIN, "exec"), m.__dict__)
    return m

def full(n=120):
    return {"places": {str(i): {"session": "s%d" % i, "project": "p"} for i in range(n)},
            "client_docs": {"1": "/x.md"}, "hooks": {}, "parents": {}, "pings": {}, "orphans": {}}

def t_corrupt_not_empty(d):
    store = os.path.join(d, "reg.json"); open(store, "w").write('{"places": {"1": {"sess')
    m = mod(store)
    try:
        reg = m.load()
    except SystemExit:
        return True, "load refused a half-written file"
    return False, "load returned a registry with %d places from a half-written file" % len(reg["places"])

def t_shrink_refused(d):
    store = os.path.join(d, "reg.json"); json.dump(full(), open(store, "w"))
    m = mod(store)
    try:
        m.save({"places": {"a": {}, "b": {}}})
    except SystemExit:
        return len(json.load(open(store))["places"]) == 120, "save refused 120 -> 2"
    return False, "save replaced 120 places with %d" % len(json.load(open(store))["places"])

def _worker(args):
    store, i = args
    m = mod(store)
    for _ in range(40):
        try:
            r = m.load(); r["places"]["w%d" % i] = {}; m.save(r)
        except SystemExit:
            pass
    return True

def t_concurrent_saves_stay_valid(d):
    store = os.path.join(d, "reg.json"); json.dump(full(), open(store, "w"))
    with mp.Pool(12) as p: p.map(_worker, [(store, i) for i in range(12)])
    reg = json.load(open(store))
    ok = len(reg["places"]) >= 120 and reg.get("client_docs")
    return bool(ok), "after 480 racing saves: %d places, client_docs %s" % (len(reg["places"]), bool(reg.get("client_docs")))

def t_missing_is_empty(d):
    m = mod(os.path.join(d, "none.json")); r = m.load()
    return r["places"] == {}, "missing file loads as empty"

fails = 0
for t in (t_corrupt_not_empty, t_shrink_refused, t_concurrent_saves_stay_valid, t_missing_is_empty):
    with tempfile.TemporaryDirectory() as d:
        ok, msg = t(d)
    print(("PASS " if ok else "FAIL ") + t.__name__ + ": " + msg); fails += (not ok)
sys.exit(1 if fails else 0)
