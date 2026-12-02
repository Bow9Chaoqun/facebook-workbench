# Facebook Workbench

用于本地运行的网页工作台，包含资料导入、顺序任务、实时阶段进度、结果归档及 Windows 便携版。

## Windows 使用

在 [Releases](https://github.com/Bow9Chaoqun/facebook-workbench/releases/latest) 下载 `facebook-workbench-windows-x64.zip`，完整解压后双击 `FacebookWorkbench.exe`。支持 Windows 10/11 x64，包内包含 Python、Node 与 Apostate，无需另装开发环境。

首次在“邮箱配置”中连接自己的邮箱后台、设置新建邮箱默认密码，并填写自己的代理配置。发布包从空白账号表开始。

网页右上角“检查更新”从本仓库的正式 Release 获取版本。安装时先校验整包 SHA256 和文件清单，退出程序后再替换代码与运行环境；失败时回滚。注册任务运行期间禁止安装更新。

## 数据存放

账号表、配置、结果、邮件会话和浏览器环境均保存在解压目录的本地文件中。它们不进入 Git 仓库，也不进入发布包。更新只替换 `程序`、`runtime`、`模板`、`licenses` 及启动文件，保留业务数据。旧程序备份保存在 `.updates` 中。

默认邮箱密码存于 `配置资料/邮箱服务.json`，也可由 `MAILBOX_PASSWORD` 环境变量提供。登录密码需自行填写，不在源码中预置。

网站要求人工验证时，任务会按现有策略停止该次尝试。自动填写通过不等于网站一定接受注册。

## 构建

构建机器需要 Python 3.12、Node/npm 和 Go 1.24 或更新版本：

```sh
python -m pip install openpyxl==3.1.5 playwright==1.58.0
python -m unittest discover -s tests -v
python 打包Windows.py
```

输出位于 `Windows发布/`。Mac/Linux 可以交叉构建 Windows 启动器及便携包；原生 Windows 自检由 GitHub Actions 完成。

## 发布新版本

修改 `release.json` 中的版本号，提交并推送对应标签：

```sh
git add release.json
git commit -m "Release next version"
git tag v2026.12.02.2
git push origin main --tags
```

`windows-release.yml` 会在 Windows 上运行回归测试、构建便携包，并使用包内的 `FacebookWorkbench.exe --self-test` 检查 Python、Node、Apostate 和文字字段定位。通过后上传安装包、`SHA256SUMS.txt` 和 `WINDOWS_SELF_TEST_OK.txt`。

## 第三方组件

浏览器配置适配使用 [meta-scheduler](https://github.com/arillera/meta-scheduler) 的 MIT 代码，授权文本保留在 `打包资源/THIRD-PARTY-NOTICES.txt`。Apostate、Python、Playwright、OpenPyXL 及 Node 依赖的授权文本随各自运行包保留。
