// -------------------------------------------------------------------------
// This file is part of the MindStudio project.
// Copyright (c) 2026 Huawei Technologies Co.,Ltd.
//
// MindStudio is licensed under Mulan PSL v2.
// You can use this software according to the terms and conditions of the Mulan PSL v2.
// You may obtain a copy of Mulan PSL v2 at:
//
//          http://license.coscl.org.cn/MulanPSL2
//
// THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
// EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
// MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
// See the Mulan PSL v2 for more details.
// -------------------------------------------------------------------------

#include <gtest/gtest.h>

#define private public
#include "data_handler.h"
#include "dump.h"
#undef private

#include <dirent.h>
#include <unistd.h>

#include <atomic>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <future>
#include <initializer_list>
#include <iterator>
#include <memory>
#include <string>
#include <thread>
#include <unordered_map>
#include <utility>
#include <vector>

#include "bit_field.h"
#include "event_dispatcher.h"
#include "event_trace/trace_manager/event_trace_manager.h"
#include "kernel_hooks/acl_hooks.h"
#include "process.h"
#include "securec.h"

#define private public
#include "inefficient_analyzer.h"
#include "leak_analyzer.h"
#undef private

// 全局符号桩表与 dlsym 空指针开关定义在 test/event_trace/test_kernel_hooks.cpp
extern std::unordered_map<std::string, void *> g_funcMocks;
extern bool g_isDlsymNullptr;

namespace MemScope {
class DumpTest : public ::testing::Test {
protected:
    void SetUp() override
    {
        // 保存全局配置，用例结束后恢复，避免影响其他测试文件
        savedConfig_ = GetConfig();
        // 打开全部用户可控事件并统一输出到测试目录，便于覆盖落盘链路
        Config config = Config{};
        BitField<decltype(config.dumpEventType)> dumpBit;
        dumpBit.setBit(static_cast<size_t>(EventType::ALLOC_EVENT));
        dumpBit.setBit(static_cast<size_t>(EventType::FREE_EVENT));
        dumpBit.setBit(static_cast<size_t>(EventType::LAUNCH_EVENT));
        dumpBit.setBit(static_cast<size_t>(EventType::ACCESS_EVENT));
        config.dumpEventType = dumpBit.getValue();
        config.dataFormat = static_cast<uint8_t>(DataFormat::CSV);
        config.enableCStack = false;
        config.enablePyStack = false;
        strncpy_s(config.outputDir, sizeof(config.outputDir), "./testmsmemscope", sizeof("./testmsmemscope") - 1);
        ConfigManager::Instance().SetConfig(config);
        Utility::FileCreateManager::GetInstance("./testmsmemscope").SetProjectDir("./testmsmemscope");
        dumper = &Dump::GetInstance();
    }

    void TearDown() override
    {
        dumper->handlerMap_.clear();
        dumper->sharedEventLists_.clear();
        Utility::FileCreateManager::GetInstance("./testmsmemscope").SetProjectDir("");
        ConfigManager::Instance().SetConfig(savedConfig_);
        RemoveFilesInDir("./testmsmemscope/device_0/dump");
        rmdir("./testmsmemscope/device_0/dump");
        rmdir("./testmsmemscope/device_0");
        rmdir("./testmsmemscope");
    }

    // 仅删除目录下的普通文件（dump 产物不建子目录）
    static void RemoveFilesInDir(const std::string &dir)
    {
        DIR *handle = opendir(dir.c_str());
        if (handle == nullptr) {
            return;
        }
        struct dirent *entry = nullptr;
        while ((entry = readdir(handle)) != nullptr) {
            std::string name = entry->d_name;
            if (name == "." || name == "..") {
                continue;
            }
            std::string path = dir + "/" + name;
            (void)unlink(path.c_str());
        }
        closedir(handle);
    }

    MemoryState *PrepareLiveState(std::initializer_list<AnalysisType> analyses)
    {
        Config config = GetConfig();
        config.analysisType = 0;
        for (auto analysis : analyses)
        {
            config.analysisType |= 1U << static_cast<size_t>(analysis);
        }
        config.dumpEventType =
            (1U << static_cast<size_t>(EventType::ALLOC_EVENT)) | (1U << static_cast<size_t>(EventType::FREE_EVENT));
        ConfigManager::Instance().SetConfig(config);
        dumper->handlerMap_[0] = MakeDataHandler(config, DataType::MEMORY_EVENT, 0);
        dumper->handlerMap_[0]->Init();
        auto allocation = std::make_shared<MemoryEvent>();
        allocation->eventType = EventBaseType::MALLOC;
        allocation->eventSubType = EventSubType::PTA_CACHING;
        allocation->poolType = PoolType::PTA_CACHING;
        allocation->pid = 10;
        allocation->device = 0;
        allocation->addr = 0x1000;
        allocation->size = 128;
        auto *state = MemoryStateManager::GetInstance().AddEvent(allocation);
        if (state != nullptr)
        {
            state->owner.AddLabel(OwnerLevel::COMPONENT, "verl");
            state->owner.AddLabel(OwnerLevel::PROCESS, "actor");
            state->owner.AddLabel(OwnerLevel::DETAIL_1, "weight");
        }
        return state;
    }

    Dump* dumper;
    Config savedConfig_;
};

// dcmi 接口桩：覆盖 DumpSystemEvent 中 TRACE_START 查询成功分支
extern "C" int MockDcmiInitForDump() { return 0; }
extern "C" int MockDcmiGetCardListForDump(int *cardNum, int *cardList, int maxCardNum)
{
    if (cardNum != nullptr) {
        *cardNum = 1;
    }
    if (cardList != nullptr && maxCardNum > 0) {
        cardList[0] = 0;
    }
    return 0;
}
extern "C" int MockDcmiGetDeviceNumInCardForDump(int cardId, int *deviceNum)
{
    (void)cardId;
    if (deviceNum != nullptr) {
        *deviceNum = 1;
    }
    return 0;
}
extern "C" int MockDcmiGetDeviceLogicIdForDump(int *logicId, int cardId, int deviceId)
{
    (void)cardId;
    (void)deviceId;
    if (logicId != nullptr) {
        *logicId = 0;
    }
    return 0;
}
extern "C" int MockDcmiGetHbmInfoForDump(int cardId, int deviceId, struct dcmi_hbm_info *info)
{
    (void)cardId;
    (void)deviceId;
    if (info != nullptr) {
        info->memory_usage = 100;
        info->memory_size = 1024;
    }
    return 0;
}

// 桩的作用域守卫：符号桩表与 dlsym 空指针开关是全局状态（dcmi_init 又是进程级一次性初始化），
// 用例结束必须逐键还原，否则会污染同一测试二进制内后续用例
class ScopedDcmiFuncMocks
{
public:
    ScopedDcmiFuncMocks() : savedDlsymNullptr_(g_isDlsymNullptr)
    {
        g_isDlsymNullptr = false;
        Install("dcmi_init", reinterpret_cast<void *>(&MockDcmiInitForDump));
        Install("dcmi_get_card_list", reinterpret_cast<void *>(&MockDcmiGetCardListForDump));
        Install("dcmi_get_device_num_in_card", reinterpret_cast<void *>(&MockDcmiGetDeviceNumInCardForDump));
        Install("dcmi_get_device_logic_id", reinterpret_cast<void *>(&MockDcmiGetDeviceLogicIdForDump));
        Install("dcmi_get_device_hbm_info", reinterpret_cast<void *>(&MockDcmiGetHbmInfoForDump));
    }

    ~ScopedDcmiFuncMocks()
    {
        for (size_t i = 0; i < saved_.size(); ++i) {
            if (saved_[i].second) {
                g_funcMocks[saved_[i].first] = savedValues_[i];
            } else {
                g_funcMocks.erase(saved_[i].first);
            }
        }
        g_isDlsymNullptr = savedDlsymNullptr_;
    }

    ScopedDcmiFuncMocks(const ScopedDcmiFuncMocks &) = delete;
    ScopedDcmiFuncMocks &operator=(const ScopedDcmiFuncMocks &) = delete;

private:
    void Install(const std::string &symbol, void *func)
    {
        const auto iter = g_funcMocks.find(symbol);
        saved_.push_back(std::make_pair(symbol, iter != g_funcMocks.end()));
        savedValues_.push_back(iter != g_funcMocks.end() ? iter->second : nullptr);
        g_funcMocks[symbol] = func;
    }

    std::vector<std::pair<std::string, bool>> saved_;
    std::vector<void *> savedValues_;
    bool savedDlsymNullptr_;
};

namespace
{
std::string ReadDumpFile(const std::string& outputDir, int32_t device)
{
    const std::string dumpDir = Utility::FileCreateManager::GetInstance(outputDir).GetProjectDir() + "/device_" +
                                std::to_string(device) + "/" + DUMP_DIR;
    DIR* dir = opendir(dumpDir.c_str());
    if (dir == nullptr)
    {
        return {};
    }
    std::string path;
    while (auto* entry = readdir(dir))
    {
        std::string name = entry->d_name;
        if (name != "." && name != "..")
        {
            path = dumpDir + "/" + name;
            break;
        }
    }
    closedir(dir);
    if (path.empty())
    {
        return {};
    }
    std::ifstream file(path);
    return std::string(std::istreambuf_iterator<char>(file), std::istreambuf_iterator<char>());
}
}  // namespace

TEST_F(DumpTest, GetInstance_Singleton)
{
    // 判断是否返回同一个实例（只会初始化一次）,后续调用直接返回该实例的引用
    Dump* instance1 = &Dump::GetInstance();
    Dump* instance2 = &Dump::GetInstance();
    EXPECT_EQ(instance1, instance2);
}

TEST_F(DumpTest, EventHandle_Interface)
{
    auto memoryEvent = std::make_shared<MemoryEvent>();
    memoryEvent->eventType = EventBaseType::MALLOC;
    memoryEvent->eventSubType = EventSubType::HAL;

    std::shared_ptr<EventBase> eventBase = memoryEvent;
    MemoryState* state = new MemoryState();

    dumper->EventHandle(eventBase, state);
}

TEST_F(DumpTest, DumpMemoryState_only_writes_new_events)
{
    auto mallocEvent = std::make_shared<MemoryEvent>();
    mallocEvent->eventType = EventBaseType::MALLOC;
    mallocEvent->eventSubType = EventSubType::PTA_CACHING;
    mallocEvent->poolType = PoolType::PTA_CACHING;
    mallocEvent->device = 0;
    mallocEvent->size = 512;
    auto state = std::make_unique<MemoryState>(mallocEvent);

    dumper->DumpMemoryState(state.get());
    EXPECT_EQ(state->dumpedEventCount, 1);

    auto freeEvent = std::make_shared<MemoryEvent>();
    freeEvent->eventType = EventBaseType::FREE;
    freeEvent->eventSubType = EventSubType::PTA_CACHING;
    freeEvent->poolType = PoolType::PTA_CACHING;
    freeEvent->device = 0;
    freeEvent->size = 512;
    state->events.push_back(freeEvent);

    dumper->DumpMemoryState(state.get());
    EXPECT_EQ(state->dumpedEventCount, 2);
}

TEST_F(DumpTest, trace_stop_flush_then_free_writes_each_row_once)
{
    char outputDir[] = "/tmp/msmemscope_dump_test_XXXXXX";
    ASSERT_NE(mkdtemp(outputDir), nullptr);

    Config config = GetConfig();
    config.analysisType = 0;
    config.dumpEventType = 0;
    BitField<decltype(config.analysisType)> analysisBits;
    analysisBits.setBit(static_cast<size_t>(AnalysisType::DECOMPOSE_ANALYSIS));
    config.analysisType = analysisBits.getValue();
    BitField<decltype(config.dumpEventType)> eventBits;
    eventBits.setBit(static_cast<size_t>(EventType::ALLOC_EVENT));
    eventBits.setBit(static_cast<size_t>(EventType::FREE_EVENT));
    config.dumpEventType = eventBits.getValue();
    config.enableCStack = false;
    config.enablePyStack = false;
    std::snprintf(config.outputDir, sizeof(config.outputDir), "%s", outputDir);
    ConfigManager::Instance().SetConfig(config);
    // FileCreateManager is process-wide and earlier suites may leave its test
    // project directory pinned. Pin this case to its own temporary directory.
    auto& fileManager = Utility::FileCreateManager::GetInstance(outputDir);
    fileManager.SetProjectDir(outputDir);

    dumper->handlerMap_[0] = MakeDataHandler(config, DataType::MEMORY_EVENT, 0);
    dumper->handlerMap_[0]->Init();

    auto mallocEvent = std::make_shared<MemoryEvent>();
    mallocEvent->id = 1;
    mallocEvent->timestamp = 100;
    mallocEvent->pid = 10;
    mallocEvent->tid = 11;
    mallocEvent->eventType = EventBaseType::MALLOC;
    mallocEvent->eventSubType = EventSubType::PTA_CACHING;
    mallocEvent->poolType = PoolType::PTA_CACHING;
    mallocEvent->device = 0;
    mallocEvent->addr = 0x1000;
    mallocEvent->size = 128;
    MemoryState* state = MemoryStateManager::GetInstance().AddEvent(mallocEvent);
    ASSERT_NE(state, nullptr);
    state->owner.AddLabel(OwnerLevel::COMPONENT, "verl");
    state->owner.AddLabel(OwnerLevel::PROCESS, "actor");
    state->owner.AddLabel(OwnerLevel::DETAIL_1, "weight");

    dumper->FlushLiveStates();

    auto freeEvent = std::make_shared<MemoryEvent>();
    freeEvent->id = 2;
    freeEvent->timestamp = 200;
    freeEvent->pid = 10;
    freeEvent->tid = 11;
    freeEvent->eventType = EventBaseType::FREE;
    freeEvent->eventSubType = EventSubType::PTA_CACHING;
    freeEvent->poolType = PoolType::PTA_CACHING;
    freeEvent->device = 0;
    freeEvent->addr = 0x1000;
    ASSERT_EQ(MemoryStateManager::GetInstance().AddEvent(freeEvent), state);
    dumper->DumpMemoryState(state);
    dumper->handlerMap_[0]->FflushFile();
    dumper->handlerMap_.erase(0);

    const std::string content = ReadDumpFile(outputDir, 0);
    EXPECT_EQ(content.find("MALLOC"), content.rfind("MALLOC"));
    EXPECT_NE(content.find("FREE"), std::string::npos);
    EXPECT_NE(content.find("verl@actor@weight"), std::string::npos);
    MemoryStateManager::GetInstance().DeteleState(PoolType::PTA_CACHING, MemoryStateKey{10, 0, 0x1000});
    fileManager.SetProjectDir("");
}

TEST_F(DumpTest, stop_flush_waits_for_inflight_owner_dispatch)
{
    const std::string outputDir = "./testmsmemscope";
    auto *state = PrepareLiveState({AnalysisType::DECOMPOSE_ANALYSIS});
    ASSERT_NE(state, nullptr);

    std::promise<void> entered;
    std::promise<void> release;
    auto releaseFuture = release.get_future().share();
    // Reserve an unused subscriber slot for an in-flight analyzer callback.
    const auto testSubscriber = static_cast<SubscriberId>(255);
    EventDispatcher::GetInstance().Subscribe(
        testSubscriber, {EventBaseType::MEMORY_OWNER}, EventDispatcher::Priority::High,
        [&](std::shared_ptr<EventBase> &, MemoryState *current)
        {
            entered.set_value();
            releaseFuture.wait();
            current->owner.AddLabel(OwnerLevel::DETAIL_1, "optimizer_state");
        },
        "stop_flush_test");
    auto owner = std::make_shared<MemoryOwnerEvent>();
    owner->pid = 10;
    owner->device = 0;
    owner->addr = 0x1000;
    owner->poolType = PoolType::PTA_CACHING;
    auto dispatch = std::async(std::launch::async, [&] { Process::GetInstance().SendEvent(owner); });
    const auto dispatchStatus = entered.get_future().wait_for(std::chrono::seconds(5));
    if (dispatchStatus != std::future_status::ready)
    {
        release.set_value();
        dispatch.get();
        EventDispatcher::GetInstance().UnSubscribe(testSubscriber);
        FAIL() << "Owner dispatch did not reach analyzer";
    }
    std::promise<void> flushStarted;
    auto flush = std::async(std::launch::async,
                            [&]
                            {
                                flushStarted.set_value();
                                Process::GetInstance().FlushLiveStates();
                            });
    flushStarted.get_future().wait();
    EXPECT_EQ(flush.wait_for(std::chrono::milliseconds(100)), std::future_status::timeout);
    release.set_value();
    dispatch.get();
    flush.get();
    EventDispatcher::GetInstance().UnSubscribe(testSubscriber);

    auto freeEvent = std::make_shared<MemoryEvent>();
    freeEvent->id = 2;
    freeEvent->timestamp = 200;
    freeEvent->pid = 10;
    freeEvent->tid = 11;
    freeEvent->eventType = EventBaseType::FREE;
    freeEvent->eventSubType = EventSubType::PTA_CACHING;
    freeEvent->poolType = PoolType::PTA_CACHING;
    freeEvent->device = 0;
    freeEvent->addr = 0x1000;
    ASSERT_EQ(MemoryStateManager::GetInstance().AddEvent(freeEvent), state);
    dumper->DumpMemoryState(state);
    dumper->handlerMap_[0]->FflushFile();
    dumper->handlerMap_.erase(0);

    const std::string content = ReadDumpFile(outputDir, 0);
    EXPECT_EQ(content.find("MALLOC"), content.rfind("MALLOC"));
    EXPECT_NE(content.find("FREE"), std::string::npos);
    EXPECT_NE(content.find("verl@actor@optimizer_state"), std::string::npos);
    MemoryStateManager::GetInstance().DeteleState(PoolType::PTA_CACHING, MemoryStateKey{10, 0, 0x1000});
}

TEST_F(DumpTest, leaks_decompose_stop_then_exit_keeps_leak_attr)
{
    const std::string outputDir = "./testmsmemscope";
    auto *state = PrepareLiveState({AnalysisType::DECOMPOSE_ANALYSIS, AnalysisType::LEAKS_ANALYSIS});
    ASSERT_NE(state, nullptr);

    Process::GetInstance().FlushLiveStates();
    EXPECT_EQ(state->dumpedEventCount, 1u);
    {
        // The destructor performs exit-only leak detection and PROC_EXIT dump.
        LeakAnalyzer probe;
    }
    dumper->handlerMap_[0]->FflushFile();
    dumper->handlerMap_.erase(0);

    const std::string content = ReadDumpFile(outputDir, 0);
    EXPECT_EQ(content.find("MALLOC"), content.rfind("MALLOC"));
    EXPECT_NE(content.find("MALLOC"), std::string::npos);
    EXPECT_NE(content.find("leak:true"), std::string::npos);
    EXPECT_NE(content.find("FREE"), std::string::npos);
    EXPECT_NE(content.find("verl@actor@weight"), std::string::npos);
    MemoryStateManager::GetInstance().DeteleState(PoolType::PTA_CACHING, MemoryStateKey{10, 0, 0x1000});
}

TEST_F(DumpTest, enable_leaks_after_exported_stop_updates_original_malloc)
{
    const std::string outputDir = "./testmsmemscope";
    auto *state = PrepareLiveState({AnalysisType::DECOMPOSE_ANALYSIS});
    ASSERT_NE(state, nullptr);

    Process::GetInstance().FlushLiveStates();
    EXPECT_EQ(state->dumpedEventCount, 1u);
    ASSERT_TRUE(ConfigManager::Instance().SetConfig(
        std::unordered_map<std::string, std::string>{{"analysis", "leaks,decompose"}}));
    {
        // The destructor performs exit-only leak detection and PROC_EXIT dump.
        LeakAnalyzer probe;
    }
    dumper->handlerMap_[0]->FflushFile();
    dumper->handlerMap_.erase(0);

    const std::string content = ReadDumpFile(outputDir, 0);
    EXPECT_EQ(content.find("MALLOC"), content.rfind("MALLOC"));
    EXPECT_NE(content.find("MALLOC"), std::string::npos);
    EXPECT_NE(content.find("leak:true"), std::string::npos);
    EXPECT_NE(content.find("FREE"), std::string::npos);
    EXPECT_NE(content.find("verl@actor@weight"), std::string::npos);
    MemoryStateManager::GetInstance().DeteleState(PoolType::PTA_CACHING, MemoryStateKey{10, 0, 0x1000});
}

TEST_F(DumpTest, inefficient_decompose_stop_then_free_keeps_late_attr)
{
    const std::string outputDir = "./testmsmemscope";
    auto *state = PrepareLiveState({AnalysisType::DECOMPOSE_ANALYSIS, AnalysisType::INEFFICIENCY_ANALYSIS});
    ASSERT_NE(state, nullptr);

    Process::GetInstance().FlushLiveStates();
    EXPECT_EQ(state->dumpedEventCount, 1u);

    auto freeEvent = std::make_shared<MemoryEvent>();
    freeEvent->id = 2;
    freeEvent->timestamp = 200;
    freeEvent->pid = 10;
    freeEvent->tid = 11;
    freeEvent->eventType = EventBaseType::FREE;
    freeEvent->eventSubType = EventSubType::PTA_CACHING;
    freeEvent->poolType = PoolType::PTA_CACHING;
    freeEvent->device = 0;
    freeEvent->addr = 0x1000;
    ASSERT_EQ(MemoryStateManager::GetInstance().AddEvent(freeEvent), state);
    auto access = std::make_shared<MemoryEvent>();
    access->eventType = EventBaseType::ACCESS;
    state->events.insert(state->events.end() - 1, access);
    state->apiId = {1, 2, 5};
    InefficientAnalyzer::PidState pidState;
    pidState.apiId.store(5);
    pidState.mallocApiTmpId = 4;
    InefficientAnalyzer::GetInstance().LateDeallocation(freeEvent, state, pidState);
    dumper->DumpMemoryState(state);
    dumper->handlerMap_[0]->FflushFile();
    dumper->handlerMap_.erase(0);

    const std::string content = ReadDumpFile(outputDir, 0);
    EXPECT_EQ(content.find("MALLOC"), content.rfind("MALLOC"));
    EXPECT_NE(content.find("MALLOC"), std::string::npos);
    EXPECT_NE(content.find("inefficient_type:late_deallocation"), std::string::npos);
    EXPECT_NE(content.find("FREE"), std::string::npos);
    EXPECT_NE(content.find("verl@actor@weight"), std::string::npos);
    MemoryStateManager::GetInstance().DeteleState(PoolType::PTA_CACHING, MemoryStateKey{10, 0, 0x1000});
}

TEST_F(DumpTest, enable_inefficient_after_exported_stop_updates_original_malloc)
{
    const std::string outputDir = "./testmsmemscope";
    auto *state = PrepareLiveState({AnalysisType::DECOMPOSE_ANALYSIS});
    ASSERT_NE(state, nullptr);

    Process::GetInstance().FlushLiveStates();
    EXPECT_EQ(state->dumpedEventCount, 1u);
    ASSERT_TRUE(ConfigManager::Instance().SetConfig(
        std::unordered_map<std::string, std::string>{{"analysis", "inefficient,decompose"}}));

    auto freeEvent = std::make_shared<MemoryEvent>();
    freeEvent->id = 2;
    freeEvent->timestamp = 200;
    freeEvent->pid = 10;
    freeEvent->tid = 11;
    freeEvent->eventType = EventBaseType::FREE;
    freeEvent->eventSubType = EventSubType::PTA_CACHING;
    freeEvent->poolType = PoolType::PTA_CACHING;
    freeEvent->device = 0;
    freeEvent->addr = 0x1000;
    ASSERT_EQ(MemoryStateManager::GetInstance().AddEvent(freeEvent), state);
    auto access = std::make_shared<MemoryEvent>();
    access->eventType = EventBaseType::ACCESS;
    state->events.insert(state->events.end() - 1, access);
    state->apiId = {1, 2, 5};
    InefficientAnalyzer::PidState pidState;
    pidState.apiId.store(5);
    pidState.mallocApiTmpId = 4;
    InefficientAnalyzer::GetInstance().LateDeallocation(freeEvent, state, pidState);
    dumper->DumpMemoryState(state);
    dumper->handlerMap_[0]->FflushFile();
    dumper->handlerMap_.erase(0);

    const std::string content = ReadDumpFile(outputDir, 0);
    EXPECT_EQ(content.find("MALLOC"), content.rfind("MALLOC"));
    EXPECT_NE(content.find("MALLOC"), std::string::npos);
    EXPECT_NE(content.find("inefficient_type:late_deallocation"), std::string::npos);
    EXPECT_NE(content.find("FREE"), std::string::npos);
    EXPECT_NE(content.find("verl@actor@weight"), std::string::npos);
    MemoryStateManager::GetInstance().DeteleState(PoolType::PTA_CACHING, MemoryStateKey{10, 0, 0x1000});
}

TEST_F(DumpTest, concurrent_dispatch_and_stop_flush_write_each_allocation_once)
{
    Config config = GetConfig();
    config.analysisType = 1U << static_cast<size_t>(AnalysisType::DECOMPOSE_ANALYSIS);
    ConfigManager::Instance().SetConfig(config);
    const std::string outputDir = "./testmsmemscope";
    dumper->handlerMap_[0] = MakeDataHandler(config, DataType::MEMORY_EVENT, 0);
    dumper->handlerMap_[0]->Init();
    std::atomic<bool> done{false};
    constexpr size_t allocations = 256;
    auto dispatch = std::async(std::launch::async,
                               [&]
                               {
                                   for (size_t i = 0; i < allocations; ++i)
                                   {
                                       auto allocation = std::make_shared<MemoryEvent>();
                                       allocation->eventType = EventBaseType::MALLOC;
                                       allocation->eventSubType = EventSubType::PTA_CACHING;
                                       allocation->poolType = PoolType::PTA_CACHING;
                                       allocation->pid = 12;
                                       allocation->device = 0;
                                       allocation->addr = 0x100000 + i * 128;
                                       allocation->size = 128;
                                       Process::GetInstance().SendEvent(allocation);
                                       auto access = std::make_shared<MemoryEvent>(*allocation);
                                       access->eventType = EventBaseType::ACCESS;
                                       Process::GetInstance().SendEvent(access);
                                       auto free = std::make_shared<MemoryEvent>(*allocation);
                                       free->eventType = EventBaseType::FREE;
                                       Process::GetInstance().SendEvent(free);
                                   }
                                   done.store(true);
                               });
    auto stop = std::async(std::launch::async,
                           [&]
                           {
                               do
                               {
                                   Process::GetInstance().FlushLiveStates();
                                   Process::GetInstance().FlushEventFiles();
                                   std::this_thread::yield();
                               } while (!done.load());
                           });
    dispatch.get();
    stop.get();
    Process::GetInstance().FlushEventFiles();
    dumper->handlerMap_.clear();
    const std::string content = ReadDumpFile(outputDir, 0);
    auto countRows = [&](const std::string &type)
    {
        size_t count = 0;
        for (size_t offset = 0; (offset = content.find(type, offset)) != std::string::npos; offset += type.size())
        {
            ++count;
        }
        return count;
    };
    EXPECT_EQ(countRows("MALLOC"), allocations);
    EXPECT_EQ(countRows("FREE"), allocations);
}

TEST_F(DumpTest, start_promotion_waits_for_inflight_dispatch)
{
    ASSERT_NE(PrepareLiveState({AnalysisType::DECOMPOSE_ANALYSIS}), nullptr);
    auto allocation = std::make_shared<MemoryEvent>();
    allocation->eventType = EventBaseType::MALLOC;
    allocation->poolType = PoolType::PTA_CACHING;
    allocation->eventSubType = EventSubType::PTA_CACHING;
    allocation->pid = 10;
    allocation->device = 0;
    allocation->addr = 0x2000;
    allocation->size = 128;
    auto *historical = MemoryStateManager::GetInstance().AddEvent(allocation);
    ASSERT_NE(historical, nullptr);
    auto free = std::make_shared<MemoryEvent>(*allocation);
    free->eventType = EventBaseType::FREE;
    free->isShadowEvent = true;
    MemoryStateManager::GetInstance().AddEvent(free);
    historical->shadowState = ShadowState::SHADOW_FREED;
    std::promise<void> entered;
    std::promise<void> release;
    auto releaseFuture = release.get_future().share();
    const auto testSubscriber = static_cast<SubscriberId>(255);
    EventDispatcher::GetInstance().Subscribe(
        testSubscriber, {EventBaseType::MEMORY_OWNER}, EventDispatcher::Priority::High,
        [&](std::shared_ptr<EventBase> &, MemoryState *)
        {
            entered.set_value();
            releaseFuture.wait();
        },
        "start_promotion_test");
    auto owner = std::make_shared<MemoryOwnerEvent>();
    owner->pid = 10;
    owner->device = 0;
    owner->addr = 0x1000;
    auto dispatch = std::async(std::launch::async, [&] { Process::GetInstance().SendEvent(owner); });
    auto enteredFuture = entered.get_future();
    const auto status = enteredFuture.wait_for(std::chrono::seconds(5));
    if (status != std::future_status::ready)
    {
        release.set_value();
        dispatch.get();
        EventDispatcher::GetInstance().UnSubscribe(testSubscriber);
        FAIL() << "Dispatch did not reach analyzer";
    }
    std::promise<void> started;
    auto promote = std::async(std::launch::async,
                              [&]
                              {
                                  started.set_value();
                                  EventTraceManager::Instance().PromoteHistoricalStates();
                              });
    started.get_future().wait();
    EXPECT_EQ(promote.wait_for(std::chrono::milliseconds(100)), std::future_status::timeout);
    release.set_value();
    dispatch.get();
    promote.get();
    EventDispatcher::GetInstance().UnSubscribe(testSubscriber);
    EXPECT_EQ(MemoryStateManager::GetInstance().GetState(allocation), nullptr);
    MemoryStateManager::GetInstance().DeteleState(PoolType::PTA_CACHING, MemoryStateKey{10, 0, 0x1000});
}

TEST_F(DumpTest, ShouldFlushLiveStates_for_all_decompose_combinations)
{
    Config config{};
    config.analysisType = 0;
    EXPECT_FALSE(dumper->ShouldFlushLiveStates(config));

    BitField<decltype(config.analysisType)> analysisBit;
    analysisBit.setBit(static_cast<size_t>(AnalysisType::LEAKS_ANALYSIS));
    config.analysisType = analysisBit.getValue();
    EXPECT_FALSE(dumper->ShouldFlushLiveStates(config));

    analysisBit.setBit(static_cast<size_t>(AnalysisType::DECOMPOSE_ANALYSIS));
    config.analysisType = analysisBit.getValue();
    EXPECT_TRUE(dumper->ShouldFlushLiveStates(config));

    config.analysisType = 1U << static_cast<size_t>(AnalysisType::DECOMPOSE_ANALYSIS);
    EXPECT_TRUE(dumper->ShouldFlushLiveStates(config));
    config.analysisType |= 1U << static_cast<size_t>(AnalysisType::INEFFICIENCY_ANALYSIS);
    EXPECT_TRUE(dumper->ShouldFlushLiveStates(config));
}

TEST_F(DumpTest, WritePublicEventToFile_Interface)
{
    auto memoryEvent = std::make_shared<MemoryEvent>();
    memoryEvent->eventType = EventBaseType::MALLOC;
    memoryEvent->eventSubType = EventSubType::HAL;

    std::shared_ptr<EventBase> eventBase = memoryEvent;
    MemoryState* state = new MemoryState();

    // 测试接口
    dumper->EventHandle(eventBase, state);
    dumper->WritePublicEventToFile();
}

TEST_F(DumpTest, FflushEventToFile_Interface)
{
    auto memoryEvent = std::make_shared<MemoryEvent>();
    memoryEvent->eventType = EventBaseType::MALLOC;
    memoryEvent->eventSubType = EventSubType::HAL;

    std::shared_ptr<EventBase> eventBase = memoryEvent;
    MemoryState* state = new MemoryState();

    // 测试接口
    dumper->EventHandle(eventBase, state);
    dumper->FflushEventToFile();
}

// ==================== RFC: Precise Event Filtering Tests ====================

TEST_F(DumpTest, ShouldDumpEvent_only_launch_enabled)
{
    // 通过全局配置设置 dumpEventType = LAUNCH_EVENT (bit 2)
    Config config = Config{};
    BitField<decltype(config.dumpEventType)> dumpBit;
    dumpBit.setBit(static_cast<size_t>(EventType::LAUNCH_EVENT));
    config.dumpEventType = dumpBit.getValue();
    ConfigManager::Instance().SetConfig(config);
    const Config& globalConfig = GetConfig();

    // MALLOC / FREE 不应落盘
    EXPECT_FALSE(dumper->ShouldDumpEvent(EventBaseType::MALLOC, globalConfig));
    EXPECT_FALSE(dumper->ShouldDumpEvent(EventBaseType::FREE, globalConfig));
    EXPECT_FALSE(dumper->ShouldDumpEvent(EventBaseType::ACCESS, globalConfig));

    // OP_LAUNCH / KERNEL_LAUNCH 应落盘（映射到 LAUNCH_EVENT）
    EXPECT_TRUE(dumper->ShouldDumpEvent(EventBaseType::OP_LAUNCH, globalConfig));
    EXPECT_TRUE(dumper->ShouldDumpEvent(EventBaseType::KERNEL_LAUNCH, globalConfig));

    // 不可控事件始终落盘
    EXPECT_TRUE(dumper->ShouldDumpEvent(EventBaseType::MSTX, globalConfig));
    EXPECT_TRUE(dumper->ShouldDumpEvent(EventBaseType::SYSTEM, globalConfig));
    EXPECT_TRUE(dumper->ShouldDumpEvent(EventBaseType::SNAPSHOT, globalConfig));
    EXPECT_TRUE(dumper->ShouldDumpEvent(EventBaseType::CLEAN_UP, globalConfig));
    EXPECT_TRUE(dumper->ShouldDumpEvent(EventBaseType::MEMORY_OWNER, globalConfig));
}

TEST_F(DumpTest, ShouldDumpEvent_all_disabled)
{
    // 通过全局配置设置 dumpEventType = 0，不落盘任何用户可控事件
    Config config = Config{};
    config.dumpEventType = 0;
    ConfigManager::Instance().SetConfig(config);
    const Config& globalConfig = GetConfig();

    EXPECT_FALSE(dumper->ShouldDumpEvent(EventBaseType::MALLOC, globalConfig));
    EXPECT_FALSE(dumper->ShouldDumpEvent(EventBaseType::FREE, globalConfig));
    EXPECT_FALSE(dumper->ShouldDumpEvent(EventBaseType::OP_LAUNCH, globalConfig));
    EXPECT_FALSE(dumper->ShouldDumpEvent(EventBaseType::KERNEL_LAUNCH, globalConfig));
    EXPECT_FALSE(dumper->ShouldDumpEvent(EventBaseType::ACCESS, globalConfig));

    // 不可控事件仍然落盘
    EXPECT_TRUE(dumper->ShouldDumpEvent(EventBaseType::MSTX, globalConfig));
    EXPECT_TRUE(dumper->ShouldDumpEvent(EventBaseType::SYSTEM, globalConfig));
}

TEST_F(DumpTest, ShouldDumpEvent_all_enabled)
{
    // 通过全局配置设置 dumpEventType = 所有用户可控事件
    Config config = Config{};
    BitField<decltype(config.dumpEventType)> dumpBit;
    dumpBit.setBit(static_cast<size_t>(EventType::ALLOC_EVENT));
    dumpBit.setBit(static_cast<size_t>(EventType::FREE_EVENT));
    dumpBit.setBit(static_cast<size_t>(EventType::LAUNCH_EVENT));
    dumpBit.setBit(static_cast<size_t>(EventType::ACCESS_EVENT));
    config.dumpEventType = dumpBit.getValue();
    ConfigManager::Instance().SetConfig(config);
    const Config& globalConfig = GetConfig();

    EXPECT_TRUE(dumper->ShouldDumpEvent(EventBaseType::MALLOC, globalConfig));
    EXPECT_TRUE(dumper->ShouldDumpEvent(EventBaseType::FREE, globalConfig));
    EXPECT_TRUE(dumper->ShouldDumpEvent(EventBaseType::OP_LAUNCH, globalConfig));
    EXPECT_TRUE(dumper->ShouldDumpEvent(EventBaseType::KERNEL_LAUNCH, globalConfig));
    EXPECT_TRUE(dumper->ShouldDumpEvent(EventBaseType::ACCESS, globalConfig));
    EXPECT_TRUE(dumper->ShouldDumpEvent(EventBaseType::MSTX, globalConfig));
}

TEST_F(DumpTest, DumpMemoryEvent_leak_attr)
{
    // dumpEventType=0：WriteToFile在ShouldDumpEvent处提前返回，仅验证attr组装不产生文件
    Config config = Config{};
    config.dumpEventType = 0;
    ConfigManager::Instance().SetConfig(config);

    auto memoryEvent = std::make_shared<MemoryEvent>();
    memoryEvent->eventType = EventBaseType::MALLOC;
    memoryEvent->eventSubType = EventSubType::PTA_CACHING;
    memoryEvent->poolType = PoolType::PTA_CACHING;
    memoryEvent->addr = 0x3039;
    memoryEvent->device = 0;
    memoryEvent->id = 1;
    memoryEvent->timestamp = 1000;
    memoryEvent->size = 10;

    // 未打标块：attr不含leak键
    auto stateNormal = std::make_shared<MemoryState>();
    dumper->DumpMemoryEvent(memoryEvent, stateNormal.get());
    EXPECT_EQ(memoryEvent->attr.find("leak:true"), std::string::npos);
    EXPECT_NE(memoryEvent->attr.find("allocation_id:"), std::string::npos);

    // 疑似泄漏块（LeakAnalyzer判定①/②后置位）：MALLOC事件attr追加leak:true
    auto stateLeak = std::make_shared<MemoryState>();
    stateLeak->isLeak = true;
    dumper->DumpMemoryEvent(memoryEvent, stateLeak.get());
    EXPECT_NE(memoryEvent->attr.find("leak:true"), std::string::npos);
}

// ==================== 事件属性组装 / 快照 / OOM / 落盘链路补充 ====================

// HAL 池：输出 used/process_used/device_used；MALLOC 且 inefficientType 非空时输出分级低效标签
TEST_F(DumpTest, DumpMemoryEvent_hal_stats_and_inefficient)
{
    auto event = std::make_shared<MemoryEvent>();
    event->eventType = EventBaseType::MALLOC;
    event->eventSubType = EventSubType::HAL;
    event->poolType = PoolType::HAL;
    event->device = GD_INVALID_NUM;
    event->size = 128;
    event->used = 10;
    event->processUsed = 20;
    event->deviceUsed = 30;
    MemoryState state;
    state.inefficientType = "fragment";

    dumper->DumpMemoryEvent(event, &state);

    EXPECT_NE(event->attr.find("used:10"), std::string::npos);
    EXPECT_NE(event->attr.find("process_used:20"), std::string::npos);
    EXPECT_NE(event->attr.find("device_used:30"), std::string::npos);
    EXPECT_NE(event->attr.find("inefficient_type:fragment"), std::string::npos);
    EXPECT_EQ(dumper->sharedEventLists_.size(), 1u);
}

// HOST 锁页内存：输出 pinned:true 与 used/process_used，不输出 device_used
TEST_F(DumpTest, DumpMemoryEvent_host_pinned_stats)
{
    auto event = std::make_shared<MemoryEvent>();
    event->eventType = EventBaseType::MALLOC;
    event->poolType = PoolType::HOST;
    event->isPinned = true;
    event->device = GD_INVALID_NUM;
    event->used = 5;
    event->processUsed = 6;
    event->deviceUsed = 7;
    MemoryState state;

    dumper->DumpMemoryEvent(event, &state);

    EXPECT_NE(event->attr.find("pinned:true"), std::string::npos);
    EXPECT_NE(event->attr.find("used:5"), std::string::npos);
    EXPECT_NE(event->attr.find("process_used:6"), std::string::npos);
    EXPECT_EQ(event->attr.find("device_used"), std::string::npos);
}

// 内存池事件：输出 used/total 以及进程/整卡用量
TEST_F(DumpTest, DumpMemoryEvent_pool_stats)
{
    auto event = std::make_shared<MemoryEvent>();
    event->eventType = EventBaseType::MALLOC;
    event->poolType = PoolType::PTA_CACHING;
    event->device = GD_INVALID_NUM;
    event->used = 11;
    event->total = 22;
    event->processUsed = 33;
    event->deviceUsed = 44;
    MemoryState state;

    dumper->DumpMemoryEvent(event, &state);

    EXPECT_NE(event->attr.find("used:11"), std::string::npos);
    EXPECT_NE(event->attr.find("total:22"), std::string::npos);
    EXPECT_NE(event->attr.find("process_used:33"), std::string::npos);
    EXPECT_NE(event->attr.find("device_used:44"), std::string::npos);
}

// 影子事件：保留 pinned:true 并输出 shadow:true，不输出统计键
TEST_F(DumpTest, DumpMemoryEvent_shadow_pinned_attr)
{
    auto event = std::make_shared<MemoryEvent>();
    event->eventType = EventBaseType::FREE;
    event->poolType = PoolType::HOST;
    event->isPinned = true;
    event->isShadowEvent = true;
    event->device = GD_INVALID_NUM;
    MemoryState state;

    dumper->DumpMemoryEvent(event, &state);

    EXPECT_NE(event->attr.find("pinned:true"), std::string::npos);
    EXPECT_NE(event->attr.find("shadow:true"), std::string::npos);
    EXPECT_EQ(event->attr.find("used:"), std::string::npos);
}

// EventHandle：SNAPSHOT 与 OOM_DETAIL 两种派生事件的分发及属性组装
TEST_F(DumpTest, EventHandle_snapshot_and_oom_dispatch)
{
    auto snapshot = std::make_shared<SnapshotEvent>();
    snapshot->eventType = EventBaseType::SNAPSHOT;
    snapshot->device = GD_INVALID_NUM;
    // 取二进制可精确表示的比例：512/1024=50%，128/256=50%
    snapshot->memory_reserved = 256;
    snapshot->max_memory_reserved = 300;
    snapshot->memory_allocated = 128;
    snapshot->max_memory_allocated = 150;
    snapshot->total_memory = 1024;
    snapshot->free_memory = 512;
    std::shared_ptr<EventBase> snapshotBase = snapshot;
    dumper->EventHandle(snapshotBase, nullptr);

    EXPECT_NE(snapshot->attr.find("reserved:256"), std::string::npos);
    EXPECT_NE(snapshot->attr.find("max_reserved:300"), std::string::npos);
    EXPECT_NE(snapshot->attr.find("allocated:128"), std::string::npos);
    EXPECT_NE(snapshot->attr.find("max_allocated:150"), std::string::npos);
    EXPECT_NE(snapshot->attr.find("device_rate:50"), std::string::npos);
    EXPECT_NE(snapshot->attr.find("reserved_rate:50"), std::string::npos);

    auto trigger = std::make_shared<OOMTriggerEvent>();
    // EventHandle 依据 eventType 分发、依据 eventSubType 选择 OOM 触发器/记录分支
    trigger->eventType = EventBaseType::OOM_DETAIL;
    trigger->eventSubType = EventSubType::OOM_TRIGGER;
    trigger->funcName = "alloc";
    trigger->requestSize = 128;
    trigger->flag = 1;
    trigger->device = GD_INVALID_NUM;
    std::shared_ptr<EventBase> triggerBase = trigger;
    dumper->EventHandle(triggerBase, nullptr);

    EXPECT_NE(trigger->attr.find("func:alloc"), std::string::npos);
    EXPECT_NE(trigger->attr.find("req_size:128"), std::string::npos);
    EXPECT_NE(trigger->attr.find("flag:1"), std::string::npos);

    auto record = std::make_shared<OOMMemRecordEvent>();
    record->eventType = EventBaseType::OOM_DETAIL;
    record->eventSubType = EventSubType::OOM_RECENT_ALLOC;
    record->poolType = PoolType::PTA_CACHING;
    record->addr = 0x10;
    record->memSize = 64;
    record->allocTimestamp = 123;
    record->device = GD_INVALID_NUM;
    std::shared_ptr<EventBase> recordBase = record;
    dumper->EventHandle(recordBase, nullptr);

    EXPECT_NE(record->attr.find("pool:PTA"), std::string::npos);
    EXPECT_NE(record->attr.find("size:64"), std::string::npos);
    EXPECT_NE(record->attr.find("timestamp:123"), std::string::npos);
}

// WriteToFile：CSV 处理器首次创建并写入，公共事件回写与 Fflush 覆盖多处理器遍历
TEST_F(DumpTest, WriteToFile_csv_handler_public_events_and_fflush)
{
    auto event = std::make_shared<MemoryEvent>();
    event->eventType = EventBaseType::MALLOC;
    event->poolType = PoolType::PTA_CACHING;
    event->device = 0;
    MemoryState state;
    dumper->DumpMemoryEvent(event, &state);

    ASSERT_EQ(dumper->handlerMap_.count(0), 1u);
    EXPECT_NE(dynamic_cast<CsvHandler *>(dumper->handlerMap_[0].get()), nullptr);

    // GD_INVALID_NUM 事件进入公共事件列表，WritePublicEventToFile 回写到已有处理器
    auto sharedEvent = std::make_shared<MemoryEvent>();
    sharedEvent->eventType = EventBaseType::MALLOC;
    sharedEvent->device = GD_INVALID_NUM;
    dumper->DumpMemoryEvent(sharedEvent, &state);
    ASSERT_EQ(dumper->sharedEventLists_.size(), 1u);

    dumper->WritePublicEventToFile();
    EXPECT_TRUE(dumper->sharedEventLists_.empty());

    dumper->FflushEventToFile();
}

// WriteToFile：DB 格式下取设备级锁并写入成功（可查询到 1 条记录）
TEST_F(DumpTest, WriteToFile_db_handler_with_lock)
{
    Config config = GetConfig();
    config.dataFormat = static_cast<uint8_t>(DataFormat::DB);
    ConfigManager::Instance().SetConfig(config);

    auto event = std::make_shared<MemoryEvent>();
    event->eventType = EventBaseType::MALLOC;
    event->poolType = PoolType::PTA_CACHING;
    event->device = 0;
    event->size = 64;
    MemoryState state;
    dumper->DumpMemoryEvent(event, &state);

    ASSERT_EQ(dumper->handlerMap_.count(0), 1u);
    auto *dbHandler = dynamic_cast<DbHandler *>(dumper->handlerMap_[0].get());
    ASSERT_NE(dbHandler, nullptr);
    ASSERT_NE(dbHandler->dataFileDb_, nullptr);

    sqlite3_stmt *stmt = nullptr;
    ASSERT_EQ(sqlite3_prepare_v2(dbHandler->dataFileDb_, "SELECT COUNT(*) FROM memscope_dump;", -1, &stmt, nullptr),
              SQLITE_OK);
    ASSERT_EQ(sqlite3_step(stmt), SQLITE_ROW);
    EXPECT_EQ(sqlite3_column_int(stmt, 0), 1);
    sqlite3_finalize(stmt);
}

// DumpSystemEvent：dcmi 可用时 TRACE_START 事件写入 free/total 属性
// 通过全局符号桩表注入 dcmi 接口；环境不允许 dcmi 初始化时跳过
TEST_F(DumpTest, DumpSystemEvent_trace_start_with_dcmi)
{
    ScopedDcmiFuncMocks mocks;

    auto event = std::make_shared<SystemEvent>();
    event->eventType = EventBaseType::SYSTEM;
    event->eventSubType = EventSubType::TRACE_START;
    event->device = GD_INVALID_NUM;
    dumper->DumpSystemEvent(event);

    if (event->attr.empty()) {
        GTEST_SKIP() << "dcmi init unavailable in current environment";
    }
    // 桩值 used=100MB、total=1024MB：free=(1024-100)*1024*1024，total=1024*1024*1024
    EXPECT_EQ(event->attr, "\"{free:968884224,total:1073741824}\"");
}

TEST_F(DumpTest, repeated_stop_refreshes_live_owner_before_free)
{
    auto *state = PrepareLiveState({AnalysisType::DECOMPOSE_ANALYSIS});
    ASSERT_NE(state, nullptr);
    Process::GetInstance().FlushLiveStates();
    Process::GetInstance().FlushEventFiles();
    for (const auto &label : {"actor_new", "actor_short", "actor_final"})
    {
        state->owner.AddLabel(OwnerLevel::PROCESS, label);
        Process::GetInstance().FlushLiveStates();
        Process::GetInstance().FlushEventFiles();
        const auto output = ReadDumpFile("./testmsmemscope", 0);
        EXPECT_NE(output.find(label), std::string::npos);
        EXPECT_EQ(output.find("MALLOC"), output.rfind("MALLOC"));
        EXPECT_EQ(state->dumpedEventCount, 1u);
    }
    MemoryStateManager::GetInstance().DeteleState(PoolType::PTA_CACHING, MemoryStateKey{10, 0, 0x1000});
}

TEST_F(DumpTest, failed_stop_write_keeps_cursor_retryable)
{
    auto *state = PrepareLiveState({AnalysisType::DECOMPOSE_ANALYSIS});
    ASSERT_NE(state, nullptr);
    auto *csv = static_cast<CsvHandler *>(dumper->handlerMap_[0].get());
    FILE *original = csv->file_;
    csv->file_ = nullptr;
    Process::GetInstance().FlushLiveStates();
    EXPECT_EQ(state->dumpedEventCount, 0u);
    csv->file_ = original;
    Process::GetInstance().FlushLiveStates();
    EXPECT_EQ(state->dumpedEventCount, 1u);
    auto free = std::make_shared<MemoryEvent>(*state->events.front());
    free->eventType = EventBaseType::FREE;
    Process::GetInstance().SendEvent(free);
    Process::GetInstance().FlushEventFiles();
    const auto output = ReadDumpFile("./testmsmemscope", 0);
    EXPECT_NE(output.find("MALLOC"), std::string::npos);
    EXPECT_NE(output.find("FREE"), std::string::npos);
    EXPECT_EQ(output.find("MALLOC"), output.rfind("MALLOC"));
}

class FailAccessOnceHandler : public DataHandler
{
   public:
    explicit FailAccessOnceHandler(std::unique_ptr<DataHandler> inner)
        : DataHandler(GetConfig()), inner_(std::move(inner))
    {
    }
    bool Init() override { return inner_->Init(); }
    bool Write(const std::shared_ptr<DataBase> &event) override { return inner_->Write(event); }
    void FflushFile() override { inner_->FflushFile(); }
    bool UpdateAllocation(const std::shared_ptr<MemoryEvent> &event, bool finalized = true) override
    {
        return inner_->UpdateAllocation(event, finalized);
    }
    bool WriteLiveEvent(const std::shared_ptr<MemoryEvent> &event) override
    {
        if (event->eventType == EventBaseType::ACCESS && fail_)
        {
            fail_ = false;
            return false;
        }
        return inner_->WriteLiveEvent(event);
    }

   private:
    std::unique_ptr<DataHandler> inner_;
    bool fail_ = true;
};

TEST_F(DumpTest, partial_stop_retry_preserves_successful_prefix_and_access_payload)
{
    auto *state = PrepareLiveState({AnalysisType::DECOMPOSE_ANALYSIS});
    ASSERT_NE(state, nullptr);
    auto access = std::make_shared<MemoryEvent>(*state->events.front());
    access->eventType = EventBaseType::ACCESS;
    access->attr = "payload:retry_marker";
    MemoryStateManager::GetInstance().AddEvent(access);
    Config config = GetConfig();
    config.dumpEventType |= 1U << static_cast<size_t>(EventType::ACCESS_EVENT);
    ConfigManager::Instance().SetConfig(config);
    dumper->handlerMap_[0].reset(new FailAccessOnceHandler(std::move(dumper->handlerMap_[0])));
    Process::GetInstance().FlushLiveStates();
    EXPECT_EQ(state->dumpedEventCount, 1u);
    EXPECT_EQ(access->attr, "payload:retry_marker");
    Process::GetInstance().FlushLiveStates();
    EXPECT_EQ(state->dumpedEventCount, 2u);
    Process::GetInstance().FlushEventFiles();
    const auto output = ReadDumpFile("./testmsmemscope", 0);
    EXPECT_NE(output.find("retry_marker"), std::string::npos);
    EXPECT_EQ(output.find("retry_marker"), output.rfind("retry_marker"));
    EXPECT_EQ(output.find("MALLOC"), output.rfind("MALLOC"));
    MemoryStateManager::GetInstance().DeteleState(PoolType::PTA_CACHING, MemoryStateKey{10, 0, 0x1000});
}

TEST_F(DumpTest, combined_analysis_refreshes_live_leak_annotation_at_stop)
{
    auto *state = PrepareLiveState({AnalysisType::DECOMPOSE_ANALYSIS, AnalysisType::LEAKS_ANALYSIS});
    ASSERT_NE(state, nullptr);
    Process::GetInstance().FlushLiveStates();
    EXPECT_EQ(state->dumpedEventCount, 1u);
    ASSERT_TRUE(MemoryStateManager::GetInstance().MarkLeak(PoolType::PTA_CACHING, MemoryStateKey{10, 0, 0x1000}));
    Process::GetInstance().FlushLiveStates();
    Process::GetInstance().FlushEventFiles();
    const auto output = ReadDumpFile("./testmsmemscope", 0);
    EXPECT_NE(output.find("leak:true"), std::string::npos);
    EXPECT_EQ(output.find("MALLOC"), output.rfind("MALLOC"));
    MemoryStateManager::GetInstance().DeteleState(PoolType::PTA_CACHING, MemoryStateKey{10, 0, 0x1000});
}

TEST_F(DumpTest, failed_stop_restart_free_and_address_reuse_retries_both_generations)
{
    auto *state = PrepareLiveState({AnalysisType::DECOMPOSE_ANALYSIS});
    ASSERT_NE(state, nullptr);
    auto originalAlloc = state->events.front();
    auto *csv = static_cast<CsvHandler *>(dumper->handlerMap_[0].get());
    FILE *originalFile = csv->file_;
    csv->file_ = nullptr;
    Process::GetInstance().FlushLiveStates();
    auto free = std::make_shared<MemoryEvent>(*originalAlloc);
    free->eventType = EventBaseType::FREE;
    Process::GetInstance().SendEvent(free);
    auto next = std::make_shared<MemoryEvent>(*originalAlloc);
    next->size = 256;
    Process::GetInstance().SendEvent(next);
    auto nextFree = std::make_shared<MemoryEvent>(*next);
    nextFree->eventType = EventBaseType::FREE;
    Process::GetInstance().SendEvent(nextFree);
    EXPECT_EQ(dumper->pendingFinalStates_.size(), 2u);
    csv->file_ = originalFile;
    Process::GetInstance().FlushEventFiles();
    EXPECT_TRUE(dumper->pendingFinalStates_.empty());
    const auto output = ReadDumpFile("./testmsmemscope", 0);
    size_t mallocs = 0, frees = 0;
    for (size_t i = 0; (i = output.find("MALLOC", i)) != std::string::npos; i += 6) ++mallocs;
    for (size_t i = 0; (i = output.find("FREE", i)) != std::string::npos; i += 4) ++frees;
    EXPECT_EQ(mallocs, 2u);
    EXPECT_EQ(frees, 2u);
}

}  // namespace MemScope
