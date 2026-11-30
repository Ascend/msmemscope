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

#include "memory_state_manager.h"

#include <algorithm>
#include <cstdio>

#include "analysis/event_dispatcher.h"
#include "framework/event_router.h"
#include "log.h"
#include "trace_manager/event_trace_manager.h"
#include "utility/file.h"
#include "utility/file_write_manager.h"
#include "utility/utils.h"

namespace MemScope
{

namespace
{
// 按(pid, addr)遍历定位state：FREE事件device缺失（hal/host内存）时key无法哈希定位，
// 遍历匹配已分配块（含地址区间containment）；key.device有效时限定同device（RFC 3.2.4：
// containment扫描条件增加device匹配，不同device的块独立state，不跨卡误并入/误回填）
MemoryState* FindStateByPidAndAddr(std::unordered_map<MemoryStateKey, MemoryState, MemoryStateKeyHasher>& statesMap,
                                   const MemoryStateKey& key, const uint64_t& size)
{
    uint64_t addr = key.addr;
    // addr和size在循环内不变，提前计算一次
    uint64_t addrLimit = Utility::GetAddResult(addr, size);
    for (auto& pair : statesMap)
    {
        if (key.pid != pair.first.pid)
        {
            continue;
        }
        if (key.device != GD_INVALID_NUM && pair.first.device != key.device)
        {
            continue;
        }
        uint64_t startingAddr = pair.first.addr;
        if (addr >= startingAddr && addrLimit <= Utility::GetAddResult(startingAddr, pair.second.size))
        {
            return &(pair.second);
        }
    }
    return nullptr;
}
}  // namespace

void OwnerLabelManager::AddLabel(OwnerLevel level, std::string label)
{
    if (level >= OwnerLevel::OWNER_LEVEL_NUM)
    {
        return;
    }
    labelList[static_cast<size_t>(level)] = std::move(label);
}

std::string OwnerLabelManager::GetLabel(OwnerLevel level) const
{
    if (level >= OwnerLevel::OWNER_LEVEL_NUM)
    {
        return "";
    }
    return labelList[static_cast<size_t>(level)];
}

std::string OwnerLabelManager::GetOwnerStr() const
{
    std::string result;
    for (uint8_t level = 0; level < static_cast<uint8_t>(OwnerLevel::OWNER_LEVEL_NUM); ++level)
    {
        const auto& label = labelList[level];
        if (label.empty())
        {
            continue;
        }
        result += result.empty() ? label : "@" + label;
    }
    return result;
}

std::atomic<uint64_t> MemoryState::count{0};

MemoryStateManager& MemoryStateManager::GetInstance()
{
    // 确保依赖的单例先于 MemoryStateManager 构造，从而在本对象析构时它们仍然存活。
    // C++ 保证函数内静态变量按构造的相反顺序析构，因此先触发构造的单例会后析构。
    EventDispatcher::GetInstance();
    Utility::FileWriteManager::GetInstance();
    // Dump::WriteToFile → GetConfig() 访问 ConfigManager，需确保其在本对象之后析构
    ConfigManager::Instance();
    // Dump::WriteToFile → MakeDataHandler → CsvHandler::Init() 访问 FileCreateManager，
    // 需确保其在本对象之后析构；outputDir 取当前已生效的配置值。
    // 注意：本调用可能先于用户config()发生（hook影子采集路径），此时以默认outputDir固化
    // projectDir_，由SetEffectiveConfig在配置生效时经RefreshOutputDir纠正
    Utility::FileCreateManager::GetInstance(GetConfig().outputDir);
    static MemoryStateManager manager{};
    return manager;
}

MemoryState* MemoryStateManager::AddEvent(std::shared_ptr<MemoryEvent>& event)
{
    if (event->poolType == PoolType::INVALID)
    {
        // LOG_DEBUG
        return nullptr;
    }
    std::lock_guard<std::mutex> lock(mtx_);
    // operator[]在key缺失时插入默认Pool，一次查找完成
    auto& statesPool = poolsMap_[event->poolType];
    auto& statesMap = statesPool.statesMap;

    // 定位事件所属state：
    // - 先按key(pid, device, addr)精确哈希；未命中时对非分配事件（FREE/ACCESS等）遍历匹配
    //   （含地址区间containment）：device缺失的FREE事件（hal/host内存）借此回填device后再哈希
    //   精确定位；ACCESS等地址落在已分配块区间内的事件并入所属块state
    // - 分配事件（MALLOC）不做模糊匹配（MALLOC冲突语义）
    MemoryState* located = nullptr;
    MemoryStateKey key{event->pid, event->device, event->addr};
    auto stateIt = statesMap.find(key);
    if (stateIt != statesMap.end())
    {
        located = &stateIt->second;
    }
    else if (!IsAllocEventType(event->eventType))
    {
        located = FindStateByPidAndAddr(statesMap, key, static_cast<uint64_t>(event->size));
    }

    // 复用同一次查找补全device和size信息
    if (located != nullptr && !located->events.empty())
    {
        auto& firstEvent = located->events[0];
        // 如果device信息是缺失的，尝试补全
        if (event->device == GD_INVALID_NUM)
        {
            event->device = firstEvent->device;
        }

        // hal和host内存存在free事件没有size信息，在此处匹配到malloc事件并填写size
        if (IsFreeEventType(event->eventType) &&
            (event->poolType == PoolType::HAL || event->poolType == PoolType::HOST) &&
            IsAllocEventType(firstEvent->eventType))
        {
            event->size = firstEvent->size;
            if (event->device == DEVICE_ID_CPU)
            {
                event->eventSubType = firstEvent->eventSubType;
                event->used = static_cast<int64_t>(Utility::GetProcessVmRss());
            }
        }
    }

    if (IsAllocEventType(event->eventType))
    {
        if (located != nullptr)
        {
            // 有一种情况会添加失败，malloc时仍有数据未释放
            return nullptr;
        }
        MemoryStateKey mallocKey{event->pid, event->device, event->addr};
        auto inserted = statesMap.emplace(mallocKey, MemoryState{event});
        MemoryState& newState = inserted.first->second;
        if (event->isShadowEvent)
        {
            newState.shadowState = ShadowState::SHADOW_CREATED;
        }
        UpdateUsage(event);  // 锁内维护统计累计并回填事件字段（影子事件内部跳过）
        return &newState;
    }
    else
    {
        if (located != nullptr)
        {
            located->events.push_back(event);
            UpdateUsage(event);  // FREE 事件 size/device 已在上方回填，累计扣减取值可靠
            return located;
        }
        // 当前事件没有匹配到已有的state，需要新建一个state表示新的内存块
        MemoryStateKey ghostKey{event->pid, event->device, event->addr};
        auto inserted = statesMap.emplace(ghostKey, MemoryState{event});
        UpdateUsage(event);
        return &inserted.first->second;
    }
}

void MemoryStateManager::UpdateUsage(const std::shared_ptr<MemoryEvent>& event)
{
    // 影子事件不累计：影子期变更不入统计，存量块由 TRACE_START 基线（ResetUsageBaseline）计入；
    // 仅分配/释放参与增减——访问类事件(ATEN/ATB ACCESS)带size但非增减,误扣generic池current
    if (event->isShadowEvent || (!IsAllocEventType(event->eventType) && !IsFreeEventType(event->eventType)))
    {
        return;
    }

    const int64_t size = event->size;
    if (event->poolType == PoolType::HAL)
    {
        // 幽灵FREE等无有效设备事件不累计(非法设备号会污染卡号集合与池表)
        if (event->device < 0 || event->device >= static_cast<int32_t>(deviceUsedCache_.size()))
        {
            return;
        }
        // HAL 事件（DEVICE 空间）：used = 本进程 HAL 维度活跃累计（MALLOC 含本次、FREE 不含本次）
        halUsed_[event->device] += (IsAllocEventType(event->eventType) ? size : -size);
        if (halUsed_[event->device] < 0)
        {
            // 事件缺失/重复 FREE 导致累计为负：截断为 0，曲线不出现负数毛刺
            LOG_WARN("[device %d]: hal used goes negative (%lld), truncated to 0", event->device,
                     halUsed_[event->device]);
            halUsed_[event->device] = 0;
        }
        // 峰值=进程全程历史最大（display memory summary 数据源，不随 TRACE_START 重置）
        if (halUsed_[event->device] > halPeak_[event->device])
        {
            halPeak_[event->device] = halUsed_[event->device];
        }
        event->used = halUsed_[event->device];
    }
    else if (event->poolType == PoolType::HOST && event->isPinned)
    {
        // 锁页内存事件（事件模型：poolType=HOST、isPinned=true）
        hostUsed_ += (event->eventType == EventBaseType::MALLOC ? size : -size);
        if (hostUsed_ < 0)
        {
            LOG_WARN("host used goes negative (%lld), truncated to 0", hostUsed_);
            hostUsed_ = 0;
        }
        if (hostUsed_ > hostPeak_)
        {
            hostPeak_ = hostUsed_;
        }
        event->used = hostUsed_;
        event->processUsed = static_cast<int64_t>(Utility::GetProcessVmRss());
    }
    else if (event->poolType == PoolType::HOST)
    {
        // CPU tensor数据内存事件（事件模型：poolType=HOST、isPinned=false），
        // used = 活跃CPU tensor数据内存累计（仅落盘，不参与分析），processUsed = 进程VmRSS
        hostTensorTotal_ += (IsAllocEventType(event->eventType) ? size : -size);
        if (hostTensorTotal_ < 0)
        {
            LOG_WARN("host tensor total goes negative (%lld), truncated to 0", hostTensorTotal_);
            hostTensorTotal_ = 0;
        }

        if (hostTensorTotal_ > hostTensorPeak_)
        {
            hostTensorPeak_ = hostTensorTotal_;
        }
        event->used = hostTensorTotal_;
        event->processUsed = static_cast<int64_t>(Utility::GetProcessVmRss());
    }
    else if (event->poolType == PoolType::PTA_CACHING || event->poolType == PoolType::PTA_WORKSPACE ||
             event->poolType == PoolType::MINDSPORE || event->poolType == PoolType::ATB)
    {
        // 无有效设备号不累计（幽灵FREE等）
        if (event->device < 0 || event->device >= static_cast<int32_t>(deviceUsedCache_.size()))
        {
            return;
        }
        // 其余池（display memory summary 数据源）：current = MALLOC+=size / FREE-=size（负截断 0），
        // peak = 进程全程历史最大；used/total/processUsed 均不动（池事件报告时已填）
        auto& usage = poolUsage_[event->poolType][event->device];
        usage.current += (IsAllocEventType(event->eventType) ? size : -size);
        if (usage.current < 0)
        {
            LOG_WARN("[pool %d][device %d]: pool usage goes negative (%lld), truncated to 0",
                     static_cast<int>(event->poolType), event->device, usage.current);
            usage.current = 0;
        }
        if (usage.current > usage.peak)
        {
            usage.peak = usage.current;
        }
    }
    // 池事件：used/total/processUsed 均不动——used/total 报告时已填（HealthAnalyzer 依赖），
    // processUsed 由报告层按设备读 dcmi_get_npu_proc_mem_info 查询缓存（QueryProcessUsed 写入）填值
}

void MemoryStateManager::ResetUsageBaseline()
{
    // 重置后重新累计：start 时刻存量块为当前事实（含影子期已转正块，防累计失真），
    // 避免与既有累计叠加造成漂移。全程持锁——控制通道监听线程并发读卡号集合/池占用，
    // 无锁写与持锁读构成数据竞争。峰值不重置——峰值语义=进程全程
    std::lock_guard<std::mutex> lock(mtx_);
    halUsed_.clear();
    hostUsed_ = 0;
    hostTensorTotal_ = 0;
    for (auto& poolEntry : poolUsage_)
    {
        for (auto& devEntry : poolEntry.second)
        {
            devEntry.second.current = 0;
        }
    }

    LiveBlockFilter filter;
    // 全部池：HAL/HOST 计入既有累计，其余池计入 poolUsage_ current
    for (const auto& blk : QueryLiveBlocksLocked(filter))
    {
        if (blk.poolType == PoolType::HOST && blk.isPinned)
        {
            hostUsed_ += static_cast<int64_t>(blk.size);
        }
        else if (blk.poolType == PoolType::HOST)
        {
            hostTensorTotal_ += static_cast<int64_t>(blk.size);
        }
        else if (blk.poolType == PoolType::HAL)
        {
            halUsed_[blk.device] += static_cast<int64_t>(blk.size);
        }
        else if (blk.poolType == PoolType::PTA_CACHING || blk.poolType == PoolType::PTA_WORKSPACE ||
                 blk.poolType == PoolType::MINDSPORE || blk.poolType == PoolType::ATB)
        {
            auto& usage = poolUsage_[blk.poolType][blk.device];
            usage.current += static_cast<int64_t>(blk.size);
        }
    }
}

void MemoryStateManager::UpdateDeviceUsedCache(int32_t devId, int64_t used)
{
    if (devId < 0 || devId >= static_cast<int32_t>(deviceUsedCache_.size()))
    {
        return;
    }
    std::lock_guard<std::mutex> lock(mtx_);
    deviceUsedCache_[devId] = used;
}

int64_t MemoryStateManager::GetDeviceUsed(int32_t devId) const
{
    if (devId < 0 || devId >= static_cast<int32_t>(deviceUsedCache_.size()))
    {
        return -1;
    }
    std::lock_guard<std::mutex> lock(mtx_);
    return deviceUsedCache_[devId];
}

void MemoryStateManager::UpdateProcessUsedCache(int32_t devId, int64_t used)
{
    if (devId < 0 || devId >= static_cast<int32_t>(processUsedCache_.size()))
    {
        return;
    }
    std::lock_guard<std::mutex> lock(mtx_);
    processUsedCache_[devId] = used;
}

int64_t MemoryStateManager::GetProcessUsed(int32_t devId) const
{
    if (devId < 0 || devId >= static_cast<int32_t>(processUsedCache_.size()))
    {
        return -1;
    }
    std::lock_guard<std::mutex> lock(mtx_);
    return processUsedCache_[devId];
}

int64_t MemoryStateManager::GetHalUsed(int32_t devId) const
{
    std::lock_guard<std::mutex> lock(mtx_);
    auto it = halUsed_.find(devId);
    return it == halUsed_.end() ? 0 : it->second;
}

int64_t MemoryStateManager::GetHalPeak(int32_t devId) const
{
    std::lock_guard<std::mutex> lock(mtx_);
    auto it = halPeak_.find(devId);
    return it == halPeak_.end() ? 0 : it->second;
}

int64_t MemoryStateManager::GetHostPinnedUsed() const
{
    std::lock_guard<std::mutex> lock(mtx_);
    return hostUsed_;
}

int64_t MemoryStateManager::GetHostPinnedPeak() const
{
    std::lock_guard<std::mutex> lock(mtx_);
    return hostPeak_;
}

int64_t MemoryStateManager::GetHostTensorUsed() const
{
    std::lock_guard<std::mutex> lock(mtx_);
    return hostTensorTotal_;
}

int64_t MemoryStateManager::GetHostTensorPeak() const
{
    std::lock_guard<std::mutex> lock(mtx_);
    return hostTensorPeak_;
}

int64_t MemoryStateManager::GetPoolCurrent(PoolType pool, int32_t devId) const
{
    std::lock_guard<std::mutex> lock(mtx_);
    auto poolIt = poolUsage_.find(pool);
    if (poolIt == poolUsage_.end())
    {
        return 0;
    }
    auto devIt = poolIt->second.find(devId);
    return devIt == poolIt->second.end() ? 0 : devIt->second.current;
}

int64_t MemoryStateManager::GetPoolPeak(PoolType pool, int32_t devId) const
{
    std::lock_guard<std::mutex> lock(mtx_);
    auto poolIt = poolUsage_.find(pool);
    if (poolIt == poolUsage_.end())
    {
        return 0;
    }
    auto devIt = poolIt->second.find(devId);
    return devIt == poolIt->second.end() ? 0 : devIt->second.peak;
}

std::vector<int32_t> MemoryStateManager::GetUsedDeviceList() const
{
    // 当前使用卡号：hal 有数据(used/peak任一) ∪ device/process 缓存非 -1 的设备（升序，去重）
    std::lock_guard<std::mutex> lock(mtx_);
    std::vector<int32_t> devices;
    auto addDevice = [&devices](int32_t dev)
    {
        if (std::find(devices.begin(), devices.end(), dev) == devices.end())
        {
            devices.push_back(dev);
        }
    };
    // 仅物理卡号(0..15)入列:幽灵FREE等无有效设备的事件不得污染卡号集合
    const int32_t maxDev = static_cast<int32_t>(deviceUsedCache_.size());
    for (const auto& kv : halUsed_)
    {
        if (kv.first >= 0 && kv.first < maxDev)
        {
            addDevice(kv.first);
        }
    }
    for (const auto& kv : halPeak_)
    {
        if (kv.first >= 0 && kv.first < maxDev)
        {
            addDevice(kv.first);
        }
    }
    for (size_t i = 0; i < deviceUsedCache_.size(); ++i)
    {
        if (deviceUsedCache_[i] >= 0)
        {
            addDevice(static_cast<int32_t>(i));
        }
    }
    for (size_t i = 0; i < processUsedCache_.size(); ++i)
    {
        if (processUsedCache_[i] >= 0)
        {
            addDevice(static_cast<int32_t>(i));
        }
    }
    std::sort(devices.begin(), devices.end());
    return devices;
}

bool MemoryStateManager::DeteleState(const PoolType& poolType, const MemoryStateKey& key)
{
    std::lock_guard<std::mutex> lock(mtx_);
    auto poolIt = poolsMap_.find(poolType);
    if (poolIt == poolsMap_.end())
    {
        // LOG_DEBUG
        return false;
    }
    auto& statesMap = poolIt->second.statesMap;
    auto it = statesMap.find(key);
    if (it == statesMap.end())
    {
        // LOG_DEBUG
        return false;
    }
    statesMap.erase(it);
    return true;
}

bool MemoryStateManager::MarkLeak(const PoolType& poolType, const MemoryStateKey& key)
{
    std::lock_guard<std::mutex> lock(mtx_);
    auto poolIt = poolsMap_.find(poolType);
    if (poolIt == poolsMap_.end())
    {
        return false;
    }
    auto& statesMap = poolIt->second.statesMap;
    auto it = statesMap.find(key);
    if (it == statesMap.end())
    {
        return false;
    }
    // 粘性标记：命中后不随FREE清除，块生命周期内任何时刻落盘均携带leak:true
    it->second.isLeak = true;
    return true;
}

MemoryState* MemoryStateManager::GetState(const std::shared_ptr<MemoryEvent>& event)
{
    std::lock_guard<std::mutex> lock(mtx_);
    return FindStateInPool(event->poolType, MemoryStateKey{event->pid, event->device, event->addr}, event->size);
}

MemoryState* MemoryStateManager::GetState(const std::shared_ptr<EventBase>& event)
{
    std::lock_guard<std::mutex> lock(mtx_);
    auto poolType = event->poolType;
    auto key = MemoryStateKey{event->pid, event->device, event->addr};
    auto poolIt = poolsMap_.find(poolType);
    if (poolIt == poolsMap_.end())
    {
        // LOG_DEBUG
        return nullptr;
    }
    auto& statesMap = poolIt->second.statesMap;
    auto stateIt = statesMap.find(key);
    if (stateIt != statesMap.end())
    {
        return &stateIt->second;
    }
    if (event->device == GD_INVALID_NUM)
    {
        // device缺失的事件（如MEMORY_OWNER直标）无法哈希定位，按(pid, addr)遍历匹配
        // （key.device为GD_INVALID_NUM，过滤条件天然不生效）
        return FindStateByPidAndAddr(statesMap, key, 0);
    }
    // LOG_DEBUG
    return nullptr;
}

MemoryState* MemoryStateManager::FindStateInPool(const PoolType& poolType, const MemoryStateKey& key, uint64_t size)
{
    auto poolIt = poolsMap_.find(poolType);
    if (poolIt == poolsMap_.end())
    {
        return nullptr;
    }
    auto& statesMap = poolIt->second.statesMap;
    auto stateIt = statesMap.find(key);
    if (stateIt != statesMap.end())
    {
        // 直接匹配到相同起始地址
        return &stateIt->second;
    }

    // 使用的地址空间位于某块已分配的内存内
    uint64_t addr = key.addr;
    if (size == 0)
    {
        // ACCESS 的动态符号形状可能无法计算字节数。此时 size=0 仅表示
        // “大小未知”，仍按地址包含关系归属内存块，不能回退成 ghost state。
        for (auto& pair : statesMap)
        {
            if (key.pid != pair.first.pid || (key.device != GD_INVALID_NUM && pair.first.device != key.device))
            {
                continue;
            }
            if (addr >= pair.first.addr && addr < Utility::GetAddResult(pair.first.addr, pair.second.size))
            {
                return &(pair.second);
            }
        }
        return nullptr;
    }
    // addr和size在循环内不变，提前计算一次
    uint64_t addrLimit = Utility::GetAddResult(addr, size);
    for (auto& pair : statesMap)
    {
        if (key.pid != pair.first.pid)
        {
            continue;
        }
        if (key.device != GD_INVALID_NUM && pair.first.device != key.device)
        {
            continue;
        }
        uint64_t startingAddr = pair.first.addr;
        if (addr >= startingAddr && addrLimit <= Utility::GetAddResult(startingAddr, pair.second.size))
        {
            return &(pair.second);
        }
    }

    return nullptr;
}

std::vector<std::pair<PoolType, MemoryStateKey>> MemoryStateManager::GetAllStateKeys()
{
    std::lock_guard<std::mutex> lock(mtx_);
    std::vector<std::pair<PoolType, MemoryStateKey>> result;
    for (auto& poolPair : poolsMap_)
    {
        for (auto& statePair : poolPair.second.statesMap)
        {
            result.push_back(std::make_pair(poolPair.first, statePair.first));
        }
    }
    return result;
}

std::vector<LiveBlockInfo> MemoryStateManager::QueryLiveBlocks(const LiveBlockFilter& filter) const
{
    std::lock_guard<std::mutex> lock(mtx_);
    return QueryLiveBlocksLocked(filter);
}

std::vector<LiveBlockInfo> MemoryStateManager::QueryLiveBlocksLocked(const LiveBlockFilter& filter) const
{
    std::vector<LiveBlockInfo> result;
    for (const auto& poolPair : poolsMap_)
    {
        if (!filter.poolTypes.empty() &&
            std::find(filter.poolTypes.begin(), filter.poolTypes.end(), poolPair.first) == filter.poolTypes.end())
        {
            continue;
        }
        for (const auto& statePair : poolPair.second.statesMap)
        {
            const auto& state = statePair.second;
            // 跳过幽灵state（events中只有FREE事件，无对应分配事件）
            if (state.events.empty() || !IsAllocEventType(state.events[0]->eventType))
            {
                continue;
            }
            // 生命周期已结束(尾部FREE,含containment释放路径):不参与存活判定。
            // 生产管线stage-3按FREE事件addr删除,此处兜底残留块(内层地址释放删
            // 不掉块起始key)与测试直连AddEvent绕过stage-3的场景
            if (IsFreeEventType(state.events.back()->eventType))
            {
                continue;
            }
            // 排除影子期创建/已释放的块：未转正的影子块和影子期释放的块不参与存活判定
            if (filter.excludeShadowCreated &&
                (state.shadowState == ShadowState::SHADOW_CREATED || state.shadowState == ShadowState::SHADOW_FREED))
            {
                continue;
            }
            const auto& allocEvent = state.events[0];
            if (filter.device != GD_INVALID_NUM && allocEvent->device != filter.device)
            {
                continue;
            }
            if (filter.pid != 0 && statePair.first.pid != filter.pid)
            {
                continue;
            }
            LiveBlockInfo info;
            info.poolType = poolPair.first;
            info.pid = statePair.first.pid;
            info.device = allocEvent->device;
            info.addr = statePair.first.addr;
            info.size = state.size;
            info.allocationId = state.allocationId;
            info.allocTimestamp = allocEvent->timestamp;
            info.allocEventId = allocEvent->id;
            info.kernelIndex = allocEvent->kernelIndex;
            info.shadowState = state.shadowState;
            info.isPinned = allocEvent->isPinned;
            info.cCallStack = allocEvent->cCallStack;
            info.pyCallStack = allocEvent->pyCallStack;
            result.push_back(info);
        }
    }
    return result;
}

void MemoryStateManager::PromoteShadowStates(const PromoteCallback& dumpFunc)
{
    std::lock_guard<std::mutex> lock(mtx_);

    uint64_t promotionTime = Utility::GetTimeNanoseconds();

    for (auto& poolPair : poolsMap_)
    {
        auto& statesMap = poolPair.second.statesMap;

        // 收集需要处理的key，避免在遍历中修改map
        std::vector<MemoryStateKey> keysToProcess;
        for (auto& statePair : statesMap)
        {
            auto& state = statePair.second;
            if (state.shadowState == ShadowState::SHADOW_CREATED || state.shadowState == ShadowState::SHADOW_FREED)
            {
                keysToProcess.push_back(statePair.first);
            }
        }

        for (auto& key : keysToProcess)
        {
            auto it = statesMap.find(key);
            if (it == statesMap.end())
            {
                continue;
            }
            auto& state = it->second;

            if (state.shadowState == ShadowState::SHADOW_CREATED)
            {
                // 影子期申请：更新MALLOC事件timestamp为start时间，标记已转正
                // MALLOC事件保留在events中，等FREE到达时由DumpMemoryState自然落盘
                state.shadowState = ShadowState::SHADOW_PROMOTED;
                if (!state.events.empty())
                {
                    state.events[0]->timestamp = promotionTime;
                }
            }

            if (state.shadowState == ShadowState::SHADOW_FREED)
            {
                // 正常申请+影子释放：更新size和时间戳后落盘
                if (!state.events.empty() && state.events.back()->eventType == EventBaseType::FREE &&
                    state.events.back()->isShadowEvent)
                {
                    auto freeEvent = state.events.back();
                    freeEvent->size = static_cast<int64_t>(state.size);
                    freeEvent->timestamp = promotionTime;
                }

                dumpFunc(&state);  // 落盘 [MALLOC, 合成FREE]
                statesMap.erase(it);
            }
        }
    }
}

void MemoryStateManager::DumpLiveStates(const PromoteCallback& dumpFunc)
{
    struct Snapshot
    {
        PoolType pool;
        MemoryStateKey key;
        MemoryState state;
    };
    std::vector<Snapshot> snapshots;
    {
        std::lock_guard<std::mutex> lock(mtx_);
        for (auto& pool : poolsMap_)
        {
            for (auto& entry : pool.second.statesMap)
            {
                auto& state = entry.second;
                if (state.events.empty() || !IsAllocEventType(state.events.front()->eventType) ||
                    IsFreeEventType(state.events.back()->eventType) ||
                    state.shadowState == ShadowState::SHADOW_CREATED || state.shadowState == ShadowState::SHADOW_FREED)
                {
                    continue;
                }
                snapshots.push_back({pool.first, entry.first, state});
            }
        }
    }
    for (auto& snapshot : snapshots)
    {
        dumpFunc(&snapshot.state);
        std::lock_guard<std::mutex> lock(mtx_);
        auto pool = poolsMap_.find(snapshot.pool);
        if (pool == poolsMap_.end())
        {
            continue;
        }
        auto current = pool->second.statesMap.find(snapshot.key);
        if (current != pool->second.statesMap.end() && current->second.allocationId == snapshot.state.allocationId)
        {
            current->second.dumpedEventCount =
                std::max(current->second.dumpedEventCount, snapshot.state.dumpedEventCount);
        }
    }
}

void MemoryStateManager::FlushProcExitResiduals()
{
    try
    {
        for (auto& state : GetAllStateKeys())
        {
            std::shared_ptr<EventBase> event = std::make_shared<CleanUpEvent>(EventSubType::PROC_EXIT, state.first,
                                                                              state.second.pid, state.second.addr);
            // 从key回填device，保证DeteleState的key(pid, device, addr)一致
            event->device = state.second.device;
            EventHandler(event);
        }
    }
    catch (const std::exception& e)
    {
        // 析构/退出阶段：各单例析构顺序不确定，Dump/FileCreateManager等可能已销毁，
        // 异常必须在此吞掉，否则逃逸出析构函数 → std::terminate。
        // 一旦出错后续迭代必然同因失败，无需继续。
        fprintf(stderr, "[msmemscope] cleanup aborted: %s\n", e.what());
    }
    catch (...)
    {
        fprintf(stderr, "[msmemscope] cleanup aborted: unknown error\n");
    }
}

MemoryStateManager::~MemoryStateManager()
{
    // PROC_EXIT兜底落盘：正常路径下LeakAnalyzer析构中已显式调用过（状态已删除，此处为空操作）
    FlushProcExitResiduals();
}

}  // namespace MemScope
