#!/usr/bin/env python3
# recover_rechunk.py — re-chunk only the error-doc payloads by a token budget.
# Reuses the existing payload file so system_text / «» marking / fields stay identical.
import argparse, json, re, math, csv

BLOCK_SPLIT = re.compile(r'(?=\[\d+\]\s+id=")')
ID_IN_BLOCK = re.compile(r'id="([^"]+)"')
#WINDOW_LINE = re.compile(r'(?m)^(window:\s*)(.*)$')
WINDOW_RE = re.compile(r'(window:\s*)(.*)\Z', re.S)   # window: から末尾まで（改行跨ぎ）
MAN = re.compile(r'(Identifiers to classify[^"]*?:\s*)((?:"[^"]+"\s*,?\s*)+)(.*)\Z', re.S)

def split_user_text(ut):
    m = re.search(r'\[\d+\]\s+id="', ut)
    if not m:
        return ut, []
    return ut[:m.start()], [p for p in BLOCK_SPLIT.split(ut[m.start():]) if p.strip()]

def bid(block):
    m = ID_IN_BLOCK.search(block); return m.group(1) if m else None

def renumber(blocks):
    return [re.sub(r'^\[\d+\]', f'[{i}]', b, count=1) for i, b in enumerate(blocks, 1)]

def est_tok(s, cpt): return math.ceil(len(s) / cpt)

def truncate_window(block, keep_chars):
    """window: 以降（複数行可）を «…» 中心に keep_chars へ切り詰める。"""
    m = WINDOW_RE.search(block)
    if not m:
        return block
    head, body = m.group(1), m.group(2)
    if len(body) <= keep_chars:
        return block
    c = body.find('«')
    if c < 0:
        c = len(body) // 2
    half = keep_chars // 2
    a = max(0, c - half); b = min(len(body), c + half)
    snip = body[a:b]
    if a > 0:  snip = '… ' + snip
    if b < len(body):  snip = snip + ' …'
    out = block[:m.start()] + head + snip
    return out if out.endswith("\n") else out + "\n"

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--payloads", required=True)        # llm_payloads_pmc000.jsonl
    ap.add_argument("--error-keys", required=True)       # error_keys.tsv (doc_id,dataset,id)
    ap.add_argument("--out", required=True)              # recovered_payloads_pmc000.jsonl
    ap.add_argument("--chars-per-tok", type=float, default=1.5)  # accession-soup ~1.5
    ap.add_argument("--server-max", type=int, default=16384)
    ap.add_argument("--safety", type=float, default=0.88)        # headroom under server-max
    ap.add_argument("--max-entities-cap", type=int, default=12)  # hard ceiling per chunk
    # --- argparse に追加 ---
    ap.add_argument("--window-chars", type=int, default=0)      # >0: 全ブロックの window: を実寸で切詰め
    ap.add_argument("--only-error-blocks", action="store_true") # error id のブロックだけ残す（成功行を再送しない）
    # --- argparse に追加 ---
    ap.add_argument("--out-per-ent", type=int, default=160)  # 1エンティティあたり出力トークン
    ap.add_argument("--min-out",     type=int, default=256)  # チャンク最低出力トークン
    args = ap.parse_args()

    # (doc_id, id) that errored
    err = set()
    with open(args.error_keys) as f:
        for r in csv.DictReader(f, delimiter="\t"):
            err.add((r["doc_id"], r["id"]))

    budget_tok = int(args.server_max * args.safety)
    n_in = n_out = n_docs = 0
    docs_seen = set()
    with open(args.payloads) as fin, open(args.out, "w") as fout:
        for line in fin:
            p = json.loads(line)
            doc = p["doc_id"]
            exp = p.get("expected_ids", [])
            hit = [i for i in exp if (doc, i) in err]
            if not hit:
                continue
            n_in += 1; docs_seen.add(doc)

            sys_t   = p["system_text"]
            ents    = {e["id"]: e for e in p.get("entities", [])}
            n0      = max(1, p.get("n_entities", 1))
            per_ent_mt = max(60, math.ceil(p.get("max_tokens", 180) / n0))
            sys_tok = est_tok(sys_t, args.chars_per_tok)

            ut = p["user_text"]
            mm = MAN.search(ut)                       # 末尾の output-keys マニフェストを分離
            man_prefix, man_suffix = (mm.group(1), mm.group(3)) if mm else (None, None)
            ut_blocks = ut[:mm.start()] if mm else ut

            preamble, blocks = split_user_text(ut_blocks)
            if args.only_error_blocks:
                blocks = [b for b in blocks if (doc, bid(b)) in err]
            if args.window_chars > 0:
                blocks = [truncate_window(b, args.window_chars) for b in blocks]
            if not blocks:
                continue
            pre_tok = est_tok(preamble, args.chars_per_tok)

            def manifest(ids):
                if man_prefix is None:
                    return ""
                return man_prefix + ", ".join(f'"{i}"' for i in ids) + man_suffix

            def fits(cur, nxt):
                k = len(cur) + 1
                cand = [bid(b) for b in cur + [nxt]]
                body = preamble + "".join(renumber(cur + [nxt])) + manifest(cand)
                return sys_tok + est_tok(body, args.chars_per_tok) + per_ent_mt * k <= budget_tok \
                       and k <= args.max_entities_cap

            chunks, cur = [], []
            for b in blocks:
                lone = sys_tok + pre_tok + est_tok(b, args.chars_per_tok) + per_ent_mt
                if lone > budget_tok:
                    keep = int((budget_tok - sys_tok - pre_tok - per_ent_mt) * args.chars_per_tok)
                    b = truncate_window(b, max(200, keep))
                if cur and not fits(cur, b):
                    chunks.append(cur); cur = []
                cur.append(b)
            if cur:
                chunks.append(cur)

            for c in chunks:
                rc  = renumber(c)
                ids = [bid(b) for b in rc]
                out = {
                    "doc_id": doc, "tier": p.get("tier"),
                    "n_entities": len(ids), "expected_ids": ids,
                    "entities": [ents[i] for i in ids if i in ents],
                    "system_text": sys_t,
                    "user_text": preamble + "".join(rc) + manifest(ids),
                    "max_tokens": max(args.min_out, args.out_per_ent * len(ids)),
                }
                fout.write(json.dumps(out, ensure_ascii=False) + "\n")
                n_out += 1

    print(f"selected {n_in} error payloads across {len(docs_seen)} docs "
          f"-> wrote {n_out} re-chunked payloads to {args.out}")

if __name__ == "__main__":
    main()
