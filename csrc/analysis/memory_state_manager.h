/* -------------------------------------------------------------------------
 * This file is part of the MindStudio project.
 * Copyright (c) 2025 Huawei Technologies Co.,Ltd.
 *
 * MindStudio is licensed under Mulan PSL v2.
 * You can use this software according to the terms and conditions of the Mulan PSL v2.
 * You may obtain a copy of Mulan PSL v2 at:
 *
 *          http://license.coscl.org.cn/MulanPSL2
 *
 * THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
 * EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
 * MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
 * See the Mulan PSL v2 for more details.
 * -------------------------------------------------------------------------
 */

#ifndef MEMORY_STATE_MANAGER_H
#define MEMORY_STATE_MANAGER_H

#include <array>
#include <atomic>
#include <cstdint>
#include <functional>
#include <memory>
#include <mutex>
#include <string>
#include <unordered_map>
#include <vector>

#include "event.h"
#include "state.h"
#include "state_manager.h"

namespace MemScope
{

class MemoryStateKey : StateKey
{
   public:
    uint64_t pid;
    int32_t device;
    uint64_t addr;

    MemoryStateKey(uint64_t pid, int32_t device, uint64_t addr) : pid(pid), device(device), addr(addr) {}

    // 必须实现相等运算符
    bool operator==(const MemoryStateKey& other) const
    {
        return (pid == other.pid) && (device == other.device) && (addr == other.addr);
    }
};

struct MemoryStateKeyHasher
{
    std::size_t operator()(const MemoryStateKey& key) const
    {
        size_t pidHash = std::hash<uint64_t>()(key.pid);
        size_t deviceHash = std::hash<int32_t>()(key.device);
        size_t addrHash = std::hash<uint64_t>()(key.addr);
        return pidHash ^ (deviceHash << 1) ^ (addrHash << 2);
    }
};

// 影子状态：追踪NOT_IN_TRACING期间内存块的生命周期变化
enum class ShadowState : uint8_t
{
    NORMAL = 0,       // 正常申请（采集期内）
    SHADOW_CREATED,   // 影子期申请，尚未转正
    SHADOW_PROMOTED,  // 影子期申请，已转正（防止被后续影子释放消亡）
    SHADOW_FREED,     // 正常申请/已转正+影子期释放
};

// OwnerLevel 枚举定义于 event.h(分级标签模型), 此处复用

class OwnerLabelManager
{
   public:
    explicit OwnerLabelManager() : labelList(static_cast<size_t>(OwnerLevel::OWNER_LEVEL_NUM)) {}

    // 添加标签，若已有则会覆盖(地址直标优先语义)
    void AddLabel(OwnerLevel level, std::string label);
    // 获取指定级别标签(不存在返回空串)
    std::string GetLabel(OwnerLevel level) const;
    // 获取描述字符串，dump时用，按OwnerLevel拼接，'@'分隔，空白值直接跳过
    std::string GetOwnerStr() const;

   private:
    std::vector<std::string> labelList;
};

class MemoryState : public StateBase
{
   public:
    std::vector<std::shared_ptr<MemoryEvent>> events;
    std::vector<uint64_t> apiId;
    uint64_t size = 0;
    uint64_t allocationId = 0;
    // Number of events already written to the output. A live allocation is
    // flushed at TRACE_STOP so post-hoc address labels are visible even when
    // the owning framework process (for example a Ray worker) stays alive.
    // A later FREE only writes the newly appended event instead of duplicating
    // the MALLOC/ACCESS records from the previous trace window.
    size_t dumpedEventCount = 0;
    ShadowState shadowState = ShadowState::NORMAL;
    OwnerLabelManager owner;
    std::string inefficientType;
    // 疑似泄漏标记：LeakAnalyzer判定①（跨step存活）/②（退出未释放）后写入；
    // Dump序列化MALLOC事件attr时读取并输出leak:true，与inefficientType同构的"分析器写、Dump读"模式
    bool isLeak = false;

    explicit MemoryState() {}

    explicit MemoryState(std::shared_ptr<MemoryEvent>& event)
    {
        events.push_back(event);
        size = static_cast<uint64_t>(event->size);
        inefficientType = "";
        // 原子自增分配唯一id:静态全局mutex保护的++count是该构造函数在事件洪峰下的
        // 唯一锁争用点(与MemoryStateManager::mtx_同尺度),而唯一性只需原子性不需互斥
        // ——relaxed全序原子足够(UT重置计数直接operator=)
        allocationId = ++count;
    }

   private:
    static std::atomic<uint64_t> count;  // static变量，用于分配唯一id（全局单调，原子自增）
};

class Pool
{
   public:
    std::unordered_map<MemoryStateKey, MemoryState, MemoryStateKeyHasher> statesMap;

    Pool() {}
};

// 存活块查询过滤条件（空vector/无效值/0表示不过滤）
struct LiveBlockFilter
{
    std::vector<PoolType> poolTypes;   // 限定池，空表示全部池
    int32_t device = GD_INVALID_NUM;   // 限定设备，GD_INVALID_NUM表示不过滤
    uint64_t pid = 0;                  // 限定进程，0表示不过滤
    bool excludeShadowCreated = true;  // 排除影子期创建的块（含已消亡的SHADOW_FREED）
};

// 池级占用统计（display memory summary 数据源；current/peak 均 mtx_ 保护）
struct PoolUsage
{
    int64_t current = 0;
    int64_t peak = 0;
};

// 存活块聚合信息（供LeakAnalyzer等只读查询，不持有引用）
struct LiveBlockInfo
{
    PoolType poolType;
    uint64_t pid;
    int32_t device;
    uint64_t addr;
    uint64_t size;
    uint64_t allocationId;
    uint64_t allocTimestamp;  // MALLOC事件时间戳
    uint64_t allocEventId;    // MALLOC事件id（与时间戳构成字典序，用于step归属推导）
    uint64_t kernelIndex;
    ShadowState shadowState;
    bool isPinned = false;  // 锁页内存标记（HOST 池内区分 pinned / CPU tensor）
    std::string cCallStack;
    std::string pyCallStack;
};

class MemoryStateManager : StateManager
{
   public:
    static MemoryStateManager& GetInstance();

    // 添加事件并返回事件所属的MemoryState（内部已定位，避免调用方二次查找）；
    // 添加失败（poolType无效或MALLOC冲突）返回nullptr
    MemoryState* AddEvent(std::shared_ptr<MemoryEvent>& event);
    bool DeteleState(const PoolType& poolType, const MemoryStateKey& key);
    // 疑似泄漏标记：按(poolType, key)给存活块打标（幂等，重复打标无副作用）；块不存在返回false。
    // 由LeakAnalyzer在判定命中时调用，须与块存活期同线程调用（事件流单线程或析构阶段）
    bool MarkLeak(const PoolType& poolType, const MemoryStateKey& key);
    // PROC_EXIT残留落盘：为所有存活块合成CleanUpEvent(PROC_EXIT)并经EventHandler路由，
    // Dump订阅者写出[MALLOC+合成FREE]（携带isLeak→leak:true），路由阶段DeteleState删除状态，
    // 重复调用为空操作（幂等）。~MemoryStateManager析构兜底调用；LeakAnalyzer析构打标后提前调用，
    // 规避hook影子采集路径下MSM先构造、~MSM最后执行时~Dump已退订导致的落盘静默丢失
    void FlushProcExitResiduals();
    MemoryState* GetState(const std::shared_ptr<EventBase>& event);
    MemoryState* GetState(const std::shared_ptr<MemoryEvent>& event);
    std::vector<std::pair<PoolType, MemoryStateKey>> GetAllStateKeys();

    // 按过滤条件查询存活块（含SHADOW_PROMOTED，不含幽灵state），供LeakAnalyzer/OOM查询
    std::vector<LiveBlockInfo> QueryLiveBlocks(const LiveBlockFilter& filter) const;

    // 线程安全的历史转正：持有mtx_遍历所有影子标记的state
    // SHADOW_CREATED → SHADOW_PROMOTED（更新timestamp，等FREE时自然落盘）
    // SHADOW_FREED → 通过dumpFunc回调落盘完整state后删除
    using PromoteCallback = std::function<void(MemoryState*)>;
    void PromoteShadowStates(const PromoteCallback& dumpFunc);
    // The callback acknowledges successful writes by advancing the snapshot cursor.
    // Only that acknowledged prefix is committed to the matching live allocation.
    void DumpLiveStates(const PromoteCallback& dumpFunc);

    void SetLastStopTimestamp(uint64_t ts) { lastStopTimestamp_ = ts; }
    void ClearLastStopTimestamp() { lastStopTimestamp_ = 0; }
    uint64_t GetLastStopTimestamp() const { return lastStopTimestamp_; }

    // 事件统计字段回填（AddEvent 内对 MALLOC/FREE 调用）：维护 HAL/HOST 活跃累计并回填
    // event->used（池事件 processUsed 由报告层查询缓存填值，见 UpdateProcessUsedCache）
    void UpdateUsage(const std::shared_ptr<MemoryEvent>& event);
    // TRACE_START 时重置累计并重新从存量块初始化基线（含 SHADOW_PROMOTED，防影子期累计失真）
    void ResetUsageBaseline();
    // 整卡用量缓存：EventReport 查询成功后写入（QueryDeviceUsed），池事件按设备读取（GetDeviceUsed）
    void UpdateDeviceUsedCache(int32_t devId, int64_t used);
    int64_t GetDeviceUsed(int32_t devId) const;  // 无缓存值/越界返回 -1
    // 本进程用量缓存（dcmi_get_npu_proc_mem_info 查询值）：EventReport 查询成功后写入（QueryProcessUsed），
    // 池事件按设备读取（GetProcessUsed）
    void UpdateProcessUsedCache(int32_t devId, int64_t used);
    int64_t GetProcessUsed(int32_t devId) const;  // 无缓存值/越界返回 -1

    // display memory 数据源只读查询（与现有统计同锁 mtx_）：
    // 峰值语义=进程全程——TRACE_START/ResetUsageBaseline 不重置峰值，仅重建 current（历史最大保留）
    int64_t GetHalUsed(int32_t devId) const;  // 无记录返回 0
    int64_t GetHalPeak(int32_t devId) const;  // 无记录返回 0
    int64_t GetHostPinnedUsed() const;
    int64_t GetHostPinnedPeak() const;
    int64_t GetHostTensorUsed() const;
    int64_t GetHostTensorPeak() const;
    int64_t GetPoolCurrent(PoolType pool, int32_t devId) const;  // 无记录返回 0
    int64_t GetPoolPeak(PoolType pool, int32_t devId) const;     // 无记录返回 0
    // 当前使用卡号集合：hal 有数据(used/peak任一) ∪ device/process 缓存非 -1 的设备
    std::vector<int32_t> GetUsedDeviceList() const;

   private:
    MemoryState* FindStateInPool(const PoolType& poolType, const MemoryStateKey& key, uint64_t size);
    // 存活块查询内部实现:调用方须已持 mtx_（ResetUsageBaseline 复用，避免二次加锁）
    std::vector<LiveBlockInfo> QueryLiveBlocksLocked(const LiveBlockFilter& filter) const;
    ~MemoryStateManager() override;
    std::unordered_map<PoolType, Pool> poolsMap_;
    mutable std::mutex mtx_;          // QueryLiveBlocks 等 const 成员函数需加锁
    uint64_t lastStopTimestamp_ = 0;  // 最后一次TRACE_STOP的时间戳，0表示无效

    // 本进程显存用量（per-device HAL 活跃申请累计 + HOST 块累计），与 poolsMap_ 数据同源，
    // AddEvent 增量维护，TRACE_START 时经 ResetUsageBaseline 从存量块重建
    std::unordered_map<int32_t, int64_t> halUsed_;
    int64_t hostUsed_ = 0;
    int64_t hostTensorTotal_ = 0;  // 活跃CPU tensor数据内存累计（poolType=HOST）
    // 峰值字段（进程全程语义，ResetUsageBaseline 不重置）：per-device HAL 活跃峰值 / 锁页内存峰值 /
    // CPU tensor 数据内存峰值
    std::unordered_map<int32_t, int64_t> halPeak_;
    int64_t hostPeak_ = 0;
    int64_t hostTensorPeak_ = 0;
    // 其余池（PTA_CACHING/PTA_WORKSPACE/MINDSPORE/ATB）占用统计（池事件，display memory summary 数据源）：
    // current = MALLOC+=size / FREE-=size（负截断 0），peak = 进程全程历史最大（不随 TRACE_START 重置）
    std::unordered_map<PoolType, std::unordered_map<int32_t, PoolUsage>> poolUsage_;
    // per-device 整卡用量缓存（初始 -1=未知）：采集层查询成功后写入、池事件读取（mtx_ 保护）
    std::array<int64_t, 16> deviceUsedCache_ = []()
    {
        std::array<int64_t, 16> cache{};
        cache.fill(-1);
        return cache;
    }();
    // per-device 本进程用量缓存（dcmi_get_npu_proc_mem_info 查询值，初始 -1=未知）：同上
    std::array<int64_t, 16> processUsedCache_ = []()
    {
        std::array<int64_t, 16> cache{};
        cache.fill(-1);
        return cache;
    }();
};

}  // namespace MemScope

#endif
