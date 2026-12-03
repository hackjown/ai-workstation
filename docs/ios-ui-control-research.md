# iOS 界面控制（巨魔版）调研笔记 — ui.control 能力

目标：iOS 17.0 + TrollStore（巨魔），不走 XCTest/WDA、不需电脑激活。让 aiw Agent 读取其他 App（如微信）无障碍控件树、模拟点击/输入/滑动、打开 App、截屏。

TrollStore 的关键能力：IPA 里的二进制可带**任意私有 entitlements**，用 `ldid -S<ent.plist>` 伪签名即可，巨魔安装时保留（AMFI/CoreTrust bug）。iOS 15 A12+ 禁了 `dynamic-codesigning` / `com.apple.private.cs.debugger` / `com.apple.private.skip-library-validation`，其余私有 ent 可用。来源：https://github.com/opa334/TrollStore/ README。

## 1. 读取其他进程的无障碍树（AX）

两套可行路线，本实现采用 **A（跨进程 AXRuntime）**，并保留 OCR 截图兜底：

- **A. 跨进程 AXUIElement / AXRuntime 私有 API**（无需注入、无需 task_for_pid）
  - 符号来自 libAccessibility / AXRuntime，用 `dlsym(RTLD_DEFAULT, ...)` 取：
    `AXUIElementCreateApplication(pid)`（部分系统用私有 `_AXUIElementCreateAppElementWithPid`）、
    `AXUIElementCopyAttributeValue`、`AXUIElementCopyMultipleAttributeValues`、`AXUIElementCopyElementAtPosition`、`AXUIElementGetPid`。
    属性常量：AXRole/AXLabel/AXValue/AXTitle/AXDescription/AXFrame/AXChildren/AXIdentifier/AXEnabled/AXTraits/AXPlaceholderValue。
  - **必须先打开 automation**，否则 SpringBoard 图标、SwiftUI、多数系统 UI 没有 label：
    `_AXSSetAutomationEnabled(1)`（配合 `_AXSApplicationAccessibilityEnabled`/`_AXSAutomationEnabled` 读状态）。XCUITest 就这么做。
    来源：doronz88/rpc-project `accessibility.py`（AXUIClient/AXElement/primaryApp），cashapp/AccessibilitySnapshot、google/EarlGrey、witchan/ios-mcp `MCPAXAttributeBridge.m`（全程 dlsym AXUIElement*）。
  - **需要的 entitlement：`com.apple.accessibility.api`**（核心），外加 HID 系列（见下）。
    来源：doronz88/rpc-project `src/rpcserver/ents.plist`（含 `com.apple.accessibility.api` + `com.apple.private.hid.client.*` + `platform-application`），leminlimez/Helium 文档，iOS 13 ent 列表。
  - 另一个更高层入口：AXRuntime/AccessibilityUI 的 `AXUIClient`/`AXElement primaryApp`（Objective-C，NSClassFromString），可直接拿当前前台 App 的树并有 `press`/`insertText`/`frame`/`label`/`value`。rpc-project 用的就是这套。

- **B. 注入 dylib 到目标 App 做进程内 UIAccessibility 遍历**（ios-mcp 的 fallback）——需要把 tweak 注入其他进程，TrollStore **做不到**（需 TF_PLATFORM）。所以不采用。

本实现：Objective-C(++) 辅助模块 `AXBridge`，全部私有符号走 `dlsym`/`NSClassFromString`，任一符号缺失即返回清晰错误、绝不崩溃。先尝试高层 `AXElement.primaryApp` 树（前台 App），拿不到再退 `AXUIElementCreateApplication(frontmostPid)`。automation 开关在首次读取时打开。

## 2. 注入触摸 / 按键（HID）

用 `IOHIDEventSystemClient` + 合成 digitizer / keyboard 事件：
- `IOHIDEventSystemClientCreate(kCFAllocatorDefault)`，事件用 `IOHIDEventCreateDigitizerEvent` / `IOHIDEventCreateDigitizerFingerEvent`（touch/move/lift，含 `kIOHIDEventFieldIsBuiltIn`/`DigitizerIsDisplayIntegrated`），`IOHIDEventAppendEvent` 组合，`IOHIDEventSetSenderID(ev, 0x8000000817319371)`，`IOHIDEventSystemClientDispatchEvent(client, ev)`。
- 硬件键（home/音量/锁屏）：`IOHIDEventCreateKeyboardEvent(..., page, usage, down)` 同样 dispatch。Home = page 0x0C usage 0x40（Consumer AC Home），音量 0xE9/0xEA 等。
- 来源：OwnGoalStudio/TrollVNC `src/STHIDEventGenerator.mm`（完整实现，GPL-2，仅作参考不抄代码），witchan/ios-mcp `HIDManager`，Lessica/TrollSpeed `TSEventFetcher`。
- **需要的 entitlement：**`com.apple.private.hid.client.event-dispatch`（核心）、`com.apple.private.hid.manager.client`、`com.apple.private.hid.client.service-protected`、`com.apple.security.iokit-user-client-class`（含 `IOHIDEventServiceFastPathUserClient`、`IOHIDLibUserClient`）。
  来源：TrollVNC/TrollSpeed entitlements.plist。坐标单位是物理像素（screen bounds in pixels）。

## 3. 按 bundleId 打开 App

`LSApplicationWorkspace`（NSClassFromString）：
`[[LSApplicationWorkspace defaultWorkspace] openApplicationWithBundleID:@"com.tencent.xin"]`。
无需特殊 ent（普通 TrollStore App 即可）。拿前台 App bundleId / pid：SpringBoard 的 `SBFrontmostApplicationDisplayIdentifier`（需 ent）较难；改用 AX 的 `primaryApp.bundleId`/`pid`，或列出运行中 App。

## 4. 全屏截图（可截其他 App）

`IOSurface` + `CARenderServerRenderDisplay(0, NULL/CFSTR, surface, 0, 0)` 把整屏（含其他 App）渲染到一个 `IOSurfaceCreate` 的 surface，再转 CGImage→JPEG。
- 来源：TrollVNC `src/ScreenCapturer.mm`（`CARenderServerRenderDisplay`、`IOSurfaceCreate`、ARGB、`_unjailedReferenceBoundsInPixels`）。
- **需要的 entitlement：**`com.apple.QuartzCore.global-capture`（关键，截整屏/其他 App）、`com.apple.QuartzCore.secure-capture`、`com.apple.private.IOSurface.protected-access`、`com.apple.security.iokit-user-client-class` 含 `IOMobileFramebufferUserClient`/`IOSurfaceRootUserClient`。
  来源：TrollVNC entitlements；Apple 文档 `com.apple.developer.persistent-content-capture` 是公开 VNC 截屏 ent（备选）。
- 普通 `UIScreen`/快照 API 只能截自己 App，所以必须走 CARenderServer。

## 5. 后台存活（关键难点）

aiw 切后台会被挂起，WS 断开。方案（取自 TrollSpeed/DarkSpeed/TrollStore `spawnRoot`）：

**采用：巨魔 root helper 常驻辅助进程。** 主 App 用 `posix_spawn` + persona override 衍生一个**同包内的辅助二进制 `aiwuid`**，令它以 root/persona 99 常驻（`posix_spawnattr_set_persona_np(&attr,99,OVERRIDE)` + `set_persona_uid_np(0)` + `set_persona_gid_np(0)`，`POSIX_SPAWN_SETPGROUP`，**不 waitpid，让它脱离**）。该 helper 不走标准 App 生命周期，SpringBoard 不会在切后台/锁屏时杀它（TrollSpeed 的 HUD 正是这样常驻；关键是「spawn with root」否则解锁时被 SpringBoard 杀）。
- helper 持有 HID/截图/AX 的全部私有 ent，自己连 WS `/ws/device`（或通过本地 unix socket 受主 App 指挥），执行 ui.* 工具，所以**即使 aiw 在后台也能跑**。
- 需 `com.apple.private.persona-mgmt`（spawn as root）、`com.apple.private.security.no-sandbox`/`no-container`、`platform-application`、`com.apple.private.kernel.jetsam` + `com.apple.private.memorystatus`（避免被 Jetsam 杀）。
- 取舍：① root helper 复杂、要在 CI 上多编一个二进制并 ldid 伪签；② 常驻进程耗电、且「操作其他 App 时仍会把前台切走」（点击必然要目标 App 在前台）。所以后台存活主要保证**连接与调度**不断，真正点击时还是要把目标 App 切到前台（ui_open_app 会做）。③ 若 helper 这条路在某设备不稳，主 App 前台时仍可直接执行（degrade 到「操作时占前台」）。

**本期实现（定稿）：**
- 全部 ui.* 工具在主 App 进程里执行（UIControl.swift），私有 ent 签在主二进制上。
- 后台存活采用**静音音频保活**：ui.control 打开时，aiw 进后台播放音量 0、`.mixWithOthers` 的 WAV 循环（Info.plist `UIBackgroundModes audio`）+ `beginBackgroundTask`，进程与 `/ws/device` 不被挂起，Agent 能在微信在前台时继续 tree/tap/type/screenshot。
  - 优点：不用第二个二进制、不用 persona/root、改动小，CI 一次编过。
  - 缺点：用户在多任务里划掉 aiw、或系统内存紧张 Jetsam 时会断；会在控制中心显示一个“正在播放”的会话（音量 0）。
- **root helper 常驻**（TrollSpeed 式）留作下一步：更稳（划掉 App 也活），但需要多编一个 ldid 签名的 helper、`com.apple.private.persona-mgmt` + no-sandbox，且 helper 要自己维护 WS 连接和权限状态。
- 重启手机后：巨魔 App 正常可启动（TrollStore 已装为 System app；若 icon cache 重建需在 TrollStore 里 Refresh App Registrations），打开一次 aiw 即恢复连接。

## entitlements 汇总（加到 apps/ios/entitlements.plist，ldid 伪签 + 巨魔接受）
核心：
- com.apple.accessibility.api
- com.apple.private.hid.client.event-dispatch / .event-filter / .event-monitor / .service-protected
- com.apple.private.hid.manager.client
- com.apple.QuartzCore.global-capture / .secure-capture
- com.apple.private.IOSurface.protected-access
- com.apple.security.iokit-user-client-class: IOHIDEventServiceFastPathUserClient, IOHIDLibUserClient, IOMobileFramebufferUserClient, IOSurfaceRootUserClient, IOSurfaceAcceleratorClient
- com.apple.private.security.no-sandbox + platform-application（跑私有 HID/AX 需要 platform-application；注意 platform-application 会收紧部分沙箱，故配合 iokit 例外）
helper 常驻（预留，默认不编）：com.apple.private.persona-mgmt, com.apple.private.security.no-container, com.apple.private.kernel.jetsam, com.apple.private.memorystatus

**不破坏现有**：保留 com.apple.developer.healthkit(.access)、application-groups、application-identifier、get-task-allow。
定稿：**不加 platform-application / no-sandbox**（避免影响 HealthKit、App Group、容器），只加 accessibility.api + HID + QuartzCore + launchapplications + iokit-user-client-class（沿用 TrollVNC 的完整 GPU 列表，防止它变成白名单后 Metal/UIKit 渲染异常）+ `com.apple.security.exception.mach-lookup.global-name`（iohideventsystem、CARenderServer、AX 服务等）。若真机上 AX/HID 仍被沙箱拦，下一步再加 `com.apple.private.security.no-sandbox`（保留容器）。ldid 伪签对这些 ent 都接受（不属 banned 三件套）；build-ipa.sh 签名后用 `ldid -e` 校验关键 ent 仍在。

## 参考链接
- TrollStore：https://github.com/opa334/TrollStore/
- TrollVNC（截屏 CARenderServer + HID digitizer，GPL-2 参考）：https://github.com/owngoal-dev/TrollVNC ；entitlements：app/TrollVNC/TrollVNC/TrollVNC.entitlements
- TrollSpeed（root helper 常驻 posix_spawn persona）：https://github.com/Lessica/TrollSpeed sources/HUDHelper.mm；ents：supports/entitlements.plist
- DarkSpeed（HUD 常驻说明）：https://deepwiki.com/huami1314/DarkSpeed/2.2
- ios-mcp（跨进程 AXUIElement dlsym 全套）：https://github.com/witchan/ios-mcp MCPAXAttributeBridge.m / AXPrivate.h
- rpc-project（AXRuntime AXUIClient/AXElement + automation enable + ents.plist）：https://github.com/doronz88/rpc-project
- LSApplicationWorkspace openApplicationWithBundleID（公开逆向，普遍可用）
