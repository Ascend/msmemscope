# MemScope Implementation Design Specifications

![image](./figures/1a451d58-83b5-4f4d-a09a-0c033012bb18.png)

The following functional features and supporting DFX capabilities are planned and designed:

| Type             | Function List                           | Function Description                                                                                                                    | Supported System Functions      |
| ---------------- | --------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------- |
| Service | Data collection                         | Supports collection of device memory usage data from the AI framework, CANN, and driver layers.                                           | Data collection                 |
| Service | Custom Data Collection                  | Users can customize the collection scope and collection items.                                                                          | Data collection                 |
| Service | Leakage analysis                        | Supports memory pool leakage analysis for the PyTorch and MindSpore frameworks, and device memory leakage analysis for the CANN component. | Memory debugging          |
| Service | Memory comparison                 | Compares memory data collected under different software versions to identify the differences.                                            | Memory debugging          |
| Service | Memory block monitoring           | Takes the operator as the monitoring event, and dumps the specified device memory values before and after the event is executed.        | Memory debugging          |
| Service | Memory decomposition              | Decomposes device memory usage and visually displays the device memory usage of each module.                                             | Memory tuning             |
| Service | Inefficient device memory identification | Identifies inefficient device memory patterns, including early allocation, late deallocation, and temporary idleness.                   | Memory tuning             |
| DFX     | Log system                              | The C++ and Python modules share the same log system and support hierarchical control.                                                  | System maintainability          |
| DFX     | DT system                               | The overall functions of the program are guarded by white-box testing through UT and FUZZ projects.                                     | White-box guarding of program functions |
| DFX     | Data collection plug-in                 | Because collection items are prone to change and addition, the hook component is isolated to facilitate extension.                      | System scalability              |
| DFX     | Smoke-test framework                    | Provides 100% coverage of all main-path functions of the tool, and runs before version release and before code is committed to the repository. | System reliability              |

## 1. Software implementation design objective analysis and key element design

### 1.1 Overall Design Objective Analysis

 * Data collection: Each data collection item is independently decoupled, so a collection item can be quickly added, deleted, or modified without affecting other collection items.
 * Data analysis: The analysis module supports fast iteration and allows customers to define their own analysis logic.
 * Strong code maintainability and testability: when a fault occurs, the root cause can be quickly located based on the symptoms and logs.

### 1.2 Key Element Design

| Key elements     | Design Objective                                                                                                                                    |
| ---------------- | --------------------------------------------------------------------------------------------------------------------------------------------------- |
| Context View     | Provides the context of the component, and describes the interactions and dependencies outside the component.                                       |
| Logical View     | Describes the static relationships between functional modules of a component, and uses the component diagram to represent the static relationships. |
| Development view | Describes the submodules required for completing each functional module, and displays them in UML class diagrams.                                   |
| Interaction view | Displays the dynamic interaction relationships between modules, and describes the logic such as concurrency and synchronization. The logic is represented by a sequence diagram. |

## 2. Development view

### 2.1 Implementation Model

#### 2.1.1 Overview

This section describes the software architecture of the components through the following views:

 * Context view: This view treats the component as a black box and describes its peripheral relationships. The dependencies show the scope of data collected by the component, covering the AI framework and application layer, the CANN layer, and the driver.
 * Logical view: Describes the interfaces anD relationships among the three major modules of the component. That is, the framework module relies on the data collection module to report data and invokes analyzers for data analysis. It also shows the submodules within each module.
 * UML class diagram: A class diagram shows the detailed internal and external interfaces and relationships of each module (including submodules) in the logical view. It is the finest-grained static view.

#### 2.1.2 Context View

Overall, the tool depends on the AI frameworks, CANN, and the driver layer, and uses Insight for data visualization and analysis.

 * AI framework: Each AI framework has its own memory pool implementation. Therefore, obtaining only the overall memory usage is not enough; the memory behavior inside the memory pool must also be obtained. Currently, the tool mainly depends on PyTorch and MindSpore.
 * CANN: Beneath the AI framework, operator execution also has a significant impact on device memory. Therefore, the tool needs to perceive kernel launches and the ACL status in the runtime.
 * Driver: The driver is at the bottom layer of the software stack. This layer can obtain the device memory allocation of all upper-layer applications and the actual execution status of the kernel.
 * Insight: Data collected by the tool is displayed by the visualization tool, where you can view the device memory trend and device memory usage details.

    ![image](./figures/207ea55fb5b442dbb72327141145d215.png)

#### 2.1.3 Logical View

![image](./figures/3c7e7422-39ee-430c-a732-b973454702ed.png)

Similar to most memory analysis tools, the component consists of three modules: the data collection module, the data analysis module, and the framework module. To enable efficient parallelism of data collection and data processing, the two run in different processes; data collection and data analysis are decoupled and connected in series through the framework module. The data collection module contains hooks corresponding to each collection item and transfers data to the framework module through the report interface. The framework module parses the received data and forwards it to the interested analyzers. The analysis module contains a series of analyzers, each of which registers callback functions with the framework module. This reverse registration is loosely coupled and highly scalable: when new data arrives at the framework, the framework forwards it according to the registered analyzers. The software unit list is as follows:

| Software unit           | Description                                                                                                                 | External interface       | Internal interface      | Relationship Description                                                                                                                                                                   |
| ----------------------- | --------------------------------------------------------------------------------------------------------------------------- | ------------------------ | ----------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Data collection module   | Collects memory-related data via hooks or other methods and sends the data to the framework module. | Process::SendEvent (internally delegates to EventRouter::Route) | Report_xx_hooks         | The entire module collects data through hooks, callback registration, and other methods. After processing, the data is sent to the framework side.         |
| Data analysis module     | Registers callbacks with the framework module to receive and analyze data sent by the collection module. | EventDispatcher::Subscribe  | EventHandle  | All analyzers register callbacks in a unified manner through the EventDispatcher subscription mode, including HalAnalyzer, StepInnerAnalyzer, DecomposeAnalyzer, InefficientAnalyzer, and Dump. |
| Framework module        | As the system entry, it parses the command line and connects the data collection and analysis modules as well as the instrumentation. | CommandParser, EventRouter | DoLaunch, SetPreloadEnv | Parses the customer's CLI configuration; EventRouter::Route routes events uniformly to EventHandler for three-stage processing (UpdateMemoryState → DispatchToAnalyzers → CleanupMemoryState).  |

#### 2.1.4 Software Implementation Unit Design

**UML class diagram**

![image](./figures/96abcebd-f98d-4594-9856-17ea7aac212c.png)
The class diagram is divided into three parts: data collection (green part), data analysis (red part), and framework (yellow part).

 * Data collection: Data collection currently includes LD_PRELOAD hijacking (Hooks), MSTX instrumentation (MstxManager), and reporting from the runtime and driver (kernel data in Hooks). The EventTraceManager class is used to determine whether data needs to be collected (including the shadow collection mode). If data needs to be reported, the EventReport interface is invoked to report the data to the framework (Process::SendEvent → EventRouter::Route). You can use the msmemscope_python module to set the collection scope and collection items.
 * Data analysis: Currently, the analysis module mainly includes leak analysis (HalAnalyzer), memory pool analysis (StepInnerAnalyzer), memory block monitoring (OpExecuteWatch), memory decomposition (DecomposeAnalyzer), inefficient pattern identification (InefficientAnalyzer), and data dump (Dump). All analyzers receive events in a unified manner through the EventDispatcher subscription mode, replacing the original hard-coded switch-case dispatch in Process::SendEvent and the self-built subscription mechanisms of MstxAnalyzer/PyStepManager.
 * Framework module: Parses common Linux command lines (ClientParser), connects the data collection and analysis modules (Process, EventRouter, EventDispatcher), and the communication module (server and client). EventRouter is a stateless event routing singleton, and EventHandler is split into three stages: UpdateMemoryState → DispatchToAnalyzers → CleanupMemoryState.
 * Tool modules: Not shown in the figure; mainly log modules, string processing, numerical calculation, and file reading and writing.

### 2.2 Interfaces

#### 2.2.1 Overall Design

The interfaces are divided into three parts:

 * External interfaces: The memory tool has two types of external interfaces: the command line interface and the Python interface. These are the interfaces directly perceived by customers, and they must remain stable and compatible.
 * External interfaces of internal modules: interfaces from major internal modules to other modules, which are critical to a stable software architecture. The interfaces must be abstract and extensible. This section focuses on these interfaces.
 * Internal interfaces within a module: this part describes how the internal interfaces of a module are organized to implement its specific functions.

#### 2.2.2 Design Objectives

 * External interfaces must be orthogonal, easy-to-use, and compatible.
 * Stable interfaces are abstracted based on the main functions of the module. For the collection module, the external interfaces remain unchanged after collection items are added, deleted, or modified. The analysis module supports dynamic addition, deletion, and modification of analysis algorithms.

#### 2.2.3 Design Constraints

NA

#### 2.2.4 Technical selection

Large model training and inference scripts are generally written in Python, so the Python interface must be supported. In addition, some device-side inference scenarios have no Python environment, so the command line interface must also be supported.

#### 2.2.5 Software Unit

The following describes the main interfaces based on the framework module, data collection module, and data analysis module.

##### 2.2.5.1 Framework module

1. Interface Description

    ```text
    The framework module provides the following functions (interfaces):
    * Parses Linux commands and generates data collection and analysis configurations.
    * Forks a subprocess to start the customer script.
    * Provides inter-process communication interfaces, including server and client read/write functions and message packing and unpacking functions.
    * Provides the message forwarding mechanism to forward messages from the data collection module to the data analysis module.
    ```

2. Interface List

    ```text
    Interface name: UserCommand Parse(int32_t argc, char **argv)
    Interface function: Parses the command line and generates configurations.
    Direction: from the command line input to the framework module
    Input parameter: number of command line parameters and their values.
    Output parameter: N/A.
    Return value: configurations obtained after parsing, including the data to be collected and the analysis algorithm.
    Precautions: Command line input must comply with the preset rules. Otherwise, parsing fails, the flow terminates, and the help information is printed.
    ```

    ```text
    Interface name: void Process::Launch(const std::vector<std::string> &execParams)
    Interface function: Forks a process and works with execvpe to start the customer script. (The LD_PRELOAD variable must be set before this.)
    Direction: internal important interface of the framework module
    Input parameter: command and input parameters of the customer script.
    Output parameter: N/A.
    Return value: N/A.
    Precautions: After the customer subprocess is started, the main process enters the waiting state until the subprocess finishes normally or exits abnormally.
    ```

    ```text
    Interface name: int ServerProcess::Notify(std::size_t clientId, const std::string& msg)
    Interface function: Sends data through shared memory.
    Direction: from the server to the client
    Input parameter: ID of the client that needs to receive data and the data packet.
    Output parameter: N/A.
    Return value: size of the sent data packet (>= 0: sent successfully, with the return value indicating the actual number of bytes sent; < 0: sending failed).
    Precautions: If the data packet fails to be sent, a corresponding maintainability mechanism or resending mechanism is required. (The ClientProcess has a symmetric interface, which is not described here.)
    ```

    ```text
    Interface name: int ServerProcess::Wait(std::size_t clientId, std::string& msg);
    Interface function: Receives data through shared memory.
    Direction: from the client to the server
    Input parameter: ID of the client that needs to receive data and the data packet.
    Output parameter: N/A.
    Return value: size of the received data packet (>= 0: received successfully, with the return value indicating the actual number of bytes received; < 0: receiving failed).
    Precautions: If the data packet fails to be received, a corresponding maintainability mechanism or resending mechanism is required. (The ClientProcess has a symmetric interface, which is not described here.)
    ```

    ```text
    Interface name: void Process::MsgHandle(size_t &clientId, std::string &msg)
    Interface function: This interface unpacks the data packets sent from the client to the server and performs first-level dispatch. Log messages are forwarded to the log module for processing, and record messages are forwarded to the record processing module.
    Direction: from the client to the server
    Input parameter: ID of the client that needs to receive data and data packets.
    Output parameter: N/A
    Return value: N/A
    Precautions: When multiple clients send messages to the server concurrently, the unpacking buffer of each pipe must be independent to avoid mutual impact.
    ```

    ```text
    Interface name: bool EventRouter::Route(std::shared_ptr<EventBase> event)
    Interface function: Stateless event routing entry point, shared by the CLI and Python API modes. Internally delegates to EventHandler for three-stage processing.
    Direction: internal of the framework module
    Input parameter: event
    Output parameter: N/A
    Return value: N/A
    Precautions: Events reported by all data collection modules enter the framework layer uniformly through this interface, replacing the original hard-coded switch-case dispatch in Process::SendEvent.
    ```

    ```text
    Interface name: void EventHandler(std::shared_ptr<EventBase> event)
    Interface function: Event processing orchestration function, executed internally in three stages in sequence:
            UpdateMemoryState (updates memory block state tracking, including shadow event processing)
            → DispatchToAnalyzers (dispatches to all registered analyzers through EventDispatcher)
            → CleanupMemoryState (cleans up memory block states whose lifecycle has completed).
    Direction: internal of the framework module (invoked by EventRouter::Route)
    Input parameter: event
    Output parameter: N/A
    Return value: N/A
    Precautions: After a shadow event is processed in the UpdateMemoryState stage, the subsequent dispatch and cleanup are skipped.
    ```

    ```text
    Interface name: void EventDispatcher::DispatchEvent(std::shared_ptr<EventBase>& event, MemoryState* state)
    Interface function: This interface is used to uniformly distribute the data events received by the framework module. All analyzers (Dump, DecomposeAnalyzer, InefficientAnalyzer, HalAnalyzer, and StepInnerAnalyzer) receive events through this interface.
    Direction: from the framework module to the analysis module
    Input parameter: data record event and memory block buffer.
    Output parameter: N/A
    Return value: N/A
    Precautions: Events are forwarded only to registered analyzers; unregistered analyzers do not receive events.
    ```

    ```text
    Interface name: void EventDispatcher::Subscribe(const SubscriberId& id, const std::vector<EventBaseType>& eventTypes, const Priority& priority, const HandlerFunc& func)
    Interface function: This interface is used by the analyzer to send the registration request to the data forwarding module.
    Direction: from the analysis module to the framework module
    Input parameter: ID of the analyzer, event types to be monitored, priority of the notification, and callback function.
    Output parameter: N/A
    Return value: N/A
    Precautions: Events are forwarded only to registered analyzers; unregistered analyzers do not receive events. In addition, forwarding follows a priority controlled by the priority parameter.
    ```

    ```text
    Interface name: void EventDispatcher::UnSubscribe(const SubscriberId& id)
    Interface function: The analyzer uses this interface to deregister from the data forwarding module.
    Direction: from the analysis module to the framework module
    Input parameter: ID of the analyzer.
    Output parameter: N/A
    Return value: N/A
    Precautions: N/A
    ```

##### 2.2.5.2 Data acquisition module

1. Interface Description

    ```text
    The data collection module provides the following functions (interfaces):
    * Hook interface for each data collection item
    * Interface for controlling whether the system currently needs to collect data and which data to collect
    * Interface for reporting data to the framework module.
    ```

2. Interface List

    ```text
    Interface name: drvError_t halMemAlloc(void **pp, unsigned long long size, unsigned long long flag);
    drvError_t halMemFree(void *pp);
    Interface description: Intercepts device memory allocation and usage at the HAL layer.
    Direction: driver -> tool
    Input parameters: address, size, and flag. The flag contains information such as the module ID and memory attributes.
    Output parameter: N/A
    Return value: Driver error code.
    Precautions: N/A
    ```

    ```text
    Interface name: atb::Status _ZN3atb6Runner7ExecuteERNS_17RunnerVariantPackE(atb::Runner* thisPtr, atb::RunnerVariantPack& runnerVariantPack)
    Interface description: This interface is used to hijack the ATB op execution interface and obtain the ATB op execution information.
    Direction: atb -> tool
    Input parameters: runner instance pointer and input and output information related to the op.
    Output parameter: N/A
    Return value: ATB error code.
    Precautions: N/A
    ```

    ```text
    Interface name: void _ZN3atb9StoreUtil15SaveLaunchParamEPvRKN3Mki11LaunchParamERKSs(aclrtStream stream, const Mki::LaunchParam& launchParam, const std::string& dirPath)
    Interface description: This interface is used to hijack the ATB kernel execution interface and obtain the ATB kernel execution information.
    Direction: atb -> tool
    Input parameters: stream status, operator input and output information, and operator information.
    Output parameter: N/A
    Return value: N/A
    Precautions: N/A
    ```

    ```text
    API name: aclError aclInit(const char *configPath)
    aclError aclFinalize()
    API description: Hijacks the ACL initialization and termination APIs.
    Direction: runtime -> tool
    Input parameter: ACL path information
    Output parameter: N/A
    Return value: N/A
    Precautions: N/A
    ```

    ```text
    API name: rtError_t rtKernelLaunch(const void *stubFunc, uint32_t blockDim, void *args, uint32_t argsSize, rtSmDesc_t *smDesc, rtStream_t stm)
    API function: Hijacks the kernel launch-related APIs. (There are several similar APIs, which are not described here.)
    API direction: runtime -> tool
    Input parameter: operator registration function, blockdim, output information, stream status, etc.
    Output parameter: runtime error code.
    Return value: N/A.
    Precautions: N/A.
    ```

    ```text
    Interface name: bool EventTraceManager::IsNeedTrace(EventBaseType type)
    Interface function: Determines whether a collection item needs to be collected.
    Interface direction: inside the collection module
    Input parameter: record type
    Output parameter: N/A
    Return value: Boolean value.
    Precautions: N/A.
    ```

    ```text
    Interface name: bool EventReport::SendEvent(std::shared_ptr<EventBase> event)
    Interface function: Sends a collection item from the data collection module to the framework module.
    Interface direction: internal of the collection module
    Input parameter: detailed information of the record.
    Output parameter: N/A
    Return value: Boolean value.
    Precautions: N/A.
    ```

    ```text
    Interface name: bool EventTraceManager::ShouldCollectShadowEvents()
    Interface function: Determines whether the shadow collection mode should currently be entered. It depends only on whether
            the state is NOT_IN_TRACING and alloc or free events have been configured.
    Direction: internal of the collection module
    Input parameter: N/A
    Output parameter: N/A
    Return value: Boolean value; true indicates that shadow events should be collected.
    Precautions: In shadow mode, hooks report only addr, size, poolType, and device, and do not collect call stacks.
    ```

    ```text
    Interface name: TraceMode DetermineTraceMode()
    Interface function: Uniformly determines the current tracing mode (NORMAL = normal collection including call stacks, SHADOW = shadow collection with a minimal data set, SKIP = no collection).
            It is called by all hook entry points in a unified manner, eliminating the repeated three-branch judgment logic.
    Direction: internal of the collection module
    Input parameter: N/A
    Output parameter: N/A
    Return value: TraceMode enumerated value.
    Precautions: In NORMAL mode, complete information such as call stacks continues to be collected. In SHADOW mode, only the minimal data set is reported.
    ```

    ```text
    Interface name: void EventTraceManager::PromoteHistoricalStates()
    Interface function: When msmemscope.start() is called, traverses all MemoryState objects with shadow markers:
            for blocks with isShadowCreated, synthesizes MALLOC events and writes them to disk; for blocks with isShadowFreed, synthesizes FREE events, writes them to disk, and cleans up the state.
    Direction: internal of the collection module (triggered by SetTraceStatus(IN_TRACING))
    Input parameter: N/A
    Output parameter: N/A
    Return value: N/A.
    Precautions: It must be called before status_ switches to IN_TRACING. Historical promotion events are only written to disk and do not trigger analyzers.
    ```

##### 2.2.5.3 Data Analysis Module

1. Interface Description

    ```text
    The data analysis module provides the following functions (interfaces):
    * Entry of the analysis module (abstract interface)
    * Entry of each analyzer (specific interface)
    ```

2. Interface List

    ```text
    Interface name: void AnalyzerBase::EventHandle(std::shared_ptr<EventBase>& event, MemoryState* state) = 0;
    Interface description: External abstract interface of the analysis module
    Direction: from the framework module to the analysis module
    Input parameter: information about the currently received event
    Output parameter: N/A
    Return value: N/A
    Precautions: N/A
    ```

    ```text
    Interface name: void Dump::EventHandle(std::shared_ptr<EventBase>& event, MemoryState* state)
    Interface description: Main interface of the dump module
    Direction: from the framework module to the analysis module
    Input parameter: information about the currently received event
    Output parameter: N/A
    Return value: N/A
    Precautions: N/A
    ```

    ```text
    Interface name: void InefficientAnalyzer::EventHandle(std::shared_ptr<EventBase>& event, MemoryState* state)
    Interface description: Main interface for identifying the inefficient memory mode
    Direction: from the framework module to the analysis module
    Input parameter: information about the currently received event
    Output parameter: status of the memory block
    Return value: N/A
    Precautions: N/A
    ```

    ```text
    Interface name: void DecomposeAnalyzer::EventHandle(std::shared_ptr<EventBase>& event, MemoryState* state)
    Interface description: Main interface for memory decomposition
    Direction: from the framework module to the analysis module
    Input parameter: information about the currently received event
    Output parameter: status of the memory block
    Return value: N/A
    Precautions: N/A
    ```

### 2.3 Algorithm Implementation

#### 2.3.1 Design Objectives

The main algorithm in this component is the memory comparison in the data analysis module. The goal of this function is to identify the differences in the memory used by the same model parameters across different CANN, PyTorch, and MindSpore versions.

#### 2.3.2 Design Constraints

1. The algorithm must accurately compare the memory usage before and after the same kernel is invoked, and calculate the difference.
2. The algorithm must be able to identify and locate the key differences between different versions of data when different kernels are invoked.
3. The algorithm must achieve efficient, stable, and scalable performance while ensuring precision and recall.

#### 2.3.3 Technical selection

For this algorithm, the core challenge is to accurately identify and locate the kernel invocation differences between different versions of data. The ideal result should be similar to the diff function in Git: efficiently identifying the kernel call locations that are added, deleted, or reordered in the two copies of data.

Considering that data between versions is usually highly similar, with only a few kernel launches added, deleted, or reordered, the Myers algorithm is a particularly suitable core difference comparison strategy. When sequence similarity is high and the difference is small (that is, the minimum edit distance D is small), the time complexity is O(ND), where N is the sum of the lengths of the two sequences and D is the minimum edit distance, which is far better than the O(N2) complexity of the traditional dynamic programming method. In actual scenarios, kernel invocations are basically identical across versions, with only local changes, which fits the optimal application scenario of the Myers algorithm. It therefore achieves efficient and accurate difference locating, balancing performance and precision.

#### 2.3.4 Algorithm Implementation

**Memory comparison flowchart**

![image](./figures/71dcaade-e055-40e4-901c-ad2e4d5766a3.png)

1. Parse the command line parameters for comparison and read the corresponding data from the CSV file, then extract the kernel launch data for comparison.
2. The Myers algorithm compares the KernelLaunch names in the two files. The core of this algorithm is to transform the text sequence comparison problem into a path search problem on an edit graph. After the optimal graph path of the two sequences is constructed, the result is obtained by backtracking from the end point. The path contains the positions where kernel names are the same and where they differ. When backtracking to each point, the memory change data is looked up and calculated based on the KernelLaunch ID.
3. Finally, save the recorded memory change data of each kernel to the comparison result file.

**Myers algorithm graph construction path flowchart**

![image](./figures/cbdaa896-d55d-45d3-9b4a-f3b0ec895e52.png)

First, the algorithm builds texts A `[a, b, c, d]` (length m) and B `[e, f, g, h]` (length n) into an m*n grid. The horizontal axis represents positions in text A, and the vertical axis represents positions in text B. Each point `(x, y)` in the grid indicates that the first x elements of A and the first y elements of B have been compared. Every step of a path from the start point `(0, 0)` to the end point `(m, n)` corresponds to one edit operation:

 * Moving one step to the right means deleting an element from A, that is, the element names in A differ.
 * Moving one step down means inserting an element from B, that is, the element names in B differ.
 * Moving one step along the diagonal means A and B have the same element name.

At the same time, the algorithm introduces the concept of the k-line (`k=x-y`), and `d` indicates the number of steps moved to the right or down. The ultimate goal is to find the shortest path from `(0, 0)` to `(m, n)`. When constructing the optimal graph path, the Myers algorithm initializes the distance and path data, records the farthest x coordinate reachable on each k-line, increases the distance d, and searches new k-lines (ranging from -d to d, with a step of 2), calculating the farthest reachable coordinates on each k-line until the end point is found. A snake node represents a diagonal node, where the texts of the two sequences at that position are the same; a Diff node represents a difference node, where the texts of the two sequences at that position are different.

### 2.4 Security Implementation Design

#### 2.4.1 Security Design Objectives

> The tool is mainly used to run customer training and inference scripts, dump data related to memory behavior, and analyze the data. The main security design objective of the tool is to collect memory behavior while ensuring that the customer's training and inference scripts run completely; the collected data must meet confidentiality requirements, and tool availability must be maintained. The security items involved include protection against external file input, security verification of generated files and logs, the use of secure hash algorithms, and memory access security.

#### 2.4.2 Security Design Context

> The northbound interfaces of the tool mainly include the commands entered by customers, the Python interfaces, and file input and output. For the Python interface and command line, parameter validity is verified at the entry; file input and output are protected according to security requirements.
> On the southbound side, the tool involves components such as the runtime, driver, PyTorch, MindSpore, and ATB. It traces their memory behavior and exposes the obtained data to customers after the data is sanitized.

#### 2.4.3 Identification of High Risks

##### 2.4.3.1 Identification of High-Risk Modules

> List modules that are considered high risk and describe why they are considered high risk.

| Module name                       | Module Function Description                                                   | Analysis of High-Risk Modules in the Design Domain            | Corresponding code directory       | Language Type | Remarks |
| --------------------------------- | ----------------------------------------------------------------------------- | ------------------------------------------------------------- | ---------------------------------- | ------------- | ------- |
| Parameter parsing module          | Parses and records command line parameters.                                     | Verify the correctness of the input parameters.               | framework/client_parser.cpp        | C++           |         |
| File read-in and write-out module | Reads and writes files                                                        | Verifies the file path, permission, type, and content validity. | utility/path.cpp                   | C++           |         |
| Hash calculation module           | Performs hash operations on the tensor binaries dumped to disk.               | Secure hash algorithms must be used to prevent cracking.      | utility/calculate_data_check_sum.h | C++           |         |

##### 2.4.3.2 High-Risk API Identification

> List the APIs that are considered high-risk and describe why they are considered high-risk.

| High-risk API                                | Interface Description                                                                                          | Analysis of High-Risk Interface Functions                                                                                | Corresponding code directory       | Language Type | Remarks |
| -------------------------------------------- | -------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------ | ---------------------------------- | ------------- | ------- |
| ClientParser.Parse                           | Parses command parameters and completes initial configuration.                                                 | The validity of each command line input must be verified, and customer input must be controlled through an allowlist. | framework/client_parser.cpp        | C++           |         |
| CheckIsValidInputPath/CheckIsValidOutputPath | Verifies the paths of input and output files, including readability, path length, soft links, and permissions. | Verifies the validity of the input and output files.                                                                     | utility/path.cpp                   | C++           |         |
| CalculateDataCheckSum64                      | Calculates the hash value of tensor values.                                                                    | A secure hash algorithm is used to prevent cracking.                                                                     | utility/calculate_data_check_sum.h | C++           |         |

#### 2.4.4 Code Implements Security Prevention Processing

> For each identified high-risk module and API, describe the security protection measures to be taken in detail.

High-risk module security hardening

**1. Data protection**
    Customer privacy data is not involved.

**2. Module Dependencies and Third-Party Libraries**
    For input to the northbound interfaces, unified validation is performed in interfaces such as ClientParser.Parse/CheckIsValidInputPath/CheckIsValidOutputPath, preventing pollution of the internal running environment. On the southbound side, data is normalized in each hijacking interface to ensure that the data dumped to disk is consistent and valid.

**3. Error Handling**
    If command line input parameter validation fails, the help information is printed for the customer and the program terminates.<br>
    The input file path, permissions, soft links, illegal characters, writability, owning group, and owner are verified. If verification fails, the process exits and no further operations are performed.<br>
    Output files are dumped to disk with permissions of 750 for folders, 640 for files, and 400 for read-only files. If dumping fails, the tool generates a log indicating the current exception.<br>
    If an error occurs when the hash algorithm is used, the program stops immediately and a corresponding message is printed in the log module.

**4. Log audit**

1. When all functions are normal, no ERROR- or WARNING-level information should be printed.
2. Do not print in loops or high-frequency APIs, to avoid flooding the screen with massive output.
3. Control the number of debug logs; do not print massive logs that mask important information.

### 2.5 Developer Test Model

#### 2.5.1 Design Objectives

Developer self-testing is a key step toward high-quality software release. Generally, functions are covered through white-box and black-box testing.

 * White-box test objective: line coverage greater than 80% and branch coverage greater than 60%; in addition, a FUZZ testing project is added to verify the code before it is committed to the repository.
 * Black-box test objective: build the smoke platform, run the full set of test cases before version release, and complete basic test cases before code is committed to the repository.

#### 2.5.2 Design Constraints

A test directory is added under the home directory for white-box test guarding. The code is mainly C++, and the gtest framework is used. For black-box testing, a new code repository is added to integrate smoke code and test cases.

#### 2.5.3 Testability Design

 * White-box test: based on the gtest framework and the mock mechanism, most code interfaces can be covered. A few private interfaces cannot be accessed directly; this can be addressed by replacing macro definitions, meeting the white-box test coverage requirements of the PDU.
 * Black-box test: test suites are divided based on major function blocks, and test cases are added based on features. The smoke environment is started through the Python interface, and test suites and test cases can be selected. If a test case fails, the running of other test cases is not affected.

#### 2.5.4 Layered Test

Generally, testing is divided into three modules: unit test (UT), interface test (IT), and system test (ST). Due to the particularity of the tool, its interfaces are relatively few and can be directly covered by the UT, so testing here is divided into two layers: UT and ST. The UT guards against logic errors in code units and intercepts problems at the front end, ensuring that a large number of problems are found and resolved before the code is deployed to boards. The ST is an end-to-end test, which is also the most important for the tool. The smoke test is also divided into two layers: level 1 guards the main path of most functions (more than 80%) with high efficiency (minute-level), and serves as verification before large-granularity code is committed to the repository; level 2 provides complete test case guarding, covering all test cases and analysis, and is performed before each version release and iteration handover to testing.

#### 2.5.5 Key test technical solution

The test technical solution is described from the white-box and black-box perspectives.

1. Test engineering design
   The UT directory (test) is at the same level as the source code directory (csrc), and its internal subdirectories are symmetric with the functional code.

    ```text
    msmemscope
    |-- build
       |-- build.py
    |-- csrc
       |-- framework
       |-- event_trace
       |-- analysis
       |-- main.cpp
    |-- output
       |-- bin
          |-- msmemscope
    |-- test
       |-- framework
       |-- event_trace
       |-- analysis
       |-- test_main.cpp
    ```

    The smoke project directory contains the msMemScope deliverable directory (`msmemscope`), the smoke case source code directory (`src`), the test script directory (`testfile`), and the output and log directory (`workbench`). The subdirectories under workbench correspond one-to-one with test suites, facilitating fault locating.

   ```text
   smoke
   |-- msmemscope
      |-- output
   |-- src
      |-- test_suit
      |-- utils
   |-- testfile
      |-- csvfile
      |-- scripts
   |-- workbench
    ```

2. Physical design
   Not applicable.
3. White-box running environment
   The white-box running environment can be a common Linux environment; both the source code and the test project can be compiled from source. The ST needs to run on an Ascend server.
   Depending on the script, up to eight NPU cards may be required; there is no requirement on the chip model.
4. Test double design
   In the white-box test, functions such as dlopen and dlsym must be mocked. Otherwise, they return failure in a common Linux environment without the Ascend environment, and most test scenarios cannot be covered.

## 3. Running view

### 3.1 Interaction Model

#### 3.1.1 Design Objectives

The tool provides two functions: data collection and data analysis, which are connected and bridged by the framework module. Collection and analysis run in different processes, and data and scheduling do not affect each other. The framework module provides shared-memory inter-process communication to maximize interaction efficiency.

#### 3.1.2 Design Constraints

NA

#### 3.1.3 Interaction Model Design

**Sequence Diagram**
After the customer enters the corresponding command line, the framework module parses the parameters entered by the customer, forks the subprocess, and starts the program under test in the subprocess. While the program under test is running, the hijacking module in `event_trace` intercepts and records the memory events in the program under test, and sends the data to the framework module. The framework module cleans the data and forwards it to the corresponding analysis module for analysis. Specifically, the inter-step comparison mode is processed offline and does not involve the data collection process. In addition, if the watch function is used, since it does not require data aggregation, its judgment and dumping are handled by the client module. The figure below shows the overall running design.

![image](./figures/a208c7b1-ef2d-4361-aa6e-f46e956f5d8e.png)

### 3.2 Concurrency Model

#### 3.2.1 Design Objectives

Currently, a single-server, multiple-client interaction mode is used. Multiple clients (usually one client corresponds to one NPU card) send messages to the server concurrently. The design must ensure that when processing highly concurrent client messages, the communication module can read and write data in an orderly and efficient manner without data loss, and that a fault tolerance mechanism is in place.

#### 3.2.2 Design Constraints

Currently, the shared memory is designed to be 200 MB (based on historical experience). When system memory is insufficient, the maximum available remaining memory is used.

#### 3.2.3 Concurrent Model Design

Each NPU card corresponds to one client that reports data, and the tool process acts as the server to receive and aggregate data from all cards for analysis. **Therefore, the concurrency model is designed as a multi-producer, single-consumer model. Shared memory plus a lock-free queue is considered the most efficient inter-process communication mode, and is also the communication mode adopted by this component.** As shown in the following figure, the shared memory is divided into two segments. The first segment carries the configuration request messages sent from the server to the client, and the global configuration is performed only once. The other segment carries data sent from the client to the server, where multiple NPU processes may write to the shared memory at the same time. A lock-free queue combined with atomic variables is used to ensure that writes from multiple NPUs do not conflict. The server uses a resident thread to read data: each time one more item is written, the tail moves one position forward; each time one item is read, the head moves one position forward; when head=tail, the queue is considered empty.
![image](./figures/511a0c05-0460-4695-95cb-d5841afb00c2.png)
