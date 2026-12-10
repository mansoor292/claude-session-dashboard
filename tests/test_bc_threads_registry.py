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

def t_interleaved_writers_keep_both(d):
    """A reply and the sweep each load, change different things, save: neither change is lost."""
    store = os.path.join(d, "reg.json")
    base = full(); base["places"]["0"]["ours"] = [1]; base["places"]["gone"] = {"session": "x"}
    base["mention_last_id"] = 100
    json.dump(base, open(store, "w"))
    a, b = mod(store), mod(store)
    ra = a.load(); rb = b.load()
    places_ref = ra["places"]                         # a caller holding a sub-dict across save
    rb["places"]["new-b"] = {"session": "b"}          # B tracks a place
    rb["places"]["0"]["ours"].append(2)               # B records a posted comment
    del rb["places"]["gone"]                          # B untracks a place
    rb["mention_last_id"] = 150                       # B moves the watermark on
    b.save(rb)
    ra["places"]["new-a"] = {"session": "a"}          # A, from its stale copy
    ra["places"]["0"]["ours"].append(3)
    ra["mention_last_id"] = 120
    a.save(ra)
    places_ref["after"] = {"session": "a"}            # A keeps using its reference, saves again
    a.save(ra)
    r = json.load(open(store)); p = r["places"]
    probs = []
    if "new-b" not in p: probs.append("B's new place lost")
    if "new-a" not in p: probs.append("A's new place lost")
    if "after" not in p: probs.append("A's change after its first save lost")
    if "gone" in p: probs.append("B's untrack undone")
    if sorted(p["0"].get("ours") or []) != [1, 2, 3]: probs.append("ours=%s, want [1,2,3]" % p["0"].get("ours"))
    if r.get("mention_last_id") != 150: probs.append("watermark %s, want 150" % r.get("mention_last_id"))
    return not probs, "; ".join(probs) or "both writers' changes kept, untrack kept, watermark never moves back"

def _adder(args):
    store, i = args
    m = mod(store)
    for j in range(15):
        r = m.load(); r["places"]["w%d-%d" % (i, j)] = {}; m.save(r)
    return True

def t_racing_adds_all_kept(d):
    store = os.path.join(d, "reg.json"); json.dump(full(), open(store, "w"))
    with mp.Pool(8) as p: p.map(_adder, [(store, i) for i in range(8)])
    got = [k for k in json.load(open(store))["places"] if k.startswith("w")]
    return len(got) == 120, "8 processes x 15 tracks at once: %d of 120 kept" % len(got)

def t_client_doc_path_is_absolute(d):
    """A session in its worktree registers docs/clients/x.md: other cwds must still find it."""
    store = os.path.join(d, "reg.json"); json.dump(full(), open(store, "w"))
    os.makedirs(os.path.join(d, "wt", "docs", "clients")); open(os.path.join(d, "wt", "docs", "clients", "x.md"), "w").write("# x\n")
    env = dict(os.environ, BC_THREADS_FILE=store)
    subprocess.run([sys.executable, os.path.abspath(BIN), "client-doc", "777", "docs/clients/x.md"],
                   cwd=os.path.join(d, "wt"), env=env, capture_output=True, text=True, timeout=60)
    got = json.load(open(store)).get("client_docs", {}).get("777")
    return bool(got) and os.path.isabs(got) and os.path.isfile(got), "stored %r" % got

def t_transcript_no_double_append(d):
    """The sweep and a session's sync both read last_id 0 and both append: one copy only."""
    m = mod(os.path.join(d, "reg.json"))
    m.TRDIR = d
    m.is_campfire = lambda reg, tid: False
    m.opening_record = lambda *a, **k: {}
    m.thread_comments = lambda p, t: [{"id": 5, "content": "hi", "creator": {"name": "C"}, "created_at": "2026-12-09T15:22"},
                                       {"id": 6, "content": "more", "creator": {"name": "C"}, "created_at": "2026-12-09T15:23"}]
    r1, r2 = {}, {}                                   # two processes, both stale
    m.sync_transcript(r1, "1", "900"); m.sync_transcript(r2, "1", "900")
    txt = open(os.path.join(d, "900.md")).read()
    n5, n6 = txt.count("\n#### 5 "), txt.count("\n#### 6 ")
    return n5 == 1 and n6 == 1, "comment 5 written %d time(s), comment 6 %d" % (n5, n6)

def t_todo_opening_has_description(d):
    """A to-do's ask is its description; its content is only the title."""
    m = mod(os.path.join(d, "reg.json"))
    m.TRDIR = d
    m.is_campfire = lambda reg, tid: False
    m.thread_comments = lambda p, t: []
    m.opening_record = lambda *a, **k: {"id": 901, "content": "Update the codes", "_what": "to-do",
                                         "description": "<div>Codes: C83CM, C83FB</div>",
                                         "creator": {"name": "AI"}, "created_at": "2026-12-10T15:24"}
    m.sync_transcript({}, "1", "901")
    txt = open(os.path.join(d, "901.md")).read()
    return "C83CM" in txt and "Update the codes" in txt, "to-do body in transcript: %s" % ("C83CM" in txt)

fails = 0
for t in (t_corrupt_not_empty, t_shrink_refused, t_concurrent_saves_stay_valid, t_missing_is_empty,
          t_interleaved_writers_keep_both, t_racing_adds_all_kept, t_client_doc_path_is_absolute,
          t_transcript_no_double_append, t_todo_opening_has_description):
    with tempfile.TemporaryDirectory() as d:
        ok, msg = t(d)
    print(("PASS " if ok else "FAIL ") + t.__name__ + ": " + msg); fails += (not ok)
sys.exit(1 if fails else 0)
