"""
大模型底座的融合检测器（方法③ / f4 系列，训练与推理共用）
=========================================================

结构与 c3 的融合头相同，只换底座和语义表示的取法（实验规范 §3.2）::

    Qwen2.5（4bit NF4 量化 + LoRA）→ 选定层的 token 隐状态 [B, T, H]
        · pool = last：取最后一层（经底座自带的最终 RMSNorm）
        · pool = mid，pool_layers = [a, b]：只加载前 b 层，取第 a..b 层输出的平均，
          再过底座最终的 RMSNorm（不训练），与 last 读到的是同一尺度
    ├─ h_sem = [最后一个有效 token ; 有效 token 均值]                 [B, 2H]
    ├─ h_cnn = 多尺度 CNN（沿用 MultiScaleTextCNN）                    [B, F·|K|]
    └─ f     = MLP(标准化后的文体特征)                                  [B, S]
    fused = LayerNorm([h_sem ; h_cnn ; f]) → classifier → logits      [B, 2]
    arch = cls_only 时只用 h_sem（f4c）。

另外提供逐句打分（f5-mil）：整篇一次前向，句子的语义表示在句子 token 区间内按同样方式计算，
CNN 在整篇上卷积后在区间内做最大池化，文体特征沿用整篇的值，见 span_logits。

层号约定：第 L 层指第 L 个 decoder 层的输出（1 起），不含嵌入层；与 ml/experiments/course_nlp/layersel.py 一致。
层输出用前向钩子取，不依赖 output_hidden_states（不同 transformers 版本对它的末项是否归一化处理不同）。

checkpoint 只存 LoRA 与各个头的参数（export_state_dict），加载时按 hyperparams.llm 重建底座再灌入，
见 ml/common/checkpoint.py。底座权重从 Hub 或本地目录读取，不随 checkpoint 保存。
"""
from __future__ import annotations

import logging
from typing import Sequence

import torch
import torch.nn as nn
import torch.nn.functional as F

from ml.common.fusion_model import ARCH_CLS_ONLY, ARCH_FUSION, ARCHS, MultiScaleTextCNN

log = logging.getLogger(__name__)

POOL_LAST = "last"
POOL_MID = "mid"
LORA_TARGETS = ("q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj")
QUANT_NF4 = "nf4"
_NOT_EXPORTED = ("backbone.", "pool_norm.")     # 底座自带的参数不随 checkpoint 保存（LoRA 除外）

__all__ = [
    "POOL_LAST", "POOL_MID", "LORA_TARGETS", "QUANT_NF4",
    "LLMFusionDetector", "is_llm_hparams", "resolve_llm_config", "load_llm_backbone", "decoder_layers",
]


def is_llm_hparams(hp: dict) -> bool:
    """
    判断 checkpoint 的超参是否属于大模型底座（f4 系列）
    @param hp checkpoint.hyperparams 或训练配置的 model 段
    @return 有 llm 字段时为 True
    """
    return bool(hp.get("llm"))


def resolve_llm_config(llm: dict) -> dict:
    """
    补全并校验 model.llm 配置
    @param llm 配置里的 llm 字段
    @return 补全默认值后的新字典
    """
    out = {
        "quantize": llm.get("quantize", QUANT_NF4),
        "pool": llm.get("pool", POOL_LAST),
        "pool_layers": llm.get("pool_layers"),
        "lora": {"r": 16, "alpha": 32, "dropout": 0.05, "target_modules": list(LORA_TARGETS), **(llm.get("lora") or {})},
    }
    if out["quantize"] not in (QUANT_NF4, None, "bf16"):
        raise ValueError(f"model.llm.quantize 只能是 nf4 / bf16 / null，得到 {out['quantize']!r}")
    if out["pool"] not in (POOL_LAST, POOL_MID):
        raise ValueError(f"model.llm.pool 只能是 {POOL_LAST} / {POOL_MID}，得到 {out['pool']!r}")
    if out["pool"] == POOL_MID:
        pl = out["pool_layers"]
        if not pl:
            raise SystemExit("model.llm.pool=mid 但 pool_layers 为空：先运行 course_nlp.sh layersel，"
                             "把 layersel.json 里的 pool_layers 写进配置并提交（实验规范 §3.2，写入后冻结）")
        if len(pl) != 2 or not 1 <= int(pl[0]) <= int(pl[1]):
            raise ValueError(f"pool_layers 必须是 [起, 止] 且 1 ≤ 起 ≤ 止，得到 {pl!r}")
        out["pool_layers"] = [int(pl[0]), int(pl[1])]
    else:
        out["pool_layers"] = None
    return out


def decoder_layers(model: nn.Module) -> nn.ModuleList:
    """
    取 decoder 层列表（Qwen2 / Llama 类的 model.layers）
    @param model AutoModel 加载的底座
    @return 层列表
    """
    layers = getattr(model, "layers", None)
    if layers is None:
        raise ValueError(f"{type(model).__name__} 没有 .layers，不是支持的 decoder 底座")
    return layers


def load_llm_backbone(path: str, quantize: str | None, num_layers: int | None, local_files_only: bool,
                      device: torch.device) -> nn.Module:
    """
    加载 decoder 底座（不含输出层 lm_head），可选 4bit NF4 量化、只加载前若干层
    @param path Hub 名称或本地目录
    @param quantize nf4 / bf16 / None（None 为 fp32，只用于本地 CPU 冒烟）
    @param num_layers 只加载前这么多层；None 为全部
    @param local_files_only 是否只读本地缓存
    @param device 目标设备；nf4 时必须是 CUDA，权重直接加载到该卡
    @return 冻结前的底座模型
    """
    from transformers import AutoConfig, AutoModel

    kwargs: dict = {"local_files_only": local_files_only}
    if num_layers is not None:
        total = int(AutoConfig.from_pretrained(path, local_files_only=local_files_only).num_hidden_layers)
        if not 1 <= int(num_layers) <= total:
            # 超出层数时 from_pretrained 会随机初始化多出来的层且只给警告，这里直接拒绝
            raise ValueError(f"只加载前 {num_layers} 层超出了底座的层数 {total}")
        kwargs["num_hidden_layers"] = int(num_layers)      # 窗口以上的层不加载、不参与计算
    if quantize == QUANT_NF4:
        if device.type != "cuda":
            raise SystemExit("4bit 量化需要 CUDA；本地 CPU 冒烟请把 model.llm.quantize 设为 null")
        from transformers import BitsAndBytesConfig
        kwargs["quantization_config"] = BitsAndBytesConfig(
            load_in_4bit=True, bnb_4bit_quant_type="nf4", bnb_4bit_use_double_quant=True,
            bnb_4bit_compute_dtype=torch.bfloat16,
        )
        kwargs["device_map"] = {"": device.index if device.index is not None else torch.cuda.current_device()}
        kwargs["torch_dtype"] = torch.bfloat16
    else:
        kwargs["torch_dtype"] = torch.bfloat16 if quantize == "bf16" else torch.float32
    model = AutoModel.from_pretrained(path, **kwargs)
    model.config.use_cache = False
    return model


def _first_tensor(output) -> torch.Tensor:
    """
    decoder 层的输出在不同 transformers 版本里可能是张量或元组，统一取隐状态
    @param output 层的 forward 输出
    @return 隐状态 [B, T, H]
    """
    return output[0] if isinstance(output, (tuple, list)) else output


class LLMFusionDetector(nn.Module):
    """大模型底座（LoRA）+ c3 融合头的检测器，forward 接口与 FusionAIGCDetector 相同。"""

    def __init__(
        self,
        backbone: str,
        llm: dict,
        arch: str = ARCH_FUSION,
        num_classes: int = 2,
        classifier_hidden: int = 256,
        dropout: float = 0.1,
        cnn_kernels: Sequence[int] = (2, 3, 5),
        cnn_filters: int = 128,
        surface_dim: int = 30,
        surface_hidden: int = 64,
        num_sources: int = 0,
        gradient_checkpointing: bool = False,
        local_files_only: bool = False,
        use_cnn: bool = True,
        use_surface: bool = True,
        device: str | torch.device = "cpu",
    ) -> None:
        """
        构建底座、注入 LoRA、创建融合头
        @param backbone 底座的 Hub 名称或本地目录
        @param llm model.llm 配置（quantize / pool / pool_layers / lora），会先经 resolve_llm_config 补全
        @param arch fusion 或 cls_only
        @param num_classes 类别数
        @param classifier_hidden 分类头隐层宽度
        @param dropout 头部 dropout
        @param cnn_kernels CNN 卷积核尺寸
        @param cnn_filters 每种卷积核的通道数
        @param surface_dim 文体特征维数
        @param surface_hidden 文体特征 MLP 宽度
        @param num_sources 溯源头类别数（0 为不启用）
        @param gradient_checkpointing 是否给底座开梯度检查点（非重入式）
        @param local_files_only 是否只读本地缓存
        @param use_cnn fusion 下是否启用 CNN 支路
        @param use_surface fusion 下是否启用文体特征支路
        @param device 设备；量化时底座直接加载到该设备
        """
        super().__init__()
        if arch not in ARCHS:
            raise ValueError(f"arch 必须是 {ARCHS}，得到 {arch!r}")
        self.llm = resolve_llm_config(llm)
        self.arch = arch
        self.num_sources = num_sources
        self.surface_dim = surface_dim
        self.use_cnn = arch == ARCH_FUSION and use_cnn
        self.use_surface = arch == ARCH_FUSION and use_surface
        self.quantized = self.llm["quantize"] == QUANT_NF4
        device = torch.device(device)

        pool_layers = self.llm["pool_layers"]
        self.backbone = load_llm_backbone(backbone, self.llm["quantize"], pool_layers[1] if pool_layers else None,
                                          local_files_only, device)
        for p in self.backbone.parameters():
            p.requires_grad = False
        self.num_layers = len(decoder_layers(self.backbone))
        if pool_layers:
            # 窗口内各层输出求平均后，过底座最终的 RMSNorm；底座自身末尾的 norm 置空，最后一层输出保持原始尺度，
            # 与 layersel 在完整模型上取到的层输出一致
            self.pool_norm = self.backbone.norm
            self.backbone.norm = nn.Identity()
            for i in range(pool_layers[0] - 1, pool_layers[1]):
                decoder_layers(self.backbone)[i].register_forward_hook(self._make_hook(i + 1))
        else:
            self.pool_norm = None
        self._capturing = False
        self._captured: dict[int, torch.Tensor] = {}

        if gradient_checkpointing:
            # 非重入式检查点：冻结的输入也能把梯度传回 LoRA，不需要 enable_input_require_grads
            self.backbone.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
        self._inject_lora()

        hidden = self.backbone.config.hidden_size
        sem_dim = 2 * hidden
        if arch == ARCH_FUSION:
            self.cnn = MultiScaleTextCNN(hidden, cnn_kernels, cnn_filters, dropout) if self.use_cnn else None
            self.surface_mlp = nn.Sequential(
                nn.Linear(surface_dim, surface_hidden), nn.GELU(), nn.Dropout(dropout),
                nn.Linear(surface_hidden, surface_hidden), nn.GELU(),
            ) if self.use_surface else None
            fused_dim = (sem_dim + (self.cnn.out_dim if self.cnn is not None else 0)
                         + (surface_hidden if self.surface_mlp is not None else 0))
            self.fuse_norm = nn.LayerNorm(fused_dim)
        else:
            self.cnn = None
            self.surface_mlp = None
            fused_dim = sem_dim
            self.fuse_norm = nn.Identity()
        self.fused_dim = fused_dim
        self.classifier = nn.Sequential(
            nn.Dropout(dropout), nn.Linear(fused_dim, classifier_hidden), nn.ReLU(),
            nn.Dropout(dropout), nn.Linear(classifier_hidden, num_classes),
        )
        self.source_head = (
            nn.Sequential(nn.Dropout(dropout), nn.Linear(fused_dim, 128), nn.ReLU(), nn.Linear(128, num_sources))
            if num_sources > 0 else None
        )
        self.to(device)

    # ------------------------------------------------------------------
    # 构建
    # ------------------------------------------------------------------
    def _make_hook(self, layer_no: int):
        """
        生成取第 layer_no 层输出的前向钩子；只在 token_states 的前向期间记录，反向重算时不覆盖
        @param layer_no 层号（1 起）
        @return 钩子函数
        """
        def hook(_module, _inputs, output):
            """记录层输出"""
            if self._capturing:
                self._captured[layer_no] = _first_tensor(output)
        return hook

    def _inject_lora(self) -> None:
        """在底座的目标线性层上注入 LoRA，只有 LoRA 参数可训练，LoRA 参数统一为 fp32"""
        from peft import LoraConfig, inject_adapter_in_model

        cfg = self.llm["lora"]
        lora = LoraConfig(r=int(cfg["r"]), lora_alpha=int(cfg["alpha"]), lora_dropout=float(cfg["dropout"]),
                          target_modules=list(cfg["target_modules"]), bias="none")
        self.backbone = inject_adapter_in_model(lora, self.backbone)
        n = 0
        for name, p in self.backbone.named_parameters():
            if "lora_" in name:
                p.data = p.data.float()
                p.requires_grad = True
                n += p.numel()
            else:
                p.requires_grad = False
        if n == 0:
            raise RuntimeError(f"没有注入任何 LoRA 参数，检查 target_modules={cfg['target_modules']}")
        log.info("LoRA 注入：r=%s alpha=%s dropout=%s 可训练 %.2fM（底座 %d 层）",
                 cfg["r"], cfg["alpha"], cfg["dropout"], n / 1e6, self.num_layers)

    def to(self, *args, **kwargs):
        """
        量化底座已按 device_map 放在显卡上，不能再整体 .to()；只搬融合头。未量化时与 nn.Module.to 相同
        @return self
        """
        if not self.quantized:
            return super().to(*args, **kwargs)
        for name, child in self.named_children():
            if name not in ("backbone", "pool_norm"):
                child.to(*args, **kwargs)
        return self

    # ------------------------------------------------------------------
    # 前向
    # ------------------------------------------------------------------
    def token_states(self, input_ids: torch.Tensor, attention_mask: torch.Tensor) -> torch.Tensor:
        """
        取选定层的 token 隐状态；填充位置置 0，CNN 在序列末尾看到的就和不填充时一样（与卷积自身的零填充一致）
        @param input_ids [B, T]
        @param attention_mask [B, T]，右侧填充
        @return [B, T, H] fp32
        """
        if self.pool_norm is None:
            out = self.backbone(input_ids=input_ids, attention_mask=attention_mask)
            states = out.last_hidden_state.float()
        else:
            a, b = self.llm["pool_layers"]
            self._captured = {}
            self._capturing = True
            try:
                self.backbone(input_ids=input_ids, attention_mask=attention_mask)
            finally:
                self._capturing = False
            missing = [i for i in range(a, b + 1) if i not in self._captured]
            if missing:
                raise RuntimeError(f"没有取到第 {missing} 层的输出")
            hs = torch.stack([self._captured[i] for i in range(a, b + 1)], dim=0).mean(0)
            self._captured = {}
            states = self.pool_norm(hs).float()
        return states * attention_mask.unsqueeze(-1).to(states.dtype)

    @staticmethod
    def sem_pool(states: torch.Tensor, attention_mask: torch.Tensor) -> torch.Tensor:
        """
        语义表示：最后一个有效 token 与有效 token 均值拼接（右侧填充）
        @param states [B, T, H]
        @param attention_mask [B, T]
        @return [B, 2H]
        """
        m = attention_mask.unsqueeze(-1).to(states.dtype)
        mean = (states * m).sum(1) / m.sum(1).clamp_min(1.0)
        last_idx = attention_mask.long().sum(1).clamp_min(1) - 1
        last = states[torch.arange(states.shape[0], device=states.device), last_idx]
        return torch.cat([last, mean], dim=-1)

    def _surface(self, surface: torch.Tensor | None, batch: int, ref: torch.Tensor) -> torch.Tensor:
        """
        文体特征支路
        @param surface [B, S] 标准化后的文体特征；None 时用 0
        @param batch batch 大小
        @param ref 参考张量（取设备与精度）
        @return [B, surface_hidden]
        """
        if surface is None:
            surface = torch.zeros(batch, self.surface_dim, device=ref.device, dtype=ref.dtype)
        return self.surface_mlp(surface.to(device=ref.device, dtype=ref.dtype))

    def encode(self, input_ids: torch.Tensor, attention_mask: torch.Tensor,
               surface: torch.Tensor | None = None) -> torch.Tensor:
        """
        整篇的融合表示
        @param input_ids [B, T]
        @param attention_mask [B, T]
        @param surface [B, S] 或 None
        @return [B, fused_dim]
        """
        states = self.token_states(input_ids, attention_mask)
        h_sem = self.sem_pool(states, attention_mask)
        if self.arch == ARCH_CLS_ONLY:
            return h_sem
        parts = [h_sem]
        if self.cnn is not None:
            parts.append(self.cnn(states, attention_mask))
        if self.surface_mlp is not None:
            parts.append(self._surface(surface, input_ids.shape[0], h_sem))
        return self.fuse_norm(torch.cat(parts, dim=-1))

    def forward(self, input_ids: torch.Tensor, attention_mask: torch.Tensor, surface: torch.Tensor | None = None,
                return_source: bool = False, return_emb: bool = False):
        """
        与 FusionAIGCDetector.forward 相同的接口
        @param input_ids [B, T]
        @param attention_mask [B, T]
        @param surface [B, S] 或 None
        @param return_source 是否返回溯源 logits
        @param return_emb 是否返回融合表示
        @return 只要 logits 时返回 [B, 2]；否则返回 (logits, source_logits, emb)
        """
        fused = self.encode(input_ids, attention_mask, surface)
        logits = self.classifier(fused)
        if not (return_source or return_emb):
            return logits
        source_logits = self.source_head(fused) if (return_source and self.source_head is not None) else None
        return logits, source_logits, (fused if return_emb else None)

    def span_logits(self, input_ids: torch.Tensor, attention_mask: torch.Tensor, surface: torch.Tensor | None,
                    spans: list[list[tuple[int, int]]]) -> list[torch.Tensor]:
        """
        逐句打分（f5-mil）：整篇一次前向，用同一个分类头给每个 token 区间打分
        语义表示 = 区间内最后一个 token 与区间均值；CNN 在整篇上卷积后在区间内最大池化；文体特征沿用整篇
        区间取整篇全部有效 token 时，结果与 forward 的整篇 logit 一致
        @param input_ids [B, T]
        @param attention_mask [B, T]
        @param surface [B, S] 或 None
        @param spans 每篇的 token 区间列表 [(起, 止)]，左闭右开，必须落在有效 token 内
        @return 每篇一个 [S_i] 张量：各区间的 AI logit（logits[:, 1]）
        """
        states = self.token_states(input_ids, attention_mask)
        maps = None
        if self.cnn is not None:
            x = states.transpose(1, 2)
            maps = torch.cat([F.relu(conv(x))[..., : states.shape[1]] for conv in self.cnn.convs], dim=1)
        surf = (self._surface(surface, input_ids.shape[0], states)
                if self.arch == ARCH_FUSION and self.surface_mlp is not None else None)
        out = []
        for i, sp in enumerate(spans):
            if not sp:
                out.append(states.new_zeros(0))
                continue
            starts = torch.as_tensor([s for s, _ in sp], device=states.device)
            ends = torch.as_tensor([e for _, e in sp], device=states.device)
            if bool((ends <= starts).any()) or int(ends.max()) > int(attention_mask[i].sum()):
                raise ValueError(f"第 {i} 篇的区间越界或为空：{sp}")
            cs = torch.cat([states.new_zeros(1, states.shape[-1]), states[i].cumsum(0)], dim=0)
            mean = (cs[ends] - cs[starts]) / (ends - starts).unsqueeze(-1).to(states.dtype)
            last = states[i, ends - 1]
            parts = [torch.cat([last, mean], dim=-1)]
            if self.arch == ARCH_FUSION:
                if maps is not None:
                    parts.append(torch.stack([maps[i, :, s:e].max(dim=-1).values for s, e in sp]))
                if surf is not None:
                    parts.append(surf[i].unsqueeze(0).expand(len(sp), -1))
                fused = self.fuse_norm(torch.cat(parts, dim=-1))
            else:
                fused = parts[0]
            out.append(self.classifier(fused)[:, 1])
        return out

    # ------------------------------------------------------------------
    # 训练与保存
    # ------------------------------------------------------------------
    def param_groups(self, lora_lr: float, head_lr: float, head_weight_decay: float,
                     lora_weight_decay: float = 0.0) -> list[dict]:
        """
        优化器参数组：LoRA 与融合头分开设学习率和权重衰减；头部的 bias / norm 不做衰减
        @param lora_lr LoRA 学习率
        @param head_lr 融合头学习率
        @param head_weight_decay 融合头权重衰减
        @param lora_weight_decay LoRA 权重衰减
        @return torch 优化器可用的参数组列表
        """
        lora, head_decay, head_nodecay = [], [], []
        for n, p in self.named_parameters():
            if not p.requires_grad:
                continue
            if "lora_" in n:
                lora.append(p)
            elif n.startswith(_NOT_EXPORTED):
                raise RuntimeError(f"底座参数不应可训练：{n}")
            elif n.endswith(".bias") or "norm" in n.lower():
                head_nodecay.append(p)
            else:
                head_decay.append(p)
        groups = [
            {"params": lora, "lr": lora_lr, "weight_decay": lora_weight_decay, "name": "lora"},
            {"params": head_decay, "lr": head_lr, "weight_decay": head_weight_decay, "name": "head"},
            {"params": head_nodecay, "lr": head_lr, "weight_decay": 0.0, "name": "head_nodecay"},
        ]
        return [g for g in groups if g["params"]]

    @staticmethod
    def _exported(name: str) -> bool:
        """
        参数是否随 checkpoint 保存：LoRA 与各个头保存，底座自带的权重不保存
        @param name 参数名
        @return 是否保存
        """
        return "lora_" in name or not name.startswith(_NOT_EXPORTED)

    def export_state_dict(self) -> dict[str, torch.Tensor]:
        """
        checkpoint 里要保存的参数（LoRA + 融合头），底座权重不保存
        @return {参数名: CPU 张量}
        """
        return {n: p.detach().cpu() for n, p in self.named_parameters() if self._exported(n)}

    def load_exported_state_dict(self, state: dict[str, torch.Tensor]) -> None:
        """
        灌入 export_state_dict 保存的参数；缺 LoRA / 头部参数或有多余参数时报错
        @param state checkpoint 的 model_state_dict
        """
        own = {n: p for n, p in self.named_parameters() if self._exported(n)}
        missing = sorted(set(own) - set(state))
        unexpected = sorted(set(state) - set(own))
        if missing or unexpected:
            raise RuntimeError(f"checkpoint 与模型结构不一致：缺 {len(missing)} 个（如 {missing[:3]}），"
                               f"多 {len(unexpected)} 个（如 {unexpected[:3]}）")
        with torch.no_grad():
            for n, p in own.items():
                src = state[n]
                if src.shape != p.shape:
                    raise RuntimeError(f"{n} 形状不一致：checkpoint {tuple(src.shape)} vs 模型 {tuple(p.shape)}")
                p.copy_(src.to(device=p.device, dtype=p.dtype))

    def llm_hparams(self) -> dict:
        """
        写进 checkpoint.hyperparams.llm 的底座配置，加载时据此重建
        @return 配置字典
        """
        return {**self.llm, "lora": dict(self.llm["lora"]), "num_layers_loaded": self.num_layers}
