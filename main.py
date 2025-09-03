import os, time, json, yaml, requests
from uuid import uuid4
from collections import deque
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from dotenv import load_dotenv
import psutil
import pynvml
from ping3 import ping

# ====== Load configs ======
load_dotenv()
with open("policy.yaml") as f: POLICY = yaml.safe_load(f)

def env_expand(value: str):
    # allow ${ENV} in yaml
    if isinstance(value, str) and value.startswith("${") and value.endswith("}"):
        return os.environ.get(value.strip("${}"))
    return value

with open("backends.yaml") as f:
    raw = yaml.safe_load(f)
    EDGES = [{"name": e["name"], "url": env_expand(e["url"]), "models": e["models"]} for e in raw["edges"]]
    CLOUDS = raw["clouds"]

LOG_PATH = os.environ.get("ROUTER_LOG", "logs/router_logs.jsonl")
OPENAI_KEY = os.environ.get("OPENAI_API_KEY")
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
GEMINI_KEY = os.environ.get("GEMINI_API_KEY")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-1.5-pro-latest")
CLOUD_TIMEOUT = float(os.environ.get("CLOUD_TIMEOUT_S","30"))

# ====== Globals ======
app = FastAPI()
LOCAL_QUEUES = {e["name"]: deque() for e in EDGES}  # 簡易キュー長

MODEL_MEM_GIB = {
  "tinyllama": 1.0,
  "mistral":   5.0,
  "llama3":    5.2,
  "llama2:13b":9.0,
  "gpt-oss:20b":14.0,
  # "llama2:70b": 38.0  # 非対応（メモ: このGPUには重すぎ）
}


# ====== Utils ======
def _post(url: str, body: dict, headers: dict, timeout: float=CLOUD_TIMEOUT):
    t0 = time.time()
    data = json.dumps(body).encode("utf-8")
    try:
        r = requests.post(url, data=data, headers=headers, timeout=timeout)
        ttfb = r.elapsed.total_seconds()*1000.0
        r.raise_for_status()
        ok, err, resp, resp_bytes = True, None, r.json(), len(r.content)
    except Exception as e:
        ok, err, resp, resp_bytes, ttfb = False, repr(e), None, 0, None
    e2e = (time.time()-t0)*1000.0
    return {"ok": ok, "error": err, "ttfb_ms": ttfb, "e2e_ms": e2e,
            "req_bytes": len(data), "resp_bytes": resp_bytes, "resp": resp}

def call_openai(prompt: str, max_tokens=256, temperature=0.7):
    url = "https://api.openai.com/v1/chat/completions"
    headers = {"Authorization": f"Bearer {OPENAI_KEY}", "Content-Type":"application/json"}
    body = {
      "model": OPENAI_MODEL,
      "messages": [{"role":"user","content": prompt}],
      "temperature": temperature,
      "max_tokens": max_tokens,
      "stream": False
    }
    return _post(url, body, headers)

def call_gemini(prompt: str, max_tokens=256, temperature=0.7):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={GEMINI_KEY}"
    headers = {"Content-Type":"application/json"}
    body = {
      "contents": [{"parts":[{"text": prompt}]}],
      "generationConfig": {"temperature": temperature, "maxOutputTokens": max_tokens}
    }
    return _post(url, body, headers)

def call_ollama(edge_url: str, model: str, prompt: str, max_tokens=256, temperature=0.7):
    url = f"{edge_url}/api/generate"
    headers = {"Content-Type":"application/json"}
    body = {
      "model": model, "prompt": prompt, "stream": False,
      "options": {"num_predict": max_tokens, "temperature": temperature}
    }
    return _post(url, body, headers)

# ====== Metrics ======
def get_edge_metrics():
    gpu_util, vram_free, temp = None, None, None
    try:
        pynvml.nvmlInit()
        h = pynvml.nvmlDeviceGetHandleByIndex(0)
        util = pynvml.nvmlDeviceGetUtilizationRates(h)
        mem = pynvml.nvmlDeviceGetMemoryInfo(h)
        gpu_util = util.gpu / 100.0
        vram_free = mem.free / (1024**3)
        temp = pynvml.nvmlDeviceGetTemperature(h, pynvml.NVML_TEMPERATURE_GPU)
    except Exception:
        pass
    return {
        "gpu_util": gpu_util,
        "vram_free_gib": vram_free,
        "temp_c": temp,
        "cpu_util": psutil.cpu_percent()/100.0,
        "ram_free_gib": psutil.virtual_memory().available/(1024**3),
        "q_len": {name: len(LOCAL_QUEUES[name]) for name in LOCAL_QUEUES}
    }

def get_net_metrics():
    # 単純化: インターネットRTTを代表値で
    try:
        rtt = ping("8.8.8.8", unit="ms")
    except Exception:
        rtt = None
    return {"rtt_ms": rtt, "jitter_ms": 0.0, "loss_pct": 0.0}

# ====== Triggers ======
def need_mem_model(model: str, input_len: int) -> float:
    base = MODEL_MEM_GIB.get(model, 4.0)
    return base + 0.0002*input_len  # ごく小さく入力依存

def evaluate_triggers(edge, net, input_len, need_quality, task_type, thr, safety=1.2):
    def cmp(v, s, op): return {"val": v, "thr": s, "ok": op(v,s) if v is not None else None}

    # 最小必要VRAM（候補モデルの中で最小）で可否判定
    candidate_models = list(MODEL_MEM_GIB.keys())
    min_need = min(need_mem_model(m, input_len) for m in candidate_models)

    trig = {
      "edge_gpu_hot":  cmp(edge.get("gpu_util"), thr["gpu_util"], lambda v,s: v>s),
      "edge_temp_hot": cmp(edge.get("temp_c"),   thr["temp_c"],   lambda v,s: v>s),
      "edge_vram_low": cmp(edge.get("vram_free_gib"), safety*min_need, lambda v,s: v<s),
      "edge_queue_high": {k: cmp(edge["q_len"].get(k), thr["queue_len"], lambda v,s: v>s)
                          for k in edge["q_len"]},
      "net_cloud_ok": {
        "rtt_ms":  cmp(net.get("rtt_ms"),   thr["net_ok"]["rtt_ms"],   lambda v,s: v<s),
        "jitter_ms":cmp(net.get("jitter_ms"),thr["net_ok"]["jitter_ms"],lambda v,s: v<s),
        "loss_pct":cmp(net.get("loss_pct"),thr["net_ok"]["loss_pct"],lambda v,s: v<s),
      },
      "long_input": {"val": input_len, "thr": POLICY["length_breaks"]["long"], "ok": input_len>=POLICY["length_breaks"]["long"]},
      "short_rt_task": {"val": input_len, "thr": POLICY["length_breaks"]["short"], "ok": (input_len<POLICY["length_breaks"]["short"] and task_type in ("chat","ar") and not need_quality)},
      "need_quality": {"val": need_quality, "thr": True, "ok": bool(need_quality)}
    }
    resource_escape_global = any([
        trig["edge_gpu_hot"]["ok"],
        trig["edge_temp_hot"]["ok"],
        trig["edge_vram_low"]["ok"],
        any(v["ok"] for v in trig["edge_queue_high"].values())
    ])
    trig["resource_escape"] = {"ok": resource_escape_global}
    return trig

# ====== Edge model choice per Edge ======
def choose_model_for_edge(edge_name: str, input_len: int, need_quality: bool, task_type: str, edge_state):
    temp = edge_state.get("temp_c") or 0
    vram = edge_state.get("vram_free_gib") or 0
    gpu_hot = (edge_state.get("gpu_util") or 0) > POLICY["thresholds"]["gpu_util"]

    # Edgeごとの優先モデル順
    pref = {
      "edge1": ["tinyllama", "mistral", "llama3"],
      "edge2": ["llama3", "llama2:13b", "mixtral", "mistral", "tinyllama"]
    }.get(edge_name, ["tinyllama","mistral","llama3","llama2:13b","mixtral"])

    # タスク補正
    if input_len < POLICY["length_breaks"]["short"] and task_type in ("chat","ar") and not need_quality:
        pref = ["tinyllama"] + [m for m in pref if m!="tinyllama"]
    elif input_len >= POLICY["length_breaks"]["long"] or need_quality:
        pref = [m for m in pref if m!="tinyllama"] + ["tinyllama"]

    # 資源チェック
    for m in pref:
        need = need_mem_model(m, input_len) * POLICY.get("vram_safety_factor", 1.2)
        if vram >= need and temp < POLICY["thresholds"]["temp_c"] and not gpu_hot:
            return m
    # どれも無理なら最軽量
    return "tinyllama"

# ====== Scoring ======
def predict_latency(kind: str, input_len: int, rtt_ms: float|None):
    base = {"edge1":120,"edge2":140,"cloudA":250,"cloudB":280}.get(kind,300)
    net = 0 if kind.startswith("edge") else (rtt_ms or 80)*2
    size = 0.05*input_len
    return base + net + size

def predict_cost(kind: str, in_tok: int, out_tok: int=300):
    table = {"edge1":0.0,"edge2":0.0,"cloudA":0.003,"cloudB":0.0045}
    return (in_tok+out_tok)/1000.0 * table.get(kind,0.004)

def predict_quality(kind: str, task_type: str):
    base = {"edge1":0.78,"edge2":0.82,"cloudA":0.86,"cloudB":0.90}
    bump = 0.03 if task_type in ("code","research") and not kind.startswith("edge") else 0.0
    return base.get(kind,0.85)+bump

def score(kind, lat, cost, qual):
    w = POLICY["weights"]
    return (w["wL"]*lat) + (w["wC"]*cost) - (w["wQ"]*qual)

# ====== Router core ======
def try_edge(edge_name: str, edge_url: str, model: str, req):
    rid = req["req_id"]
    LOCAL_QUEUES[edge_name].append(rid)
    try:
        r = call_ollama(edge_url, model, req["prompt"], req["max_tokens"], req["temperature"])
    finally:
        if LOCAL_QUEUES[edge_name] and LOCAL_QUEUES[edge_name][0]==rid:
            LOCAL_QUEUES[edge_name].popleft()
        else:
            # 念のため remove
            try:
                LOCAL_QUEUES[edge_name].remove(rid)
            except ValueError:
                pass
    return r

def decide_and_call(payload, edge_state, net_state):
    # 入力
    req_id = payload.get("req_id") or str(uuid4())
    task_type = payload.get("task_type","chat")
    input_len = int(payload.get("input_len",200))
    need_quality = bool(payload.get("need_quality", False))
    prompt = payload.get("prompt","")
    max_tokens = int(payload.get("max_tokens",256))
    temperature = float(payload.get("temperature",0.7))

    triggers = evaluate_triggers(edge_state, net_state, input_len, need_quality, task_type, POLICY["thresholds"], POLICY.get("vram_safety_factor",1.2))
    short_rt = triggers["short_rt_task"]["ok"]
    long_in  = triggers["long_input"]["ok"]
    resource_escape = triggers["resource_escape"]["ok"]

    # 候補セット
    candidates = []
    if resource_escape or long_in or need_quality:
        candidates = ["cloudA","cloudB","edge1","edge2"]  # まずCloud寄り
    else:
        candidates = ["edge1","edge2","cloudA","cloudB"]
        if short_rt:
            # 短文はEdge fast-path
            candidates = ["edge1","edge2","cloudA","cloudB"]

    # スコアして並び替え
    scored = []
    for k in candidates:
        lat = predict_latency(k, input_len, net_state.get("rtt_ms"))
        cost = predict_cost(k, input_len)
        qual = predict_quality(k, task_type)
        s = score(k, lat, cost, qual)
        scored.append((s,k,{"lat":lat,"cost":cost,"qual":qual}))
    scored.sort(key=lambda x: x[0])

    # 実送信（上から順に試行）
    tag = {}
    for _,k,br in scored:
        if k.startswith("edge"):
            e = next(e for e in EDGES if e["name"]==k)
            model = choose_model_for_edge(k, input_len, need_quality, task_type, edge_state)
            r = try_edge(k, e["url"], model, {
                "req_id": req_id, "prompt": prompt, "max_tokens": max_tokens, "temperature": temperature
            })
            tag = {"edge_name": k, "edge_model": model, "score_breakdown": br}
        elif k=="cloudA":
            r = call_openai(prompt, max_tokens, temperature)
            tag = {"cloud_name": "cloudA", "cloud_model": "openai:"+OPENAI_MODEL, "score_breakdown": br}
        else:
            r = call_gemini(prompt, max_tokens, temperature)
            tag = {"cloud_name": "cloudB", "cloud_model": "gemini:"+GEMINI_MODEL, "score_breakdown": br}
        if r["ok"]:
            return k, r, triggers, tag

    return "none", {"ok":False,"error":"all routes failed"}, triggers, tag

# ====== API ======
@app.post("/route")
async def route_api(payload: dict):
    ts = time.time()
    edge_state = get_edge_metrics()
    net_state = get_net_metrics()

    route, result, triggers, tag = decide_and_call(payload, edge_state, net_state)

    logline = {
        "ts": ts,
        "req_id": payload.get("req_id"),
        "task_type": payload.get("task_type","chat"),
        "input_len": int(payload.get("input_len",200)),
        "Edge": edge_state,
        "Net": net_state,
        "Triggers": triggers,
        "DecisionPost": {"route_final": route, **tag},
        "Outcome": {
            "ttfb_ms": result.get("ttfb_ms"),
            "e2e_ms": result.get("e2e_ms"),
            "ok": result.get("ok"),
            "error": result.get("error"),
        }
    }
    os.makedirs("logs", exist_ok=True)
    with open(LOG_PATH, "a") as f: f.write(json.dumps(logline, ensure_ascii=False)+"\n")

    return JSONResponse(logline)
