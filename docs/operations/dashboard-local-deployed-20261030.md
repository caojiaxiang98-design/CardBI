# 本机新版看板部署状态

日期：2026-10-30。

已获用户明确确认，仅CardBI专属实例和运行库范围执行。

- SQL备份已用当前Windows用户DPAPI加密，受限备份目录含原运行配置密文副本及SHA256清单。备份目录：raw/local-validation/deployment-backups/20261030-35d0bc359feb4c879171f1f1ad670801。
- 隔离恢复库cardbi_local_restore_20261030_35d0bc35保留，恢复18表、逐表行数与原库一致；恢复副本l05迁移演练通过，39表。此证据不是完整业务恢复或PITR验收，没有异地副本/RPO/RTO承诺。
- 运行库已升级20261026_l05，共39表；独立只读回查确认。
- 执行91项增量GRANT；撤回CONTROL在local_job_filter/local_job_unit/local_plan的INSERT，Worker事件表UPDATE收紧为event_id列。READ原local_report_pointer SELECT保留兼容；没有重置密码或修改Host。
- 授权执行前的本地SQL列名校验曾因不允许数字而停止；当时迁移已成功，尚未执行GRANT。修正校验后从已确认l05状态继续权限阶段，没有重新建表或采集。
- 独立dashboard-cursor.dpapi已创建；原runtime.dpapi未改写。qualification私有目录已创建并限制为当前用户和SYSTEM，没有伪造资格记录。
- 新start-dashboard.ps1已准备。真实Web配置、真实数据库角色的进程内ASGI登录/看板/status分别200；测试后运行资源已关闭，没有保留后台Web服务器。首次测试误查不必出现的ECharts大写字符串，修正为真实表单标识后通过。尚未进行本次实际浏览器/网络服务验收。

## 启动新版Web

在原Windows用户交互PowerShell执行：

```powershell
cd D:\Projects\CardBI
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\ops\local-validation\start-dashboard.ps1
```

终端显示一次性登录码，访问http://127.0.0.1:8091/local-validation/login。此入口只启动Web；页面没有已发布快照时显示无可用数据，不会伪造示例或自动采集。保持终端打开，Ctrl+C停止。

## Worker配置仍有缺项

现有密文包含三个数据库DSN，但缺少EXECUTABLE、EXECUTABLE_SHA256、CAPABILITY_PROFILE、CAPABILITY_SHA256、PROFILE_ROOT、BINDING_GENERATION六个来源绑定字段。不能仅凭cardbi-v220别名猜测这些值或伪造能力契约。没有读取个人SmartBI登录配置、调用CLI、启动Worker或采集。Worker在补齐受审查绑定信息及资格检查前保持不可启动。当前部署不能宣称一键采集已就绪。

保留临时恢复库及加密备份供复核，未自动删除或修改其他项目实例/账号。

## Worker六项绑定配置更新

2026-10-30 用户委托后，已定位本机安装CLI并将相同摘要的副本放入项目忽略运行目录；创建当前项目既有规范能力契约文件并校验canonical bytes/摘要；profile根使用现有Windows用户目录，仅核对config文件存在及无reparse，未读取其内容。生成绑定generation，六项写入原用户DPAPI配置，保留变更前加密备份，配置类型与解密回读验证通过。此更新取代前文“缺少六项”的状态。

注意：这不证明cardbi-v220别名所指身份、登录有效性或当前CLI的实际能力兼容性。未调用CLI、未更改个人profile或其权限。随后无采集的native metadata/ACL/storage preflight返回LocalStorageError；具体拒绝位置仍待定位。不能宣称Worker已就绪，不得跳过该检查。Worker和真实采集始终未启动。
