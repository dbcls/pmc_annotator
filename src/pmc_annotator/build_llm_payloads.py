"""
build_llm_payloads.py — 役割判定 部品(b1): doc-level LLM ペイロードビルダ + コスト見積り
                        [API を呼ばない]

role_prelim_*.tsv(to_llm=1) + windows.jsonl を doc 単位に束ね、Messages API 形の
リクエストを llm_payloads.jsonl に出力。system(ルーブリック)は prompt cache 前提で
全 doc 共通。トークン概算と(価格指定時の)コストを stderr に表示。実呼び出しは (b2)。

チャンク分割は「エンティティ件数」ではなく「トークン予算」で行う(密なアクセッション
羅列での context 溢れ / 出力途切れ / Timeout を構造的に回避)。窓は «...» マーカーを
中心に切り詰める。出力キーのマニフェストは常にそのチャンクの ID だけで生成する。
"""
from __future__ import annotations
import argparse, csv, json, sys
from collections import defaultdict, Counter

DEPOSIT_CLASSES = {"deposited_research_record", "deposited_entity_registry"}

# ---- ルーブリック(system, prompt cache 対象。全 doc 共通) ----
RUBRIC = """\
You classify how each referenced database identifier is used IN THIS PAPER.
Assign exactly one role per identifier:

- "generated": THIS paper's study produced the data/record and registered/deposited it.
  Signals: Data Availability / Accession Numbers sections; "deposited", "submitted",
  "we generated/sequenced", "the following data were generated", "has been deposited".
  Credit goes to this paper's authors.
- "used": a pre-existing dataset, reference resource, or biological material (a
  strain/organism, cell line, or clone) is taken as input/material for this study.
  Signals: "downloaded/obtained/retrieved from",
  "reanalyzed", "we used data from", "publicly available data ... we compared to",
  aligning/mapping to a reference genome/assembly, or using it as the query/reference.
  Also "used" when an accession identifies a gene/transcript/protein/miRNA whose
  SEQUENCE this study consumes as experimental material — designing primers, probes,
  siRNA/shRNA or guides; cloning/subcloning or building a plasmid/construct; or as the
  reference for mutation/polymorphism/variant detection — EVEN when written
  parenthetically as "GeneName (accession NM_...)". Likewise, obtaining a biological
  material — a strain/organism, cell line, or clone — by its registry/accession ID and
  then using it in the experiments is "used".
  Credit goes to the ORIGINAL depositor.
- "mentioned": the identifier only NAMES or CITES an entity, with NO use of its
  sequence/data and NO acquisition/use of it as material in THIS paper. Includes: naming
  a gene/protein/domain by its accession; stating a property/annotation of it (e.g.
  "X (NM_...) lacks an intron"); a pointer to where a protocol/record is described
  (e.g. "procedure is described in GEO sample GSM..."); examples; related-work
  citations; a BLAST/search HIT reported as a result; database or tool descriptions.

Rules:
- Decide from the WINDOW TEXT. The «...» markers show the exact identifier occurrence.
- A "prior" may be given per identifier. Treat it as a weak hint only; the window text
  overrides it. If the window contradicts the prior, follow the window.
- "publicly available" is ambiguous: if the paper produced the data and made it available
  -> "generated"; if the paper used available data made by others -> "used".
- Reference-resource use (aligned/mapped to a genome, used as query/reference) -> "used".
  Merely being named or annotated as a domain/family -> "mentioned".
- evidence_span: a short quote (<= 15 words) copied from the window that justifies the role.
- confidence: 0.0-1.0.

Examples:
- "GAPDH («NM_204305») ggagtcaacggatttggcc" (primer from the sequence) -> used
- "siRNAs targeting c-Met (accession no. «NM_000245»)" -> used
- "BACE(-/-) mice («MGI:2389228») were obtained from Jackson Laboratory" -> used
- "LAMA2 («NM_000426»), lacking an intron in mouse" -> mentioned
- "procedure is fully described in sample series «GSM162978» in the GEO" -> mentioned
- "the IUPAC name for abietic acid («CHEBI:28987») is ..." -> mentioned

Return ONLY a JSON object of this exact shape, no prose, no markdown fences:
{"results": [{"id": "<identifier>", "role": "generated|used|mentioned", "evidence_span": "<<=15 words from the window>", "confidence": 0.0}]}
Include exactly one results entry for every identifier in the INPUT, copying the identifier string verbatim into "id".
"""


def est_tokens(s: str, cpt: float = 4.0) -> int:
    # 英語ルーブリックは ~4文字/tok。密なアクセッション羅列は cpt を下げて渡す。
    return int(len(s) / cpt) + 1


_MARK = "«"
def truncate_window_centered(text: str, keep: int) -> str:
    """«...» を中心に keep 文字へ切り詰める(改行を含む本文もそのまま対象)。"""
    if keep <= 0 or len(text) <= keep:
        return text
    c = text.find(_MARK)
    if c < 0:
        c = len(text) // 2
    half = keep // 2
    a = max(0, c - half); b = min(len(text), c + half)
    snip = text[a:b]
    if a > 0:          snip = "… " + snip
    if b < len(text):  snip = snip + " …"
    return snip


def load_prelim(path):
    rows = {}
    with open(path, newline="") as f:
        for r in csv.DictReader(f, delimiter="\t"):
            if r.get("to_llm") != "1":
                continue
            rows[(r["doc_id"], r["dataset"], r["id"])] = {
                "class": r.get("class", ""),
                "prior": r.get("prior", "") or "none",
                "section_type": r.get("section_type", "") or "",
                "note": r.get("note", ""),
            }
    return rows


def load_best_windows(path):
    """(doc,dataset,id)->代表窓。gen_cue>use_cue>先頭 で1つ選ぶ。"""
    best = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            r = json.loads(line)
            if not r.get("matched"):
                continue
            key = (r["doc_id"], r["dataset"], r["id"])
            cur = best.get(key)
            score = (2 if r.get("gen_cue") else 0) + (1 if r.get("use_cue") else 0)
            if cur is None or score > cur[0]:
                best[key] = (score, r.get("window_text", ""), r.get("section_type", ""))
    return {k: (v[1], v[2]) for k, v in best.items()}


def build_user_text(entities):
    """doc 内の対象 entity 群 -> user メッセージ本文。
    末尾の出力キー・マニフェストは、渡された entities(=このチャンク)の ID だけで生成する。"""
    lines = ["Classify the role of each identifier below. Return the JSON object described "
             "in the system message.\n"]
    for i, e in enumerate(entities, 1):
        lines.append(
            f'[{i}] id="{e["id"]}"  database={e["dataset"]}  class={e["class"]}  '
            f'section={e["section_type"] or "?"}  prior={e["prior"]}\n'
            f'window: {e["window"]}\n'
        )
    ids = ", ".join(f'"{e["id"]}"' for e in entities)
    lines.append(f"\nIdentifiers to classify (output keys, all required): {ids}")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prelim", required=True, help="role_prelim_*.tsv")
    ap.add_argument("--windows", required=True, help="windows.jsonl")
    ap.add_argument("--out", required=True, help="出力 llm_payloads.jsonl")
    ap.add_argument("--model-upper", default="claude-sonnet-5", help="deposit 系 doc 用(仮)")
    ap.add_argument("--model-cheap", default="claude-haiku-4-5", help="derived 残余 doc 用(仮)")
    ap.add_argument("--max-window-chars", type=int, default=1500,
                    help="窓の最大長。«...» を中心に切り詰める(密な回は 1200 推奨)")
    ap.add_argument("--show", type=int, default=1, help="先頭 N doc の user 本文を stderr 表示")
    # 価格($/Mtok)。両方指定でコスト表示。未指定ならトークンのみ。
    ap.add_argument("--price-upper-in", type=float, default=None)
    ap.add_argument("--price-upper-out", type=float, default=None)
    ap.add_argument("--price-cheap-in", type=float, default=None)
    ap.add_argument("--price-cheap-out", type=float, default=None)
    ap.add_argument("--price-cache-mult", type=float, default=0.1,
                    help="キャッシュ読取の入力単価倍率(概算, 既定0.1)")
    # チャンク分割: トークン予算が主。件数は保険の上限。
    ap.add_argument("--max-entities-per-doc", type=int, default=40,
                    help="1リクエスト最大entity数(保険の上限。実質はトークン予算で分割)")
    ap.add_argument("--chars-per-tok", type=float, default=1.3,
                    help="user_text のトークン概算 文字/tok。密な羅列は ~1.3")
    ap.add_argument("--server-max", type=int, default=16384,
                    help="推論サーバの最大コンテキスト長")
    ap.add_argument("--safety", type=float, default=0.85,
                    help="入力+出力を server-max のこの割合以下に収める")
    ap.add_argument("--out-base", type=int, default=120, help="出力トークン基礎量")
    ap.add_argument("--out-per-ent", type=int, default=90, help="出力トークン/entity")
    ap.add_argument("--out-cap", type=int, default=4096, help="出力トークン上限")
    args = ap.parse_args()

    prelim = load_prelim(args.prelim)
    windows = load_best_windows(args.windows)

    # doc 単位に集約
    by_doc = defaultdict(list)
    miss = 0
    for (doc_id, dataset, ent_id), meta in prelim.items():
        win = windows.get((doc_id, dataset, ent_id))
        if win is None:
            miss += 1
            continue
        wtext = truncate_window_centered(win[0], args.max_window_chars)
        by_doc[doc_id].append({
            "id": ent_id, "dataset": dataset, "class": meta["class"],
            "prior": meta["prior"], "section_type": meta["section_type"] or win[1],
            "window": wtext,
        })

    rubric_tok = est_tokens(RUBRIC)  # 英語なので既定 cpt=4.0
    cnt = Counter()
    var_in = {"upper": 0, "cheap": 0}
    out_tok = {"upper": 0, "cheap": 0}
    n_docs = {"upper": 0, "cheap": 0}

    budget = int(args.server_max * args.safety)

    def out_budget(k):
        return min(args.out_cap, args.out_base + k * args.out_per_ent)

    def chunk_by_budget(ents):
        """rubric(system) + user_text + 出力予算 が budget 以下に収まるよう貪欲にパック。
        件数上限 --max-entities-per-doc も同時に満たす。"""
        chunks, cur = [], []
        for e in ents:
            trial = cur + [e]
            need = (rubric_tok
                    + est_tokens(build_user_text(trial), args.chars_per_tok)
                    + out_budget(len(trial)))
            if cur and (need > budget or len(trial) > args.max_entities_per_doc):
                chunks.append(cur); cur = [e]
            else:
                cur = trial
        if cur:
            chunks.append(cur)
        return chunks

    shown = 0
    max_in = 0
    with open(args.out, "w") as fo:
        for doc_id, all_entities in by_doc.items():
            for entities in chunk_by_budget(all_entities):
                tier = "upper" if any(e["class"] in DEPOSIT_CLASSES for e in entities) else "cheap"
                user_text = build_user_text(entities)
                n_ent = len(entities)
                max_out = out_budget(n_ent)
                in_tok = rubric_tok + est_tokens(user_text, args.chars_per_tok)
                max_in = max(max_in, in_tok + max_out)
                payload = {
                    "doc_id": doc_id, "tier": tier, "n_entities": n_ent,
                    "expected_ids": [e["id"] for e in entities],
                    "entities": [{"id": e["id"], "dataset": e["dataset"],
                                  "class": e["class"], "prior": e["prior"]} for e in entities],
                    "system_text": RUBRIC, "user_text": user_text, "max_tokens": max_out,
                }
                fo.write(json.dumps(payload, ensure_ascii=False) + "\n")
                cnt["docs"] += 1; cnt["entities"] += n_ent
                n_docs[tier] += 1
                var_in[tier] += est_tokens(user_text); out_tok[tier] += max_out
                if shown < args.show:
                    shown += 1
                    print(f"\n===== sample payload {shown} (doc={doc_id}, tier={tier}, "
                          f"entities={n_ent}) =====", file=sys.stderr)
                    print(user_text[:2000], file=sys.stderr)

    # ---- 集計 ----
    print("\n[summary]", file=sys.stderr)
    print(f"  docs={cnt['docs']}  entities={cnt['entities']}  "
          f"window欠落(スキップ)={miss}", file=sys.stderr)
    print(f"  rubric(system,共通)≈{rubric_tok} tok", file=sys.stderr)
    print(f"  最大(入力+出力)/payload ≈ {max_in} tok  (budget={budget} / server-max={args.server_max})",
          file=sys.stderr)
    if max_in > budget:
        print(f"  [WARN] budget 超過の payload あり。--max-window-chars を下げるか "
              f"--safety を上げてください。", file=sys.stderr)
    for tier in ("upper", "cheap"):
        print(f"  [{tier}] docs={n_docs[tier]}  可変入力≈{var_in[tier]} tok  "
              f"出力上限≈{out_tok[tier]} tok", file=sys.stderr)

    def cost(pin, pout, var, out, nd):
        if pin is None or pout is None:
            return None
        # キャッシュ: rubric は書込1回 + 読取(nd-1)回を概算。可変入力/出力は都度。
        cached_in = rubric_tok * (1 + (nd - 1) * args.price_cache_mult) + var
        naive_in = rubric_tok * nd + var
        c_cached = cached_in / 1e6 * pin + out / 1e6 * pout
        c_naive = naive_in / 1e6 * pin + out / 1e6 * pout
        return c_naive, c_cached

    total = 0.0
    have_price = False
    for tier, pin, pout in (("upper", args.price_upper_in, args.price_upper_out),
                            ("cheap", args.price_cheap_in, args.price_cheap_out)):
        c = cost(pin, pout, var_in[tier], out_tok[tier], n_docs[tier])
        if c:
            have_price = True
            print(f"  [{tier}] コスト概算: naive=${c[0]:.2f}  prompt-cache=${c[1]:.2f}",
                  file=sys.stderr)
            total += c[1]
    if have_price:
        print(f"  合計(cache適用)≈${total:.2f}", file=sys.stderr)
    else:
        print("  (価格未指定: --price-*-in/out $/Mtok を渡すとコスト概算を表示)",
              file=sys.stderr)


if __name__ == "__main__":
    main()
