# -------------------------------------------------------------------------
# This file is part of the MindStudio project.
# Copyright (c) 2025 Huawei Technologies Co.,Ltd.
#
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#
#          http://license.coscl.org.cn/MulanPSL2
#
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
# -------------------------------------------------------------------------
"""
按框架维度组织的地址直标器集合(回调标记)。

decompose 条目的第4字段支持两种标记方式, 由类型分派:
- list: 范围标记, 标记整个函数窗口内全部显存申请, 显式分级标签 [(label, level), ...];
- callable: 回调标记, 由工具框架传入被劫持函数的出参入参 (ret, *args, **kwargs),
  args[0] 为被劫持方法所属的实例(如 NPUModelRunner), 回调自行处理标记逻辑
  (通常为 describe_addr 地址直标, 同样为显式分级标签)。

本模块按框架组织: 每个框架一个 tagger 类, 类内放置该框架的标记函数, 避免后续
框架扩展时钩子类型/注册表膨胀。新增框架时在对应类中补充静态方法, 并在 hijack_map
的 decompose 条目中以函数引用作为第4字段。

地址直标与范围标记是两类互补的打标机制(分级标签模型):
- 范围标记: 在块 carve 时刻按 DescribeTrace 各级标签栈打标, 粒度=缓存池块;
- 地址直标: 事后按张量地址打标, 与 carve 时机解耦, 可纠正块复用/窗口外分配,
  同级别重复时以地址标签为准(OwnerLabelManager 覆盖语义)。

vllm-ascend 场景采用"方案a"规避双标: 被地址直标的目标(load_model /
initialize_kv_cache_tensors)不使用范围标记条目, 其 carve 发生在空栈下,
地址直标后 owner 为干净分级标签(见 RFC 2026-08-03-vllm-ascend-decompose-improve)。

本模块不依赖 torch/torch_npu/vllm, 通过鸭子类型访问张量地址, 避免导入耦合。
"""

import weakref
from collections.abc import Mapping
from typing import Dict, Iterable, Optional

from .._msmemscope import _describer
from ..describe import COMPONENT, DETAIL_1, DETAIL_2, PROCESS

# vllm 分级标签常量(显式分级: 组件@细化1@细化2)
_VLLM_WEIGHTS = [("vllm", COMPONENT), ("weights", DETAIL_1)]
_VLLM_WEIGHTS_LORA = [("vllm", COMPONENT), ("weights", DETAIL_1), ("lora", DETAIL_2)]
_VLLM_WEIGHTS_DRAFTER = [("vllm", COMPONENT), ("weights", DETAIL_1), ("drafter", DETAIL_2)]
_VLLM_KV_ATTN = [("vllm", COMPONENT), ("kv_cache", DETAIL_1), ("attn", DETAIL_2)]
_VLLM_KV_MAMBA = [("vllm", COMPONENT), ("kv_cache", DETAIL_1), ("mamba", DETAIL_2)]
_VLLM_KV_HIDDEN_STATE = [("vllm", COMPONENT), ("kv_cache", DETAIL_1), ("hidden_state", DETAIL_2)]

_VERL_WEIGHT = "weight"
_VERL_GRADIENT = "gradient"
_VERL_OPTIMIZER_STATE = "optimizer_state"
_MISSING = object()

# ---------------------------------------------------------------------------
# 通用辅助(跨框架): 张量地址提取与去重打标
# ---------------------------------------------------------------------------


def _tensor_addr(tensor) -> Optional[int]:
    """
    取张量 NPU 设备地址。分布式张量(DTensor 等)以 _local_tensor 承载实际存储,
    需取本地张量(参考 optimizer_step_hook._to_local_tensor 的适配思路);
    通过鸭子类型识别, 不强制依赖 torch.distributed.tensor。
    """
    local = getattr(tensor, "_local_tensor", None)
    if callable(getattr(local, "data_ptr", None)):
        tensor = local
    data_ptr = getattr(tensor, "data_ptr", None)
    if data_ptr is None:
        return None
    try:
        addr = data_ptr()
    except Exception:
        return None
    return addr if addr else None


def _describe_tensor_addr(tensor, labels: list, seen: Optional[set] = None) -> None:
    """
    按地址打标(显式分级): labels 为 [(label, level), ...]。
    地址无效或重复(data_ptr 去重)时跳过; 同一回调内必须经 seen 去重,
    避免对同一地址重复打标(覆盖语义下重复打标无意义且浪费)。
    """
    addr = _tensor_addr(tensor)
    if addr is None:
        return
    if seen is not None:
        should_describe = getattr(seen, "should_describe", None)
        if callable(should_describe):
            if not should_describe(tensor, addr):
                return
        else:
            if addr in seen:
                return
            seen.add(addr)
    _describer.describe_addr(addr, labels)


class VllmAscendTaggers:
    """
    vllm-ascend 框架的地址直标器集合(回调标记)。

    回调约定: `callback(ret, *args, **kwargs)`, ret 为被劫持函数返回值,
    args[0] 为被劫持方法所属的实例。异常由 MemScopeHooklet 吞掉并告警,
    不影响推理主流程。
    """

    # ------------------------------------------------------------------
    # 权重: NPUModelRunner.load_model 回调
    # ------------------------------------------------------------------
    @staticmethod
    def tag_model_weights(ret, *args, **kwargs) -> None:
        """
        load_model 回调: 遍历主模型参数/buffer, 以及条件存在的 drafter
        (投机解码草稿模型)与 LoRA 权重, 按用途打标。与范围标记互斥(方案a):
        load_model 不注册范围标记条目, carve 在空栈下发生, describe_addr
        追加后标签干净。打标顺序: 特定用途(LoRA/drafter)优先, 同地址只标一次。
        """
        runner = args[0] if args else None
        model = getattr(runner, "model", None) if runner is not None else None
        if model is None:
            return
        try:
            seen = set()
            # LoRA: vllm LoRAModel 的 lora_a/lora_b 为 dict[str, nn.Parameter]
            for _, module in model.named_modules():
                for attr in ("lora_a", "lora_b"):
                    lora_params = getattr(module, attr, None)
                    if isinstance(lora_params, dict):
                        for param in lora_params.values():
                            _describe_tensor_addr(param, _VLLM_WEIGHTS_LORA, seen)
            # 投机解码草稿模型权重(条件存在)
            drafter = getattr(runner, "drafter", None)
            drafter_model = getattr(drafter, "model", None) if drafter is not None else None
            if drafter_model is not None:
                VllmAscendTaggers._tag_module_tensors(drafter_model, _VLLM_WEIGHTS_DRAFTER, seen)
            # 主模型权重
            VllmAscendTaggers._tag_module_tensors(model, _VLLM_WEIGHTS, seen)
        except Exception as exc:
            # 打标失败不影响推理主流程
            print(f"[msmemscope] Warning: failed to tag vllm weight addresses, error: {exc}")

    @staticmethod
    def _tag_module_tensors(module, labels: list, seen: set) -> None:
        """遍历模块的参数与 buffer 打标(参数优先, buffer 含量化 scale 等非参数存储)"""
        for _, param in module.named_parameters():
            _describe_tensor_addr(param, labels, seen)
        for _, buf in module.named_buffers():
            _describe_tensor_addr(buf, labels, seen)

    # ------------------------------------------------------------------
    # KV Cache: NPUModelRunner.initialize_kv_cache_tensors 回调
    # ------------------------------------------------------------------
    @staticmethod
    def tag_kv_cache(ret, *args, **kwargs) -> None:
        """
        initialize_kv_cache_tensors 回调: ret 为 {layer_name: tensor | tuple | dict}
        的逐层缓存张量映射。按层判定 kv_cache_spec 类型后归类打标
        (attn/mamba/hidden_state), data_ptr 去重(跨层共享/混合共享只标一次)。
        依赖 vllm-ascend 11.0 内部结构(kv_cache_config.kv_cache_groups 的 spec 类型
        与 _get_layer_kv_cache_specs), 结构变化时静默退化。
        """
        kv_caches = ret if isinstance(ret, dict) else None
        if not kv_caches:
            return
        runner = args[0] if args else None
        try:
            config = getattr(runner, "kv_cache_config", None) if runner is not None else None
            layer_specs = VllmAscendTaggers._get_layer_specs(runner, config) if config is not None else {}
            seen = set()
            for layer_name, tensors in kv_caches.items():
                label = VllmAscendTaggers._kv_cache_label(layer_specs.get(layer_name))
                if label is None:
                    continue
                if isinstance(tensors, dict):
                    tensors = list(tensors.values())
                elif not isinstance(tensors, (list, tuple)):
                    tensors = [tensors]
                for tensor in tensors:
                    _describe_tensor_addr(tensor, label, seen)
        except Exception as exc:
            # 打标失败不影响推理主流程, 与 tag_model_weights 一致打告警
            print(f"[msmemscope] Warning: failed to tag vllm kv_cache addresses, error: {exc}")

    # kv_cache_spec 类型名匹配: 版本间命名漂移时按关键字兜底
    _MAMBA_SPEC_NAMES = ("MambaSpec",)
    _HIDDEN_STATE_SPEC_NAMES = ("HiddenStateCacheSpec", "HiddenStateSpec", "MambaCacheSpec")
    _ATTN_SPEC_NAMES = (
        "AttentionSpec",
        "AscendMLAAttentionSpec",
        "AscendSlidingWindowMLASpec",
        "AscendSFAIndexerCacheSpec",
    )

    @staticmethod
    def _kv_cache_label(spec) -> Optional[list]:
        """
        kv_cache_spec → 分级用途标签; 无法判定返回 None(该层跳过)。
        SFA indexer 缓存并入 attention; MLA 量化 scale 张量与 k/v 共享同一块
        (_adjust_kv_layout 的 overlap 布局), 无法按地址分离, 并入 attn。
        """
        if spec is None:
            return None
        spec_name = type(spec).__name__
        if spec_name in VllmAscendTaggers._MAMBA_SPEC_NAMES or "mamba" in spec_name.lower():
            return _VLLM_KV_MAMBA
        if spec_name in VllmAscendTaggers._HIDDEN_STATE_SPEC_NAMES or "hidden_state" in spec_name.lower():
            return _VLLM_KV_HIDDEN_STATE
        # 其余 kv cache spec(AttentionSpec 系/SFA indexer/未来新增)归为 attention
        return _VLLM_KV_ATTN

    @staticmethod
    def _get_layer_specs(runner, config) -> Dict[str, object]:
        """
        layer_name → kv_cache_spec 映射。
        首选 runner._get_layer_kv_cache_specs(11.0 内部方法, 含 AttentionLayerBase
        的 spec 覆写); 退化路径从 kv_cache_config.kv_cache_groups 构建
        (UniformTypeKVCacheSpecs 按层展开)。
        """
        getter = getattr(runner, "_get_layer_kv_cache_specs", None)
        if getter is not None:
            try:
                specs = getter(config)
            except Exception:
                # 内部接口异常时静默降级, 由下方 kv_cache_groups 兜底
                specs = None
            if isinstance(specs, dict):
                return specs
        specs = {}
        for group in getattr(config, "kv_cache_groups", None) or []:
            layer_names = getattr(group, "layer_names", None) or []
            spec = getattr(group, "kv_cache_spec", None)
            if spec is None:
                continue
            kv_specs = getattr(spec, "kv_cache_specs", None)
            if isinstance(kv_specs, dict):
                for name in layer_names:
                    specs[name] = kv_specs.get(name, spec)
            else:
                for name in layer_names:
                    specs[name] = spec
        return specs


# ---------------------------------------------------------------------------
# VERL: persistent training-state address tagging
# ---------------------------------------------------------------------------


def _local_tensor(tensor):
    """Return the storage-bearing tensor for DTensor/FSDP wrappers."""
    local = getattr(tensor, "_local_tensor", None)
    return local if callable(getattr(local, "data_ptr", None)) else tensor


def _iter_modules(module) -> Iterable[object]:
    """Normalize a module, ModuleList, or virtual-pipeline module sequence."""
    if module is None:
        return
    if isinstance(module, (list, tuple)):
        for item in module:
            yield from _iter_modules(item)
        return
    yield module


def _iter_module_tensors(module, visited: Optional[set] = None) -> Iterable[object]:
    if visited is None:
        visited = set()
    for item in _iter_modules(module):
        if item is None or id(item) in visited:
            continue
        visited.add(id(item))
        named_parameters = getattr(item, "named_parameters", None)
        if callable(named_parameters):
            for _, parameter in named_parameters():
                yield parameter
        named_buffers = getattr(item, "named_buffers", None)
        if callable(named_buffers):
            for _, buffer in named_buffers():
                yield buffer
        flat_parameter = getattr(item, "_flat_param", None)
        if flat_parameter is not None:
            yield flat_parameter
        for attr in ("_fsdp_wrapped_module", "module"):
            wrapped = getattr(item, attr, None)
            if wrapped is not None and wrapped is not item:
                yield from _iter_module_tensors(wrapped, visited)


def _iter_tensor_values(value, visited: Optional[set] = None) -> Iterable[object]:
    """Walk optimizer-state containers without importing torch."""
    if visited is None:
        visited = set()
    if value is None:
        return
    value_id = id(value)
    if value_id in visited:
        return
    visited.add(value_id)
    if callable(getattr(_local_tensor(value), "data_ptr", None)):
        yield value
        return
    if isinstance(value, Mapping):
        for item in value.values():
            yield from _iter_tensor_values(item, visited)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _iter_tensor_values(item, visited)


def _iter_optimizer_state_tensors(optimizer, visited: Optional[set] = None) -> Iterable[object]:
    """Walk standard and Megatron optimizer state, excluding param_groups parameters."""
    if optimizer is None:
        return
    if visited is None:
        visited = set()
    optimizer_id = id(optimizer)
    if optimizer_id in visited:
        return
    visited.add(optimizer_id)

    state = getattr(optimizer, "state", None)
    if isinstance(state, Mapping):
        for value in state.values():
            yield from _iter_tensor_values(value)

    for attr in ("shard_fp32_from_float16_groups", "fp32_from_float16_groups"):
        yield from _iter_tensor_values(getattr(optimizer, attr, None))

    chained = getattr(optimizer, "chained_optimizers", None)
    if chained is not None:
        for inner in chained:
            yield from _iter_optimizer_state_tensors(inner, visited)

    inner = getattr(optimizer, "optimizer", None)
    if inner is not None and inner is not optimizer:
        yield from _iter_optimizer_state_tensors(inner, visited)


def _describe_npu_tensors(tensors: Iterable[object], labels: list, seen: Optional[set] = None) -> None:
    if seen is None:
        seen = set()
    for tensor in tensors:
        tensor = _local_tensor(tensor)
        device = getattr(tensor, "device", None)
        if device is not None and str(device).startswith("npu"):
            _describe_tensor_addr(tensor, labels, seen)


def _verl_labels(role: str, memory_type: str) -> list:
    return [("verl", COMPONENT), (role, PROCESS), (memory_type, DETAIL_1)]


def _config_value(config, name: str, default=None):
    if isinstance(config, Mapping):
        return config.get(name, default)
    return getattr(config, name, default)


def _infer_engine_worker_role(worker) -> Optional[str]:
    """Infer the role before ``TrainingWorker.reset`` allocates NPU memory."""
    config = getattr(worker, "config", None)
    model_type = _config_value(config, "model_type")
    optimizer_config = _config_value(config, "optimizer_config", _MISSING)
    engine_config = _config_value(config, "engine_config")
    forward_only = bool(_config_value(engine_config, "forward_only", False))
    if model_type == "value_model":
        return "critic"
    if forward_only:
        return "ref"
    if optimizer_config is _MISSING:
        return None
    if optimizer_config is None:
        return "ref"
    return "actor"


def _infer_engine_role(engine) -> Optional[str]:
    """Infer an engine role from engine-local state without a process context."""
    if engine is None:
        return None
    class_name = type(engine).__name__.lower()
    if "valuehead" in class_name or "value_head" in class_name or "critic" in class_name:
        return "critic"
    engine_config = getattr(engine, "engine_config", None)
    if bool(_config_value(engine_config, "forward_only", False)):
        return "ref"
    registered_role = _VERL_ROLES.lookup(getattr(engine, "module", None))
    if registered_role is not None:
        return registered_role
    # Actor cannot be inferred safely from the engine class: actor, ref, and
    # critic may share an engine implementation. Require worker registration.
    return None


def _tag_training_state(module, optimizer, role: str, force: bool = False) -> None:
    """Tag the currently resident weight, gradient, and optimizer-state tensors."""
    module_tensors = []
    gradients = []
    for parameter in _iter_module_tensors(module):
        module_tensors.append(parameter)
        grad = getattr(parameter, "grad", None)
        if grad is not None:
            gradients.append(grad)
        main_grad = getattr(parameter, "main_grad", None)
        if main_grad is not None:
            gradients.append(main_grad)

    seen = _TRAINING_STATE_CACHE.get_seen(module, optimizer, role, force=force)
    seen.begin_update()
    try:
        _describe_npu_tensors(module_tensors, _verl_labels(role, _VERL_WEIGHT), seen)
        _describe_npu_tensors(gradients, _verl_labels(role, _VERL_GRADIENT), seen)
        _describe_npu_tensors(
            _iter_optimizer_state_tensors(optimizer),
            _verl_labels(role, _VERL_OPTIMIZER_STATE),
            seen,
        )
    finally:
        seen.end_update()


def _iter_registry_objects(obj) -> Iterable[object]:
    """Flatten module/optimizer containers without retaining their elements."""
    if isinstance(obj, (list, tuple)):
        for item in obj:
            yield from _iter_registry_objects(item)
        return
    if isinstance(obj, Mapping):
        for item in obj.values():
            yield from _iter_registry_objects(item)
        return
    yield obj


class _IdentityRoleRegistry:
    """Identity-safe role registry backed only by weak references."""

    def __init__(self):
        self._entries = {}

    def register(self, obj, role: str) -> None:
        for item in _iter_registry_objects(obj):
            if item is None:
                continue
            object_id = id(item)
            try:
                reference = weakref.ref(item, lambda _, key=object_id: self._entries.pop(key, None))
            except TypeError:
                continue
            self._entries[object_id] = (reference, role)

    def lookup(self, obj) -> Optional[str]:
        roles = set()
        for item in _iter_registry_objects(obj):
            if item is None:
                continue
            entry = self._entries.get(id(item))
            if entry is None:
                continue
            reference, role = entry
            if reference() is item:
                roles.add(role)
        return roles.pop() if len(roles) == 1 else None


class _TrainingStateCache:
    """Cache tagged addresses per live module/optimizer set without owning objects."""

    def __init__(self):
        self._entries = {}

    @staticmethod
    def _objects(module, optimizer):
        return (*_iter_registry_objects(module), *_iter_registry_objects(optimizer))

    def _prune(self):
        dead = [key for key, (refs, _) in self._entries.items() if not refs or any(ref() is None for ref in refs)]
        for key in dead:
            self._entries.pop(key, None)

    def get_seen(self, module, optimizer, role: str, force: bool = False) -> set:
        objects = [obj for obj in self._objects(module, optimizer) if obj is not None]
        key = (role, tuple(id(obj) for obj in objects))
        self._prune()
        if key in self._entries:
            seen = self._entries[key][1]
            if force:
                seen.clear()
            return seen

        refs = []
        for obj in objects:
            try:
                refs.append(weakref.ref(obj))
            except TypeError:
                continue
        seen = _TrainingStateSeen()
        if refs:
            self._entries[key] = (refs, seen)
        return seen


class _TrainingStateSeen:
    """Remember tensor identity per address so allocator address reuse is retagged."""

    def __init__(self):
        self._entries = {}
        self._updated_addresses = set()

    def begin_update(self):
        self._updated_addresses.clear()

    def end_update(self):
        self._updated_addresses.clear()

    def should_describe(self, tensor, addr: int) -> bool:
        if addr in self._updated_addresses:
            return False
        tensor = _local_tensor(tensor)
        tensor_id = id(tensor)
        entry = self._entries.get(addr)
        if entry is not None:
            registered_id, reference = entry
            if registered_id == tensor_id and (reference is None or reference() is tensor):
                return False

        try:
            reference = weakref.ref(tensor)
        except TypeError:
            reference = None
        self._entries[addr] = (tensor_id, reference)
        self._updated_addresses.add(addr)
        return True

    def clear(self):
        self._entries.clear()
        self._updated_addresses.clear()


_VERL_ROLES = _IdentityRoleRegistry()
_TRAINING_STATE_CACHE = _TrainingStateCache()
_VERL_WARNED = set()


def _register_training_state(module, optimizer, role: str) -> None:
    _VERL_ROLES.register(module, role)
    _VERL_ROLES.register(optimizer, role)
    _tag_training_state(module, optimizer, role, force=True)


def _tag_owner(
    owner,
    module_attr: str,
    optimizer_attr: Optional[str],
    role: str,
    register: bool = False,
    force: bool = False,
) -> None:
    module = getattr(owner, module_attr, None)
    optimizer = getattr(owner, optimizer_attr, None) if optimizer_attr is not None else None
    if register:
        _register_training_state(module, optimizer, role)
    else:
        _tag_training_state(module, optimizer, role, force=force)


def _legacy_actor_state(worker):
    actor = getattr(worker, "actor", None)
    module = getattr(worker, "actor_module_fsdp", None)
    optimizer = getattr(worker, "actor_optimizer", None)
    if actor is not None:
        module = getattr(actor, "actor_module", None) or module
        optimizer = getattr(actor, "actor_optimizer", None) or optimizer
    return module, optimizer


def _warn_once(key, message: str) -> None:
    if key in _VERL_WARNED:
        return
    _VERL_WARNED.add(key)
    print(f"[msmemscope] Warning: {message}")


def _first_arg_or_kwarg(args, kwargs, *names):
    for name in names:
        if name in kwargs:
            return kwargs[name]
    return args[0] if args else None


def _engine_state(engine):
    module = getattr(engine, "module", None)
    optimizer = getattr(engine, "optimizer", None)
    if module is None:
        _warn_once(
            ("engine-module", type(engine)),
            f"VERL engine {type(engine).__name__} has no module attribute",
        )
        return None, None
    return module, optimizer


def _tag_engine(engine, role: Optional[str] = None, register: bool = False, force: bool = False) -> None:
    role = _infer_engine_role(engine) if role is None else role
    if role is None:
        return
    module, optimizer = _engine_state(engine)
    if module is not None:
        if register:
            _register_training_state(module, optimizer, role)
        else:
            _tag_training_state(module, optimizer, role, force=force)


class VerlTaggers:
    """Address taggers shared by all known legacy and engine VERL layouts."""

    @staticmethod
    def tag_actor_init(ret, *args, **kwargs) -> None:
        actor = args[0] if args else None
        optimizer = getattr(actor, "actor_optimizer", None)
        role = "ref" if optimizer is None else "actor"
        _tag_owner(actor, "actor_module", "actor_optimizer", role, register=True)

    @staticmethod
    def tag_actor_step(ret, *args, **kwargs) -> None:
        _tag_owner(args[0] if args else None, "actor_module", "actor_optimizer", "actor")

    @staticmethod
    def tag_critic_init(ret, *args, **kwargs) -> None:
        _tag_owner(args[0] if args else None, "critic_module", "critic_optimizer", "critic", register=True)

    @staticmethod
    def tag_critic_step(ret, *args, **kwargs) -> None:
        _tag_owner(args[0] if args else None, "critic_module", "critic_optimizer", "critic")

    @staticmethod
    def tag_legacy_actor_worker_init(ret, *args, **kwargs) -> None:
        """Refresh legacy FSDP actor/ref state after worker model construction."""
        worker = args[0] if args else None
        actor_module, actor_optimizer = _legacy_actor_state(worker)
        _register_training_state(actor_module, actor_optimizer, "actor")
        ref_module = getattr(worker, "ref_module_fsdp", None)
        if ref_module is not None:
            _register_training_state(ref_module, None, "ref")

    @staticmethod
    def tag_legacy_actor_worker_update(ret, *args, **kwargs) -> None:
        """Capture post-update resident actor state before optional offload."""
        module, optimizer = _legacy_actor_state(args[0] if args else None)
        _tag_training_state(module, optimizer, "actor")

    @staticmethod
    def tag_legacy_critic_worker_init(ret, *args, **kwargs) -> None:
        """Refresh legacy FSDP critic state after worker model construction."""
        _tag_owner(args[0] if args else None, "critic_module", "critic_optimizer", "critic", register=True)

    @staticmethod
    def tag_legacy_critic_worker_update(ret, *args, **kwargs) -> None:
        """Capture post-update resident critic state before optional offload."""
        _tag_owner(args[0] if args else None, "critic_module", "critic_optimizer", "critic")

    @staticmethod
    def tag_fsdp_reward_init(ret, *args, **kwargs) -> None:
        _tag_owner(args[0] if args else None, "reward_module", None, "rm", register=True)

    @staticmethod
    def tag_loaded_model(ret, *args, **kwargs) -> None:
        module = _first_arg_or_kwarg(args, kwargs, "model", "module", "module_list", "models")
        role = _VERL_ROLES.lookup(module)
        if role is None:
            _warn_once(
                ("loaded-model", type(module)),
                "skipping unregistered VERL model after device load",
            )
            return
        _tag_training_state(module, None, role, force=True)

    @staticmethod
    def tag_loaded_optimizer(ret, *args, **kwargs) -> None:
        optimizer = _first_arg_or_kwarg(args, kwargs, "optimizer", "optimizers")
        role = _VERL_ROLES.lookup(optimizer)
        if role is None:
            _warn_once(
                ("loaded-optimizer", type(optimizer)),
                "skipping unregistered VERL optimizer after device load",
            )
            return
        _describe_npu_tensors(
            _iter_optimizer_state_tensors(optimizer),
            _verl_labels(role, _VERL_OPTIMIZER_STATE),
        )

    @staticmethod
    def tag_megatron_reward_init(ret, *args, **kwargs) -> None:
        _tag_owner(args[0] if args else None, "reward_model_module", None, "rm", register=True)

    @staticmethod
    def tag_megatron_reward_load(ret, *args, **kwargs) -> None:
        _tag_owner(args[0] if args else None, "reward_model_module", None, "rm", force=True)

    @staticmethod
    def tag_engine_actor_ref_init(ret, *args, **kwargs) -> None:
        worker = args[0] if args else None
        for attr, role in (("actor", "actor"), ("ref", "ref")):
            training_worker = getattr(worker, attr, None)
            engine = getattr(training_worker, "engine", None)
            if engine is not None:
                _tag_engine(engine, role, register=True)

    @staticmethod
    def tag_engine_training_reset(ret, *args, **kwargs) -> None:
        worker = args[0] if args else None
        _tag_engine(getattr(worker, "engine", None), _infer_engine_worker_role(worker), register=True)

    @staticmethod
    def tag_engine_context_enter(ret, *args, **kwargs) -> None:
        context = args[0] if args else None
        _tag_engine(getattr(context, "engine", None))

    @staticmethod
    def tag_engine_to(ret, *args, **kwargs) -> None:
        """Refresh resident VERL tensors after an explicit engine load/offload."""
        engine = args[0] if args else None
        device = kwargs.get("device", args[1] if len(args) > 1 else None)
        if device is not None and str(device).startswith("cpu"):
            # Do not relabel on CPU offload. Some FSDP parameter views can keep
            # their old NPU storage alive; its existing weight owner remains
            # valid until the allocator frees that block. Reload tags new NPU
            # addresses independently.
            return
        _tag_engine(engine, force=True)

    @staticmethod
    def tag_engine_optimizer_step(ret, *args, **kwargs) -> None:
        _tag_engine(args[0] if args else None)
