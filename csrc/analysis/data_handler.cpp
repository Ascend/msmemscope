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

#include "data_handler.h"

#include <limits.h>
#include <stdio_ext.h>
#include <sys/stat.h>
#include <unistd.h>

#include <algorithm>
#include <sstream>

#include "file.h"
#include "utils.h"

namespace MemScope
{

inline std::string DevID2String(int32_t dev)
{
    if (dev == GD_INVALID_NUM)
    {
        return "N/A";
    }
    if (dev == DEVICE_ID_CPU)
    {
        return "cpu";
    }
    return std::to_string(dev);
}

DataHandler::DataHandler(const Config& config) : outputDir_(config.outputDir) {}

// csv handler
CsvHandler::CsvHandler(const Config& config, DataType dataType, int32_t devId)
    : DataHandler(config), dataType_(dataType), devId_(devId)
{
    InitSetParm();
}

void CsvHandler::InitSetParm()
{
    switch (dataType_)
    {
        case DataType::MEMORY_EVENT:
        {
            prefix_ = CSV_FILE_PREFIX;
            csvHeader_ = MEMSCOPE_HEADERS;
            break;
        }
        case DataType::PYTHON_TRACE_EVENT:
            prefix_ = PYTHON_TRACE_FILE_PREFIX;
            csvHeader_ = TRACE_HEADERS;
            break;
        default:
            LOG_ERROR("Unsupported data type : %d\n", static_cast<int>(dataType_));
            break;
    }
    if (!Init())
    {
        LOG_ERROR("Create csv file failed.");
    }
}

bool CsvHandler::Init()
{
    const bool fresh = file_ == nullptr;
    const bool ready = Utility::FileCreateManager::GetInstance(outputDir_)
                           .CreateCsvFile(&file_, devId_, prefix_, DUMP_DIR, csvHeader_);
    if (ready && fresh && dataType_ == DataType::MEMORY_EVENT)
    {
        // Own the header as well as records; stdio must hold no hidden prefix.
        __fpurge(file_);
        pendingRecords_.push_back({0, csvHeader_, "", false});
        DrainRecords();
    }
    return ready;
}

bool CsvHandler::Write(const std::shared_ptr<DataBase>& data)
{
    if (!data)
    {
        LOG_ERROR("Null data pointer");
        return false;
    }

    if (data->GetDataType() != DataType::MEMORY_EVENT && !file_)
    {
        LOG_ERROR("Create csv file failed.");
        return false;
    }

    switch (data->GetDataType())
    {
        case DataType::MEMORY_EVENT:
        {
            auto event = std::dynamic_pointer_cast<EventBase>(data);
            if (event)
            {
                return WriteDumpRecord(event);
            }
            break;
        }
        case DataType::PYTHON_TRACE_EVENT:
        {
            auto event = std::dynamic_pointer_cast<TraceEvent>(data);
            if (event)
            {
                return WriteTraceEvent(event);
            }
            break;
        }
        default:
            LOG_ERROR("Unsupported data type : %d\n", static_cast<int>(data->GetDataType()));
            return false;
    }
    return false;
}

std::string CsvHandler::SerializeDumpRecord(const std::shared_ptr<EventBase>& event) const
{
    auto type = EVENT_BASE_TYPE_MAP.find(event->eventType);
    auto subType = EVENT_SUB_TYPE_MAP.find(event->eventSubType);
    const std::string addr = (IsAllocEventType(event->eventType) || IsFreeEventType(event->eventType) ||
                              event->eventType == EventBaseType::ACCESS)
                                 ? Uint64ToHexString(event->addr)
                                 : "N/A";
    std::ostringstream row;
    row.imbue(std::locale::classic());
    row << event->id << ',' << (type == EVENT_BASE_TYPE_MAP.end() ? "N/A" : type->second) << ','
        << (subType == EVENT_SUB_TYPE_MAP.end() ? "N/A" : subType->second) << ',' << event->name << ','
        << event->timestamp << ',' << (event->pid == INVALID_PROCESSID ? "N/A" : std::to_string(event->pid)) << ','
        << (event->tid == INVALID_THREADID ? "N/A" : std::to_string(event->tid)) << ',' << DevID2String(event->device)
        << ',' << addr << ',' << event->attr << ',' << event->pyCallStack << ',' << event->cCallStack << '\n';
    return row.str();
}

bool CsvHandler::DrainRecords()
{
    if (!file_) return false;
    if (rollbackOffset_ >= 0)
    {
        struct stat sink;
        if (fstat(fileno(file_), &sink) != 0) return false;
        if (sink.st_dev == rollbackDevice_ && sink.st_ino == rollbackInode_ &&
            ftruncate(fileno(file_), rollbackOffset_) != 0)
            return false;
        rollbackOffset_ = -1;
    }
    while (!pendingRecords_.empty())
    {
        struct stat sink;
        if (fstat(fileno(file_), &sink) != 0) return false;
        const auto offset = lseek(fileno(file_), 0, SEEK_END);
        if (offset < 0) return false;
        auto& record = pendingRecords_.front();
        size_t done = 0;
        while (done < record.bytes.size())
        {
            const auto written = write(fileno(file_), record.bytes.data() + done, record.bytes.size() - done);
            if (written < 0 && errno == EINTR) continue;
            if (written <= 0)
            {
                if (ftruncate(fileno(file_), offset) != 0)
                {
                    rollbackOffset_ = offset;
                    rollbackDevice_ = sink.st_dev;
                    rollbackInode_ = sink.st_ino;
                    LOG_ERROR("CSV rollback failed; pending records retained.");
                }
                return false;
            }
            done += static_cast<size_t>(written);
        }
        if (record.track) liveAllocations_[record.id] = {offset, record.bytes.size(), record.attr};
        pendingRecords_.pop_front();
    }
    return true;
}

bool CsvHandler::WriteDumpRecord(std::shared_ptr<EventBase>& event, bool trackAllocation)
{
    std::lock_guard<std::mutex> lock(dumpFileMutex_);
    if (!file_) return false;
    auto record = std::make_shared<EventBase>(*event);
    if (record->eventType == EventBaseType::MSTX) record->name = "\"" + record->name + "\"";
    pendingRecords_.push_back({event->id, SerializeDumpRecord(record), event->attr, trackAllocation});
    // true acknowledges ownership, including on a recoverable persistence error.
    // The caller must not resubmit an accepted record.
    if (!DrainRecords()) LOG_WARN("CSV records queued for retry.");
    return true;
}

bool CsvHandler::WriteLiveAllocation(const std::shared_ptr<MemoryEvent>& event)
{
    std::shared_ptr<EventBase> base = event;
    return WriteDumpRecord(base, true);
}

bool CsvHandler::WriteLiveEvent(const std::shared_ptr<MemoryEvent>& event)
{
    std::shared_ptr<EventBase> base = event;
    return WriteDumpRecord(base, IsAllocEventType(event->eventType));
}

bool CsvHandler::UpdateAllocation(const std::shared_ptr<MemoryEvent>& event, bool finalized)
{
    std::lock_guard<std::mutex> lock(dumpFileMutex_);
    for (auto& record : pendingRecords_)
    {
        if (record.track && record.id == event->id)
        {
            record.bytes = SerializeDumpRecord(event);
            record.attr = event->attr;
            if (finalized) record.track = false;
            return true;
        }
    }
    auto it = liveAllocations_.find(event->id);
    if (it == liveAllocations_.end())
    {
        return true;
    }
    if (it->second.attr != event->attr)
    {
        allocationUpdates_[it->second.offset] = {it->second.length, SerializeDumpRecord(event)};
        it->second.attr = event->attr;
    }
    if (finalized)
    {
        liveAllocations_.erase(it);
    }
    return true;
}

bool CsvHandler::ApplyAllocationUpdates()
{
    if (allocationUpdates_.empty())
    {
        return true;
    }
    if (fflush(file_) != 0)
    {
        return false;
    }
    char path[PATH_MAX + 1];
    const std::string descriptor = "/proc/self/fd/" + std::to_string(fileno(file_));
    const auto length = readlink(descriptor.c_str(), path, PATH_MAX);
    struct stat original;
    if (length <= 0 || length >= PATH_MAX || fstat(fileno(file_), &original) != 0)
    {
        return false;
    }
    path[length] = '\0';
    using File = std::unique_ptr<FILE, decltype(&fclose)>;
    File input(fopen(path, "rb"), fclose);
    if (!input)
    {
        return false;
    }
    std::string temporary = std::string(path) + ".XXXXXX";
    std::vector<char> tempName(temporary.begin(), temporary.end());
    tempName.push_back('\0');
    const int fd = mkstemp(tempName.data());
    if (fd < 0)
    {
        return false;
    }
    temporary = tempName.data();
    File replacement(fdopen(fd, "a"), fclose);
    if (!replacement)
    {
        close(fd);
        std::remove(temporary.c_str());
        return false;
    }
    auto discard = [&temporary]()
    {
        std::remove(temporary.c_str());
        return false;
    };
    if (fchmod(fd, original.st_mode & 0777) != 0)
    {
        return discard();
    }
    // Copy by byte offsets: call stacks may contain quoted newlines, so CSV
    // records cannot be reconstructed safely by splitting the file into lines.
    auto copy = [&](off_t bytes)
    {
        char buffer[65536];
        while (bytes > 0)
        {
            const auto count = static_cast<size_t>(std::min<off_t>(bytes, sizeof(buffer)));
            if (fread(buffer, 1, count, input.get()) != count || fwrite(buffer, 1, count, replacement.get()) != count)
            {
                return false;
            }
            bytes -= count;
        }
        return true;
    };
    off_t position = 0;
    off_t delta = 0;
    std::map<off_t, off_t> shifts;
    for (const auto& update : allocationUpdates_)
    {
        const auto& row = update.second.second;
        if (update.first < position || !copy(update.first - position) ||
            fseeko(input.get(), static_cast<off_t>(update.second.first), SEEK_CUR) != 0 ||
            fwrite(row.data(), 1, row.size(), replacement.get()) != row.size())
        {
            return discard();
        }
        position = update.first + static_cast<off_t>(update.second.first);
        delta += static_cast<off_t>(row.size()) - static_cast<off_t>(update.second.first);
        shifts[update.first] = delta;
    }
    if (position > original.st_size || !copy(original.st_size - position) || fflush(replacement.get()) != 0 ||
        rename(temporary.c_str(), path) != 0)
    {
        return discard();
    }
    fclose(file_);
    file_ = replacement.release();
    for (auto& allocation : liveAllocations_)
    {
        auto updated = allocationUpdates_.find(allocation.second.offset);
        if (updated != allocationUpdates_.end())
        {
            allocation.second.length = updated->second.second.size();
        }
        auto it = shifts.lower_bound(allocation.second.offset);
        if (it != shifts.begin())
        {
            allocation.second.offset += (--it)->second;
        }
    }
    allocationUpdates_.clear();
    return true;
}

bool CsvHandler::WriteTraceEvent(std::shared_ptr<TraceEvent>& event)
{
    std::lock_guard<std::mutex> lock(traceFileMutex_);
    std::string startTime = event->startTs ? std::to_string(event->startTs) : "N/A";
    std::string endTime = event->endTs ? std::to_string(event->endTs) : "N/A";
    if (!Utility::Fprintf(file_, "%s,%s,%s,%lu,%lu\n", event->info.c_str(), startTime.c_str(), endTime.c_str(),
                          event->tid, event->pid))
    {
        return false;
    }
    return true;
}

void CsvHandler::FflushFile()
{
    std::unique_lock<std::mutex> dumpLock(dumpFileMutex_, std::defer_lock);
    std::unique_lock<std::mutex> traceLock(traceFileMutex_, std::defer_lock);
    std::lock(dumpLock, traceLock);
    if (file_ == nullptr && !Init()) return;
    if (file_ != nullptr)
    {
        if (!DrainRecords())
        {
            LOG_WARN("CSV records remain pending.");
        }
        else if (!ApplyAllocationUpdates())
        {
            LOG_ERROR("Failed to apply allocation attribute updates; original CSV retained.");
        }
        fflush(file_);
    }
}

CsvHandler::~CsvHandler()
{
    FflushFile();
    if (file_ != nullptr)
    {
        std::fclose(file_);
        file_ = nullptr;
    }
}

DbHandler::DbHandler(const Config& config, DataType dataType, int32_t devId)
    : DataHandler(config), dataType_(dataType), devId_(devId)
{
    InitSetParm();
}

void DbHandler::InitSetParm()
{
    switch (dataType_)
    {
        case DataType::MEMORY_EVENT:
        {
            std::vector<std::pair<std::string, std::string>> schema = DUMP_RECORD_TABLE_SQL;
            eventColumns_ = ParserHeader(DUMP_RECORD_TABLE_SQL);

            schema.emplace_back("Call Stack(Python)", "TEXT");
            eventColumns_.push_back("Call Stack(Python)");
            schema.emplace_back("Call Stack(C)", "TEXT");
            eventColumns_.push_back("Call Stack(C)");

            tableName_ = DUMP_RECORD_TABLE;
            dbHeader_ = BuildCreateStatement(tableName_, schema);
            if (!Init())
            {
                LOG_ERROR("Sqlite create error: %s", sqlite3_errmsg(dataFileDb_));
                break;
            }
            std::string insertSql = BuildInsertStatement(tableName_, eventColumns_);
            int resultCount1 = sqlite3_prepare_v2(dataFileDb_, insertSql.c_str(), -1, &insertEventStmt_, nullptr);
            if (resultCount1 != SQLITE_OK)
            {
                LOG_ERROR("Sqlite prepare error: %s", sqlite3_errmsg(dataFileDb_));
                insertEventStmt_ = nullptr;
            }
            break;
        }
        case DataType::PYTHON_TRACE_EVENT:
        {
            tableName_ = PYTHON_TRACE_TABLE + std::to_string(Utility::GetPid());
            dbHeader_ = BuildCreateStatement(tableName_, PYTHON_TRACE_TABLE_SQL);
            traceColumns_ = ParserHeader(PYTHON_TRACE_TABLE_SQL);
            if (!Init())
            {
                LOG_ERROR("Sqlite create error: %s", sqlite3_errmsg(dataFileDb_));
                break;
            }
            std::string insertSql = BuildInsertStatement(tableName_, traceColumns_);
            int resultCount2 = sqlite3_prepare_v2(dataFileDb_, insertSql.c_str(), -1, &insertTraceStmt_, nullptr);
            if (resultCount2 != SQLITE_OK)
            {
                LOG_ERROR("Sqlite prepare error: %s", sqlite3_errmsg(dataFileDb_));
                insertTraceStmt_ = nullptr;
            }
            break;
        }
        default:
            LOG_ERROR("Unsupported data type : %d\n", static_cast<int>(dataType_));
            break;
    }
}

bool DbHandler::Init()
{
    return Utility::FileCreateManager::GetInstance(outputDir_)
        .CreateDbFile(&dataFileDb_, devId_, CSV_FILE_PREFIX, DUMP_DIR, tableName_, dbHeader_);
}

bool DbHandler::Write(const std::shared_ptr<DataBase>& data)
{
    if (!data)
    {
        LOG_ERROR("Null data pointer");
        return false;
    }

    if (!dataFileDb_)
    {
        LOG_ERROR("Create db file failed.");
        return false;
    }

    switch (data->GetDataType())
    {
        case DataType::MEMORY_EVENT:
        {
            auto event = std::dynamic_pointer_cast<EventBase>(data);
            if (event)
            {
                return WriteDumpRecord(event);
            }
            break;
        }
        case DataType::PYTHON_TRACE_EVENT:
        {
            auto event = std::dynamic_pointer_cast<TraceEvent>(data);
            if (event)
            {
                return WriteTraceEvent(event, tableName_);
            }
            break;
        }
        default:
            LOG_ERROR("Unsupported data type : %d\n", static_cast<int>(data->GetDataType()));
            return false;
    }
    return false;
}

bool DbHandler::WriteDumpRecord(std::shared_ptr<EventBase>& event, bool trackAllocation)
{
    std::lock_guard<std::mutex> lock(dumpFileMutex_);
    auto typeIt = EVENT_BASE_TYPE_MAP.find(event->eventType);
    const char* eventType = typeIt == EVENT_BASE_TYPE_MAP.end() ? "N/A" : typeIt->second.c_str();
    auto subTypeIt = EVENT_SUB_TYPE_MAP.find(event->eventSubType);
    const char* eventSubType = subTypeIt == EVENT_SUB_TYPE_MAP.end() ? "N/A" : subTypeIt->second.c_str();
    std::string addr = (event->eventType == EventBaseType::MALLOC || event->eventType == EventBaseType::FREE ||
                        event->eventType == EventBaseType::ACCESS)
                           ? Uint64ToHexString(event->addr)
                           : "N/A";
    std::string attrJson = FixJson(event->attr);
    std::string devId = DevID2String(event->device);
    int paramIndex = 1;
    if (!insertEventStmt_)
    {
        LOG_ERROR("Sqlite prepare failed.");
        return false;
    }
    if (event->eventType == EventBaseType::MSTX)
    {
        event->name = "\"" + event->name + "\"";
    }
    sqlite3_bind_int64(insertEventStmt_, paramIndex++, event->id);
    sqlite3_bind_text(insertEventStmt_, paramIndex++, eventType, -1, SQLITE_STATIC);
    sqlite3_bind_text(insertEventStmt_, paramIndex++, eventSubType, -1, SQLITE_STATIC);
    sqlite3_bind_text(insertEventStmt_, paramIndex++, event->name.c_str(), -1, SQLITE_STATIC);
    sqlite3_bind_int64(insertEventStmt_, paramIndex++, event->timestamp);
    sqlite3_bind_int(insertEventStmt_, paramIndex++, event->pid);
    sqlite3_bind_int(insertEventStmt_, paramIndex++, event->tid);
    sqlite3_bind_text(insertEventStmt_, paramIndex++, devId.c_str(), -1, SQLITE_STATIC);
    sqlite3_bind_text(insertEventStmt_, paramIndex++, addr.c_str(), -1, SQLITE_STATIC);
    sqlite3_bind_text(insertEventStmt_, paramIndex++, attrJson.c_str(), -1, SQLITE_STATIC);
    sqlite3_bind_text(insertEventStmt_, paramIndex++, event->pyCallStack.c_str(), -1, SQLITE_STATIC);
    sqlite3_bind_text(insertEventStmt_, paramIndex++, event->cCallStack.c_str(), -1, SQLITE_STATIC);
    sqlite3_busy_timeout(dataFileDb_, SQLITE_TIME_OUT);
    int rc = sqlite3_step(insertEventStmt_);
    if (rc != SQLITE_DONE)
    {
        LOG_ERROR("Sqlite insert error in memscope dump: %s  %d", sqlite3_errmsg(dataFileDb_), getpid());
        sqlite3_reset(insertEventStmt_);
        return false;
    }
    if (trackAllocation)
    {
        liveAllocations_[event->id] = {sqlite3_last_insert_rowid(dataFileDb_), event->attr};
    }
    sqlite3_reset(insertEventStmt_);
    return true;
}

bool DbHandler::WriteLiveAllocation(const std::shared_ptr<MemoryEvent>& event)
{
    std::shared_ptr<EventBase> base = event;
    return WriteDumpRecord(base, true);
}

bool DbHandler::UpdateAllocation(const std::shared_ptr<MemoryEvent>& event, bool finalized)
{
    std::lock_guard<std::mutex> lock(dumpFileMutex_);
    auto it = liveAllocations_.find(event->id);
    if (it == liveAllocations_.end())
    {
        return true;
    }
    if (it->second.second != event->attr)
    {
        allocationUpdates_[it->second.first] = FixJson(event->attr);
        it->second.second = event->attr;
    }
    if (finalized)
    {
        liveAllocations_.erase(it);
    }
    if (!ApplyAllocationUpdates())
    {
        LOG_WARN("Allocation attribute update queued for retry.");
    }
    return true;
}

bool DbHandler::ApplyAllocationUpdates()
{
    if (allocationUpdates_.empty())
    {
        return true;
    }
    sqlite3_stmt* statement = nullptr;
    const std::string sql = "UPDATE " + DUMP_RECORD_TABLE + " SET Attr=? WHERE rowid=?";
    if (sqlite3_prepare_v2(dataFileDb_, sql.c_str(), -1, &statement, nullptr) != SQLITE_OK)
    {
        return false;
    }
    while (!allocationUpdates_.empty())
    {
        const auto& update = *allocationUpdates_.begin();
        sqlite3_bind_text(statement, 1, update.second.c_str(), -1, SQLITE_TRANSIENT);
        sqlite3_bind_int64(statement, 2, update.first);
        const int rc = sqlite3_step(statement);
        sqlite3_reset(statement);
        if (rc != SQLITE_DONE)
        {
            sqlite3_finalize(statement);
            return false;
        }
        allocationUpdates_.erase(allocationUpdates_.begin());
    }
    sqlite3_finalize(statement);
    return true;
}

bool DbHandler::WriteTraceEvent(std::shared_ptr<TraceEvent>& event, const std::string& tableName)
{
    std::lock_guard<std::mutex> lock(dumpFileMutex_);
    if (!insertTraceStmt_)
    {
        LOG_ERROR("Sqlite prepare failed.");
        return false;
    }
    std::string startTime = event->startTs ? std::to_string(event->startTs) : "N/A";
    std::string endTime = event->endTs ? std::to_string(event->endTs) : "N/A";
    int paramIndex = 1;
    sqlite3_bind_text(insertTraceStmt_, paramIndex++, event->info.c_str(), -1, SQLITE_STATIC);
    sqlite3_bind_text(insertTraceStmt_, paramIndex++, startTime.c_str(), -1, SQLITE_STATIC);
    sqlite3_bind_text(insertTraceStmt_, paramIndex++, endTime.c_str(), -1, SQLITE_STATIC);
    sqlite3_bind_int64(insertTraceStmt_, paramIndex++, event->tid);
    sqlite3_bind_int64(insertTraceStmt_, paramIndex++, event->pid);

    sqlite3_busy_timeout(dataFileDb_, SQLITE_TIME_OUT);
    int rc = sqlite3_step(insertTraceStmt_);
    if (rc != SQLITE_DONE)
    {
        LOG_ERROR("Sqlite insert error in python trace: %s", sqlite3_errmsg(dataFileDb_));
        sqlite3_reset(insertTraceStmt_);
        return false;
    }
    sqlite3_reset(insertTraceStmt_);
    return true;
}

void DbHandler::FflushFile()
{
    std::lock_guard<std::mutex> lock(dumpFileMutex_);
    if (!ApplyAllocationUpdates())
    {
        LOG_ERROR("Failed to apply allocation attribute updates; pending updates retained.");
    }
    if (dataFileDb_ != nullptr)
    {
        sqlite3_exec(dataFileDb_, "PRAGMA wal_checkpoint(FULL);", nullptr, nullptr, nullptr);
        // 提交任何未完成的事务
        sqlite3_exec(dataFileDb_, "COMMIT;", nullptr, nullptr, nullptr);
    }
}

DbHandler::~DbHandler()
{
    FflushFile();
    if (dataFileDb_ != nullptr)
    {
        if (insertEventStmt_ != nullptr)
        {
            sqlite3_finalize(insertEventStmt_);
            insertEventStmt_ = nullptr;
        }
        if (insertTraceStmt_ != nullptr)
        {
            sqlite3_finalize(insertTraceStmt_);
            insertTraceStmt_ = nullptr;
        }
        int rc = sqlite3_close(dataFileDb_);
        if (rc != SQLITE_OK)
        {
            LOG_ERROR("Sqlite close error: %s", sqlite3_errmsg(dataFileDb_));
        }
        dataFileDb_ = nullptr;
    }
}

std::string BuildInsertStatement(const std::string& table, const std::vector<std::string>& columns)
{
    std::ostringstream oss;
    oss << "INSERT INTO " << table << " (";
    for (size_t i = 0; i < columns.size(); ++i)
    {
        if (i > 0) oss << ",";
        oss << "\"" << columns[i] << "\"";
    }
    oss << ") VALUES (";
    for (size_t i = 0; i < columns.size(); ++i)
    {
        if (i > 0) oss << ",";
        oss << "?";
    }
    oss << ");";
    return oss.str();
}

std::string BuildCreateStatement(const std::string& table,
                                 const std::vector<std::pair<std::string, std::string>>& columns)
{
    std::ostringstream oss;
    oss << "CREATE TABLE IF NOT EXISTS " << table << " (";

    for (size_t i = 0; i < columns.size(); ++i)
    {
        if (i > 0) oss << ", ";
        oss << "\"" << columns[i].first << "\" " << columns[i].second;
    }

    oss << ");";
    return oss.str();
}

std::unique_ptr<DataHandler> MakeDataHandler(const Config& config, DataType data, int32_t devId)
{
    switch (config.dataFormat)
    {
        case static_cast<uint8_t>(DataFormat::CSV):
            return std::unique_ptr<DataHandler>(new CsvHandler(config, data, devId));
            break;
        case static_cast<uint8_t>(DataFormat::DB):
            return std::unique_ptr<DataHandler>(new DbHandler(config, data, devId));
            break;
        default:
            LOG_ERROR("Unsupported format: %lu", config.dataFormat);
            return nullptr;
    }
}

// 将"\"{addr:20616937226752,size:28160,...}\"" 转成标准JSON字符串{"addr":"20616937226752","size":"28160",...}
std::string FixJson(const std::string& input)
{
    std::string str = input;
    uint32_t minSize = 4;
    if (str.size() >= minSize)
    {
        str = str.substr(2, str.length() - minSize);
    }
    size_t pos = 0;
    std::vector<std::string> parts;

    while (pos < str.length())
    {
        size_t colonPos = str.find(':', pos);
        if (colonPos == std::string::npos)
        {
            parts.push_back(str.substr(pos, str.length() - pos));
            break;
        }
        size_t lastCommaPos = str.rfind(',', colonPos);
        if (lastCommaPos == std::string::npos || lastCommaPos < pos)
        {
            // 没有找到逗号或者逗号在pos之前
            parts.push_back(str.substr(pos, colonPos - pos));
        }
        else
        {
            parts.push_back(str.substr(pos, lastCommaPos - pos));
            parts.push_back(str.substr(lastCommaPos + 1, colonPos - lastCommaPos - 1));
        }
        pos = colonPos + 1;
    }

    std::ostringstream oss;
    auto partsNum = parts.size();
    oss << "{";
    for (size_t i = 0; i < partsNum; i++)
    {
        oss << "\"" << parts[i] << "\":";
        i++;
        if (i >= partsNum)
        {
            oss << "\"\"";
            break;
        }
        oss << "\"" << parts[i] << "\"";
        if (i != partsNum - 1)
        {
            oss << ",";
        }
    }
    oss << "}";
    return oss.str();
}

std::vector<std::string> ParserHeader(const std::vector<std::pair<std::string, std::string>>& header)
{
    std::vector<std::string> result;
    result.reserve(header.size());
    for (const auto& item : header)
    {
        result.push_back(item.first);
    }
    return result;
}

std::string Uint64ToHexString(uint64_t value)
{
    char buf[19];
    snprintf(buf, sizeof(buf), "0x%016llx", static_cast<unsigned long long>(value));
    return std::string(buf);
}
};  // namespace MemScope
