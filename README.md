# Pilot 更新通道

[Gitee 安卓和 Windows 下载](https://gitee.com/sinsimito/codeex-updates/releases) · [Windows 最新配套和安装说明](https://github.com/rickrocki/Codeex/blob/main/docs/windows-distribution.md) · [客户端源码与 PR](https://github.com/rickrocki/Codeex)

Pilot（原 Codeex）在手机上分别连接电脑上的 Codex 和 DeepSeek Harness。下载安装包后，按 Windows 配套说明分别扫码。不要在公开仓库、运行参数或日志里填写个人资料、中继地址、配对码或密钥。

安卓 APK 和 Windows 兼容更新包保留 Codeex 文件名前缀。手动安装 Windows 版请选 Pilot 开头的 EXE。

## 安卓更新

手机打开「设置 → 应用更新」，使用默认 Gitee 仓库 `sinsimito/codeex-updates`。安装时保留旧版并确认 Android 的覆盖安装提示。应用会核对安装包大小、摘要、包名、版本和原证书。Windows v1.6 起支持自动更新，可在电脑端「更新」页开关。文件互传需要 Windows v1.6 和安卓 v1.5 或更高版本。

## 同步到 Gitee

GitHub 发布正式版或安卓正式发布工作流成功后，[同步工作流](https://github.com/rickrocki/Codeex-Updates/actions/workflows/gitee.yml)读取两端最新正式版的标签、大小和 SHA-256，通过 SSH 触发 OVE 下载和同步。失败最多尝试 3 次，每 6 小时再检查一次。安卓使用 GitHub Latest，Windows 使用 `windows-v主版本.次版本`。旧客户端仍能从 GitHub 升级。

1. 在 [Gitee 私人令牌](https://gitee.com/profile/personal_access_tokens)生成仓库级令牌，只选 `sinsimito/codeex-updates` 和 `projects` 权限。在 [Actions Secrets](https://github.com/rickrocki/Codeex-Updates/settings/secrets/actions) 保存为 `GITEE_TOKEN`。
2. 在同一处配置 `PILOT_OVE_HOST`（转发到 OVE 的 SSH 主机，端口 6022）、`PILOT_OVE_HOST_KEY`（OVE 的 Ed25519 公钥类型和公钥）和 `PILOT_OVE_KEY`（专用 SSH 私钥）。服务器的 `pilot-sync` 账号仅允许运行同步脚本。Gitee 令牌经 SSH 标准输入传入。
3. OVE 并行试下载 GitHub 公开安装包的前 512 KiB，按耗时从短到长选用节点。下载失败或校验不符时切换到下一个节点。Gitee 查询和上传全程直连。安卓保留原 APK 和 `codeex-update.json`，Windows 另生成 `pilot-windows.json`，记录标签、文件名、字节数和 SHA-256。附件齐全后才将 Gitee 预览版设为正式版。
4. 上传中断时，在同步工作流选择 **Run workflow → main**。重试会核对已有预览附件并补齐缺失文件，已发布的正式版保持不变。普通仓库附件总容量为 1 GB，工作流不自动删除历史版本。

更新 `release/gitee.py` 后，在更新仓库根目录执行以下命令部署。OVE 需要 Python 3.10 以上、curl、同目录的 mihomo 和仅同步账号可读的 nodes.json（包含回环 HTTP 监听器及对应节点），工作流会比对脚本 SHA-256。

```powershell
git show HEAD:release/gitee.py | ssh ove 'set -e; cd /opt/pilot-sync; tr -d "\r" | sudo -n install -m 644 /dev/stdin gitee.py.new; sudo -n mv gitee.py.new gitee.py'
```

## 授权维护者发布

1. 在[源码仓库](https://github.com/rickrocki/Codeex) 的 `main` 合并要发布的修改。检查实际差异、依赖、许可、使用的地址与构建脚本，复制最新提交的 40 位 SHA。
2. 打开 [Actions → Codeex Android](https://github.com/rickrocki/Codeex-Updates/actions/workflows/android.yml)，选择 **Run workflow → main → check**，填入源码 SHA。演练验证线上版本、运行测试和 Lint，构建未签名 APK 并在另一台运行机上复核。Gradle 缓存依赖、工具和构建结果。演练不签名，不创建 Release，不触发 Gitee 同步。
3. 取得分发授权后选择 **Run workflow → main → release**，填入已审核的源码 SHA 和单行公开说明，勾选分发确认。系统自动分配下一构建号，在最近的成功运行中查找一天内通过演练的 APK。安卓目录、构建号和发布工具一致时，摘要中会显示演练链接，编译任务会跳过。没有可用的演练包时自动构建。
4. 打开运行详情，检查来源、提交差异、版本、说明和待签包摘要。只有确认无误后才点 **Review deployments → codeex-signing → Approve and deploy**。两名受信维护者中任意一位可完成。请拒绝来源不明或意外的请求。
5. 发布任务再次验签，生成 `codeex-update.json`，创建全新草稿，核对 APK 与清单的大小和 SHA-256 后设置为 Latest。查看 [Release](https://github.com/rickrocki/Codeex-Updates/releases) 及手机更新页，在保留配对的测试设备上验证覆盖安装。

### 异常处理与保护

- 桌面端或文档合入后，已审核提交仍在 main 历史中且 `android-native/` 内容相同即可继续。安卓源码、发布工具、Latest 或标签变动时，核对差异后重新点 **Run workflow**。旧运行的 **Re-run jobs** 不允许签名。出现草稿时先核对上传结果，保留已发布标签和原附件。修复已发布的版本须递增构建号。
- 本仓库的受保护 `main` 保存发布工具和工作流。只有管理员可以变更该分支。普通构建只用读取权限，签名任务单独使用受保护环境，发布任务单独使用本次运行有效的写权限。工作流固定依赖版本，不在签名机上执行客户端脚本。
- 演练和正式构建的中间文件在公开仓库的 Actions 中保留一天。复用时核对运行来源、附件 ID 和 SHA-256，审批后再次核对。审批即授权将该次构建签成现有安装会信任的更新。签名验证不能替代源码审核。
- 如需撤销维护权限，请同时移除两个仓库的协作者、环境审核人和工作流中的授权身份，取消待审批的运行。若怀疑密钥泄露，立即停用流程并联系项目所有者。不要自行更换证书。
