#!/usr/bin/env bash
# NLP 课程实验（DetectRL-ZH）一键脚本：数据 → 训练 → 评测 → 传统 / 零样本基线 → 汇总 → 打包
# ⚠️ DetectRL 为研究用许可，产出 checkpoint 不登记 VERSIONS.md、不部署；实验规范见 docs/reports/course-nlp/实验规范.md
# 前置：setup_env.sh 已执行（或已有含 torch / transformers 的环境）
# 用法:
#   bash training/scripts/course_nlp.sh data                  # 拉 NLPCC-2025-Task1 数据并转 schema
#   bash training/scripts/course_nlp.sh smoke                 # 200 条 dry-run + 零样本 16 条，验证链路与显存
#   bash training/scripts/course_nlp.sh train c3-fusion [43]  # 训练单个实验；第二个参数为种子（缺省用配置里的 42）
#   bash training/scripts/course_nlp.sh eval  c3-fusion [43]  # 在 6 套评测集上评估（0.5 阈值 + val Youden 阈值各一份）
#   bash training/scripts/course_nlp.sh seeds                 # 关键对比（c1 / c3）补跑种子 43、44
#   bash training/scripts/course_nlp.sh zeroshot              # z 系列零样本基线：打分（val / 评测集 / train）+ 评估
#   bash training/scripts/course_nlp.sh baselines             # b 系列传统基线（TF-IDF + LR / SVM、文体特征 + LR，CPU 即可）
#   bash training/scripts/course_nlp.sh aggregate             # 汇总全部结果为 results.md
#   bash training/scripts/course_nlp.sh all                   # data → c1–c6 → baselines → seeds → zeroshot → aggregate → pack
#   bash training/scripts/course_nlp.sh pack                  # 打包指标 / 日志 / 运行信息 / 零样本分数，不含权重
# 实验名：c1-cls-plain / c2-cls / c3-fusion / c4-no-cnn / c5-no-surface / c6-fusion-mtl
# 环境变量：ZS_OBSERVER / ZS_PERFORMER（零样本模型，默认 Qwen2.5-1.5B / -Instruct）、ZS_BATCH（默认 8）
set -euo pipefail

cd "$(dirname "$0")/../.."          # 仓库根，以便 python -m ml.xxx
export PYTHONPATH="${PYTHONPATH:-}:$(pwd)"

DATA_DIR="ml/datasets/text/data/detectrl"
SRC_DIR="${DETECTRL_SRC:-ml/datasets/text/raw/nlpcc2025-task1}"
CFG_DIR="ml/configs/text/course"
CKPT_DIR="ml/checkpoints/text/course"
ZS_DIR="${CKPT_DIR}/zeroshot"
EXPS=(c1-cls-plain c2-cls c3-fusion c4-no-cnn c5-no-surface c6-fusion-mtl)
SEED_EXPS=(c1-cls-plain c3-fusion)   # 实验规范 §4：关键对比跑 3 个种子（42 为默认，另补 43 / 44）
EXTRA_SEEDS=(43 44)
ZS_OBSERVER="${ZS_OBSERVER:-Qwen/Qwen2.5-1.5B}"
ZS_PERFORMER="${ZS_PERFORMER:-Qwen/Qwen2.5-1.5B-Instruct}"
ZS_BATCH="${ZS_BATCH:-8}"

# 实验名 + 可选种子 → 产物目录名（与 train.py --seed 的 -s{seed} 后缀一致）
run_name() {
  if [ -n "${2:-}" ]; then echo "$1-s$2"; else echo "$1"; fi
}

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
  # 零样本：下载两个模型，用 val 和 512 字档各 16 条试跑，确认显存够；产物写到临时目录，不污染正式结果
  local tmp
  tmp="$(mktemp -d)"
  python -m ml.experiments.course_nlp.zeroshot score --data-dir "${DATA_DIR}" --out "${tmp}" \
    --splits val,eval_len512 --max-samples 16 --batch-size "${ZS_BATCH}" \
    --observer "${ZS_OBSERVER}" --performer "${ZS_PERFORMER}"
  python -m ml.experiments.course_nlp.zeroshot eval --out "${tmp}"
  rm -rf "${tmp}"
  echo "smoke OK"
}

step_train() {
  local exp="$1" seed="${2:-}" name
  name="$(run_name "$exp" "$seed")"
  echo "=== [train] ${name} ==="
  python -m ml.training.text.train --config "${CFG_DIR}/course-${exp}.yaml" ${seed:+--seed "$seed"} \
    2>&1 | tee "${CKPT_DIR}/${name}.train.log"
}

step_eval() {
  local exp="$1" seed="${2:-}" name
  name="$(run_name "$exp" "$seed")"
  echo "=== [eval] ${name} ==="
  # 主结果：校准后 0.5 阈值（实验规范 §2.3）
  python -m ml.evaluation.text.eval --checkpoint "${CKPT_DIR}/${name}/best.pth" \
    --evalset-dir "${DATA_DIR}/evalsets" 2>&1 | tee "${CKPT_DIR}/${name}.eval.log"
  # 补充：val 上的 Youden 阈值，对照 val / test 先验差异的影响
  python -m ml.evaluation.text.eval --checkpoint "${CKPT_DIR}/${name}/best.pth" \
    --evalset-dir "${DATA_DIR}/evalsets" --threshold-key youden \
    --out "${CKPT_DIR}/${name}/eval-report.youden.json" 2>&1 | tee "${CKPT_DIR}/${name}.eval-youden.log"
}

step_seeds() {
  for e in "${SEED_EXPS[@]}"; do
    for s in "${EXTRA_SEEDS[@]}"; do step_train "$e" "$s"; step_eval "$e" "$s"; done
  done
}

step_zeroshot() {
  echo "=== [zeroshot] ${ZS_OBSERVER} / ${ZS_PERFORMER} ==="
  mkdir -p "${ZS_DIR}"
  # val 与评测集先跑：z 系列结果只依赖这两部分；train 的分数留给第二阶段 f 系列当特征
  python -m ml.experiments.course_nlp.zeroshot score --data-dir "${DATA_DIR}" --out "${ZS_DIR}" \
    --splits val,evalsets,train --batch-size "${ZS_BATCH}" \
    --observer "${ZS_OBSERVER}" --performer "${ZS_PERFORMER}" 2>&1 | tee "${CKPT_DIR}/zeroshot.score.log"
  python -m ml.experiments.course_nlp.zeroshot eval --out "${ZS_DIR}" 2>&1 | tee "${CKPT_DIR}/zeroshot.eval.log"
}

step_baselines() {
  echo "=== [baselines] b1–b3 ==="
  python -m ml.experiments.course_nlp.baselines --config "${CFG_DIR}/course-c3-fusion.yaml"     --evalset-dir "${DATA_DIR}/evalsets" --out "${CKPT_DIR}" 2>&1 | tee "${CKPT_DIR}/baselines.log"
}

step_aggregate() {
  # 远程先在产物目录生成一份，随 pack 回传；正式的 docs/reports/course-nlp/results.md 在本地由回传包生成
  python -m ml.experiments.course_nlp.aggregate --root "${CKPT_DIR}" --out "${CKPT_DIR}/results.md"
}

step_pack() {
  local out list
  out="${CKPT_DIR}/course-results-$(date +%Y%m%d-%H%M).tar.gz"
  list="$(mktemp)"
  # 只打包指标、配置快照、运行信息、日志和零样本分数（分数文件不含原文，只有文本指纹），不含权重
  (cd "${CKPT_DIR}" && find . -maxdepth 3 -type f \( -name metrics.json -o -name 'eval-report*.json' \
    -o -name config.snapshot.yaml -o -name 'run-meta*.json' -o -name '*.log' \
    -o -path './zeroshot/scores/*.jsonl' -o -path ./results.md \) | sort) > "${list}"
  tar -czf "${out}" -C "${CKPT_DIR}" -T "${list}"
  echo "打包完成：${out}（$(wc -l < "${list}") 个文件）"
  rm -f "${list}"
}

mkdir -p "${CKPT_DIR}"
case "${1:-}" in
  data)     step_data ;;
  smoke)    step_smoke ;;
  train)    step_train "${2:?需要实验名}" "${3:-}" ;;
  eval)     step_eval "${2:?需要实验名}" "${3:-}" ;;
  seeds)    step_seeds ;;
  zeroshot) step_zeroshot ;;
  baselines) step_baselines ;;
  aggregate) step_aggregate ;;
  all)      step_data; for e in "${EXPS[@]}"; do step_train "$e"; step_eval "$e"; done
            step_baselines; step_seeds; step_zeroshot; step_aggregate; step_pack ;;
  pack)     step_pack ;;
  *)        sed -n '2,17p' "$0"; exit 1 ;;
esac
