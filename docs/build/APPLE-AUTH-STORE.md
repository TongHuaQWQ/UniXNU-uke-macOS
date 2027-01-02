# UniXNU/AppleAuthStore 与 macOS 27.3 用户态配置（真机验证）

## 安装（推荐一键）

- **推荐：通过 `UniXNU Updater.app`**：
  - 在个人 Fork 上 dispatch `build-apple-auth-store.yml`（默认运行在 `ubuntu-latest` 纯 Linux 构建；`platform=macos`、`pagesize=16384`；macOS 测试构建加 `build_macos=true`）（或使用已签名的 release catalog），然后打开 **`UniXNU Updater.app`** → **「其他可用更新」** → 安装 **Apple ID / App Store / iCloud 套件**。
  - Updater 会自动安装**四件套**（`libunixnu_apple_auth_store.dylib`、`unixnu-anisetted` `:6969`、`unixnu-sapd` `:8099`、`unixnu-nacd` 零 VM APNs/NAC），把官方 FairPlay 引擎（`libCoreFP.so`、`libstoreapi.so`）下载到 `/private/var/db/unixnu-auth/fp-engines/`，补齐 `auth_native_mode.txt=fast` 与 `cdpd_guard.txt=0`（若不存在），把只读的 `/System/Volumes/Data/Library/Apple` 符号链接转换为真实可写目录（修复 Xcode / Apple `.pkg` 的 `system_installd` `Code=100`），把全部 16K CDHash 登记到 `/Library/Application Support/UniXNUUpdater/trust-registry.json`，并原地重包 `vendor_boot`。

- **手动注意事项**：
  - 内核注入补丁（`apple-auth-store-inject.patch` + `csops-entitlements-teamid.patch`）已包含在 `patches/xnu/series` 中，仅当 `/Library/Application Support/UniXNU/AppleAuthStore/libunixnu_apple_auth_store.dylib` 存在时才自动激活。
  - 安装 `AppleAuthStore` 之前，移除任何遗留的 `libuke_appleid.dylib` 或 `redwood_anisetted`（`com.uke.anisetted`）（互斥）。

## CI 产物签名与架构契约

`build-apple-auth-store.yml` 在 Linux（默认 `ubuntu-latest` 交叉构建）和 macOS runner（`build_macos=true` 测试构建）上产出的四件套都按 UniXNU（macOS 27.3）可直接运行的要求构建：

- **签名格式**：与 macOS 原生 `codesign --sign -` 对齐——主 CodeDirectory 为 SHA-256（`hashType=2`、`hashSize=32`）、`flags=0x2`（`CS_ADHOC`）、仅含单一 SHA-256 CodeDirectory，16 KiB CodeDirectory 页（`--pagesize 16384`）。Linux 的 `codesign` shim 调用 `ldid -Cadhoc -Hsha256`，不再使用 ldid 默认的 SHA-1 主 CD + `flags=0x0`。
- **私有 entitlements**：CI 产物为纯 ad-hoc 签名，不携带 `com.apple.private.*`、`com.apple.rootless.*`、`platform-application`、`dynamic-codesigning` 等受限权限。AMFI 会以 `adhoc signed but contains restricted entitlements`（`-424`）拒绝并 `SIGKILL` 这类进程；适配器在构建前移除 AppleAuthStore 脚本中的 `--entitlements` 参数，Linux shim 也会过滤受限键作为兜底。
- **架构**：`unixnu-anisetted`、`unixnu-sapd`、`unixnu-nacd` 编译为非 PAC `arm64`（`cpusubtype=0x0`）；`libunixnu_apple_auth_store.dylib` 保持 `arm64e`。UniXNU 的 `dyld` 加载 `arm64e` 主可执行文件时会在 `dyld4::ExternallyViewableState` 阶段崩溃，因此 `anisetted` 使用 `--target arm64-apple-macos15.0`，AppleAuthStore 的 mbedTLS 静态库也跟随 `--target` 推导架构（适配器修正 `CMAKE_OSX_ARCHITECTURES`）。
- **CI 自检**：Linux 构建脚本解析每个产物的 Mach-O 头、CodeDirectory 与 entitlements，校验 page shift、`hashType`/`flags`、CPU subtype 与受限权限；任一项不符会让构建失败，避免出现 CI 通过但设备拒绝执行的产物。

### 设备端手工重签（仅旧产物/排障）

若使用旧版 CI 产物或需要手工重签，注意：

- 使用原生 ad-hoc 签名并**去掉私有 entitlements**：`codesign --force --sign - --pagesize 16384 -i <identifier> <file>`。
- 先在同目录生成临时文件并签名，再 `mv` 原子替换目标文件；不要直接 `cp` 原地覆盖正被 launchd 拉起的旧 inode，否则会触发内核 `cs_invalid_page (tainted:1)` 污染页缓存并再次被杀。
- 把新的 CDHash 同步登记到 `/Library/Application Support/UniXNUUpdater/trust-registry.json`（及 `vendor_boot` trustcache）。

## 三件套/四件套路径与守护进程

- **四件套 `AppleAuthStore` 栈**（由 `build-apple-auth-store.yml` 构建）：
  - `/Library/Application Support/UniXNU/AppleAuthStore/libunixnu_apple_auth_store.dylib`（包含 macOS 进程别名 + `+[AMSDevice deviceGUID]` 按设备 `en0` MAC 回退）
  - `/usr/local/bin/unixnu-anisetted`（`127.0.0.1:6969`，LaunchDaemon `org.unixnu.anisetted`）—— 首次运行时在 `/private/var/db/unixnu-auth/adi/state.json` 生成每机唯一 ID（绝不硬编码设备 ID）
  - `/usr/local/bin/unixnu-sapd`（`127.0.0.1:8099`，LaunchDaemon `org.unixnu.sapd`）+ FairPlay 引擎（`libCoreFP.so`、`libstoreapi.so`）位于 `/private/var/db/unixnu-auth/fp-engines/`
  - `/usr/local/bin/unixnu-nacd`（LaunchDaemon `org.unixnu.nacd`）—— 零 VM APNs/NAC，每机独立序列号与 ID

## `/private/var/db/unixnu-auth/` 下的运行时开关（缺失时由 `UniXNU Updater.app` 自动补齐）

- `auth_native_mode.txt` = `fast` —— App Store 原生 `/auth/v1/native/fast` 登录必需
- `cdpd_guard.txt` = `0` —— 关闭 iOS 非 SEP 的 `cdpd` 短路，让 macOS 27.3 能注册 Octagon（`otctl status` → `State: Ready`）并同步 iCloud Passwords / 钥匙串

## `system_installd` 所需可写 `/Library/Apple`

- 在 UniXNU Data 卷上，`/System/Volumes/Data/Library/Apple` 必须是**真实可写目录**（从 `/System/Library/Templates/Data/Library/Apple` 拷贝），**不能**是指回只读 rootfs 的符号链接。否则 `system_installd` 在创建 `/Library/Apple/System/Library/InstallerSandboxes` 时会报 `PKInstallErrorDomain Code=100`（阻塞 Xcode 首次启动包和 Apple `.pkg` 安装）。

## Rootfs 可用空间镜像（`patches/xnu-12377/macos-rootfs-statfs-data-space.patch`）

- 在 `vfs_getattr()` 中把 `/System/Volumes/Data` 的块计数镜像到 `/`，让 `appstoreagent`、`installer` 和 Finder 看到完整的 Data 卷容量，而不是约 2.9 GB 的封存 System Cryptex DMG（修复安装 Xcode 时的 `ASDErrorDomain Code=706`）。

## 诊断分诊

- 用户可以在 `UniXNU Updater.app` 中点击 **「导出诊断…」**（`⌘D`）导出脱敏报告，包含槽位状态、Ed25519 策略、`AppleAuthStore`/FairPlay 状态、`auth_native_mode.txt`/`cdpd_guard.txt`、`/Library/Apple` 类型、`df -h`、`otctl` 状态行、GPU bundle 哈希以及 `trust-registry.json`。
