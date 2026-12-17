"""Build a self-contained HTML "Data Reuse Dashboard" from build_metrics.py's
usage_long.tsv, following the recommended choices in the design-decision deck
(Framing 1-3, Decisions 1-9): a denominator that excludes out_of_scope
(Decision 1), a normalized links-per-paper rate alongside absolute counts
(Decision 2, partial -- no year-based rate without an oa_file_list.csv),
credit-class x data-type as a headline cross-tab (Framing 3), a
curie-normalized "most reused" list with version suffixes collapsed
(Decision 3), dynamic AND-across/OR-within facets computed client-side, no
backend (Decision 4/5), a data-provenance line (Decision 9), an evidence-span
detail view per row plus an occurrence count when --windows is given
(Decision 6 / Framing 1), Identifiers.org/Europe PMC link-outs (Decision 7),
and a public/internal-QA page-tab pair (Decision 8).

Role (generated/used/mentioned) is included when --usage-roles (the
role_llm_run.py output) is supplied: it adds a Roles tab with the role
distribution and role x credit-class/data-type, plus a role facet/column
in Explore, and -- with --doc-year -- a role-over-publication-year view.
Without --usage-roles the Roles tab shows a 'not run yet' note rather
than fabricating numbers.

  python -m pmc_annotator.build_data_reuse_dashboard \\
      --usage-long ./workdir/metrics/usage_long.tsv \\
      --patterns src/pmc_annotator/data/togoid_extract_patterns.yaml \\
      --windows ./workdir/windows.jsonl \\
      --output ./workdir/data_reuse_dashboard.html --run-label "run_17th_September"

--windows expects build_windows.py run with --per-mention (no LLM needed):
  python -m pmc_annotator.build_windows \\
      --usage ./workdir/metrics/usage_long.tsv \\
      --parquet-dir ./workdir/regex_togoid/accession_annotations_togoid \\
      --xml-root /path/to/PMC_Data --out ./workdir/windows.jsonl --per-mention
  # --xml-root is the PARENT of the PMC0xxxxxxxxx-style shard folders (it
  # builds "PMC{id//1_000_000:03d}xxxxxx" itself) -- not that folder directly.
"""
import argparse
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import yaml

TEMPLATE_PATH = Path(__file__).parent / 'data' / 'data_reuse_dashboard_template.html'
DEFAULT_PATTERNS = Path(__file__).parent / 'data' / 'togoid_extract_patterns.yaml'

_VER_RE = re.compile(r'\.\d+$')


def _strip_version(accession_id):
    return _VER_RE.sub('', str(accession_id).strip())


def _truncate_around_marker(text, radius=220):
    """window_text already carries the target accession marked as
    «...» (build_windows.py's _mark()). Truncates further, centered on
    that marker, so the embedded payload doesn't have to carry the full
    (sometimes 1500-char, sometimes a whole flattened table row) window
    for all ~19k links -- only enough to read in a detail card."""
    i = text.find('«')  # '«'
    if i == -1:
        return text[:radius * 2] + ('...' if len(text) > radius * 2 else '')
    lo, hi = max(0, i - radius), min(len(text), i + radius)
    prefix = '...' if lo > 0 else ''
    suffix = '...' if hi < len(text) else ''
    return prefix + text[lo:hi] + suffix


def _load_evidence(windows_path):
    """(doc_id, dataset, id) -> {section_type, window_text, n_occurrences,
    align_ok}, one representative record per key (mirrors build_windows.py's
    own non-per-mention selection: gen-cue > use-cue > first non-flat-table
    > first) plus a count of how many mentions were seen in this paper
    (Framing 1's "occurrence is a drill-down detail under the pair-row").
    windows.jsonl itself is per-mention and can be tens of MB; this keeps
    only what the page needs."""
    # Keyed on the version-stripped id, same as everywhere else in this page
    # (rows/curie use norm_id) -- usage_long.tsv's raw id can carry a
    # version suffix (e.g. AC019220.3), which build_windows.py passes
    # through unchanged, so this also merges occurrences of different
    # versions of the same accession into one evidence entry.
    groups = {}
    with open(windows_path, encoding='utf-8') as f:
        for line in f:
            r = json.loads(line)
            key = (r['doc_id'], r['dataset'], _strip_version(r['id']))
            groups.setdefault(key, []).append(r)

    evidence = {}
    for key, recs in groups.items():
        matched = [r for r in recs if r.get('matched')]
        if not matched:
            continue
        ranked = [r for r in matched if not r.get('flat_table')] or matched
        best = (next((r for r in ranked if r.get('gen_cue')), None)
                or next((r for r in ranked if r.get('use_cue')), None)
                or ranked[0])
        doc_id, dataset, ent_id = key
        evidence[f'{doc_id}||{dataset}||{ent_id}'] = {
            'section_type': best.get('section_type') or '',
            'window_text': _truncate_around_marker(best.get('window_text', '')),
            'n_occurrences': len(matched),
            'align_ok': bool(best.get('align_ok')),
        }
    return evidence


def _load_db_meta(patterns_path):
    """db -> {category (data type), uri (identifiers.org prefix)}, from the
    same yaml the extractor itself reads -- not a new/invented taxonomy."""
    spec = yaml.safe_load(Path(patterns_path).read_text())
    meta = {}
    for tier in ('safe', 'context_required', 'excluded'):
        for db, s in (spec.get(tier) or {}).items():
            meta[db] = {'data_type': s.get('category') or '(uncategorized)',
                       'uri': s.get('uri') or ''}
    return meta


def build_payload(usage_long_path, patterns_path=None, run_label=None, windows_path=None,
                  usage_roles_path=None, doc_year_path=None):
    df = pd.read_csv(usage_long_path, sep='\t', dtype=str)
    df['n_in_doc'] = df['n_in_doc'].astype(int)

    db_meta = _load_db_meta(patterns_path or DEFAULT_PATTERNS)
    df['data_type'] = df['dataset'].map(lambda d: db_meta.get(d, {}).get('data_type', '(uncategorized)'))
    df['uri'] = df['dataset'].map(lambda d: db_meta.get(d, {}).get('uri', ''))
    df['norm_id'] = df['id'].map(_strip_version)
    df['curie'] = df['dataset'] + ':' + df['norm_id']

    # Role (generated / used / mentioned) joined from the role-classification
    # output (role_llm_run.py's usage_roles.tsv). Keyed on the raw id --
    # usage_long keeps it even though curie/norm_id strip the version. Rows
    # with no role (out-of-scope, or unmatched) are '(none)'.
    ROLE_ORDER = ['generated', 'used', 'mentioned']
    if usage_roles_path is not None:
        if not Path(usage_roles_path).exists():
            raise FileNotFoundError(
                f'--usage-roles file not found: {usage_roles_path} '
                '(pass an existing path, or omit --usage-roles to skip roles)')
        roles = pd.read_csv(usage_roles_path, sep='\t', dtype=str)[
            ['doc_id', 'dataset', 'id', 'role']].drop_duplicates(
            ['doc_id', 'dataset', 'id'])
        df = df.merge(roles, on=['doc_id', 'dataset', 'id'], how='left')
        df['role'] = df['role'].fillna('(none)')
    else:
        df['role'] = '(none)'
    has_roles = bool(df['role'].isin(ROLE_ORDER).any())

    # Decision 1's exact denominator: "status = confirmed AND class !=
    # out_of_scope". usage_long.tsv is already confirmed-only by
    # construction (build_metrics.py); out_of_scope rows still need
    # excluding here explicitly. out_of_scope stays visible elsewhere
    # (its own column in the cross-tab, its own facet option) -- it's
    # excluded from the *denominator*, not hidden from the page.
    denom = df[df['class'] != 'out_of_scope']
    n_links = len(denom)
    n_papers = denom['doc_id'].nunique()
    n_accessions = denom['curie'].nunique()
    links_per_paper = round(n_links / n_papers, 1) if n_papers else 0

    # Credit class x data type cross-tab (distinct papers per cell) --
    # the Framing-3-B headline. Rows = data type, cols = credit class.
    class_order = ['deposited_research_record', 'deposited_entity_registry',
                   'curated_entity_registry', 'derived_curated', 'out_of_scope']
    cross = (df.groupby(['data_type', 'class'])['doc_id'].nunique()
             .rename('n_papers').reset_index())
    cross_pivot = {}
    for dt, grp in cross.groupby('data_type'):
        cross_pivot[dt] = {row['class']: int(row['n_papers']) for _, row in grp.iterrows()}

    # Most-reused datasets: rank by distinct papers on the curie-normalized
    # key (Decision 3-B) so version splits (NM_x.5 / NM_x.6) don't fragment
    # the ranking.
    reused = (df.groupby(['curie', 'dataset', 'norm_id', 'uri'])['doc_id']
              .nunique().rename('n_papers').reset_index()
              .sort_values('n_papers', ascending=False).head(30))

    # Credit-class summary (KPI strip + facet option list)
    by_class = (df.groupby('class').agg(
        n_papers=('doc_id', 'nunique'), n_accessions=('curie', 'nunique'),
        n_links=('curie', 'size')).reset_index())

    by_data_type = (df.groupby('data_type').agg(
        n_papers=('doc_id', 'nunique'), n_accessions=('curie', 'nunique'),
        n_links=('curie', 'size')).reset_index().sort_values('n_links', ascending=False))

    by_db = (df.groupby('dataset').agg(
        data_type=('data_type', 'first'),
        n_papers=('doc_id', 'nunique'), n_accessions=('curie', 'nunique'),
        n_links=('curie', 'size')).reset_index().sort_values('n_links', ascending=False))

    # Leaf level of the data-type -> database -> accession drill-down tree
    # (the "database usage" table): every accession's counts within its
    # database. curie already encodes (dataset, norm_id) 1:1, so this is
    # ~n_accessions rows, not a full cross-product -- fine to ship in full
    # rather than capping like most_reused's top-30 does, since each
    # database's accession list is only rendered on demand (expand click).
    usage_tree_leaves = (df.groupby(['data_type', 'dataset', 'curie', 'norm_id'])
                         .agg(n_papers=('doc_id', 'nunique'), n_links=('curie', 'size'))
                         .reset_index().sort_values('n_papers', ascending=False))

    by_oracle = (df.groupby('oracle').size().rename('n_links').reset_index()
                 .sort_values('n_links', ascending=False))
    by_confidence = (df.groupby('confidence').size().rename('n_links').reset_index()
                     .sort_values('n_links', ascending=False))

    n_out_of_scope_excluded = len(df) - n_links
    evidence = _load_evidence(windows_path) if windows_path and Path(windows_path).exists() else {}

    # Framing 1's (paper, accession) atom also needs to show *which
    # section* it's in (methods / results / abstract / ...) -- pull that
    # straight from the same evidence lookup used for the drill-down card,
    # so it's a real column/facet on the atom row, not only visible after
    # expanding evidence. Rows with no matched mention (no build_windows
    # alignment) fall back to '(unknown)', shown and filterable as such
    # rather than silently blank.
    def _section_for(row):
        key = f"{row['doc_id']}||{row['dataset']}||{row['norm_id']}"
        return evidence.get(key, {}).get('section_type') or '(unknown)'
    df['section'] = df.apply(_section_for, axis=1) if evidence else '(unknown)'

    by_section = (df.groupby('section').agg(
        n_papers=('doc_id', 'nunique'), n_links=('curie', 'size')
    ).reset_index().sort_values('n_links', ascending=False))

    # Role aggregates (in-scope only -- 'denom' already excludes out_of_scope
    # and now carries the joined role column).
    rmask = denom['role'].isin(ROLE_ORDER)
    by_role = (denom[rmask].groupby('role').agg(
        n_links=('curie', 'size'), n_papers=('doc_id', 'nunique'),
        n_accessions=('curie', 'nunique')).reset_index())
    role_by_class = (denom[rmask].groupby(['class', 'role'])['curie'].size()
                     .rename('n_links').reset_index())
    role_by_data_type = (denom[rmask].groupby(['data_type', 'role'])['curie'].size()
                         .rename('n_links').reset_index()
                         .sort_values('n_links', ascending=False))
    role_by_year = None
    if doc_year_path is not None:
        if not Path(doc_year_path).exists():
            raise FileNotFoundError(
                f'--doc-year file not found: {doc_year_path} '
                '(pass an existing path, or omit --doc-year to skip the over-time view)')
        yr = pd.read_csv(doc_year_path, sep='\t', dtype=str, header=None,
                         names=['doc_id', 'year']).drop_duplicates('doc_id')
        ry = denom[rmask].merge(yr, on='doc_id', how='left')
        # make_doc_year writes a missing year as the literal 'NA', not '' --
        # drop those so they don't form a bogus 'NA' year bucket.
        ry = ry[ry['year'].notna() & ~ry['year'].isin(['', 'NA'])]
        role_by_year = (ry.groupby(['year', 'role'])['curie'].size()
                        .rename('n_links').reset_index().sort_values('year'))

    # rows drops the per-db 'uri' (repeated ~20k times) in favor of a small
    # db -> uri lookup the page joins client-side -- meaningfully smaller
    # payload for the same data.
    rows = df[['doc_id', 'dataset', 'norm_id', 'curie', 'class', 'data_type',
              'section', 'role', 'oracle', 'confidence', 'n_in_doc']].rename(
        columns={'dataset': 'db', 'norm_id': 'id'})
    db_uri = {db: m['uri'] for db, m in db_meta.items() if m.get('uri')}

    return {
        'run_label': run_label or '',
        'generated_at': datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC'),
        'source_file': Path(usage_long_path).name,
        'n_links': n_links,
        'n_papers': n_papers,
        'n_accessions': n_accessions,
        'links_per_paper': links_per_paper,
        'n_out_of_scope_excluded': n_out_of_scope_excluded,
        'class_order': class_order,
        'cross_pivot': cross_pivot,
        'most_reused': reused.drop(columns=['uri']).to_dict(orient='records'),
        'by_class': by_class.to_dict(orient='records'),
        'by_data_type': by_data_type.to_dict(orient='records'),
        'by_db': by_db.to_dict(orient='records'),
        'usage_tree_leaves': usage_tree_leaves.drop(columns=['data_type']).to_dict(orient='records'),
        'by_section': by_section.to_dict(orient='records'),
        'has_roles': has_roles,
        'role_order': ROLE_ORDER,
        'by_role': by_role.to_dict(orient='records'),
        'role_by_class': role_by_class.to_dict(orient='records'),
        'role_by_data_type': role_by_data_type.to_dict(orient='records'),
        'role_by_year': (role_by_year.to_dict(orient='records') if role_by_year is not None else None),
        'by_oracle': by_oracle.to_dict(orient='records'),
        'by_confidence': by_confidence.to_dict(orient='records'),
        'db_uri': db_uri,
        'evidence': evidence,
        'rows': rows.to_dict(orient='records'),
    }


def build(usage_long_path, output, patterns_path=None, run_label=None, windows_path=None,
          usage_roles_path=None, doc_year_path=None):
    payload = build_payload(usage_long_path, patterns_path, run_label, windows_path,
                            usage_roles_path, doc_year_path)
    template = TEMPLATE_PATH.read_text(encoding='utf-8')
    html = template.replace('__DATA_PLACEHOLDER__', json.dumps(payload))
    Path(output).write_text(html, encoding='utf-8')
    print(f'Wrote {output} ({payload["n_papers"]:,} papers, {payload["n_accessions"]:,} '
          f'distinct accessions, {payload["n_links"]:,} links)')


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--usage-long', required=True, help='build_metrics.py usage_long.tsv')
    ap.add_argument('--patterns', default=str(DEFAULT_PATTERNS),
                    help='togoid_extract_patterns.yaml (source of the data-type/uri map)')
    ap.add_argument('--output', required=True, help='.html path to write')
    ap.add_argument('--run-label', default=None)
    ap.add_argument('--windows', default=None,
                    help='Optional windows.jsonl from build_windows.py (--per-mention). Adds an '
                         'evidence-span detail view per row (Decision 6) and an occurrence count '
                         '(Framing 1) -- both skipped if not given.')
    ap.add_argument('--usage-roles', default=None,
                    help='role_llm_run.py usage_roles.tsv. Populates the Roles tab '
                         '(role distribution, role x credit-class/data-type) -- skipped if not given.')
    ap.add_argument('--doc-year', default=None,
                    help='doc_year.tsv (doc_id<TAB>year) from make_doc_year.py. Adds the '
                         'role-over-publication-year view -- skipped if not given.')
    args = ap.parse_args()
    build(args.usage_long, args.output, args.patterns, args.run_label, args.windows,
          args.usage_roles, args.doc_year)


if __name__ == '__main__':
    main()
