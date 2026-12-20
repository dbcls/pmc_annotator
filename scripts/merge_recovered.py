#!/usr/bin/env python3
# merge_recovered.py — replace the full role column-set on error/missing rows.
import argparse, csv

ROLE_COLS = ["role", "role_source", "role_confidence", "evidence_span", "model", "note"]

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--usage-roles", required=True)
    ap.add_argument("--recovered", required=True)     # role_llm_run output, same 10-col schema
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    # key (doc_id,id) -> recovered row
    rec = {}
    with open(args.recovered) as f:
        for r in csv.DictReader(f, delimiter="\t"):
            rec[(r["doc_id"], r["id"])] = r

    with open(args.usage_roles) as f:
        rows = list(csv.DictReader(f, delimiter="\t"))
        fields = list(rows[0].keys())

    n_fix = n_still = 0
    for r in rows:
        if r["role"] not in ("error", "missing"):
            continue
        rr = rec.get((r["doc_id"], r["id"]))
        if rr and rr.get("role") not in ("error", "missing", "", None):
            for c in ROLE_COLS:
                if c in rr:
                    r[c] = rr[c]
            # provenance marker without inventing a new role_source value
            note = (r.get("note") or "").strip()
            r["note"] = (note + "; " if note else "") + "recovered_rechunk"
            n_fix += 1
        else:
            n_still += 1

    with open(args.out, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, delimiter="\t")
        w.writeheader(); w.writerows(rows)
    print(f"recovered {n_fix} rows | still error/missing: {n_still} -> {args.out}")

if __name__ == "__main__":
    main()
