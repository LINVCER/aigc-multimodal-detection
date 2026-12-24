#!/usr/bin/env bash
# NLP 课程实验（DetectRL-ZH）一键脚本：数据 → 训练 → 评测 → 传统 / 零样本基线 → 汇总 → 打包
# ⚠️ DetectRL 为研究用许可，产出 checkpoint 不登记 VERSIONS.md、不部署；实验规范见 docs/reports/course-nlp/实验规范.md
# 前置：setup_env.sh 已执行（或已有含 torch / transformers 的环境）
# 用法:
#   bash training/scripts/course_nlp.sh data                  # 拉 NLPCC-2025-Task1 数据并转 schema
#   bash training/scripts/course_nlp.sh smoke                 # 200 条 dry-run + 零样本 16 条，验证链路与显存
#   bash training/scripts/course_nlp.sh train c3-fusion [43]  # 按主矩阵口径训练单个实验；第二个参数为种子（缺省 42）
#   bash training/scripts/course_nlp.sh eval  c3-fusion [43]  # 6 套评测集：0.5 阈值、val Youden 阈值、f3 长度分档校准各一份（f4 另加 f5-mil）
#   bash training/scripts/course_nlp.sh seeds                 # 关键对比（c1-1ep / c3）补跑种子 43、44
#   bash training/scripts/course_nlp.sh zeroshot              # z 系列零样本基线：打分（val / 评测集 / train）+ 评估
#   bash training/scripts/course_nlp.sh baselines             # b 系列传统基线（TF-IDF + LR / SVM、文体特征 + LR，CPU 即可）
#   bash training/scripts/course_nlp.sh aggregate             # 汇总全部结果为 results.md
#   bash training/scripts/course_nlp.sh all                   # data → c1–c6 → baselines → seeds → zeroshot → aggregate → pack
#   bash training/scripts/course_nlp.sh pack                  # 打包指标 / 日志 / 运行信息 / 零样本分数，不含权重
# 方法③（f4 / f5，24 GB 显卡，实验规范 §3.2 / §5.4），按顺序执行：
#   bash training/scripts/course_nlp.sh smoke-f4              # f4a 与占位窗口的 f4b 各训 2 步，再在小样本上跑 eval / lencal / MIL
#   bash training/scripts/course_nlp.sh lenstats              # 训练集 token 长度分布，首跑前定最大长度（不需要显卡）
#   bash training/scripts/course_nlp.sh layersel              # f4b 选层：冻结 Qwen2.5-7B + 训练集加噪验证（只用训练集）
#   bash training/scripts/course_nlp.sh sweep                 # f4a 扫参：LoRA 学习率 × 秩 9 组、20% 训练集，只看 val；可断点续跑
#   bash training/scripts/course_nlp.sh train f4a-qwen-fusion [43]  # 选定值写回配置并提交后再训，训练前自动核对
# 实验名：c1-cls-plain / c2-cls / c3-fusion / c4-no-cnn / c5-no-surface / c6-fusion-mtl / f2-fusion-crop /
#   f4a-qwen-fusion / f4b-qwen-mid / f4c-qwen-mid-cls
# 主矩阵口径（实验规范 §3.1）：1 epoch + 梯度检查点；c1 的产物目录为 c1-cls-plain-1ep，其余组不带后缀
# 训练环境变量：EPOCHS（默认 1）、GRAD_CKPT（默认 1）、RUN_TAG（目录后缀；改了轮数必须给，如 RUN_TAG=3ep EPOCHS=3）、
#   FORCE=1（允许覆盖已有 best.pth / layersel.json，仅用于实验规范 §7 的崩溃重跑）、
#   SKIP_F4_CHECK=1（跳过 f4 训练前的扫参 / 选层核对，须在结果备注中写明）
# 零样本环境变量：ZS_OBSERVER / ZS_PERFORMER（默认 Qwen2.5-1.5B / -Instruct）、ZS_BATCH（默认 8）
set -euo pipefail

cd "$(dirname "$0")/../.."          # 仓库根，以便 python -m ml.xxx
export PYTHONPATH="${PYTHONPATH:-}:$(pwd)"
export PYTHONUNBUFFERED=1           # 进度日志逐行落盘，不攒在 Python 的块缓冲里

# 三个目录可用 COURSE_* 环境变量覆盖，只为在本地用小模型自测整条链路；正式实验不要设
DATA_DIR="${COURSE_DATA_DIR:-ml/datasets/text/data/detectrl}"
SRC_DIR="${DETECTRL_SRC:-ml/datasets/text/raw/nlpcc2025-task1}"
CFG_DIR="${COURSE_CFG_DIR:-ml/configs/text/course}"
CKPT_DIR="${COURSE_CKPT_DIR:-ml/checkpoints/text/course}"
TOTAL_LOG="${CKPT_DIR}/run-all.log"    # 总日志：一条命令一行时间线，同时追加各命令完整输出
RUN_T0=$(date +%s)
ZS_DIR="${CKPT_DIR}/zeroshot"
EXPS=(c1-cls-plain c2-cls c3-fusion c4-no-cnn c5-no-surface c6-fusion-mtl)
SEED_EXPS=(c1-cls-plain c3-fusion)   # 实验规范 §4：关键对比跑 3 个种子（42 为默认，另补 43 / 44）
EXTRA_SEEDS=(43 44)
MAIN_EPOCHS=1                        # 主矩阵轮数（6 GB 显存约束下统一为 1 epoch，见实验规范 §3.1）
EPOCHS="${EPOCHS:-${MAIN_EPOCHS}}"
GRAD_CKPT="${GRAD_CKPT:-1}"
ZS_OBSERVER="${ZS_OBSERVER:-Qwen/Qwen2.5-1.5B}"
ZS_PERFORMER="${ZS_PERFORMER:-Qwen/Qwen2.5-1.5B-Instruct}"
ZS_BATCH="${ZS_BATCH:-8}"
SWEEP_DIR="${CKPT_DIR}/sweep-f4a"    # f4a 扫参产物（实验规范 §5.4），不进结果表
SWEEP_FRACTION=0.2                   # 扫参用的训练集比例
LAYERSEL_DIR="${CKPT_DIR}/layersel"  # f4b 选层与 token 长度统计

# 主矩阵里各组的默认目录后缀：不带后缀的 c1-cls-plain 是早先 3 epoch 的补充组，1 epoch 版本为 -1ep
default_tag() {
  if [ "$1" = "c1-cls-plain" ]; then echo "1ep"; fi
}

# 本次运行的目录后缀：显式给了 RUN_TAG（包括空串）就用它，否则用主矩阵默认值
tag_for() {
  if [ -n "${RUN_TAG+x}" ]; then echo "${RUN_TAG}"; else default_tag "$1"; fi
}

# 实验名 + 可选种子 → 产物目录名（与 train.py --tag / --seed 的 -{tag}-s{seed} 后缀一致）
run_name() {
  local tag
  tag="$(tag_for "$1")"
  echo "$1${tag:+-${tag}}${2:+-s$2}"
}

# ---------------------------------------------------------------------------
# 日志：每组实验各自一份日志（实验规范 §6 的 <编号>.train.log / <编号>.eval.log），
# 同时把全部命令的起止时间、耗时、退出码记进一份总日志 ${TOTAL_LOG}
# ---------------------------------------------------------------------------

ts() { date '+%Y-%m-%d %H:%M:%S'; }

# 写一行到控制台 + 总日志；给了本步日志路径时一并追加
note() {
  local logfile="${1:-}"
  shift
  mkdir -p "${CKPT_DIR}"
  if [ -n "${logfile}" ]; then
    printf '%s\n' "$*" | tee -a "${logfile}" "${TOTAL_LOG}"
  else
    printf '%s\n' "$*" | tee -a "${TOTAL_LOG}"
  fi
}

# 执行一条命令：记录开始 / 结束时间、耗时、退出码；失败立刻打印错误摘要并终止脚本，
# 不会静默跳到下一组实验。
# 用法：run_cmd <标签> <本步日志路径，空串表示只写总日志> -- <命令...>
run_cmd() {
  local label="$1" logfile="${2:-}"
  shift 2
  [ "${1:-}" = "--" ] && shift
  [ -n "${logfile}" ] && mkdir -p "$(dirname "${logfile}")"
  local t_start rc elapsed tail_txt=""
  t_start=$(date +%s)
  note "${logfile}" "[$(ts)] >>> BEGIN ${label}"
  # 单条命令的失败要在这里显式取退出码，不能被 set -e 直接吞掉
  set +e
  if [ -n "${logfile}" ]; then
    "$@" 2>&1 | tee -a "${logfile}" "${TOTAL_LOG}"
  else
    "$@" 2>&1 | tee -a "${TOTAL_LOG}"
  fi
  rc=${PIPESTATUS[0]}
  set -e
  elapsed=$(( $(date +%s) - t_start ))
  if [ "${rc}" -eq 0 ]; then
    note "${logfile}" "[$(ts)] <<< END   ${label} exit=0 elapsed=${elapsed}s"
    return 0
  fi
  # 先把错误摘要切出来，再写结束行，避免摘要里全是收尾信息
  tail_txt="$(tail -n 20 "${logfile:-${TOTAL_LOG}}" 2>/dev/null || true)"
  note "${logfile}" "[$(ts)] <<< END   ${label} exit=${rc} elapsed=${elapsed}s"
  note "${logfile}" "!!!! ${label} 失败（exit=${rc}，耗时 ${elapsed}s），已中止，后续步骤不再执行"
  note "${logfile}" "---- 错误摘要：$(basename "${logfile:-${TOTAL_LOG}}") 末 20 行 ----"
  printf '%s\n' "${tail_txt}" | tee -a "${TOTAL_LOG}"
  exit "${rc}"
}

_on_exit() {
  local rc=$?
  note "" "[$(ts)] ##### course_nlp.sh 结束 exit=${rc} 总耗时=$(( $(date +%s) - RUN_T0 ))s 总日志=${TOTAL_LOG}" || true
  return "${rc}"
}
trap _on_exit EXIT

step_data() {
  if [ ! -f "${SRC_DIR}/data/test_with_label.json" ]; then
    note "" "=== [data] clone NLPCC-2025-Task1 → ${SRC_DIR} ==="
    rm -rf "${SRC_DIR}"
    run_cmd "data.clone" "" -- git clone --depth 1 https://github.com/NLP2CT/NLPCC-2025-Task1 "${SRC_DIR}"
  fi
  note "" "=== [data] ingest → ${DATA_DIR} ==="
  run_cmd "data.ingest" "" -- python -m ml.datasets.text.ingest_detectrl --src "${SRC_DIR}/data" --out "${DATA_DIR}"
}

step_smoke() {
  note "" "=== [smoke] 200 条 dry-run + 零样本 16 条 ==="
  run_cmd "smoke.train" "" -- python -m ml.training.text.train --config "${CFG_DIR}/course-c3-fusion.yaml" \
    --max-train-samples 200 --epochs 1 --dry-run
  # 零样本：下载两个模型，用 val 和 512 字档各 16 条试跑，确认显存够；产物写到临时目录，不污染正式结果
  local tmp
  tmp="$(mktemp -d)"
  run_cmd "smoke.zeroshot.score" "" -- python -m ml.experiments.course_nlp.zeroshot score --data-dir "${DATA_DIR}" --out "${tmp}" \
    --splits val,eval_len512 --max-samples 16 --batch-size "${ZS_BATCH}" \
    --observer "${ZS_OBSERVER}" --performer "${ZS_PERFORMER}"
  run_cmd "smoke.zeroshot.eval" "" -- python -m ml.experiments.course_nlp.zeroshot eval --out "${tmp}"
  rm -rf "${tmp}"
  note "" "smoke OK"
}

step_train() {
  local exp="$1" seed="${2:-}" name log tag
  name="$(run_name "$exp" "$seed")"
  tag="$(tag_for "$exp")"
  # 编号冻结（实验规范 §3）：轮数偏离主矩阵却沿用默认目录名，会和主矩阵结果混在一起
  if [ "${EPOCHS}" != "${MAIN_EPOCHS}" ] && [ -z "${RUN_TAG+x}" ]; then
    note "" "!!!! EPOCHS=${EPOCHS} 与主矩阵（${MAIN_EPOCHS}）不同，请同时给 RUN_TAG（如 RUN_TAG=${EPOCHS}ep）"
    exit 2
  fi
  if [ -f "${CKPT_DIR}/${name}/best.pth" ] && [ "${FORCE:-0}" != "1" ]; then
    note "" "!!!! ${CKPT_DIR}/${name}/best.pth 已存在，拒绝覆盖；崩溃重跑请加 FORCE=1（实验规范 §7）"
    exit 2
  fi
  # f4 系列：扫参选定的 lr / LoRA 秩、选层窗口和最大长度必须已写进配置（实验规范 §5.4、§3.2）
  if [[ "${exp}" == f4* ]] && [ "${SKIP_F4_CHECK:-0}" != "1" ]; then
    run_cmd "f4check:${name}" "" -- python -m ml.experiments.course_nlp.sweep check \
      --config "${CFG_DIR}/course-${exp}.yaml" --root "${CKPT_DIR}"
  fi
  log="${CKPT_DIR}/${name}/${name}.train.log"      # §6：日志落在该组自己的产物目录
  note "" "=== [train] ${name}（epochs=${EPOCHS} grad_ckpt=${GRAD_CKPT}）→ ${log} ==="
  local extra=()
  [ -n "${tag}" ] && extra+=(--tag "${tag}")
  [ -n "${seed}" ] && extra+=(--seed "${seed}")
  [ "${GRAD_CKPT}" = "1" ] && extra+=(--grad-ckpt)
  run_cmd "train:${name}" "${log}" -- python -m ml.training.text.train \
    --config "${CFG_DIR}/course-${exp}.yaml" --epochs "${EPOCHS}" ${extra[@]+"${extra[@]}"}
}

step_eval() {
  local exp="$1" seed="${2:-}" name log
  name="$(run_name "$exp" "$seed")"
  log="${CKPT_DIR}/${name}/${name}.eval.log"
  note "" "=== [eval] ${name} ==="
  # 主结果：校准后 0.5 阈值（实验规范 §2.3）
  run_cmd "eval:${name}" "${log}" -- python -m ml.evaluation.text.eval \
    --checkpoint "${CKPT_DIR}/${name}/best.pth" --evalset-dir "${DATA_DIR}/evalsets" \
    --dump-preds "${CKPT_DIR}/${name}/preds"      # 逐条预测（只含文本指纹），供错例分析与画图
  # 补充：val 上的 Youden 阈值，对照 val / test 先验差异的影响
  run_cmd "eval-youden:${name}" "${CKPT_DIR}/${name}/${name}.eval-youden.log" -- python -m ml.evaluation.text.eval \
    --checkpoint "${CKPT_DIR}/${name}/best.pth" --evalset-dir "${DATA_DIR}/evalsets" --threshold-key youden \
    --out "${CKPT_DIR}/${name}/eval-report.youden.json"
  # f3-lencal：长度分档校准（后处理，只用 val），结果单独写 eval-report.lencal.json，不影响主结果
  run_cmd "lencal:${name}" "${CKPT_DIR}/${name}/${name}.lencal.log" -- python -m ml.experiments.course_nlp.lencal \
    --checkpoint "${CKPT_DIR}/${name}/best.pth" --val-jsonl "${DATA_DIR}/val.jsonl" --evalset-dir "${DATA_DIR}/evalsets"
  # f5-mil：句级多示例打分（后处理，只用 val 校准），只适用于大模型底座；整篇 logit 与上面的逐条预测对照
  if [[ "${exp}" == f4* ]]; then
    run_cmd "mil:${name}" "${CKPT_DIR}/${name}/${name}.mil.log" -- python -m ml.experiments.course_nlp.mil \
      --checkpoint "${CKPT_DIR}/${name}/best.pth" --val-jsonl "${DATA_DIR}/val.jsonl" --evalset-dir "${DATA_DIR}/evalsets" \
      --dump-preds "${CKPT_DIR}/${name}/preds-mil" --check-preds "${CKPT_DIR}/${name}/preds"
  fi
}

# ---------------------------------------------------------------------------
# 方法③（f4 / f5）的准备步骤：冒烟 → 长度统计 → 选层 → 扫参，结果写回配置并提交后再训练
# ---------------------------------------------------------------------------

step_smoke_f4() {
  local tmp v
  tmp="$(mktemp -d)"
  note "" "=== [smoke-f4] f4a 与占位窗口的 f4b 各训 2 步，再在小样本上跑 eval / lencal / MIL（临时目录 ${tmp}）==="
  run_cmd "smoke-f4.prepare" "" -- python -m ml.experiments.course_nlp.smoke_f4 \
    --config "${CFG_DIR}/course-f4a-qwen-fusion.yaml" --data-dir "${DATA_DIR}" --out "${tmp}"
  for v in f4a f4b; do
    run_cmd "smoke-f4.train:${v}" "" -- python -m ml.training.text.train --config "${tmp}/${v}.yaml" \
      --max-train-samples 64 --grad-ckpt
    run_cmd "smoke-f4.eval:${v}" "" -- python -m ml.evaluation.text.eval --checkpoint "${tmp}/${v}/best.pth" \
      --evalset-dir "${tmp}/data/evalsets" --dump-preds "${tmp}/${v}/preds"
    run_cmd "smoke-f4.lencal:${v}" "" -- python -m ml.experiments.course_nlp.lencal --checkpoint "${tmp}/${v}/best.pth" \
      --val-jsonl "${tmp}/data/val.jsonl" --evalset-dir "${tmp}/data/evalsets"
    run_cmd "smoke-f4.mil:${v}" "" -- python -m ml.experiments.course_nlp.mil --checkpoint "${tmp}/${v}/best.pth" \
      --val-jsonl "${tmp}/data/val.jsonl" --evalset-dir "${tmp}/data/evalsets" \
      --dump-preds "${tmp}/${v}/preds-mil" --check-preds "${tmp}/${v}/preds"
  done
  rm -rf "${tmp}"
  note "" "smoke-f4 OK（显存峰值见训练日志里的 peak_mem）"
}

step_lenstats() {
  note "" "=== [lenstats] 训练集 token 长度分布 → ${LAYERSEL_DIR}/lenstats.json ==="
  run_cmd "lenstats" "${LAYERSEL_DIR}/lenstats.log" -- python -m ml.experiments.course_nlp.layersel lenstats \
    --config "${CFG_DIR}/course-f4a-qwen-fusion.yaml" --out "${LAYERSEL_DIR}"
}

step_layersel() {
  # 选层结果写进配置后冻结：已有结果时不覆盖（重跑可能因浮点差异选到别的层）
  if [ -f "${LAYERSEL_DIR}/layersel.json" ] && [ "${FORCE:-0}" != "1" ]; then
    note "" "!!!! ${LAYERSEL_DIR}/layersel.json 已存在，拒绝覆盖；崩溃重跑请加 FORCE=1（实验规范 §7）"
    exit 2
  fi
  note "" "=== [layersel] f4b 选层：冻结底座 + 训练集加噪验证 → ${LAYERSEL_DIR}/layersel.json ==="
  run_cmd "layersel" "${LAYERSEL_DIR}/layersel.log" -- python -m ml.experiments.course_nlp.layersel select \
    --config "${CFG_DIR}/course-f4b-qwen-mid.yaml" --out "${LAYERSEL_DIR}"
}

step_sweep() {
  local cfg name
  note "" "=== [sweep] f4a 扫参：LoRA 学习率 × 秩 9 组，训练集 ${SWEEP_FRACTION}，只看 val → ${SWEEP_DIR} ==="
  run_cmd "sweep.configs" "" -- python -m ml.experiments.course_nlp.sweep configs \
    --config "${CFG_DIR}/course-f4a-qwen-fusion.yaml" --out "${SWEEP_DIR}" --fraction "${SWEEP_FRACTION}"
  for cfg in "${SWEEP_DIR}"/configs/*.yaml; do
    name="$(basename "${cfg}" .yaml)"
    if [ -f "${SWEEP_DIR}/${name}/metrics.json" ]; then
      note "" "--- [sweep] ${name} 已完成，跳过"
      continue
    fi
    run_cmd "sweep:${name}" "${SWEEP_DIR}/${name}/${name}.train.log" -- python -m ml.training.text.train \
      --config "${cfg}" --train-fraction "${SWEEP_FRACTION}" --grad-ckpt
  done
  run_cmd "sweep.summary" "${SWEEP_DIR}/sweep-summary.log" -- python -m ml.experiments.course_nlp.sweep summary \
    --out "${SWEEP_DIR}"
}

step_seeds() {
  for e in "${SEED_EXPS[@]}"; do
    for s in "${EXTRA_SEEDS[@]}"; do step_train "$e" "$s"; step_eval "$e" "$s"; done
  done
}

step_zeroshot() {
  note "" "=== [zeroshot] ${ZS_OBSERVER} / ${ZS_PERFORMER} ==="
  mkdir -p "${ZS_DIR}"
  # val 与评测集先跑：z 系列结果只依赖这两部分；train 的分数留给第二阶段 f 系列当特征
  run_cmd "zeroshot.score" "${CKPT_DIR}/zeroshot.score.log" -- python -m ml.experiments.course_nlp.zeroshot score \
    --data-dir "${DATA_DIR}" --out "${ZS_DIR}" --splits val,evalsets,train --batch-size "${ZS_BATCH}" \
    --observer "${ZS_OBSERVER}" --performer "${ZS_PERFORMER}"
  run_cmd "zeroshot.eval" "${CKPT_DIR}/zeroshot.eval.log" -- python -m ml.experiments.course_nlp.zeroshot eval --out "${ZS_DIR}"
}

step_baselines() {
  note "" "=== [baselines] b1–b3 ==="
  run_cmd "baselines" "${CKPT_DIR}/baselines.log" -- python -m ml.experiments.course_nlp.baselines \
    --config "${CFG_DIR}/course-c3-fusion.yaml" --evalset-dir "${DATA_DIR}/evalsets" --out "${CKPT_DIR}"
}

step_aggregate() {
  # 远程先在产物目录生成一份，随 pack 回传；正式的 docs/reports/course-nlp/results.md 在本地由回传包生成
  note "" "=== [aggregate] → ${CKPT_DIR}/results.md ==="
  run_cmd "aggregate" "" -- python -m ml.experiments.course_nlp.aggregate --root "${CKPT_DIR}" --out "${CKPT_DIR}/results.md"
}

step_pack() {
  local out list
  out="${CKPT_DIR}/course-results-$(date +%Y%m%d-%H%M).tar.gz"
  list="$(mktemp)"
  # 只打包指标、配置快照、运行信息、日志和零样本分数（分数文件不含原文，只有文本指纹），不含权重；
  # f4 另含选层 / 长度统计 / 扫参汇总与 MIL 逐条预测（同样只有文本指纹）
  (cd "${CKPT_DIR}" && find . -maxdepth 3 -type f \( -name metrics.json -o -name 'eval-report*.json' \
    -o -name config.snapshot.yaml -o -name 'run-meta*.json' -o -name '*.log' \
    -o -name layersel.json -o -name lenstats.json -o -name 'sweep-summary.*' \
    -o -path './zeroshot/scores/*.jsonl' -o -path './*/preds/*.jsonl' -o -path './*/preds-mil/*.jsonl' \
    -o -path ./results.md \) | sort) > "${list}"
  tar -czf "${out}" -C "${CKPT_DIR}" -T "${list}"
  note "" "打包完成：${out}（$(wc -l < "${list}") 个文件）"
  rm -f "${list}"
}

mkdir -p "${CKPT_DIR}"
case "${1:-}" in
  data)     step_data ;;
  smoke)    TOTAL_LOG="${CKPT_DIR}/run-smoke.log"; step_smoke ;;   # 冒烟不写进正式总日志
  train)    step_train "${2:?需要实验名}" "${3:-}" ;;
  eval)     step_eval "${2:?需要实验名}" "${3:-}" ;;
  seeds)    step_seeds ;;
  zeroshot) step_zeroshot ;;
  baselines) step_baselines ;;
  aggregate) step_aggregate ;;
  all)      step_data; for e in "${EXPS[@]}"; do step_train "$e"; step_eval "$e"; done
            step_baselines; step_seeds; step_zeroshot; step_aggregate; step_pack ;;
  pack)     step_pack ;;
  smoke-f4) TOTAL_LOG="${CKPT_DIR}/run-smoke-f4.log"; step_smoke_f4 ;;   # 冒烟不写进正式总日志
  lenstats) step_lenstats ;;
  layersel) step_layersel ;;
  sweep)    step_sweep ;;
  *)        trap - EXIT; sed -n '2,/^set -euo pipefail/p' "$0" | sed '$d'; exit 1 ;;   # 只打印用法（文件头注释），不记总日志
esac
