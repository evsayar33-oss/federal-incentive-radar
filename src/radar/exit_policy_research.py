"""Matched exit-policy experiments. No orders, promotion, or historical rewrites."""
from math import isfinite
from statistics import mean

# Finite preregistered exploratory catalogue, never selected on outcomes.
POLICIES = ("fixed", "no_progress_2", "no_progress_3", "no_progress_5",
            "target_1", "target_2", "target_4", "stop_1", "stop_2", "stop_4",
            "bracket_2_1", "bracket_4_2", "trail_1", "trail_2",
            "recover_1", "recover_2", "decay_target", "momentum_loss",
            "bracket_or_no_progress", "trail_or_decay")
# New identities are separate; historical fixed policies retain exact semantics.
# Thresholds adapt only to marks strictly earlier than the current trigger.
ADAPTIVE = {
    "adaptive_bracket_2_1_v1": ("bracket", 2., 1., "bracket_2_1"),
    "adaptive_bracket_4_2_v1": ("bracket", 4., 2., "bracket_4_2"),
    "adaptive_trail_1_v1": ("trail", 1., 1., "trail_1"),
    "adaptive_trail_2_v1": ("trail", 2., 2., "trail_2"),
    "adaptive_target_2_v1": ("target", 2., 1., "target_2"),
    "adaptive_stop_2_v1": ("stop", 2., 2., "stop_2"),
}
POLICIES += tuple(ADAPTIVE)

def adaptive_scales(triggers):
    """EWMA absolute increments, one-bar lag, bounded in fractional units.
    The 1% starting scale is a preregistered scenario, not a calibrated forecast.
    """
    scale=.01;prev=0.
    for value in triggers:
        yield min(.05,max(.0025,scale))
        scale=.8*scale+.2*abs(value-prev)
        prev=value


def compare(triggers, fills, cost):
    """Signed fractional return paths; trigger i can only use fill i+1.
    fills[0]=0, terminal fill is the matched fixed exit. Caller verifies clocks.
    On a close-only/snapshot path, next mark is descriptive, not executable.
    """
    n=len(fills)-1
    if n<2 or len(triggers)!=n or not isfinite(cost) or cost<0 or not all(isfinite(x) for x in (*triggers,*fills)):
        return {}
    if abs(fills[0])>1e-10:
        return {}
    base=fills[-1]-cost
    result={}
    scales=list(adaptive_scales(triggers))
    for policy in POLICIES:
        peak=0.; trough=0.; at=n; previous=None; falling=0
        for i,v in enumerate(triggers):
            peak=max(peak,v);trough=min(trough,v)
            falling=falling+1 if previous is not None and v<previous else 0
            previous=v
            age=i+1
            hit=False
            if policy in ADAPTIVE:
                kind,up,down,_=ADAPTIVE[policy]
                unit=scales[i]
                if kind=="bracket":hit=v>=up*unit or v<=-down*unit
                elif kind=="trail":hit=peak>=up*unit and peak-v>=down*unit
                elif kind=="target":hit=v>=up*unit
                elif kind=="stop":hit=v<=-down*unit
            elif policy.startswith("no_progress_"):
                hit=age==int(policy.rsplit("_",1)[1]) and v<=0
            elif policy.startswith("target_"):
                hit=v>=int(policy.rsplit("_",1)[1])*.01
            elif policy.startswith("stop_"):
                hit=v<=-int(policy.rsplit("_",1)[1])*.01
            elif policy.startswith("bracket_") and policy!="bracket_or_no_progress":
                _,t,s=policy.split("_");hit=v>=int(t)*.01 or v<=-int(s)*.01
            elif policy.startswith("trail_") and policy!="trail_or_decay":
                x=int(policy.rsplit("_",1)[1])*.01;hit=peak>=x and peak-v>=x
            elif policy.startswith("recover_"):
                x=int(policy.rsplit("_",1)[1])*.01;hit=trough<=-x and v>=0
            elif policy=="decay_target":
                hit=v>=max(.01,.04*(1-age/n)) or v<=-.02
            elif policy=="momentum_loss":
                hit=peak>=.01 and falling>=2
            elif policy=="bracket_or_no_progress":
                hit=v>=.02 or v<=-.01 or (age==3 and v<=0)
            elif policy=="trail_or_decay":
                hit=(peak>=.01 and peak-v>=.01) or v>=max(.01,.04*(1-age/n))
            if hit:
                at=i+1;break
        net=fills[at]-cost
        result[policy]={"net":net,"net_2x":net-cost,"delta":net-base,"hold":at}
    return result

def add(book, cohort, result):
    if not result:return
    g=book.setdefault(cohort,{})
    for name,row in result.items():
        cell=g.setdefault(name,[0,0.,0.,0.,0.,0])
        if "peer_design" in row:
            if len(cell)==6 and cell[0]==0:cell.append(row["peer_design"])
            if len(cell)!=7 or cell[6]!=row["peer_design"]:
                raise ValueError("peer design provenance mixed within cohort")
        cell[0]+=1
        for i,k in enumerate(("net","net_2x","delta","hold"),1):cell[i]+=row[k]
        cell[5]+=int(row["net"]>0)

def report(book):
    return {k:{p:{"n":v[0],"mean_net":v[1]/v[0],"mean_net_2x":v[2]/v[0],
                  "mean_delta_vs_fixed":v[3]/v[0],"mean_hold":v[4]/v[0],
                  "win_fraction":v[5]/v[0],
                  **({"parent_policy":ADAPTIVE[p][3],"matched_subset_only":True,
                      "selection":"preregistered_causal_volatility_variant",
                      "independent_validation":False} if p in ADAPTIVE else {}),
                  **({"peer_design":v[6],"matched_subset_only":True,
                      "selection":"peer_inspired_local_retrospective",
                      "independent_validation":False} if len(v)==7 else {})} for p,v in g.items()} for k,g in book.items()}


# Typed, bounded peer-inspired hypotheses. Source outcomes are discovery hints,
# never local performance, significance, or a recommendation to trade.
from functools import lru_cache
import hashlib
import json
import os
import re
from datetime import datetime, timezone, timedelta
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

PEER_SOURCES = (
    ("tier1_quant_terminal", "state", "challenger_report.json"),
    ("islem_onerisi_alarmi", "research/ict-firstseen-ohlcv", "observations/ict/session_replay_latest.json"),
)
PEER_LIMIT = 12 * 1024 * 1024
PEER_OWNER = "evsayar33-oss"
PEER_MIN_PATHS = 3  # design hint only; NOT an alpha or acceptance threshold
PEER_SCALES = (("050", .5), ("075", .75), ("100", 1.), ("125", 1.25), ("150", 1.5), ("200", 2.))
PEER_SCALE_TAGS={v:k for k,v in PEER_SCALES}

def peer_stamp(s):
    t = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    if t.utcoffset() is None: raise ValueError("peer clock missing offset")
    return t

def peer_read(url, limit):
    with urlopen(Request(url, headers={"User-Agent":"native-exit-peer-research/1.0"}), timeout=5) as f:
        loc = urlsplit(f.geturl())
        if loc.scheme != "https" or loc.hostname not in ("api.github.com","raw.githubusercontent.com"):
            raise ValueError("unexpected peer redirect")
        raw=f.read(limit+1)
    if not raw or len(raw)>limit: raise ValueError("peer size limit")
    return raw

def peer_groups(source, doc):
    if source=="tier1_quant_terminal":
        e=doc.get("exit_replay",{})
        if doc.get("status")!="RESEARCH_ONLY" or e.get("current_vintage_replay_only") is not True:
            raise ValueError("peer source scope")
        yield from e.get("groups",{}).items()
    elif source=="islem_onerisi_alarmi":
        if (doc.get("schema")!="ICT.session_observed_fvg_replay.v1" or doc.get("historical_replay") is not True
                or doc.get("research_only") is not True or doc.get("paper_approved") is not False
                or doc.get("live_allowed") is not False or doc.get("untouched_oos") is not False):
            raise ValueError("peer source scope")
        for asset,v in doc.get("results",{}).items():
            if not asset.endswith(":EXACT"): continue
            for h,row in v.get("horizons",{}).items():
                for side,g in row.get("expanded_exit_policy_replay_only",{}).items():
                    yield "/".join((asset,h,side)),g
    else: raise ValueError("unknown source")

def peer_hints(source, doc, proof):
    rows=[]
    for group,g in peer_groups(source,doc):
        fixed=g.get("fixed",{})
        n=fixed.get("n")
        if type(n) is not int or n<PEER_MIN_PATHS:continue
        for name,v in sorted(g.items()):
            if not isinstance(v,dict) or v.get("n")!=n or v.get("matched_subset_only") is not True or v.get("independent_validation") is not False:
                continue
            if name in ADAPTIVE:
                parent,source_scale=name,1.
                if (v.get("parent_policy")!=ADAPTIVE[parent][3] or
                        v.get("selection")!="preregistered_causal_volatility_variant"):continue
            else:
                # Do not relay retrospective peer descendants as independent seeds.
                continue
            if "peer_design" in v:
                continue
            delta,stress=v.get("mean_delta_vs_fixed"),v.get("mean_net_2x")
            if not all(type(x) in (float,int) and isfinite(x) for x in (delta,stress)):continue
            category="POSITIVE_DESCRIPTIVE" if delta>0 and stress>0 else "NEGATIVE_DESCRIPTIVE" if delta<0 else None
            if category:rows.append((n,group,parent,category,source_scale,name))
    # At most one parent per sign and per source. No ranking by holdout PnL.
    hints=[]
    for category in ("POSITIVE_DESCRIPTIVE","NEGATIVE_DESCRIPTIVE"):
        selected=sorted((r for r in rows if r[3]==category),key=lambda r:(-r[0],r[4]==1.,r[1],r[2],r[4]))
        if selected:
            n,group,parent,_,source_scale,name=selected[0]
            hints.append({**proof,"cohort":group,"parent":parent,"source_paths":n,
                          "source_class":category,"source_scale":source_scale,"source_policy":name,"source_independent_validation":False})
    return hints

def peer_blob(root, meta, raw_url, reader):
    """Alternative transport of the SAME commit-pinned blob, not new evidence."""
    blob,size=meta["sha"],meta["size"]
    transport="PINNED_RAW"
    try:
        raw=reader(raw_url,PEER_LIMIT)
    except OSError:
        # Only transport failure permits another route; a digest mismatch
        # never triggers a fallback or acceptance of unverified bytes.
        envelope=meta
        transport="PINNED_CONTENTS_BASE64"
        if meta.get("encoding")!="base64" or not meta.get("content"):
            envelope=json.loads(reader(root+"/git/blobs/"+blob,PEER_LIMIT*2))
            transport="PINNED_GIT_BLOB_BASE64"
        if (envelope.get("sha")!=blob or envelope.get("size")!=size
                or envelope.get("encoding")!="base64" or not isinstance(envelope.get("content"),str)):
            raise ValueError("peer fallback blob locator")
        import base64
        raw=base64.b64decode("".join(envelope["content"].split()),validate=True)
    if len(raw)!=size or hashlib.sha1(f"blob {len(raw)}\0".encode()+raw).hexdigest()!=blob:
        raise ValueError("peer blob digest")
    return raw,transport


def peer_template_id(parent,scale):
    """Shared formula-template identity, NOT a local strategy or trial identity."""
    if parent not in ADAPTIVE or type(scale) not in (int,float) or scale not in PEER_SCALE_TAGS:
        raise ValueError("peer template not allowlisted")
    spec=["NATIVE_EXIT_NEIGHBOUR_V1",parent,list(ADAPTIVE[parent]),float(scale)]
    return hashlib.sha256(json.dumps(spec,separators=(",",":"),allow_nan=False).encode()).hexdigest()


def peer_fetch(source, branch, path, now, reader=peer_read):
    if (source,branch,path) not in PEER_SOURCES:raise ValueError("unregistered peer source")
    root=f"https://api.github.com/repos/{PEER_OWNER}/{source}"
    info=json.loads(reader(root+"/commits/"+quote(branch,safe=""),PEER_LIMIT))
    pin=info["sha"];published=peer_stamp(info["commit"]["committer"]["date"])
    if not re.fullmatch(r"[a-f0-9]{40}",pin) or not now-timedelta(days=7)<=published<=now:
        raise ValueError("peer commit clock or identity")
    meta=json.loads(reader(root+"/contents/"+path+"?ref="+pin,PEER_LIMIT*2))
    blob=meta["sha"];size=meta["size"]
    if (meta["path"]!=path or type(size) is not int or not 0<size<=PEER_LIMIT
            or not re.fullmatch(r"[a-f0-9]{40}",blob)):
        raise ValueError("peer blob locator")
    raw,transport=peer_blob(root,meta,f"https://raw.githubusercontent.com/{PEER_OWNER}/{source}/{pin}/{path}",reader)
    doc=json.loads(raw)
    if source=="tier1_quant_terminal" and not now-timedelta(days=7)<=peer_stamp(doc["as_of"])<=now:
        raise ValueError("peer native clock")
    return peer_hints(source,doc,{"source_repo":source,"source_ref":branch,"source_path":path,
           "source_commit":pin,"source_blob":blob,"source_transport":transport,
           "source_receipt_id":hashlib.sha256(json.dumps([source,branch,path,blob],separators=(",",":")).encode()).hexdigest(),
           "publication_utc":published.isoformat(),
           "acquisition_utc":now.isoformat(),"source_scope":"DESCRIPTIVE_MATCHED_REPLAY_ONLY"})

def peer_designs(hints):
    """Finite formula mutations; source parameters/returns are never executed."""
    out={}
    for hint in hints:
        parent=hint["parent"]
        if parent not in ADAPTIVE:continue
        center=hint.get("source_scale",1.)
        if type(center) not in (float,int) or center!=1. or hint.get("source_policy")!=parent:continue
        lower=[x for x in PEER_SCALES if x[1]<center and x[1]!=1.]
        upper=[x for x in PEER_SCALES if x[1]>center and x[1]!=1.]
        # Finite neighbourhood; do not generate a new identity for every snapshot.
        for tag,scale in lower[-1:]+upper[:1]:
            key=f"peer_{parent}_{tag}"
            template=peer_template_id(parent,scale)
            out.setdefault(key,{"parent":parent,"scale":scale,"template_id":template,"hints":[]})["hints"].append({**hint,"proposed_template_id":template})
    return out

@lru_cache(maxsize=1)
def load_peer_designs():
    # The explicit env is set only at native retrospective research steps.
    if os.getenv("PEER_EXIT_LEARNING")!="1" or os.getenv("GITHUB_EVENT_NAME")=="pull_request":
        return {}
    local=os.getenv("GITHUB_REPOSITORY","").split("/")[-1]
    if not local:return {}
    now=datetime.now(timezone.utc);hints=[]
    for source,branch,path in PEER_SOURCES:
        if source==local:continue
        try:hints.extend(peer_fetch(source,branch,path,now))
        except (OSError,ValueError,TypeError,KeyError,AttributeError) as exc:
            print("PEER_EXIT_SOURCE_UNAVAILABLE",source,type(exc).__name__,flush=True)
    plan=peer_designs(hints)
    print("PEER_EXIT_DESIGNS",json.dumps({"source_hints":hints,"variants":sorted(plan),
          "local_repository":local,"research_only":True,"trade_authorized":False},sort_keys=True),flush=True)
    return plan

def compare_peer(triggers, fills, cost, *, plan=None):
    """Local matched-path challenger only; never use for a frozen forward settlement."""
    result=compare(triggers,fills,cost)
    if not result:return result
    plan=load_peer_designs() if plan is None else plan
    if not plan:return result
    n=len(triggers);base=fills[-1]-cost;scales=list(adaptive_scales(triggers))
    for name,p in plan.items():
        parent=p["parent"];scale=p["scale"]
        if parent not in ADAPTIVE or type(scale) not in (float,int) or scale not in PEER_SCALE_TAGS or scale==1.:raise ValueError("peer variant not allowlisted")
        tag=PEER_SCALE_TAGS[scale]
        if name!=f"peer_{parent}_{tag}":raise ValueError("peer identity")
        template=peer_template_id(parent,scale)
        if p.get("template_id",template)!=template:raise ValueError("peer template identity mismatch")
        kind,up,down,_=ADAPTIVE[parent];at=n;peak=0.
        for i,v in enumerate(triggers):
            peak=max(peak,v);unit=scales[i]*scale
            hit=(v>=up*unit or v<=-down*unit) if kind=="bracket" else (
                peak>=up*unit and peak-v>=down*unit) if kind=="trail" else (
                v>=up*unit) if kind=="target" else v<=-down*unit
            if hit:at=i+1;break
        net=fills[at]-cost
        result[name]={"net":net,"net_2x":net-cost,"delta":net-base,"hold":at,
                      "peer_design":{"parent":parent,"scale":scale,"template_id":template,"hints":p["hints"],
                        "local_retrospective_only":True,"independent_validation":False,"trade_authorized":False}}
    return result
