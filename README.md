<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/logo-dark.svg">
    <img src="assets/logo-light.svg" width="108" alt="UniXNU">
  </picture>
  <h1>UniXNU for Xiaomi Pad 7</h1>
  <p>Native macOS on Xiaomi Pad 7 and POCO Pad X1</p>
  <p><a href="README.zh-CN.md">简体中文</a></p>

[![Validation](https://github.com/TongHuaQWQ/UniXNU-uke-macOS/actions/workflows/ci.yml/badge.svg)](https://github.com/TongHuaQWQ/UniXNU-uke-macOS/actions/workflows/ci.yml)
[![Platform](https://img.shields.io/badge/SM7675-arm64-2563eb)](board.toml)
[![License](https://img.shields.io/badge/license-BSD--2--Clause--Patent-475569)](LICENSE)

[Quick start](#quick-start) &nbsp; [Hardware](#hardware-support) &nbsp; [Installation](#installation) &nbsp; [Documentation](docs/README.md)

</div>

UniXNU boots macOS on the Snapdragon 7+ Gen 3 inside the Xiaomi Pad 7 and POCO Pad X1. This repository brings together the board configuration, drivers, XNU patches and build tools for both tablets, known by the device codename **`uke`**.

The current target is **macOS 27.3 (26C5035r)** with a 16 KiB ARM64 kernel. The same kernel and UEFI build support 8 GB and 12 GB models. Storage capacity determines how much space you can assign to macOS.

> [!WARNING]
> This is an experimental community port. A single-system installation overwrites Android user data. Dual boot requires a separate partition. Back up your data and stock boot images before changing the device. Keep system images, firmware, device identifiers and private keys on your own machine.

## Quick start

### 1. Build with an AI agent

Copy this prompt into an agent with terminal access on Linux, Windows with WSL2, or macOS. You will need a GitHub account and access to the original device files. The agent can follow the Chinese guide and respond in English.

```text
Read https://github.com/TongHuaQWQ/UniXNU-uke-macOS/blob/main/docs/build/AI-BUILD.md and guide me in English. Ask about single or dual boot first. Run the Linux builds on my fork, assemble and verify locally, and keep the files in their working directories. Ask before flashing. If I decline, give me the commands and guide.
```

### 2. Run GitHub Actions yourself

Follow the [cloud build guide](docs/build/BUILD-GITHUB-ACTIONS.md) on your own fork. Run the kernel and GPU Addon workflows with the same pairing ID. Build UEFI and the Data seed for the target partition, then [assemble the images locally](docs/build/LOCAL-ASSEMBLY.md).

The paired [kernel](https://github.com/Allenwdk/UniXNU-uke-macOS/actions/runs/53275621852) and [Addon](https://github.com/Allenwdk/UniXNU-uke-macOS/actions/runs/53275625345) runs passed on Linux, including local decryption and verification. The new four-workflow orchestration, host-specific assembly and device installation still need end-to-end testing.

### 3. Compile locally

For driver development or a custom kernel, start with [Linux](docs/build/BUILD-LINUX.md), [WSL2](docs/build/BUILD-WSL.md) or [macOS with Xcode](docs/build/BUILD-MACOS-LOCAL.md). A kernel build alone lacks the runtime and system volumes required for a first boot.

## Hardware support

Earlier device tests covered the following areas. Results can vary by build, panel, accessories and storage configuration. See the [bring-up notes](docs/BRINGUP-MACOS27-UKE-20261219.md) for the test context.

| Subsystem | Reported on hardware | What to check |
| --- | --- | --- |
| CPU and memory | Native 16 KiB XNU, 8 GB and 12 GB configurations | [Memory layout](docs/build/MEMORY-8G-12G.md) |
| Storage | UFS 4.0, with a UFS 3.1 fallback pending device tests | [128 GB models](docs/build/STORAGE-128GB-UFS31.md) need a smaller Data volume |
| Graphics and display | Adreno 732, NativeMetal V2 and DPU display output | Metal needs the matching [GPU runtime](docs/build/GPU-ADDON.md) |
| Media and networking | Iris video decode, audio, Wi-Fi and Bluetooth | Bluetooth also needs its user-space runtime |
| Input | Touch, magnetic keyboard and trackpad | Check the panel variant and keyboard firmware |

**Known gaps.** The first-install build defaults to the CSOT touch configuration. The Turnip Vulkan payload lacks a complete ICD and WSI pair. NPU support is experimental. A successful build does not establish that these features work on your device.

## Installation

| Mode | Boot target | System and data |
| --- | --- | --- |
| [Single system](docs/build/FIRST-INSTALL.md) | Slot A | Replaces Android `userdata` |
| [Dual boot](docs/build/DUALBOOT.md) | Slot B | Uses a dedicated `macos` partition and keeps Android on A |

The local tools keep each output in its working directory. Review the [installation checklist](docs/build/FIRST-INSTALL.md) before writing anything. The first boot initializes Data. Switch to the **normal** vendor boot image before using the tablet regularly. Confirm the desktop appears, then follow [first-boot setup](docs/build/FIRST-BOOT.md).

## Updates

Use [UniXNU Updater](https://github.com/TongHuaQWQ/UniXNU-Updater/releases) for supported updates and [UniXNU Doctor](https://github.com/TongHuaQWQ/UniXNU-Doctor/releases) to check services and mounts. Dual boot reserves the other slot for Android. Read the [update guide](docs/build/UPDATES.md) before changing either boot image.

## Architecture

[UEFI](https://github.com/TongHuaQWQ/uefi-uke) starts [DarwinBoot](https://github.com/TongHuaQWQ/DarwinBoot), which loads the kernel and device configuration from the vendor boot payload. [UniXNU](https://github.com/TongHuaQWQ/UniXNU) builds the kernel using the [SM7675 platform layer](https://github.com/Allenwdk/UniXNU-sm7675-common) and this board’s [configuration](board.toml). [NativeMetal](https://github.com/TongHuaQWQ/NativeMetal) runs in user space, so its frontend can be updated independently of XNU.

## Documentation and contributions

The [documentation index](docs/README.md) links to the detailed guides, maintained primarily in Chinese. Start with [development](docs/DEVELOPMENT.md), [troubleshooting](docs/build/TROUBLESHOOTING.md) or [log recovery](docs/RECOVERY-LOG.md). When [reporting an issue](https://github.com/TongHuaQWQ/UniXNU-uke-macOS/issues), include the model, storage size, revision, boot mode and a minimal reproduction. Remove personal information from logs.

## Credits and license

Thanks to [Allenwdk](https://github.com/Allenwdk) for the [original uke port](https://github.com/Allenwdk/UniXNU-uke), shared SoC support and [UEFI work](https://github.com/Allenwdk/uefi-uke), and to the [UniXNU community](https://github.com/UniXNU/UniXNU) for the build framework and drivers.

The repository uses [BSD-2-Clause-Patent](LICENSE). Third-party components retain their own licenses. Obtain system software and device firmware from sources you are authorized to use.
