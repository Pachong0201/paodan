# Windows 桌面安装程序说明

本目录用于将「报社爆料筛选操作台」打包为标准的 Windows 安装程序：
- **`Paodan_Workbench_Setup_<version>.exe`**：标准安装向导（推荐给同事下载使用）
- **`Paodan_Workbench_Portable_<version>.zip`**：免安装便携版压缩包

## 一、同事如何安装与使用

1. **安装**：下载 `Paodan_Workbench_Setup_<version>.exe`，双击后按向导点击「Next → Install → Finish」。
   - **无需安装 Python 或任何命令行环境**。
   - **默认不需要管理员密码**（安装到当前用户的 `%LOCALAPPDATA%\Programs\PaodanWorkbench`）。
2. **启动**：直接双击桌面上的 **「报社爆料筛选操作台」** 图标，会自动启动本地服务并打开浏览器进入五步工作台（无黑框命令行窗口）。
3. **日常数据与隐私**：
   - 数据库、导入暂存区、日志与本地 `.env` 均保存在 `%LOCALAPPDATA%\PaodanWorkbench\data`。
   - 升级安装或卸载程序时，**不会删除**已筛查过的邮件与复核记录。
4. **退出**：在弹出的小控制窗中点击 **「安全退出」** 或直接关闭该窗口即可停止后台服务。
5. **重复打开**：如果后台已在运行，再次双击桌面图标会直接唤起浏览器页面，不会重复启动多个服务。

## 二、如何生成安装包

### 方式 A：通过 GitHub Actions 自动出包（推荐）
将代码推送到 GitHub 后：
1. 在仓库页面打开 **Actions → Build Windows Installer → Run workflow**（或推送 `v5.1.0` 等版本标签）。
2. 等待构建完成（会自动运行单元测试与 `.exe --selfcheck` 端到端验收）。
3. 在构建结果的 **Artifacts**（或对应的 **Release**）中下载 `Paodan_Workbench_Setup_<version>.exe` 分发给同事。

### 方式 B：在 Windows 电脑本地打包
需要准备 Python 3.11/3.12 与 Inno Setup 6，然后双击运行：
`packaging\windows\build_windows_installer.bat`

产物输出在 `dist\installer\` 目录。
