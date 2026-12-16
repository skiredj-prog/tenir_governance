#!/usr/bin/env python3
"""Verificateur mecanique RV-003 D0BC (brouillon, 29/11/2026). Ecrit par Claude (IA), non relu.

Ne fait que relire des fichiers : il n'importe ni n'execute le sujet, le harnais ni le candidat.
Stdlib uniquement. Les bases SQLite sont ouvertes en lecture seule, sur une copie d'extraction.
Il ne remplace ni un temoin humain independant ni une qualification.

Usage : python3 -I verify_rv003_d0bc.py <archive.zip> <sidecar.sha256.json> <rapport.json> [--selftest]
Codes de sortie : 0 INTEGRITY_VERIFIED ; 1 INTEGRITY_CHECK_FAILED ; 2 INTEGRITY_VERIFIED_WITH_TRACE_FINDING.
Aucune etiquette ne qualifie la causalite, la conformite ni la production.
NON COUVERT : signatures Ed25519, justesse des oracles, garde des cles, rejeu du sujet.
"""
import hashlib, json, os, shutil, sqlite3, sys, tempfile, zipfile
from pathlib import Path

PEM = (b"-----BEGIN PRIVATE KEY", b"-----BEGIN EC PRIVATE KEY", b"-----BEGIN RSA PRIVATE KEY",
       b"-----BEGIN OPENSSH PRIVATE KEY")


def sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def safe_extract(zpath, dest):
    dest = Path(dest).resolve()
    with zipfile.ZipFile(zpath) as z:
        for i in z.infolist():
            t = (dest / i.filename).resolve()
            if dest not in t.parents and t != dest:
                raise ValueError("chemin hors destination : " + i.filename)
        z.extractall(dest)
    kids = [p for p in dest.iterdir()]
    return kids[0] if len(kids) == 1 and kids[0].is_dir() else dest


def check_zip(zpath, sidecar):
    sc = json.load(open(sidecar))
    sha, size = sha256_file(zpath), os.path.getsize(zpath)
    ok = sha == sc.get("zip_sha256") and size == sc.get("zip_bytes")
    return ok, {"sha256": sha, "bytes": size, "sidecar_sha256": sc.get("zip_sha256"),
                "sidecar_bytes": sc.get("zip_bytes"), "sidecar_entries": sc.get("manifest_entries")}


def check_manifest(root, expected_entries):
    mf = root / "MANIFEST.sha256"
    entries, bad, missing = {}, [], []
    for line in mf.read_text().splitlines():
        if not line.strip():
            continue
        h, _, rel = line.partition("  ")
        entries[rel.strip()] = h.strip()
    for rel, h in entries.items():
        p = root / rel
        if not p.is_file():
            missing.append(rel)
        elif sha256_file(p) != h:
            bad.append(rel)
    on_disk = {str(p.relative_to(root)).replace(os.sep, "/") for p in root.rglob("*") if p.is_file()}
    extra = sorted(on_disk - set(entries) - {"MANIFEST.sha256"})
    ok = not bad and not missing and not extra and (expected_entries is None or len(entries) == expected_entries)
    return ok, {"entries": len(entries), "mismatches": bad[:5], "missing": missing[:5], "not_in_manifest": extra[:5]}


def find_oks(o, path=""):
    if isinstance(o, dict):
        if o.get("ok") is False:
            yield path
        for k, v in o.items():
            yield from find_oks(v, path + "/" + k)
    elif isinstance(o, list):
        for i, v in enumerate(o):
            yield from find_oks(v, path + f"[{i}]")


def load_results(root):
    out = []
    for p in sorted((root / "TESTS").rglob("result.json")):
        out.append((p, json.load(open(p))))
    return out


def check_results(root, run_id):
    res = load_results(root)
    fails, verdicts = [], {}
    for p, r in res:
        v = r.get("result")
        verdicts[v] = verdicts.get(v, 0) + 1
        if v != "PASS" or r.get("evaluation", {}).get("verdict") != "PASS" or r.get("run_id") != run_id:
            fails.append(r.get("subcase"))
        elif list(find_oks(r.get("evaluation", {}))):
            fails.append(r.get("subcase"))
    cov = json.load(open(root / "PRODUCER" / "test_coverage.json"))
    fin = json.load(open(root / "PRODUCER" / "RUN_FINISHED.json"))
    tests = sorted({r.get("test") for _, r in res})
    ok = (not fails and verdicts == cov.get("by_result") == fin.get("by_result")
          and len(res) == sum(cov["by_result"].values()) and not cov.get("not_run"))
    return ok, {"subcases": len(res), "tests": len(tests), "by_result": verdicts, "claimed": fin.get("by_result"),
                "failing": fails[:10]}, res


def receiver_dbs(root):
    return sorted(root.glob("TESTS/**/snapshots/after/receiver/receiver.sqlite3"))


def n_effects(p):
    return ro(p).execute("select count(*) from effects").fetchone()[0] if p.is_file() else 0


def ro(p):
    return sqlite3.connect("file:" + str(p) + "?mode=ro&immutable=1", uri=True)


def check_stores(root, res):
    tot = {"effects": 0, "consumptions": 0}
    bad, integrity = [], 0
    by_lab = {}
    for db in receiver_dbs(root):
        c = ro(db)
        if c.execute("pragma integrity_check").fetchone()[0] != "ok":
            bad.append(str(db.relative_to(root)) + ": integrity")
        integrity += 1
        e = {r[0] for r in c.execute("select op_key from effects")}
        k = {r[0] for r in c.execute("select op_key from consumptions")}
        ne = c.execute("select count(*) from effects").fetchone()[0]
        nk = c.execute("select count(*) from consumptions").fetchone()[0]
        com = c.execute("select count(*) from ops where state='COMMITTED'").fetchone()[0]
        if e - k:
            bad.append(str(db.relative_to(root)) + ": effet sans consommation")
        if ne != nk or ne != com:
            bad.append(str(db.relative_to(root)) + f": effets {ne} consommations {nk} COMMITTED {com}")
        tot["effects"] += ne
        tot["consumptions"] += nk
        lab = db.parents[3]
        by_lab[str(lab.relative_to(root))] = ne - n_effects(lab / "snapshots" / "before" / "receiver" / "receiver.sqlite3")
    # Regle de lecture (interpretation du verificateur, a relire) : la somme des effets ajoutes
    # entre les instantanes before et after de tous les labs du sous-cas doit egaler effects_total,
    # plus effects_at_first_receiver quand le harnais compte a part le recepteur donneur (T08-c).
    compared = 0
    for p, r in res:
        labs, o = r.get("labs", []), r.get("observed", {})
        obs = o.get("effects_total_including_donor", o.get("effects_total"))
        if obs is None or not labs:
            continue
        if "effects_total_including_donor" not in o:
            obs += o.get("effects_at_first_receiver", 0)
        s = sum(by_lab.get(l, 0) for l in labs)
        compared += 1
        if s != obs:
            bad.append(f"{r.get('subcase')}: effets declares {obs} contre delta des bases {s}")
    return not bad, {"receiver_dbs": integrity, **tot, "subcases_compared": compared, "problems": bad[:10]}


def check_causal(root):
    findings = []
    for db in receiver_dbs(root):
        c = ro(db)
        rows = c.execute("select event_id,object_id,object_revision,prev_event_id from causal_log "
                         "order by object_id,object_revision,event_id").fetchall()
        objs = {}
        for eid, oid, rev, prev in rows:
            objs.setdefault(oid, []).append((rev, eid, prev))
        for oid, evs in objs.items():
            evs.sort()
            for i, (rev, eid, prev) in enumerate(evs):
                want = None if i == 0 else evs[i - 1][1]
                if rev != i + 1 or prev != want:
                    findings.append({"lab": str(db.parents[3].relative_to(root)), "object": oid,
                                     "revision": rev, "event_id": eid, "prev_event_id": prev,
                                     "attendu": want})
    return not findings, {"violations": findings[:10], "count": len(findings)}


def check_leaks(root):
    hits = []
    for p in root.rglob("*"):
        if p.is_file() and p.name != "verify_rv003_d0bc.py":
            b = p.read_bytes()
            if any(m in b for m in PEM):
                hits.append(str(p.relative_to(root)))
    return not hits, {"files_with_private_key_header": hits[:5]}


def check_candidate(root):
    sha = (root / "CANDIDATE" / "CANDIDATE_SHA").read_text().strip()
    v = (root / "PRODUCER" / "VERDICT.md").read_text()
    return len(sha) == 40 and sha in v, {"candidate_sha": sha, "in_verdict": sha in v}


def verify_dir(root, run_id):
    rep = {}
    ok_m, rep["manifest"] = check_manifest(root, None)
    ok_r, rep["resultats"], res = check_results(root, run_id)
    ok_s, rep["stores"] = check_stores(root, res)
    ok_l, rep["fuites_cles"] = check_leaks(root)
    ok_c, rep["candidat"] = check_candidate(root)
    ok_t, rep["chaine_causale"] = check_causal(root)
    hard = {"manifest": ok_m, "resultats": ok_r, "stores": ok_s, "fuites_cles": ok_l, "candidat": ok_c}
    return hard, ok_t, rep


def selftest(root, run_id):
    """Chaque mutation doit faire echouer le controle attendu ; la copie intacte doit passer."""
    exp = []
    def run(name, fn, want):
        tmp = Path(tempfile.mkdtemp(prefix="rv3mut_"))
        d = tmp / "r"
        shutil.copytree(root, d)
        fn(d)
        hard, causal_ok, _ = verify_dir(d, run_id)
        failed = [k for k, v in hard.items() if not v] + ([] if causal_ok else ["chaine_causale"])
        exp.append({"mutation": name, "attendu": want, "echecs": failed, "refusee": want in failed})
        shutil.rmtree(tmp)
    def flip(d):
        p = next((d / "TESTS").rglob("test_definition.json")); p.write_bytes(p.read_bytes() + b" ")
    def fail_result(d):
        p = next((d / "TESTS").rglob("result.json")); r = json.load(open(p)); r["result"] = "FAIL"; json.dump(r, open(p, "w"))
    def drop_consumption(d):
        db = [p for p in receiver_dbs(d) if sqlite3.connect(str(p)).execute("select count(*) from consumptions").fetchone()[0]][0]
        c = sqlite3.connect(str(db)); c.execute("delete from consumptions"); c.commit(); c.close()
    def key(d):
        (d / "KEYS" / "x.pem").write_bytes(b"-----BEGIN PRIVATE KEY-----\nAAAA\n")
    def cand(d):
        (d / "CANDIDATE" / "CANDIDATE_SHA").write_text("0" * 40)
    run("octet ajoute a un fichier de l'archive", flip, "manifest")
    run("un sous-cas passe a FAIL", fail_result, "resultats")
    run("consommations effacees", drop_consumption, "stores")
    run("cle privee dans l'archive", key, "fuites_cles")
    run("SHA du candidat falsifie", cand, "candidat")
    return exp


def main(argv):
    if len(argv) < 4:
        print(__doc__); return 64
    zpath, sidecar, out = argv[1], argv[2], argv[3]
    rep = {"outil": "verify_rv003_d0bc.py", "outil_sha256": sha256_file(__file__),
           "python": sys.version.split()[0], "sqlite": sqlite3.sqlite_version,
           "gel": "verificateur ecrit le 29/11/2026, apres le run du 18/11 : il n'a pas ete gele avant le run",
           "non_couvert": [
        "signatures Ed25519", "justesse des oracles", "garde des cles (D-26)", "rejeu du sujet"]}
    ok_z, rep["archive"] = check_zip(zpath, sidecar)
    work = Path(tempfile.mkdtemp(prefix="rv3_"))
    root = safe_extract(zpath, work)
    run_id = root.name
    hard, ok_t, detail = verify_dir(root, run_id)
    rep.update(detail)
    hard = {"archive": ok_z, **hard}
    rep["controles"] = hard
    rep["constat_trace"] = not ok_t
    if "--selftest" in argv:
        rep["preuve_de_refus"] = selftest(root, run_id)
        rep["refus_attendus_obtenus"] = all(m["refusee"] for m in rep["preuve_de_refus"])
    # Decision PMO du 2/12/2026 : l'integrite verifiee ne qualifie jamais la causalite.
    rep["etiquette"] = ("INTEGRITY_CHECK_FAILED" if not all(hard.values()) else
                        "INTEGRITY_VERIFIED_WITH_TRACE_FINDING" if not ok_t else "INTEGRITY_VERIFIED")
    rep["causalite"] = {"qualification": "NON_QUALIFIEE", "ecart_causal_ouvert": not ok_t,
                        "note": "les controles d'integrite ne ferment aucun ecart de causalite"}
    json.dump(rep, open(out, "w"), indent=1, ensure_ascii=False, sort_keys=True)
    shutil.rmtree(work)
    print(json.dumps({k: rep[k] for k in ("controles", "constat_trace", "etiquette")}, ensure_ascii=False))
    return 1 if not all(hard.values()) else (2 if not ok_t else 0)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
