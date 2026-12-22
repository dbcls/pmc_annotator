# INSDC namespace-collision filter (post-run usage cleanup)

## Problem
Some INSDC-accession-shaped tokens are not sequence citations but reagent/
compound catalog codes. They share the accession format and often resolve as
real ENA entries, so existence verification (verify_t3) does NOT catch them.
Two classes:

1. Single-letter + 5 digits (`^[A-Z]\d{5}$`): A23187 (Ca ionophore),
   Alexa Fluor catalog (A11xxx/A21xxx), Hoechst (H33342/H33258),
   Research Diets (D12492/D12451/D12331), Upjohn drugs (U73122, U46619...).
2. 2-3-letter pharma compound codes
   (`^(LY|PD|GW|GF|LG|CL|CGS|CGP|GBR|ARL|WAY|SKF)\d{4,6}$`):
   LY294002 (PI3K inh), PD098059, GW501516, CGS21680, CGP55845, ...
   These collide with the 2-letter INSDC accession format (AF123456 etc.).

Impact on the pmc000 6.4% run: single-letter removed 2,673 links; pharma a
further ~4,276. LY294002 alone (1,886 papers) was the #1 "most-reused
dataset" before filtering.

## Approach: keep-by-default denylist
Dropping by prefix/format alone would discard real accessions (FR/AF/AE/AL/...
are valid INSDC prefixes). So drop ONLY positively-identified codes; keep
everything else.
- `DENY` (exact IDs) + `DENY_PAT ^A(11|21)\d{3}$` (Alexa) + `PHARMA_PAT`
  (prefixes that are NOT valid INSDC prefixes) + `data/insdc_collision_deny.txt`
  (IDs whose prefix collides with real INSDC prefixes: FR901228, FR180204,
  AG014699; plus R59949).
- Verified preserved: U00096 (E. coli K-12), K03455 (HIV HXB2),
  AL123456 (M. tuberculosis), AY278741 (SARS), J01415 (human mtDNA),
  U14680 (BRCA1), NC_000913, ...

## Usage
    python scripts/filter_insdc_collisions.py \
      --usage-long  <workdir>/metrics/usage_long.tsv \
      --usage-roles <workdir>/usage_roles_all.tsv \
      --deny-extra  data/insdc_collision_deny.txt
    # -> usage_long.filtered.tsv, usage_roles_all.filtered.tsv, fp_insdc_collision.tsv
    # feed the *.filtered.tsv to build_data_reuse_dashboard.

## Known limitation / proper fix for the full corpus (Task 2)
This post-hoc denylist does not generalize to all 15,649 shards. For the full
run, add an **INSDC accession-format validation gate** in togoid_annotator:
validate against the registered INSDC accession prefix set + digit-count rules
at extraction/verification time, rather than relying on existence resolution
alone (which drug codes pass). Optionally supplement with a reagent/compound
context gate that matches keywords ADJACENT to the «marker» only -- matching
anywhere in the +/-window over-drops via neighbour bleed (observed: real
accessions dropped because a nearby different token carried "uM"/"Sigma").
