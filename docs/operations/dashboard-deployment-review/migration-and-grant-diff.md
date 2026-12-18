# 精确迁移与权限差异（只读快照基线）

基线：2026-10-29，cardbi_local_validation，head 20261020_l02。仅生成文件，没有执行。

## 迁移顺序

- 20261026_l03：新增13表；源码SHA256 `ed862c88d923626cd042d27c2dcd234efa1382b18ce8712f4bcb0338fd9a6d14`。
  - `local_dashboard_dataset`
  - `local_dashboard_bucket`
  - `local_dashboard_build`
  - `local_dashboard_dependency`
  - `local_dashboard_input`
  - `local_dashboard_pointer`
  - `local_dashboard_build_freeze`
  - `local_dashboard_build_institution`
  - `local_dashboard_cell`
  - `local_dashboard_member`
  - `local_dashboard_publication`
  - `local_dashboard_build_dependency`
  - `local_dashboard_build_input`

- 20261026_l04：新增4表；源码SHA256 `8541c1cdf03bd43115884a4c9f3db113123d16c0d9f4aafef1c16e33e8c9204a`。
  - `local_dashboard_worker_health`
  - `local_dashboard_collection_request`
  - `local_dashboard_health_institution`
  - `local_dashboard_collection_institution`

- 20261026_l05：新增4表；源码SHA256 `ae5e1fcde76b68bc9819b8fd7c8a2c505d8ec0377595f78e98f5227bad32a234`。
  - `local_dashboard_archive`
  - `local_dashboard_archive_audit`
  - `local_dashboard_archive_institution`
  - `local_dashboard_archive_filter`

原18表及历史数据保留；目标共39表。由注入经过验证的迁移连接的 Alembic 升级至20261026_l05；不能用裸预览DDL替代原迁移中的存量形状、重启及约束检查。MySQL DDL隐式提交，失败不能靠事务回滚。快照未包含完整FK规则/CHECK表达式，不能声称已完成旧表全量形状等价核对；执行前必须运行原迁移验证器。

## 账号逐项差异

本表基于现有表/列授权和无角色/库级/全局扩权的快照；缺项只生成注释SQL。多余权限不自动撤销。Worker资格要求精确清单，存在多余项时必须先评审处理，不能靠新增权限解决。

### cardbi_local_control @ 172.22.0.1
缺少22项；现有但未列入目标矩阵3项（包括表级权限替代列级权限的情况，须单独裁定）。

| 类型 | 表 | 动作 | 列 |
|---|---|---|---|
| 缺少 | `local_dashboard_archive` | INSERT | `` |
| 缺少 | `local_dashboard_archive` | SELECT | `` |
| 缺少 | `local_dashboard_archive_audit` | INSERT | `` |
| 缺少 | `local_dashboard_archive_audit` | SELECT | `` |
| 缺少 | `local_dashboard_archive_filter` | INSERT | `` |
| 缺少 | `local_dashboard_archive_filter` | SELECT | `` |
| 缺少 | `local_dashboard_archive_institution` | INSERT | `` |
| 缺少 | `local_dashboard_archive_institution` | SELECT | `` |
| 缺少 | `local_dashboard_build` | INSERT | `` |
| 缺少 | `local_dashboard_build` | SELECT | `` |
| 缺少 | `local_dashboard_build_freeze` | SELECT | `` |
| 缺少 | `local_dashboard_build_institution` | INSERT | `` |
| 缺少 | `local_dashboard_build_institution` | SELECT | `` |
| 缺少 | `local_dashboard_collection_institution` | INSERT | `` |
| 缺少 | `local_dashboard_collection_institution` | SELECT | `` |
| 缺少 | `local_dashboard_collection_request` | INSERT | `` |
| 缺少 | `local_dashboard_collection_request` | SELECT | `` |
| 缺少 | `local_dashboard_dataset` | SELECT | `` |
| 缺少 | `local_dashboard_health_institution` | SELECT | `` |
| 缺少 | `local_dashboard_input` | SELECT | `` |
| 缺少 | `local_dashboard_publication` | SELECT | `` |
| 缺少 | `local_dashboard_worker_health` | SELECT | `` |
| 待裁定现有 | `local_job_filter` | INSERT | `` |
| 待裁定现有 | `local_job_unit` | INSERT | `` |
| 待裁定现有 | `local_plan` | INSERT | `` |

### cardbi_local_read @ 172.22.0.1
缺少13项；现有但未列入目标矩阵1项（包括表级权限替代列级权限的情况，须单独裁定）。

| 类型 | 表 | 动作 | 列 |
|---|---|---|---|
| 缺少 | `local_dashboard_archive` | SELECT | `` |
| 缺少 | `local_dashboard_archive_filter` | SELECT | `` |
| 缺少 | `local_dashboard_archive_institution` | SELECT | `` |
| 缺少 | `local_dashboard_bucket` | SELECT | `` |
| 缺少 | `local_dashboard_cell` | SELECT | `` |
| 缺少 | `local_dashboard_dataset` | SELECT | `` |
| 缺少 | `local_dashboard_dependency` | SELECT | `` |
| 缺少 | `local_dashboard_health_institution` | SELECT | `` |
| 缺少 | `local_dashboard_input` | SELECT | `` |
| 缺少 | `local_dashboard_member` | SELECT | `` |
| 缺少 | `local_dashboard_pointer` | SELECT | `` |
| 缺少 | `local_dashboard_publication` | SELECT | `` |
| 缺少 | `local_dashboard_worker_health` | SELECT | `` |
| 待裁定现有 | `local_report_pointer` | SELECT | `` |

### cardbi_local_worker @ 172.22.0.1
缺少56项；现有但未列入目标矩阵1项（包括表级权限替代列级权限的情况，须单独裁定）。

| 类型 | 表 | 动作 | 列 |
|---|---|---|---|
| 缺少 | `local_alembic_version` | SELECT | `` |
| 缺少 | `local_control_request` | INSERT | `` |
| 缺少 | `local_dashboard_archive` | SELECT | `` |
| 缺少 | `local_dashboard_archive` | UPDATE | `artifact_id` |
| 缺少 | `local_dashboard_archive` | UPDATE | `artifact_sha256` |
| 缺少 | `local_dashboard_archive` | UPDATE | `byte_count` |
| 缺少 | `local_dashboard_archive` | UPDATE | `lease_expires_at_utc` |
| 缺少 | `local_dashboard_archive` | UPDATE | `lease_generation` |
| 缺少 | `local_dashboard_archive` | UPDATE | `lease_owner` |
| 缺少 | `local_dashboard_archive` | UPDATE | `receipt_id` |
| 缺少 | `local_dashboard_archive` | UPDATE | `receipt_sha256` |
| 缺少 | `local_dashboard_archive` | UPDATE | `safe_error` |
| 缺少 | `local_dashboard_archive` | UPDATE | `state` |
| 缺少 | `local_dashboard_archive` | UPDATE | `view_sha256` |
| 缺少 | `local_dashboard_archive_audit` | SELECT | `` |
| 缺少 | `local_dashboard_archive_filter` | SELECT | `` |
| 缺少 | `local_dashboard_archive_institution` | SELECT | `` |
| 缺少 | `local_dashboard_bucket` | INSERT | `` |
| 缺少 | `local_dashboard_bucket` | SELECT | `` |
| 缺少 | `local_dashboard_build` | INSERT | `` |
| 缺少 | `local_dashboard_build` | SELECT | `` |
| 缺少 | `local_dashboard_build` | UPDATE | `` |
| 缺少 | `local_dashboard_build_dependency` | INSERT | `` |
| 缺少 | `local_dashboard_build_dependency` | SELECT | `` |
| 缺少 | `local_dashboard_build_freeze` | INSERT | `` |
| 缺少 | `local_dashboard_build_freeze` | SELECT | `` |
| 缺少 | `local_dashboard_build_input` | INSERT | `` |
| 缺少 | `local_dashboard_build_input` | SELECT | `` |
| 缺少 | `local_dashboard_build_institution` | INSERT | `` |
| 缺少 | `local_dashboard_build_institution` | SELECT | `` |
| 缺少 | `local_dashboard_cell` | INSERT | `` |
| 缺少 | `local_dashboard_cell` | SELECT | `` |
| 缺少 | `local_dashboard_collection_institution` | SELECT | `` |
| 缺少 | `local_dashboard_collection_request` | SELECT | `` |
| 缺少 | `local_dashboard_collection_request` | UPDATE | `` |
| 缺少 | `local_dashboard_dataset` | INSERT | `` |
| 缺少 | `local_dashboard_dataset` | SELECT | `` |
| 缺少 | `local_dashboard_dependency` | INSERT | `` |
| 缺少 | `local_dashboard_dependency` | SELECT | `` |
| 缺少 | `local_dashboard_health_institution` | INSERT | `` |
| 缺少 | `local_dashboard_health_institution` | SELECT | `` |
| 缺少 | `local_dashboard_input` | INSERT | `` |
| 缺少 | `local_dashboard_input` | SELECT | `` |
| 缺少 | `local_dashboard_member` | INSERT | `` |
| 缺少 | `local_dashboard_member` | SELECT | `` |
| 缺少 | `local_dashboard_pointer` | INSERT | `` |
| 缺少 | `local_dashboard_pointer` | SELECT | `` |
| 缺少 | `local_dashboard_pointer` | UPDATE | `` |
| 缺少 | `local_dashboard_publication` | INSERT | `` |
| 缺少 | `local_dashboard_publication` | SELECT | `` |
| 缺少 | `local_dashboard_worker_health` | INSERT | `` |
| 缺少 | `local_dashboard_worker_health` | SELECT | `` |
| 缺少 | `local_dashboard_worker_health` | UPDATE | `` |
| 缺少 | `local_input_version` | UPDATE | `complete` |
| 缺少 | `local_job_filter` | UPDATE | `` |
| 缺少 | `local_plan` | UPDATE | `` |
| 待裁定现有 | `local_event` | UPDATE | `` |
