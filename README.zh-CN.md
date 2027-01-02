<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/logo-dark.svg">
    <img src="assets/logo-light.svg" width="108" alt="UniXNU">
  </picture>
  <h1>小米平板 7 上的 UniXNU</h1>
  <p>在小米平板 7 和 POCO Pad X1 上原生运行 macOS</p>
  <p><a href="README.md">English</a></p>

[![代码检查](https://github.com/TongHuaQWQ/UniXNU-uke-macOS/actions/workflows/ci.yml/badge.svg)](https://github.com/TongHuaQWQ/UniXNU-uke-macOS/actions/workflows/ci.yml)
[![平台](https://img.shields.io/badge/SM7675-arm64-2563eb)](board.toml)
[![许可证](https://img.shields.io/badge/license-BSD--2--Clause--Patent-475569)](LICENSE)

[快速开始](#快速开始) &nbsp; [硬件支持](#硬件支持) &nbsp; [系统安装](#系统安装) &nbsp; [文档中心](docs/README.md)

</div>

UniXNU 让小米平板 7 和 POCO Pad X1 从本机存储启动 macOS，直接使用骁龙 7+ Gen 3 和 Adreno 732。两款平板共用设备代号 **`uke`**。这里维护它们的板级配置、硬件驱动、XNU 补丁和构建工具。

当前适配 **macOS 27.3（26C5035r）**，采用 16 KiB 页面的 ARM64 内核。8 GB 和 12 GB 内存机型共用同一套内核与 UEFI，分给 macOS 的数据卷大小取决于实际可用空间。

> [!WARNING]
> 这是社区维护的实验性移植项目。单系统安装会覆盖 Android 用户数据，双系统需要独立分区。动手前请备份个人数据和原厂引导镜像。系统镜像、固件、设备标识和私钥请妥善保存在本机。

## 快速开始

### 1. 使用 AI Agent 自动构建

把下面这段话复制给能操作本机终端的 Agent。可以使用 Linux、Windows 上的 WSL2 或 macOS。请准备好 GitHub 账号和原机文件。

```text
请阅读 https://github.com/TongHuaQWQ/UniXNU-uke-macOS/blob/main/docs/build/AI-BUILD.md，先问我装单系统还是双系统，再用我的 Fork 跑完 Linux Actions，在本机组装并校验，文件保留在各自工作目录。完成后问我是否需要代刷。如果我选择自己刷，请给我命令和操作指南。
```

### 2. 手动运行 GitHub Actions

按[云端构建指南](docs/build/BUILD-GITHUB-ACTIONS.md)在个人 Fork 中操作。用同一个配对号构建内核和 GPU Addon，再准备 UEFI 和适合目标分区的 Data Seed，最后[在本机组装镜像](docs/build/LOCAL-ASSEMBLY.md)。

[内核](https://github.com/Allenwdk/UniXNU-uke-macOS/actions/runs/53275621852)和 [Addon](https://github.com/Allenwdk/UniXNU-uke-macOS/actions/runs/53275625345) 已有同一提交下的 Linux 构建记录，下载、解密和配对核验均已通过。新增的四项调度、不同主机上的镜像组装和真机安装仍待完整实测。

### 3. 本地编译

需要修改驱动或定制内核时，按主机选择 [Linux](docs/build/BUILD-LINUX.md)、[Windows WSL2](docs/build/BUILD-WSL.md) 或 [macOS 与 Xcode](docs/build/BUILD-MACOS-LOCAL.md)。首次启动还需要配套的用户态组件和系统卷，单独的内核不能直接刷入。

## 硬件支持

下表汇总此前的实机记录。不同版本、屏幕批次、配件和存储规格可能影响结果，具体环境见[移植记录](docs/BRINGUP-MACOS27-UKE-20261219.md)。

| 子系统 | 已有实机记录 | 安装时留意 |
| --- | --- | --- |
| 处理器与内存 | 原生 16 KiB XNU，8 GB 和 12 GB 机型 | [内存布局](docs/build/MEMORY-8G-12G.md) |
| 存储 | UFS 4.0，UFS 3.1 回退逻辑待实机确认 | [128 GB 机型](docs/build/STORAGE-128GB-UFS31.md)需缩小 Data 卷 |
| 图形与显示 | Adreno 732、NativeMetal V2、DPU 显示输出 | Metal 依赖配套的 [GPU 运行时](docs/build/GPU-ADDON.md) |
| 音视频与网络 | Iris 视频解码、音频、Wi-Fi、蓝牙 | 蓝牙还需要用户态运行时 |
| 输入设备 | 触控、磁吸键盘、触控板 | 核对屏幕批次和键盘固件 |

**已知限制**　首装默认采用 CSOT 触控配置。Turnip Vulkan 尚缺配套的 ICD 与 WSI，NPU 仍属实验功能。构建成功后，仍需在目标设备上逐项确认。

## 系统安装

| 模式 | 启动槽 | 系统与数据 |
| --- | --- | --- |
| [单系统](docs/build/FIRST-INSTALL.md) | A 槽 | 覆盖 Android 的 `userdata` |
| [双系统](docs/build/DUALBOOT.md) | B 槽 | 使用独立的 `macos` 分区，Android 留在 A 槽 |

构建结果分别保留在各自的工作目录。先核对[备份和刷写清单](docs/build/FIRST-INSTALL.md)。第一次启动会初始化 Data，完成后务必换回**日常启动镜像**。确认能进入 macOS 桌面后，再进行[首次配置](docs/build/FIRST-BOOT.md)。

## 系统更新

使用 [UniXNU Updater](https://github.com/TongHuaQWQ/UniXNU-Updater/releases) 获取兼容的更新，用 [UniXNU Doctor](https://github.com/TongHuaQWQ/UniXNU-Doctor/releases) 检查服务和挂载状态。双系统的另一槽留给 Android，更新引导组件前请先阅读[更新指南](docs/build/UPDATES.md)。

## 项目架构

[UEFI](https://github.com/TongHuaQWQ/uefi-uke) 启动 [DarwinBoot](https://github.com/TongHuaQWQ/DarwinBoot)，从 vendor_boot 加载内核和设备配置。[UniXNU 核心构建器](https://github.com/TongHuaQWQ/UniXNU) 根据[板级配置](board.toml)整合 [SM7675 共享平台层](https://github.com/Allenwdk/UniXNU-sm7675-common)和设备驱动。[NativeMetal](https://github.com/TongHuaQWQ/NativeMetal) 前端运行在用户态，可以独立于内核更新。

## 文档与贡献

[文档中心](docs/README.md)以中文维护详细操作说明。参与开发前请阅读[开发指南](docs/DEVELOPMENT.md)。遇到问题可以先[按阶段排查](docs/build/TROUBLESHOOTING.md)并[采集启动日志](docs/RECOVERY-LOG.md)。[提交问题](https://github.com/TongHuaQWQ/UniXNU-uke-macOS/issues)时请注明机型、存储容量、提交版本、安装模式和复现步骤，附上脱敏后的日志。

## 致谢与许可证

感谢 [Allenwdk](https://github.com/Allenwdk) 在 [uke 初始移植](https://github.com/Allenwdk/UniXNU-uke)、SoC 适配和 [UEFI](https://github.com/Allenwdk/uefi-uke) 上的工作，感谢 [UniXNU 社区](https://github.com/UniXNU/UniXNU) 提供构建框架和驱动支持。

本仓库采用 [BSD-2-Clause-Patent](LICENSE) 许可证。第三方组件沿用各自的许可条款。请从有权使用的来源取得系统软件和设备固件。
