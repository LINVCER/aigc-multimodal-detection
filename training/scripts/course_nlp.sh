#!/usr/bin/env bash
# NLP 课程实验（DetectRL-ZH）一键脚本：数据 → 训练 → 评测
# ⚠️ DetectRL 为研究用许可，产出 checkpoint 不登记 VERSIONS.md、不部署
# 前置：setup_env.sh 已执行（或已有含 torch / transformers 的环境）
# 用法:
#   bash training/scripts/course_nlp.sh data                 # 拉 NLPCC-2025-Task1 数据并转 schema
#   bash training/scripts/course_nlp.sh smoke                # 200 条 dry-run，验证链路
#   bash training/scripts/course_nlp.sh train c3-fusion      # 训练单个实验（c1-cls-plain / c2-cls / c3-fusion / c4-no-cnn / c5-no-surface / c6-fusion-mtl）
#   bash training/scripts/course_nlp.sh eval  c3-fusion      # 在 8 套评测集上评估
#   bash training/scripts/course_nlp.sh all                  # data → 6 组实验依次 train + eval
#   bash training/scripts/course_nlp.sh pack                 # 把各实验 metrics / eval-report 打包，便于回传
set -euo pipefail

cd "$(dirname "$0")/../.."          # 仓库根，以便 python -m ml.xxx
export PYTHONPATH="${PYTHONPATH:-}:$(pwd)"

DATA_DIR="ml/datasets/text/data/detectrl"
SRC_DIR="${DETECTRL_SRC:-ml/datasets/text/raw/nlpcc2025-task1}"
CFG_DIR="ml/configs/text/course"
CKPT_DIR="ml/checkpoints/text/course"
EXPS=(c1-cls-plain c2-cls c3-fusion c4-no-cnn c5-no-surface c6-fusion-mtl)

step_data() {
  if [ ! -f "${SRC_DIR}/data/test_with_label.json" ]; then
    echo "=== [data] clone NLPCC-2025-Task1 → ${SRC_DIR} ==="
    rm -rf "${SRC_DIR}"
    git clone --depth 1 https://github.com/NLP2CT/NLPCC-2025-Task1 "${SRC_DIR}"
  fi
  python -m ml.datasets.text.ingest_detectrl --src "${SRC_DIR}/data" --out "${DATA_DIR}"
}

step_smoke() {
  python -m ml.training.text.train --config "${CFG_DIR}/course-c3-fusion.yaml" \
    --max-train-samples 200 --epochs 1 --dry-run
}

step_train() {
  local exp="$1"
  echo "=== [train] ${exp} ==="
  python -m ml.training.text.train --config "${CFG_DIR}/course-${exp}.yaml" 2>&1 | tee "${CKPT_DIR}/${exp}.train.log"
}

step_eval() {
  local exp="$1"
  echo "=== [eval] ${exp} ==="
  python -m ml.evaluation.text.eval --checkpoint "${CKPT_DIR}/${exp}/best.pth" \
    --evalset-dir "${DATA_DIR}/evalsets" 2>&1 | tee "${CKPT_DIR}/${exp}.eval.log"
}

step_pack() {
  local out="${CKPT_DIR}/course-results-$(date +%Y%m%d-%H%M).tar.gz"
  # 只打包指标与日志，不含权重
  tar -czf "${out}" -C "${CKPT_DIR}" $(cd "${CKPT_DIR}" && ls -d */metrics.json */eval-report.json */config.snapshot.yaml *.log 2>/dev/null)
  echo "打包完成：${out}"
}

mkdir -p "${CKPT_DIR}"
case "${1:-}" in
  data)  step_data ;;
  smoke) step_smoke ;;
  train) step_train "${2:?需要实验名}" ;;
  eval)  step_eval "${2:?需要实验名}" ;;
  all)   step_data; for e in "${EXPS[@]}"; do step_train "$e"; step_eval "$e"; done; step_pack ;;
  pack)  step_pack ;;
  *)     sed -n '2,12p' "$0"; exit 1 ;;
esac
