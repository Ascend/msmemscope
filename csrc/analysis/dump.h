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

#ifndef DUMP_H
#define DUMP_H

#include <mutex>
#include <unordered_map>
#include <unordered_set>

#include "analyzer_base.h"
#include "config_info.h"
#include "data_handler.h"
#include "file_write_manager.h"

namespace MemScope
{

class Dump : public AnalyzerBase
{
   public:
    static Dump& GetInstance();
    void EventHandle(std::shared_ptr<EventBase>& event, MemoryState* state) override;
    const char* GetName() const override;  // "dump"(控制通道display analyzer)
    void WritePublicEventToFile();
    void FflushEventToFile();

   private:
    friend class Process;
    void DumpHistoricalState(MemoryState* state);  // 落盘完整MemoryState（用于影子FREE转正）
    void FlushLiveStates();
    void FinalizeState(MemoryState* state);
    void RetryFinalStates();
    std::unordered_map<uint64_t, MemoryState> pendingFinalStates_;
    explicit Dump();
    ~Dump() override;
    Dump(const Dump&) = delete;
    Dump& operator=(const Dump&) = delete;
    Dump(Dump&& other) = delete;
    Dump& operator=(Dump&& other) = delete;

    bool DumpMemoryState(MemoryState* state, bool liveSnapshot = false);
    bool DumpMemoryEvent(std::shared_ptr<MemoryEvent>& event, MemoryState* state, bool liveSnapshot = false,
                         bool updateAllocation = false);

    void DumpMstxEvent(std::shared_ptr<MstxEvent>& event);
    void DumpOpLaunchEvent(std::shared_ptr<OpLaunchEvent>& event);
    void DumpKernelLaunchEvent(std::shared_ptr<KernelLaunchEvent>& event);
    void DumpSystemEvent(std::shared_ptr<SystemEvent>& event);
    void DumpSnapshotEvent(std::shared_ptr<SnapshotEvent>& snapshotEvent);
    void DumpOOMTriggerEvent(const std::shared_ptr<OOMTriggerEvent>& event);
    void DumpOOMMemRecordEvent(const std::shared_ptr<OOMMemRecordEvent>& event);

    bool WriteToFile(const std::shared_ptr<EventBase>& event);
    bool ShouldDumpEvent(EventBaseType type, const Config& config) const;
    bool ShouldFlushLiveStates(const Config& config) const;

    std::unordered_map<int32_t, std::unique_ptr<DataHandler>> handlerMap_;
    std::vector<std::shared_ptr<EventBase>> sharedEventLists_;
    std::unordered_map<uint64_t, std::unordered_set<int32_t>> publicDelivered_;
};

}  // namespace MemScope

#endif
