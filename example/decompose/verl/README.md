# VERL一键显存拆解示例

本示例不修改 VERL 训练代码。msMemScope 会在各 Ray worker 导入 VERL 模块时
自动安装 Hook。

## 运行

在启动 Ray 和 VERL 之前加载 msMemScope Python API 环境：

```bash
source /usr/local/Ascend/ascend-toolkit/set_env.sh
source <msmemscope-install-path>/msmemscope/set_env.sh
source msmemscope --load-api-env

msmemscope --events=alloc,free --analysis=decompose \
  --output-path=./verl_memscope_output \
  python -m verl.trainer.main_ppo \
  --config-path=<config-path> \
  <other-verl-arguments>

source msmemscope --unload-api-env
```

`source msmemscope --load-api-env` 必须在 Ray worker 创建前执行，否则 worker 不会继承
采集库和自动 Hook 环境。

## 输出

采集 CSV 的 `owner` 字段中可见：

```text
PTA@verl@actor@weight
PTA@verl@actor@gradient
PTA@verl@actor@optimizer_state
PTA@verl@critic@weight
PTA@verl@ref@weight
PTA@verl@rollout@ops
PTA@verl@rm@weight
```

`actor/ref/critic/rm` 是训练角色，`infer/train/rollout` 是执行阶段，二者
共用 PROCESS 段。`ref` 表示 reference policy；`rm` 只在 legacy worker
中出现，0.8 及以后的 engine worker 没有独立 RM worker。`weight/gradient`
按真实 Tensor 地址标记，`optimizer_state` 按 optimizer state Tensor 地址
标记。`@ops` 来自 ACCESS 的算子名兜底，与是否显式采集 ACCESS CSV 行无关。
未归入上述类别的显存保留原有 PTA/CANN 标签；独立 vLLM-Ascend server 的
weight 和 KV Cache 继续使用 `vllm@...`。

## 校验结果

1. 只筛选 `Event=MALLOC` 的行，按 `owner` 汇总 `Attr.size`，确认
   weight、gradient、optimizer_state 的量级与训练状态一致。
2. 将同一次运行的 owner 汇总值、PTA allocator 已分配量和 NPU 进程显存
   对账，差额应落在未标记的 activation、workspace、通信缓冲等类别中。
3. 对关键 Tensor 抽查 `data_ptr()`，并确认其地址位于对应 MALLOC 的
   `[addr, addr + size)` 区间内。

真实模型验收若同时提供了运行期 Tensor/allocator oracle 日志，可执行严格校验：

```bash
python3 validate_csv.py \
  --csv <memscope_dump.csv> \
  --result-log <validation_result.log> \
  --require-latest-malloc
```

已知限制：动态符号 shape 无法计算访问字节数时，ACCESS 的 `size` 记为
`0` 并按地址包含关系归属内存块；`TRACE_STOP` 写入的是停止时刻的 owner
快照，后续不会再追加框架标签。
