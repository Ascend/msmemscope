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

#ifndef DATA_HANDLER_H
#define DATA_HANDLER_H

#include <sys/types.h>

#include <cstdio>
#include <list>
#include <map>
#include <memory>
#include <mutex>
#include <string>
#include <unordered_map>
#include <vector>

#include "config_info.h"
#include "constant.h"
#include "event.h"
#include "file.h"
#include "log.h"
#include "python_trace_event.h"
#include "record_info.h"
#include "sqlite3.h"
#include "utils.h"

namespace MemScope
{

// DumpHandler类主要用于将analyzer分析的数据dump至csv或者db文件
class DataHandler
{
   public:
    virtual ~DataHandler() = default;
    virtual bool Init() = 0;
    virtual bool Write(const std::shared_ptr<DataBase>& data) = 0;
    virtual void FflushFile() = 0;
    virtual bool WriteLiveEvent(const std::shared_ptr<MemoryEvent>& event)
    {
        return IsAllocEventType(event->eventType) ? WriteLiveAllocation(event) : Write(event);
    }
    virtual bool WriteLiveAllocation(const std::shared_ptr<MemoryEvent>& event) { return Write(event); }
    virtual bool UpdateAllocation(const std::shared_ptr<MemoryEvent>& event, bool finalized = true) { return false; }

   protected:
    explicit DataHandler(const Config& config);
    // 文件创建时固化的输出目录（仅用于 Init 创建文件，不持有 Config 副本）
    std::string outputDir_;

   private:
    DataHandler(const DataHandler&) = delete;
    DataHandler& operator=(const DataHandler&) = delete;
    DataHandler(DataHandler&& other) = delete;
    DataHandler& operator=(DataHandler&& other) = delete;
};

class CsvHandler : public DataHandler
{
   public:
    ~CsvHandler() override;
    explicit CsvHandler(const Config& config, DataType dataType, int32_t devId);
    bool Init() override;
    bool WriteLiveEvent(const std::shared_ptr<MemoryEvent>& event) override;
    bool WriteLiveAllocation(const std::shared_ptr<MemoryEvent>& event) override;
    bool Write(const std::shared_ptr<DataBase>& data) override;
    void FflushFile() override;
    bool UpdateAllocation(const std::shared_ptr<MemoryEvent>& event, bool finalized = true) override;

   private:
    void InitSetParm();
    bool WriteDumpRecord(std::shared_ptr<EventBase>& event, bool trackAllocation = false);
    std::string SerializeDumpRecord(const std::shared_ptr<EventBase>& event) const;
    bool DrainRecords();
    struct PendingRecord
    {
        uint64_t id;
        std::string bytes;
        std::string attr;
        bool track;
    };
    std::list<PendingRecord> pendingRecords_;
    off_t rollbackOffset_ = -1;
    dev_t rollbackDevice_ = 0;
    ino_t rollbackInode_ = 0;
    bool ApplyAllocationUpdates();
    struct AllocationRow
    {
        off_t offset;
        size_t length;
        std::string attr;
    };
    std::unordered_map<uint64_t, AllocationRow> liveAllocations_;
    std::map<off_t, std::pair<size_t, std::string>> allocationUpdates_;
    bool WriteTraceEvent(std::shared_ptr<TraceEvent>& event);
    FILE* file_ = nullptr;
    std::string csvHeader_;
    std::string prefix_;
    DataType dataType_;
    int32_t devId_;
    std::mutex dumpFileMutex_;
    std::mutex traceFileMutex_;
};

class DbHandler : public DataHandler
{
   public:
    explicit DbHandler(const Config& config, DataType dataType, int32_t devId);
    ~DbHandler() override;
    bool Init() override;
    bool WriteLiveAllocation(const std::shared_ptr<MemoryEvent>& event) override;
    bool Write(const std::shared_ptr<DataBase>& data) override;
    void FflushFile() override;
    bool UpdateAllocation(const std::shared_ptr<MemoryEvent>& event, bool finalized = true) override;

   private:
    void InitSetParm();
    bool ApplyAllocationUpdates();
    bool WriteDumpRecord(std::shared_ptr<EventBase>& event, bool trackAllocation = false);
    std::unordered_map<uint64_t, std::pair<sqlite3_int64, std::string>> liveAllocations_;
    std::map<sqlite3_int64, std::string> allocationUpdates_;
    bool WriteTraceEvent(std::shared_ptr<TraceEvent>& event, const std::string& tableName);
    sqlite3* dataFileDb_ = nullptr;
    sqlite3_stmt* insertEventStmt_ = nullptr;
    sqlite3_stmt* insertTraceStmt_ = nullptr;
    std::vector<std::string> eventColumns_;
    std::vector<std::string> traceColumns_;
    std::string dbHeader_;
    std::string tableName_;
    DataType dataType_;
    int32_t devId_;
    std::mutex dumpFileMutex_;
};

std::string Uint64ToHexString(uint64_t value);
std::string BuildInsertStatement(const std::string& table, const std::vector<std::string>& columns);
std::string BuildCreateStatement(const std::string& table,
                                 const std::vector<std::pair<std::string, std::string>>& columns);

std::unique_ptr<DataHandler> MakeDataHandler(const Config& config, DataType data, int32_t devId);
std::string FixJson(const std::string& input);
std::vector<std::string> ParserHeader(const std::vector<std::pair<std::string, std::string>>& header);
}  // namespace MemScope
#endif
