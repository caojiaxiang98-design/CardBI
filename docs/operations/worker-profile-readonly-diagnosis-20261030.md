# cardbi-v220账号及LocalStorageError只读诊断

日期：2026-10-30。用户明确批准仅核对账号信息及定位错误，不采集。

账号：在现有本地CLI配置中精确定位cardbi-v220记录，仅输出username，确认wuqian。未输出密码、令牌、服务器地址或其他配置；没有调用CLI。这仅证明配置映射，不证明登录仍有效。

错误：native preflight在hold_local_profile对home/profile/config进行ACL证明时，经_require_acl拒绝，尚未进入CLI或来源执行。三个路径均无法产生当前安全reader接受的ACL证据。

只读ACL摘要：profile_home的OwnerIsCurrent=False且有1条不在当前用户/SYSTEM/Administrators名单内的主体规则；CLI目录和config均OwnerIsCurrent=True，各有2条名单外主体规则且继承开启；均无Deny规则。上述是拒绝边界，不能据此断言这些主体实际具有写权限，或把继承开启本身当作个人模式下必然失败原因。

没有修改owner、ACL、profile或登录信息；没有Worker/采集。不要为通过检查而更改整个用户home权限或放宽reader。后续可评估专用CLI home，由CLI自身创建登录状态并限制专属目录权限，不能手工复制密码/加密profile。实际绑定切换、登录及Worker启动另行决定，当前未执行。

## 修复与实机复验

用户授权后已备份并只收紧CLI目录与config两处ACL，保留当前用户/SYSTEM/管理员；没有读取/改写登录内容，没有修改整个Windows home的ACL或所有者。项目个人模式新增显式SYSTEM-owner证据，并仅对HOME允许Windows capability主体的Traverse/Synchronize权限；owner_is_current保持false，profile/config/制品/存储/managed模式仍严格。规则变化会使lease/generation失效。

实机metadata/ACL/storage preflight已通过，CLI未调用、Worker未启动、来源调用零、登录有效性仍未验证。主进程定向29项测试通过，Ruff和两模块mypy通过；作者更广回归152通过2跳过。之前的LocalStorageError已在本机复验消除，不代表远端登录或CLI实际协议验证完成。
