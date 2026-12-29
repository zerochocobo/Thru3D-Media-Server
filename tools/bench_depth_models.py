"""Times one depth map per model on this computer: python tools/bench_depth_models.py trt thru3d zipdepth (the first run compiles)."""
import sys,time,numpy as np
sys.path.insert(0,'.'); from utils.runtime_dll_paths import apply_runtime_dll_paths; apply_runtime_dll_paths(); from offline.player_depth import session_for; from utils.player_models import VIDEO_MODELS
prov=sys.argv[1]; S={}
for k in sys.argv[2:]:
    t=time.time(); S[k]=session_for(prov,k); print(k,S[k].providers[0],'ready in',round(time.time()-t,1),'s',flush=True)
rng=np.random.default_rng(1); X={k:rng.random((3,s.size[1],s.size[0]),np.float32) for k,s in S.items()}; R={k:[] for k in S}
for turn in range(4):
    for k,s in S.items():
        for i in range(120):
            a=time.perf_counter(); s.inverse_depth(X[k]); b=(time.perf_counter()-a)*1e3
            if i>=20: R[k].append(b)
for k,v in R.items(): print(prov,k,VIDEO_MODELS[k][:2],'median',round(float(np.median(v)),2),'p90',round(float(np.percentile(v,90)),2),'ms')
