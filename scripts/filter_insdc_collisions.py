#!/usr/bin/env python3
# insdc namespace-collision filter: 既知の試薬/薬剤コードのみ drop（keep 既定）。
import argparse, csv, os, re, sys
DENY={"A23187","H33342","H33258","U73122","U73343","U46619","U69593","U50488","A85380",
      "D12492","D12451","D12331"}
DENY_PAT=re.compile(r"^A(11|21)\d{3}$")                          # Alexa Fluor カタログ(単文字)
PHARMA_PAT=re.compile(r"^(LY|PD|GW|GF|LG|CL|CGS|CGP|GBR|ARL|WAY|SKF)\d{4,6}$")  # 製薬化合物コード
def norm(x): return x.split(":")[-1].strip() if x else x
def find_col(h,*names):
    low=[c.lower() for c in h]
    for n in names:
        if n in low: return low.index(n)
    for i,c in enumerate(low):
        if any(n in c for n in names): return i
    return None
def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--usage-long",required=True); ap.add_argument("--usage-roles",required=True)
    ap.add_argument("--out-long",default="usage_long.filtered.tsv")
    ap.add_argument("--out-roles",default="usage_roles_all.filtered.tsv")
    ap.add_argument("--out-fp",default="fp_insdc_collision.tsv")
    ap.add_argument("--deny-extra",default=None)
    a=ap.parse_args()
    if a.deny_extra and os.path.exists(a.deny_extra):
        for l in open(a.deny_extra):
            s=l.strip()
            if s and not s.startswith("#"): DENY.add(s)
    def is_fp(nid):
        return bool(nid in DENY or DENY_PAT.match(nid) or PHARMA_PAT.match(nid))
    def filt(path,out):
        rd=csv.reader(open(path),delimiter="\t"); hdr=next(rd)
        dc=find_col(hdr,"doc_id","doc","pmcid"); di=find_col(hdr,"dataset","db")
        ii=find_col(hdr,"id","accession","identifier")
        if None in (dc,di,ii): sys.exit(f"[ERR] {path}: 列不明 header={hdr}")
        kept=0; drops=[]
        w=csv.writer(open(out,"w",newline=""),delimiter="\t"); w.writerow(hdr)
        for row in rd:
            if len(row)<=max(dc,di,ii): w.writerow(row); kept+=1; continue
            nid=norm(row[ii])
            if row[di]=="insdc" and is_fp(nid):
                drops.append(row); continue
            w.writerow(row); kept+=1
        return hdr,dc,di,ii,kept,drops
    hR,dcR,diR,iiR,keptR,dropsR=filt(a.usage_roles,a.out_roles)
    hL,dcL,diL,iiL,keptL,dropsL=filt(a.usage_long,a.out_long)
    rc=find_col(hR,"role")
    w=csv.writer(open(a.out_fp,"w",newline=""),delimiter="\t"); w.writerow(["doc_id","id","role"])
    for row in dropsR:
        w.writerow([row[dcR],row[iiR],row[rc] if rc is not None and len(row)>rc else ""])
    uniq=len({row[iiR] for row in dropsR})
    print(f"DENY={len(DENY)} +Alexa +pharma(LY/PD/GW/GF/LG/CL/CGS/CGP/GBR/ARL/WAY/SKF)")
    print(f"usage_roles: kept={keptR} dropped={len(dropsR)}  distinct_ids={uniq}")
    print(f"usage_long : kept={keptL} dropped={len(dropsL)}")
if __name__=="__main__": main()
