🔧 手順（実行方法）
1. main.py を編集する

decide_and_call() 内にルールを 1 行入れます。

def decide_and_call(payload, edge_state, net_state):
    ...
    triggers = evaluate_triggers(...)
    short_rt = triggers["short_rt_task"]["ok"]
    long_in  = triggers["long_input"]["ok"]
    need_quality = triggers["need_quality"]["ok"]
    resource_escape = triggers["resource_escape"]["ok"]

    # 候補セット（ここまで既存）
    candidates = []
    if resource_escape or long_in or need_quality:
        candidates = ["cloudA","cloudB","edge1","edge2"]
    else:
        candidates = ["edge1","edge2","cloudA","cloudB"]
        if short_rt:
            candidates = ["edge1","edge2","cloudA","cloudB"]

    # 👇 このブロックを追加 👇
    if long_in and need_quality:
        candidates = ["edge2","cloudB","cloudA","edge1"]


これで「長文かつ高品質要求」の場合は強制的に edge2 → cloudB → cloudA → edge1 の順に評価されます。

2. サーバを再起動する

仮想環境を有効化してから uvicorn を再起動。

cd ~/kondoHome/202509ReduceOffloadGA/logForDistributedLLM
source venv/bin/activate  # もし venv を作った場所が .venv なら: source .venv/bin/activate
uvicorn main:app --reload --port 8000

3. Edge2 の Ollama サーバを用意

Edge2 用に heavy モデル（gpt-oss:20b, llama2:13b）をロードしてウォームアップ。

# Edge2 サーバ起動
OLLAMA_HOST=127.0.0.1:11435 ollama serve &

# モデルをpull（済なら不要）
OLLAMA_HOST=127.0.0.1:11435 ollama pull gpt-oss:20b
OLLAMA_HOST=127.0.0.1:11435 ollama pull llama2:13b

# ウォームアップ
curl -s http://127.0.0.1:11435/api/generate -d '{"model":"gpt-oss:20b","prompt":"warm","stream":false,"options":{"num_predict":8}}' >/dev/null

4. リクエストを送ってみる
短文テスト（Edge1に行く想定）
curl -s localhost:8000/route -H 'Content-Type: application/json' \
  -d '{"req_id":"s1","task_type":"chat","input_len":120,"need_quality":false,"prompt":"Why sky is blue?","max_tokens":200,"temperature":0.3}'


👉 edge1/tinyllama が選ばれ、TTFB ~1s 以下を狙えます。

長文＋高品質テスト（Edge2かCloudに行く想定）
curl -s localhost:8000/route -H 'Content-Type: application/json' \
  -d '{"req_id":"l1","task_type":"chat","input_len":1200,"need_quality":true,"prompt":"Explain Meiji reformation clearly","max_tokens":300}'


👉 今度は edge2/gpt-oss:20b または cloudB(Gemini) に流れるはずです。
ログの DecisionPost が edge2 か cloudB になっていれば成功。

🧾 実行したらどうなるか？

短文・軽いタスク
→ これまで通り edge1/tinyllama に行く。低遅延で安価。

長文＋高品質要求タスク
→ 今回追加したルールで、edge1 には行かず、まず edge2 heavy → CloudB → CloudA に回る。

Edge2 が空いていれば gpt-oss:20b / llama2:13b が選ばれ、精度寄りの応答が返る。

Edge2 が使えない場合は Cloud に逃がし、精度を確保する。# architectureForGenerativeAI
