# Architecture Document: Iceberg Schema Evolution Tool


## 1. Executive Summary

The **Iceberg Schema Evolution Tool** is a robust infrastructure-as-code (IaC) utility designed to manage the lifecycle of Apache Iceberg tables. It adopts a **declarative** paradigm, similar to Terraform or Kubernetes, where engineers define the *desired state* of a dataset (in SQL or YAML), and the tool automatically computes and applies the minimal necessary changes to reach that state.

This architecture prioritizes safety, idempotency, and correctness by leveraging **PySpark** for strict local validation and **PyIceberg** for ACID-compliant remote execution.

---

## 2. Architectural Principles

1.  **Declarative over Imperative:** Users define *what* the table should look like (e.g., "Table `users` has columns A, B, C"), not *how* to get there (e.g., "ALTER TABLE users ADD COLUMN C").
2.  **Safety & Validation:** No change is applied to the production catalog without first being validated syntactically and semantically in an isolated local environment.
3.  **Idempotency:** The execution pipeline allows re-running the same configuration multiple times without side effects.
4.  **Transactional Integrity:** All schema updates are applied via Iceberg transactions, ensuring atomic "all-or-nothing" success.
5.  **Auditability:** Every change is computed as a structured "Diff" that can be previewed (Dry Run) and logged before execution.

---

## 3. System Context (C4 Level 1)

This diagram illustrates how the tool fits into the broader data platform ecosystem.

```mermaid
graph TB
    %% --- STYLING (Mimic C4 Colors) ---
    classDef person fill:#08427b,color:#fff,stroke:none,rx:50,ry:50;
    classDef system fill:#1168bd,color:#fff,stroke:none,rx:10,ry:10;
    classDef ext_system fill:#999999,color:#fff,stroke:none,rx:10,ry:10;
    classDef container fill:#438dd5,color:#fff,stroke:none,rx:10,ry:10;
    
    %% --- NODES ---
    
    %% Top Node
    git("Version Control<br/>(SQL/YAML)"):::ext_system

    %% Bottom Layer Container
    subgraph Execution_Flow [Execution Flow]
        direction LR
        
        eng(Data Engineer):::person
        tool(Schema Evolution Tool):::system
        
        %% Grouping the storage together
        subgraph Env Infrastructure
            direction TB
            catalog("Target Catalog<br/>(Iceberg/JDBC)"):::ext_system
            s3("Object Storage<br/>(S3/MinIO)"):::ext_system
        end
    end

    %% --- RELATIONS ---
    
    %% Vertical Links (The Pyramid Shape)
    eng -- "Commits DDLs" --> git
    git -- "Reads Definitions" --> tool

    %% Horizontal Links (The Workflow)
    eng -- "Triggers (CI/CD)" --> tool
    tool -- "Applies Transactions" --> catalog
    tool -- "Reads Metadata" --> s3

    %% Fix styling for lines
    linkStyle default stroke:#666,stroke-width:2px;
```

---

## 4. Container Diagram (C4 Level 2)

This view details the internal processing pipeline, highlighting the architectural separation between **Local State Construction** (where the 'Desired State' is validated and built using a transient PySpark + SQLite environment) and **Remote State Execution** (where the diff is applied atomically using the PyIceberg SDK).

```mermaid
graph TB
    %% --- STYLING ---
    classDef container fill:#438dd5,color:#fff,stroke:none,rx:5,ry:5;
    classDef external fill:#999999,color:#fff,stroke:none,rx:5,ry:5;
    classDef decision fill:#f0ad4e,color:#fff,stroke:none,rx:2,ry:2;
    classDef output fill:#5cb85c,color:#fff,stroke:none,rx:5,ry:5;

    %% --- NODES ---

    %% 1. SOURCE
    git("Source of Truth<br/>(Git: .sql / .yaml)"):::external

    %% 2. CLI TOOL INTERNALS
    subgraph Tool_Boundary [Schema Evolution Tool]
        direction TB
        
        %% Step 1: Build Desired State
        %% The Catalog *is* the builder. It takes raw files and turns them into a Table Object.
        local_catalog("Local Catalog (SQLite)<br/>(PySpark Session)"):::container
        
        %% Step 2: Compare
        comparator("Schema Comparator<br/>(Python Diff Engine)"):::container
        
        %% Step 3: Branching Logic
        mode_check{"Execution Mode?"}:::decision
        
        %% Step 4a: Execution
        executor("Native Executor<br/>(PyIceberg SDK)"):::container

        %% Step 4b: Reporting
        console("Console Output<br/>(Plan Preview)"):::output
    end

    %% 3. TARGET
    subgraph Infrastructure [Target Environment]
        direction TB
        target("Target Catalog<br/>(JDBC/Postgres + MinIO)"):::external
    end

    %% --- RELATIONSHIPS ---

    %% 1. Ingest
    git -- "1: Reads & Parses DDLs" --> local_catalog

    %% 2. Build & Diff
    local_catalog -- "2: Extracts 'Desired' Objects" --> comparator
    target -. "3: Fetches 'Current' Objects" .-> comparator

    %% 3. Plan & Decision
    comparator -- "4: Generates Evolution Plan" --> mode_check

    %% 4. Branching
    mode_check -- "If Dry-Run" --> console
    mode_check -- "If Apply" --> executor

    %% 5. Commit
    executor -- "5: Applies Atomic Update per Object (DB/Table)" --> target

    %% --- LINK STYLING ---
    linkStyle default stroke:#666,stroke-width:2px;
```

---

## 5. Detailed Component Design

### 5.1 The Processing Pipeline
The architecture decouples **Definition Validation** from **Production Execution**, ensuring that invalid schemas never reach the target environment.

#### Phase 1: Local State Construction (The "Desired State")
Before communicating with the production catalog, the tool hydrates a **transient local environment**.
* **Component:** `Local Catalog (SQLite)` driven by a PySpark session.
* **Process:**
    1.  **Schemas reading:** Reads definitions from Git (`.sql` files or `.yaml` schemas).
    2.  **Schemas materialization:** Executes these definitions against a temporary, embedded SQLite Iceberg catalog.
* **Purpose:** This serves as the **Validation Layer**. It proves that the user's SQL/YAML is syntactically valid and logically sound (e.g., partition columns exist in the schema) by letting the Spark engine try to "build" it locally first.
* **Output:** A fully hydrated **Iceberg Table Object** representing the "Desired State."

#### Phase 2: Differential Analysis (The "Comparator")
* **Component:** `Schema Comparator` (Python Diff Engine).
* **Logic:** The engine compares the **Desired State** (from Phase 1) against the **Current State** (fetched from the Target Catalog).
* **Detection:** It identifies specific drift types:
    * **Safe Evolution:** Adding optional columns, updating documentation.
    * **Breaking Changes:** Dropping columns, changing types.
    * **Partitioning/Sorting:** Changes to physical layout strategies.
* **Output:** An **Evolution Plan** detailing every operation required to sync the states.

#### Phase 3: Execution Strategy (Dry Run vs. Apply)
* **Decision Node:** The tool checks the execution mode before proceeding.
    * **Dry Run:** The Evolution Plan is printed to the console for review, with the destructive changes first. `--report-out` also writes it as a Markdown report. No changes are made.
    * **Apply:** The plan is passed to the **Native Executor**.
* **Component:** `Native Executor` (PyIceberg SDK).
* **Mechanism:** It translates the plan into atomic Iceberg Transaction API calls (e.g., `update_schema().add_column(...)`).
* **Safety:** It does **not** generate or execute raw SQL strings against the target, eliminating SQL injection risks and syntax errors during deployment.

For trust boundaries, least-privilege access per mode and credential handling, see the
[security model](security.md).

### 5.2 Handling Input Formats
The tool treats both SQL and YAML as first-class citizens:
* **SQL (`.sql`):** Parsed as standard DDL (`CREATE TABLE ...`). Ideal for teams who prefer "Code as Configuration" and standard SQL syntax.
* **YAML (`.yaml`):** Parsed via `PyYAML` and validated against a JSON Schema. Converted internally to table definitions. Ideal for CI/CD pipelines that require strict structural enforcement (e.g., mandatory metadata tags).

---

## 6. Supported Evolution Operations

| Resource | Change Type | Handling | Notes |
| :--- | :--- | :--- | :--- |
| **Schema** | `Add Column` | ✅ Auto-Apply | Safe operation. |
| **Schema** | `Drop Column` | ⚠️ Warn & Apply | Requires explicit allow flag (safety gate). |
| **Schema** | `Rename` | ✅ Auto-Apply | Metadata operation only. |
| **Schema** | `Type Promotion` | ✅ Auto-Apply | E.g., `int` -> `long`. |
| **Schema** | `Nested Field` | ✅ Auto-Apply | Struct fields (also in list elements and map values) are matched by name and added, dropped (allow flag) or promoted by path. |
| **Schema** | `Kind / Map Key Change` | ❌ Fails | E.g., `struct` -> `string`: Iceberg cannot change it in place. |
| **Partitioning** | `Update Spec` | ✅ Auto-Apply | Iceberg supports partition evolution (old data remains). |
| **Properties** | `Update/Remove` | ✅ Auto-Apply | Updates `TBLPROPERTIES`. |
| **Sort Order** | `Create` | ✅ Auto-Apply | Supported on table creation. |
| **Sort Order** | `Update` | ❌ Manual | Complex to automate safely; currently flagged as manual intervention. |

---

## 7. Key Design Decisions

### ADR-001: Why PySpark for Validation?
**Decision:** Use PySpark with a local catalog to parse inputs.
**Rationale:** Implementing a robust SQL parser (supporting `CREATE TABLE`, `PARTITIONED BY`, `TBLPROPERTIES` with complex types like `MAP<STRING, STRUCT<...>>`) is incredibly difficult. Spark is the de-facto standard for Iceberg SQL. By asking Spark to compile the DDL locally, we get "compiler-grade" validation for free.

### ADR-002: Why PyIceberg for Execution?
**Decision:** Use PyIceberg library calls instead of sending `ALTER TABLE` SQL strings to a remote Spark cluster.
**Rationale:**
1.  **Speed:** PyIceberg interacts directly with the metadata (Catalog/S3). It does not need to spin up a heavy Spark driver/executor DAG.
2.  **Atomicity:** PyIceberg offers a dedicated Transaction API (`update_schema()`, `commit_transaction()`) which guarantees ACID compliance. Sending raw SQL strings relies on the receiving engine's stability.

### ADR-003: No Audit Table
**Decision:** Do not maintain a `schema_migrations` audit table (Flyway style).
**Rationale:** The State-Based approach relies on the Iceberg Snapshots and Metadata as the source of truth. If the Git definition matches the Catalog definition, the system is consistent. An external audit table introduces a "split-brain" risk where the log says a migration ran, but the catalog update actually failed.
