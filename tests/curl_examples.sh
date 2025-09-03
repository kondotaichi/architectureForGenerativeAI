#!/bin/bash

# 短文（Edge軽量モデルが選ばれるはず）
curl -s localhost:8000/route \
  -H "Content-Type: application/json" \
  -d '{"req_id":"t1","task_type":"chat","input_len":180,"prompt":"Why sky is blue?"}'

# 長文（Cloudへ行くはず）
curl -s localhost:8000/route \
  -H "Content-Type: application/json" \
  -d '{"req_id":"t2","task_type":"chat","input_len":1600,"prompt":"Why sky is blue?"}'
