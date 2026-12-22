# 再走行ランブック — insdc 再分類 ＋ PR#4 preprocess 改善の反映

対象: 役割判定パイプラインを、PR#4（`main` 取り込み済み）の **preprocess/パターン/アノテータ改善**と
**`build_metrics` の DB_CLASS 再分類（`insdc` → `deposited_research_record`）**を折り込んだ状態で、
実現可能性サブセット **pmc000（shard `0:1000`）** に対して抽出から再走行する手順。

- 前提ブランチ: **`main`（`d6690da` 以降）**。insdc 再分類も preprocess 改善もコードに入っているので、
  **抽出から通して走らせれば両方が自動的に効く**。preprocess が変わった以上、旧 parquet のオフセットは
  使えないため **再抽出が必須**。
- 実行環境: LLM 実行マシン（vLLM/Qwen3.6-27B）。出力（parquet/tsv/jsonl/html）はリポジトリ外に置く。
- データフロー:
  `phase_regex_togoid → build_candidates → verify_t2 → verify_t3 → build_metrics → build_windows → role_prepass → build_llm_payloads → role_llm_run → (eval)`

> プレースホルダ: `<OUT>`=抽出出力ルート、`~/PMC_xml`=OA XML ルート、`<oa_file_list.csv>`=OA メタ一覧。

---

## 0. 事前チェック（加算性・安い regression）

PR#4 の抽出変更（preprocess＋`togoid_extract_patterns.yaml`＋`togoid_annotator.py`＋`phase_regex_togoid.py`）が
gold 文書上で **純粋に加算的（新規回収あり・損失なし）** かを先に確認する。

```bash
PMC_XML_ROOT=~/PMC_xml  bash step0_additivity_check.sh
```

- `step0_additivity_check.sh` は pre-PR#4（`bb1d0e9^1`）を git worktree に取り出し、
  現 `main` と同じ gold 文書を各版のコード・パターンで抽出して
  アクセッション集合 `(doc_id, db, identifier)` を差分する。
- 出力: `step0_additivity_out/{recovered,lost}.tsv`。
- **判定**
  - `LOST = 0` → 加算的。**本走行（§1）へ進む**。
  - `LOST > 0` → `lost.tsv` を DB 別に精査。PR#4 はパターンも締めているので、
    脱落＝必ずしも悪ではない（旧の偽陽性の意図的除去の可能性）。妥当な除去か本当の取りこぼしかを判断してから進む。

---

## 1. 抽出（現行 preprocess・CPU）

```bash
python -m pmc_annotator.phase_regex_togoid run \
  --plan ./data/oa/phase1/shard_plan.json \
  --global-range 0:1000 \
  --output <OUT> \
  --workers 64
# --patterns 省略時は同梱の togoid_extract_patterns.yaml を自動使用
```

出力: `<OUT>/accession_annotations_togoid/shard_*.parquet`（offset 等のメタのみ・本文なし）。

## 2. 候補生成（抽出 parquet → 検証入力）

```bash
python -m pmc_annotator.build_candidates build \
  --input <OUT>/accession_annotations_togoid \
  --out-candidates candidates.tsv \
  --out-mentions   mentions.tsv
```

## 3. 実在性検証 T2 → T3

```bash
python -m pmc_annotator.verify_t2 verify --in candidates.tsv --out verified.tsv
python -m pmc_annotator.verify_t3 run    --in verified.tsv   --out verified.t3.tsv --workers 8
```

- T2: TogoID label graph（第一）/ rdf-config native（予備, `t2_registry.json`）で照合 → `confirmed/pending`。
- T3: NCBI eutils / ENA で検証（権威DB・`absent` 主張可）。

## 4. 集計（★insdc 再分類が効く）＋ 年代分布

```bash
python -m pmc_annotator.make_doc_year build \
  --oa <oa_file_list.csv> --mentions mentions.tsv --out doc_year.tsv

python -m pmc_annotator.build_metrics \
  --verified verified.t3.tsv --mentions mentions.tsv \
  --out-dir metrics --doc-year doc_year.tsv
# 必要なら: --reconciliation <namespace_reconciliation.tsv>
```

出力: `metrics/usage_long.tsv`（＋ `usage_by_entry/db/doc/class.tsv`, `usage_by_year.tsv`）。
`insdc` が `deposited_research_record` に分類され、このコホートが役割判定へ流入する。

## 5. 文脈窓生成（★現行 preprocess で再パース＝オフセット整合）

```bash
python -m pmc_annotator.build_windows \
  --usage metrics/usage_long.tsv \
  --parquet-dir <OUT>/accession_annotations_togoid \
  --xml-root ~/PMC_xml \
  --out windows_all.jsonl
```

本文ストアは無いので、同じ `JATSParser` で OA XML を再パースし、保存済み offset でバイト一致の窓を復元する
（自己アライメント検証つき）。

## 6. ルール前段（クラスルーティング＋近接ガード）

```bash
python -m pmc_annotator.role_prepass --windows windows_all.jsonl --out role_prelim_all.tsv
```

## 7. LLM ペイロード＋実行

insdc 流入で対象が増えるため、**最初からエラー回収前提**の設定で回す。

```bash
python -m pmc_annotator.build_llm_payloads \
  --prelim role_prelim_all.tsv --windows windows_all.jsonl \
  --out llm_payloads_all.jsonl --max-entities-per-doc 4

# vLLM を2本立て（各GPU, --max-model-len 16384 程度）で起動しておく
python -m pmc_annotator.role_llm_run \
  --payloads llm_payloads_all.jsonl --prelim role_prelim_all.tsv \
  --out usage_roles_all.tsv --backend oss \
  --base-url http://localhost:8001 --base-url http://localhost:8002 \
  --model qwen3.6-27b --json-mode guided --concurrency 4 --retries 5 --timeout 180
```

残差エラーは `--max-entities-per-doc 2 → 1`、`--json-mode guided` のまま小さく分割して回収する。

---

## 検証ゲート（全集合へ進む前に、すべて pmc000 で）

1. **加算性**（§0）: `LOST = 0`、または全脱落が妥当と確認済み。
2. **オフセット整合**: `build_windows` の自己アライメント検証がパス（«marker» がバイト一致で復元）。
3. **gold 再採点**: 固定 gold に対し評価を再走行し、**held-out macro-F1 ≈ 0.904 が維持**（回帰なし）。
   ```bash
   python -m pmc_annotator.make_gold_sample \
     --usage-roles usage_roles_all.tsv --windows windows_all.jsonl \
     --n 300 --min-per-cell 20 --cap-per-cell 60
   python -m pmc_annotator.eval_roles --todo gold_todo.tsv --key gold_key.tsv
   ```
   ※ 既存の固定 held-out（`data/heldout_gold.md`）に対して採点する運用でも可。
4. **分布の妥当性**: insdc コホート流入で、前回 pmc000（used 23,987 / mentioned 24,159 / generated 5,508）
   より **generated/used が増える方向**のはず。逆なら要調査。
5. **LLM エラー**: 残差を回収し、最終 `usage_roles_all.tsv` の error/missing が十分小さい。

---

## 8. ダッシュボード再生成＋デプロイ

```bash
python -m pmc_annotator.build_data_reuse_dashboard \
  --usage-long metrics/usage_long.tsv \
  --usage-roles usage_roles_all.tsv \
  --doc-year doc_year.tsv \
  --output index.html
# 公開
bash scripts/deploy_dashboard_to_pages.sh index.html "Dashboard: pmc000 roles (insdc + PR#4 re-run)"
```

> `--usage-roles` / `--doc-year` は存在しないパスを渡すと `FileNotFoundError`（fail-loud）。
> 省略した場合のみ roles/over-time はスキップされる。

---

## 9. 次段: 全集合スケール（確定後に一度だけ）

§0〜§8 の検証ゲートがすべて通ってから、同じ確定版パイプラインで
`--global-range 0:15649`（全 15,649 シャード）を一回だけ走らせる。
抽出は CPU・並列、LLM は GPU 本数とスループットで所要が決まる。
年代バイアスの解消と寄託系文献率の本推定はこの段で得る。

---

## 付録: 主要スクリプトと入出力

| ステージ | コマンド | 入力 | 出力 |
|---|---|---|---|
| 抽出 | `phase_regex_togoid run` | OA JATS XML（自前パース） | `accession_annotations_togoid/*.parquet` |
| 候補 | `build_candidates build` | 上記 parquet | `candidates.tsv` / `mentions.tsv` |
| 検証T2 | `verify_t2 verify` | `candidates.tsv` ＋ registry | `verified.tsv` |
| 検証T3 | `verify_t3 run` | `verified.tsv` の pending | `verified.t3.tsv` |
| 集計 | `build_metrics` | `verified.t3.tsv` ＋ `mentions.tsv` | `metrics/usage_long.tsv` 他 |
| 年代 | `make_doc_year build` | `oa_file_list` ＋ `mentions.tsv` | `doc_year.tsv` |
| 窓 | `build_windows` | `usage_long.tsv` ＋ parquet ＋ XML | `windows_all.jsonl` |
| 前段 | `role_prepass` | `windows_all.jsonl` | `role_prelim_all.tsv` |
| 払い出し | `build_llm_payloads` | `role_prelim` ＋ `windows` | `llm_payloads_all.jsonl` |
| LLM | `role_llm_run` | `llm_payloads` ＋ `role_prelim` | `usage_roles_all.tsv` |
| 評価 | `make_gold_sample` → `eval_roles` | `usage_roles` ＋ `windows` / gold | 指標 |
| 公開 | `build_data_reuse_dashboard` → `deploy_dashboard_to_pages.sh` | `usage_long` ＋ `usage_roles` ＋ `doc_year` | `index.html`（gh-pages） |

（コマンド・フラグは `main`＝`d6690da` のソースに基づく。各スクリプトの詳細は `--help` を参照。）

## Post-run: INSDC namespace-collision cleanup
Before publishing the dashboard, filter reagent/compound codes shaped like
INSDC accessions (they pass existence verification but are not data
citations): single-letter reagents (A23187, Alexa, Hoechst, diets) and
2-3-letter pharma codes (LY294002, PD/GW/CGS/CGP/GBR...). Run
`scripts/filter_insdc_collisions.py` (keep-by-default denylist) and feed the
`*.filtered.tsv` to `build_data_reuse_dashboard`. See
docs/INSDC_COLLISION_FILTER.md for the method, verified-preserved accessions,
and the Task-2 togoid_annotator format-validation gate.
