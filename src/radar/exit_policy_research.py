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
        cell[0]+=1
        for i,k in enumerate(("net","net_2x","delta","hold"),1):cell[i]+=row[k]
        cell[5]+=int(row["net"]>0)

def report(book):
    return {k:{p:{"n":v[0],"mean_net":v[1]/v[0],"mean_net_2x":v[2]/v[0],
                  "mean_delta_vs_fixed":v[3]/v[0],"mean_hold":v[4]/v[0],
                  "win_fraction":v[5]/v[0],
                  **({"parent_policy":ADAPTIVE[p][3],"matched_subset_only":True,
                      "selection":"preregistered_causal_volatility_variant",
                      "independent_validation":False} if p in ADAPTIVE else {})} for p,v in g.items()} for k,g in book.items()}
