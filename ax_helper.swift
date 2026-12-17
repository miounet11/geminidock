import Cocoa
import ApplicationServices
import Foundation

// MARK: - Exit codes
// 0: success
// 10: missing Accessibility permission
// 11: Gemini.app not installed or failed to launch / no main window
// 12: failed to switch to Task mode / start new task
// 13: failed to connect folder (or target outside connected roots / no idle mounted conversation)
// 14: failed to input prompt or submit
// 2: invalid CLI arguments

let kGeminiBundleID = "com.google.GeminiMacOS" // 依据: /Applications/Gemini.app/Contents/Info.plist CFBundleIdentifier; 实测: v1.153.4.1690 一致
let kGeminiAppPath = "/Applications/Gemini.app" // 依据: 本机安装路径; 实测: 存在且可执行
let kDefaultPlistRelPath = "Library/Preferences/com.google.GeminiMacOS.plist" // 依据: Gemini.app UserDefaults 域 com.google.GeminiMacOS; 实测: 按账号别名存 <user_alias>_connected_folders_bookmarks
let kDefaultAccountConfigRelPath = "Library/Application Support/com.google.GeminiMacOS/account_config" // 依据: Gemini.app argo.auth.AccountManagerConfig protobuf; 实测: field 4 为 active_user_alias（如 user1/user2/user3）
let kConnectedFoldersPlistKeySuffix = "_connected_folders_bookmarks" // 依据: 实测多账号 plist 确认按账号别名分键存储 (<user_alias>_connected_folders_bookmarks)
let kRecommendedRoots: [String] = { // 依据: 默认推荐父目录，可用 GEMINI_APP_RUN_PARENT_ROOTS 覆盖
    if let raw = ProcessInfo.processInfo.environment["GEMINI_APP_RUN_PARENT_ROOTS"], !raw.isEmpty {
        let parts = raw.split { $0 == ":" || $0 == "," }.map { String($0).trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
        if !parts.isEmpty { return parts }
    }
    return [
        NSHomeDirectory() + "/work",
        NSHomeDirectory() + "/Projects",
    ]
}() // 默认推荐父目录，可用 GEMINI_APP_RUN_PARENT_ROOTS 覆盖

let kDefaultMaxAXDepth = 25 // 依据: 继承原 ax_helper.swift 对 Gemini v1.153 AX 树深度预留; 实测: 目标控件均在 depth<=18 命中; 未验证: 大版本 UI 改版后是否需调大
let kDefaultPollIntervalMs: UInt32 = 80 // 依据: 兼顾 AX IPC 开销与响应速度; 实测: 正常负载下每轮查询 <30ms; 未验证: 15 槽并发高负载下是否需微调
let kMenuPollIntervalMs: UInt32 = 25 // 依据: 仅在显式 prepare-pool / --allow-folder-menu 建槽时轮询 AXMenu; 实测: 20-30ms 轮询可快速点选关闭; 未验证: 满载时最优间隔
let kFolderMenuPressTimeoutSec: Float = 4.0 // 依据: ConnectedFolderNSMenu 走同步 NSMenu.popUp 会阻塞 AXPress 返回,仅限显式建槽路径使用; 实测: 点选后 0.34-0.61s 返回; 未验证: 目录 >50 个时耗时
let kFolderMenuAppearTimeoutSec: Double = 2.5 // 依据: 显式建槽路径等待 AXMenu 出现上限; 实测: 0.16-0.33s 出现; 未验证: 极高负载首次弹窗上限
let kMenuCloseWaitSec: Double = 3.0 // 依据: 显式建槽路径点选或取消菜单后等待异步 AXPress 收尾; 实测: 0.16-0.27s 返回; 未验证: 异常卡死场景
let kMainWindowMinHeight: CGFloat = 200 // 依据: 过滤迷你对话/工具浮层窗口; 实测: 主窗口高度 882-893px; 未验证: 极小缩放窗口
let kAppLaunchTimeoutSec: Double = 15.0 // 依据: 冷启动 Gemini.app 预留; 实测: 已运行时 0s; 未验证: 冷机首次启动耗时
let kWindowAppearTimeoutSec: Double = 5.0 // 依据: 无主窗口时后台重建主窗口等待上限; 实测: 已有窗口 0s; 未验证: 关窗重建极限耗时
let kModeSwitchTimeoutSec: Double = 4.0 // 依据: 新建对话与切任务模式等待 AX 树刷新; 实测: 0.25-0.35s 完成; 未验证: 慢网/高负载上限
let kSendEnableTimeoutSec: Double = 3.0 // 依据: AXValue 写入后等待 send_button 启用; 实测: 0.2-0.3s 启用; 未验证: 超长提示词场景
let kSubmitVerifyHalfTimeoutSec: Double = 2.5 // 依据: 首次按发送后确认已提交,超时后台重试一次(总 5s); 实测: 0.5-0.8s 出现 stop_button 且输入框清空; 未验证: 网络抖动场景
let kBackupPromptPostDispatchWaitSec: Double = 1.5 // 依据: 派发后短窗检测立即弹出的备份上限提示卡片,同时不拖慢并发派发锁; 实测: 晚弹卡片由轮询阶段 dismiss-backup-prompt 兜底; 未验证: 不同体量目录首次弹窗延迟分布
let kSkipPostWaitSettleUs: UInt32 = 60_000 // 依据: 并发锁优化，--skip-post-wait 模式下点击发送后等待 60ms 让 SwiftUI 接收并配合浅层确认
let kSkipPostWaitQuickVerifySec: Double = 0.6 // 依据: --skip-post-wait 模式下锁内快速确认窗口上限 0.6s，未清空时补按一次并复核
let kBackupPromptDismissWaitSec: Double = 2.0 // 依据: 后台 AXPress「继续」后等待备份上限卡片消失确认; 实测: AXPress 后 SwiftUI 卡片 0.2-0.5s 移除; 未验证: 高负载极限刷新耗时
let kMaxReuseScanCandidates = 15 // 依据: 侧边栏复用扫描候选上限,平衡冷启动发现成功率与派发耗时; 实测: 15 条以内扫描 <2s; 未验证: 超长历史列表场景
let kSidebarToggleTimeoutSec: Double = 1.5 // 依据: 侧边栏折叠时后台按 sidebar_toggle 等待会话列表出现; 实测: 0.2-0.4s 展开; 未验证: 高负载极限耗时
let kConvSwitchTimeoutSec: Double = 1.5 // 依据: 侧边栏 AXPress 切换会话后等待输入区与挂载标签就绪; 实测: 0.25-0.5s 渲染完成; 未验证: 长对话渲染上限
let kSidebarScrollParentMaxHops = 12 // 依据: 从 sidebar.conversation 按钮沿 AXParent 向上找侧栏 AXScrollArea 的最大层数; 未验证: 大版本嵌套加深时需调大
let kSidebarScrollStep: Double = 0.18 // 依据: 侧栏懒加载每屏约 20 条,按 0.18 步进配合可见行优先扫描覆盖全表且减少滚屏次数
let kSidebarMaxScrollSteps = 12 // 依据: 侧栏滚动查找最大步数上限 12,防止异常滚动条死循环并控制最坏滚屏耗时 <1s
let kSidebarScrollSettleUs: UInt32 = 70_000 // 依据: 调整 AXVerticalScrollBar 后等待 SwiftUI 懒加载列表渲染新行的时间(70ms)
let kSidebarScrollRestoreUs: UInt32 = 50_000 // 依据: 还原侧栏滚动位置后等待 AXValue 稳定再读回确认的时间(50ms)
let kRenameMenuAppearTimeoutSec: Double = 2.0 // 依据: 侧栏会话打开菜单等待 AXMenu 出现上限，避免无菜单时拖慢派发
let kRenameFieldAppearTimeoutSec: Double = 2.0 // 依据: 点击重命名菜单项后等待标题输入框(AXTextField)出现上限
let kRenameConfirmWaitSec: Double = 1.5 // 依据: 提交新标题后等待输入框收起与侧栏标题刷新上限
let kRenameMenuScanDepth = 16 // 依据: 扫描主窗口与侧栏内 AXMenu 的深度上限，与 listSidebarConversations 一致
let kRenameMenuItemDepth = 8 // 依据: AXMenu 内部扫描 AXMenuItem 的深度上限，与 withBackgroundFolderMenu 一致
let kRenameParentMaxHops = 3 // 依据: 从 sidebar.conversation 按钮沿 AXParent 向上找行容器与更多按钮的最大层数
let kRenamePollIntervalMs: UInt32 = 40 // 依据: 侧栏重命名菜单与输入框轮询间隔 40ms，兼顾响应速度与 AX IPC 开销

let kMaxModelCycleSteps = 24 // 依据: Gemini.app 多模型×多思考等级（含 xhigh/高/中/低/自动）可达 12-16 步，上限 24 步确保完整遍历
let kModelSwitchWaitSec: Double = 0.8 // 依据: 按下「下一个模型」菜单项后等待 tab_stop_model_selector 文案刷新的上限
let kSidebarPressMaxRetries = 3 // 依据: SwiftUI 虚拟化侧栏重排偶发 AXError -25202/-25204，重定位句柄最多重试 3 次
let kVerifiedSlotCacheTTLSec: Double = 600.0 // 依据: serve 常驻会话槽位挂载校验缓存 10 分钟，避免每次派发全正文遍历
let kBackupNegativeCacheTTLSec: Double = 25.0 // 依据: 无备份上限卡片负缓存 25 秒，避免轮询空扫 AX 树
let kModelReadCacheTTLSec: Double = 5.0 // 依据: read-model 短缓存 5 秒，降低重复查询 AX 开销
let kQuotaLimitedModelTTLSec: Double = 300.0 // 依据: 已知配额达上限模型缓存 5 分钟，减少无效切换探测
let kBackupScrollTailLimit = 8 // 依据: 备份上限卡片仅出现在最新回合底部，仅扫描 AXScrollArea 末尾 8 个子节点
let kAXMessagingTimeoutSec: Float = 2.0 // 依据: 限制单次 AX Mach IPC 阻塞上限为 2.0s，避免默认 6s 超时卡死
let kAXLeafRoles: Set<String> = ["AXStaticText", "AXHeading", "AXImage", "AXScrollBar", "AXSplitter", "AXValueIndicator"] // 依据: 叶子角色无子控件树，遍历时跳过 AXChildren 避免无效 IPC（保留 AXUnknown 因 SwiftUI 自定义视图可能嵌套子控件）
let kContentControlScanMaxDepth = 8 // 依据: 实测 Gemini v1.153 内容区控件通常位于 depth<=8，且叶子/按钮/滚区早停几乎零开销
let kTranscriptTailGroupLimit = 16 // 依据: 备份卡片与工具确认仅出现在最新回合，逆序仅扫尾部最多 16 个消息组
let kBackupScanNodeBudget = 180 // 依据: 有界逆序扫描节点预算上限 180，防止长对话正文遍历卡死
let kTranscriptMarkerNodeBudget = 800 // 依据: 正文挂载标记逆序早停扫描节点预算上限 800
let kToolConfirmationRegexes: [NSRegularExpression] = [ // 依据: 预编译工具运行确认标题正则，避免高频轮询重复编译
    #"^要运行\s*[“「『"]([^”」』"\r\n]+)[”」』"]\s*吗\s*[?？]$"#,
    #"^(?:Do you want to run|Run)\s+[“"]([^”"\r\n]+)[”"]\s*[?？]$"#,
].compactMap { try? NSRegularExpression(pattern: $0, options: [.caseInsensitive]) }

final class AXSessionCache {
    struct CachedAliasEntry {
        var cfgPath: String
        var statSig: String
        var plistEnv: String
        var alias: String?
    }
    struct CachedFoldersEntry {
        var plistPath: String
        var activeUserAlias: String
        var statSig: String
        var plistEnv: String
        var folders: [String]
    }

    var pid: pid_t = 0
    var mainWindow: AXUIElement?
    var sidebarContainer: AXUIElement?
    var sidebarOutline: AXUIElement?
    var contentContainer: AXUIElement?
    var convButtons: [String: AXUIElement] = [:]
    var cachedMachineId: String?
    var aliasCache: CachedAliasEntry?
    var foldersCache: CachedFoldersEntry?

    func ensurePid(_ newPid: pid_t) {
        if pid != newPid {
            pid = newPid
            clearUIHandles()
        }
    }

    func clearUIHandles() {
        mainWindow = nil
        sidebarContainer = nil
        sidebarOutline = nil
        contentContainer = nil
        convButtons.removeAll()
    }
}

let gAXCache = AXSessionCache()

final class ServeSessionCache {
    struct VerifiedSlotEntry {
        var mountCanonical: String
        var machineId: String
        var verifiedAt: CFAbsoluteTime
    }

    var verifiedSlots: [String: VerifiedSlotEntry] = [:]
    var backupNegativeCache: [String: CFAbsoluteTime] = [:]
    var cachedModelName: String = ""
    var cachedModelRaw: String = ""
    var cachedModelAt: CFAbsoluteTime = 0
    var modelCycleOrder: [String] = []
    var quotaLimitedModels: [String: CFAbsoluteTime] = [:]

    func isBackupNegativeCached(key: String, now: CFAbsoluteTime = CFAbsoluteTimeGetCurrent()) -> Bool {
        guard let ts = backupNegativeCache[key] else { return false }
        if (now - ts) < kBackupNegativeCacheTTLSec {
            return true
        }
        backupNegativeCache.removeValue(forKey: key)
        return false
    }

    func setBackupNegativeCache(key: String, now: CFAbsoluteTime = CFAbsoluteTimeGetCurrent()) {
        backupNegativeCache[key] = now
    }

    func clearBackupNegativeCache(key: String) {
        backupNegativeCache.removeValue(forKey: key)
    }

    func isSlotVerified(convId: String, mountCanonical: String, machineId: String, now: CFAbsoluteTime = CFAbsoluteTimeGetCurrent()) -> Bool {
        guard let entry = verifiedSlots[convId] else { return false }
        if (now - entry.verifiedAt) >= kVerifiedSlotCacheTTLSec {
            verifiedSlots.removeValue(forKey: convId)
            return false
        }
        return entry.mountCanonical == mountCanonical && entry.machineId == machineId
    }

    func markSlotVerified(convId: String, mountCanonical: String, machineId: String, now: CFAbsoluteTime = CFAbsoluteTimeGetCurrent()) {
        verifiedSlots[convId] = VerifiedSlotEntry(mountCanonical: mountCanonical, machineId: machineId, verifiedAt: now)
    }

    func isModelQuotaLimited(_ modelName: String, now: CFAbsoluteTime = CFAbsoluteTimeGetCurrent()) -> Bool {
        let key = modelName.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard let ts = quotaLimitedModels[key] else { return false }
        if (now - ts) < kQuotaLimitedModelTTLSec {
            return true
        }
        quotaLimitedModels.removeValue(forKey: key)
        return false
    }

    func markModelQuotaLimited(_ modelName: String, now: CFAbsoluteTime = CFAbsoluteTimeGetCurrent()) {
        let key = modelName.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if !key.isEmpty {
            quotaLimitedModels[key] = now
        }
    }
}

struct BatchConvPollItem: Codable {
    var conv_found: Bool
    var in_progress: Bool
    var needs_attention: Bool
    var sidebar_busy: Bool
    var has_stop_button: Bool
    var sidebar_desc: String?
    var tool_allowed: String?
    var backup_skipped: Bool
}

struct JSONResult: Codable {
    var ok: Bool
    var code: Int
    var message: String?
    var error: String?
    var folder_mode: String?
    var mount_dir: String?
    var target_dir: String?
    var foreground_sec: Double?
    var prev_app: String?
    var window_title: String?
    var trusted: Bool?
    var gemini_running: Bool?
    var gemini_installed: Bool?
    var connected_folders: [String]?
    var active_user_alias: String?
    var recommended_roots: [String: Bool]?
    var backup_skipped: Bool?
    var conv_id: String?
    var dispatch_mode: String?
    var pool_all_busy: Bool?
    var invalid_convs: [String]?
    var desktop_restored: Bool?
    var gemini_prev_state: String?
    var restore_steps: [String]?
    var restore_sec: Double?
    var conv_found: Bool?
    var in_progress: Bool?
    var needs_attention: Bool?
    var sidebar_busy: Bool?
    var has_stop_button: Bool?
    var sidebar_desc: String?
    var continued: Bool?
    var sidebar_scrolled: Bool?
    var sidebar_scroll_before: Double?
    var sidebar_scroll_after: Double?
    var press_fallback_selected: Bool?
    var stopped: Bool?
    var tool_allowed: String?
    var renamed: Bool?
    var conv_title: String?
    var model_tier: String?
    var model_readable: Bool?
    var model_name: String?
    var model_requested: String?
    var model_switched: Bool?
    var model_warning: String?
    var available_models: [String]?
    var batch_results: [String: BatchConvPollItem]?
    var composer_ready: Bool?
    var composer_has_draft: Bool?
    var composer_draft_len: Int?
    var composer_draft_text: String?
    var slot_idle_ready: Bool?
    var screen_locked: Bool?
    var step_timings_ms: [String: Double]?
    var machine_id: String?
    var foreign_device: Bool?
}

func normalizeConvId(_ raw: String) -> String {
    let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    if trimmed.hasPrefix("c_") && !trimmed.hasPrefix("sidebar.conversation.") {
        return "sidebar.conversation." + trimmed
    }
    return trimmed
}

func runProcessCapture(executable: String, arguments: [String]) -> String {
    let task = Process()
    task.executableURL = URL(fileURLWithPath: executable)
    task.arguments = arguments
    let pipe = Pipe()
    task.standardOutput = pipe
    task.standardError = Pipe()
    do {
        try task.run()
        task.waitUntilExit()
        guard task.terminationStatus == 0 else { return "" }
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        return String(data: data, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
    } catch {
        return ""
    }
}

func sanitizeMachineId(_ raw: String) -> String {
    var s = raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    if s.hasSuffix(".local") {
        s = String(s.dropLast(6))
    }
    let allowed = CharacterSet(charactersIn: "abcdefghijklmnopqrstuvwxyz0123456789-_")
    let scalars = s.unicodeScalars.map { allowed.contains($0) ? Character($0) : "-" }
    let collapsed = String(scalars).trimmingCharacters(in: CharacterSet(charactersIn: "-_"))
    if collapsed.isEmpty { return "" }
    return String(collapsed.prefix(32))
}

func resolveMachineId(_ explicit: String = "") -> String {
    let exp = sanitizeMachineId(explicit)
    if !exp.isEmpty { return exp }
    if let env = ProcessInfo.processInfo.environment["GEMINI_DOCK_MACHINE_ID"] {
        let s = sanitizeMachineId(env)
        if !s.isEmpty { return s }
    }
    if let plist = ProcessInfo.processInfo.environment["GEMINI_APP_RUN_PLIST"], !plist.isEmpty {
        return ""
    }
    if let cached = gAXCache.cachedMachineId, !cached.isEmpty {
        return cached
    }
    let sc = sanitizeMachineId(runProcessCapture(executable: "/usr/sbin/scutil", arguments: ["--get", "LocalHostName"]))
    if !sc.isEmpty {
        gAXCache.cachedMachineId = sc
        return sc
    }
    let host = sanitizeMachineId(ProcessInfo.processInfo.hostName)
    let resolved = host.isEmpty ? "mac-local" : host
    gAXCache.cachedMachineId = resolved
    return resolved
}

func isForeignMachineSidebarDesc(_ desc: String, myMachineId: String) -> Bool {
    guard !myMachineId.isEmpty else { return false }
    let lowerDesc = desc.lowercased()
    let lowerMine = myMachineId.lowercased()
    if let range = lowerDesc.range(of: "gd:") {
        let after = lowerDesc[range.upperBound...]
        if let hashIdx = after.firstIndex(of: "#") {
            let tag = String(after[..<hashIdx]).trimmingCharacters(in: .whitespacesAndNewlines)
            if !tag.isEmpty && tag != lowerMine {
                return true
            }
        }
    }
    if let range = lowerDesc.range(of: "[host=") {
        let after = lowerDesc[range.upperBound...]
        if let endIdx = after.firstIndex(of: "]") {
            let tag = String(after[..<endIdx]).trimmingCharacters(in: .whitespacesAndNewlines)
            if !tag.isEmpty && tag != lowerMine {
                return true
            }
        }
    }
    return false
}

func bodyBelongsToMachine(_ joinedBody: String, myMachineId: String) -> Bool {
    guard !myMachineId.isEmpty else { return true }
    let lowerBody = joinedBody.lowercased()
    let lowerMine = myMachineId.lowercased()
    var searchStart = lowerBody.startIndex
    var sawAnyHostTag = false
    while let range = lowerBody.range(of: "[host=", range: searchStart..<lowerBody.endIndex) {
        let after = lowerBody[range.upperBound...]
        if let endIdx = after.firstIndex(of: "]") {
            sawAnyHostTag = true
            let tag = String(after[..<endIdx]).trimmingCharacters(in: .whitespacesAndNewlines)
            if tag == lowerMine {
                return true
            }
            searchStart = after.index(after: endIdx)
        } else {
            break
        }
    }
    return !sawAnyHostTag
}

func findMainWindowSheet(_ mw: AXUIElement) -> AXUIElement? {
    if let sheets = axAttr(mw, "AXSheets") as? [AXUIElement], let s = sheets.first {
        return s
    }
    for c in axChildren(mw) {
        if axString(c, kAXRoleAttribute) == "AXSheet" {
            return c
        }
    }
    return nil
}

func detectAndDismissDeviceChangeAlert(_ axApp: AXUIElement, dismiss: Bool = true) -> Bool {
    guard let mw = getMainWindow(axApp) else { return false }
    guard let sheet = findMainWindowSheet(mw) else {
        return false
    }
    var texts: [String] = []
    collectNonSidebarTexts(sheet, maxDepth: 8, out: &texts)
    let joined = texts.joined(separator: "\n")
    let isDeviceAlert = joined.contains("要发起新对话串吗") ||
        joined.contains("在其他设备上创建") ||
        joined.contains("Start a new thread") ||
        joined.contains("another device")
    guard isDeviceAlert else { return false }
    if dismiss {
        if let okBtn = axFind(sheet, maxDepth: 6, pred: { el in
            guard axString(el, kAXRoleAttribute) == "AXButton" else { return false }
            let t = axString(el, kAXTitleAttribute)
            let d = axString(el, kAXDescriptionAttribute)
            return t == "继续" || t == "Continue" || t == "确定" || t == "OK" ||
                   d == "继续" || d == "Continue" || d == "确定" || d == "OK"
        }) {
            axPress(okBtn)
            _ = waitUntil(timeoutSec: 1.5, intervalMs: 60) {
                findMainWindowSheet(mw) == nil
            }
        }
    }
    return true
}

func emitAndExit(_ res: JSONResult) -> Never {
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.withoutEscapingSlashes]
    if let data = try? encoder.encode(res), let s = String(data: data, encoding: .utf8) {
        print(s)
    } else {
        print("{\"ok\":\(res.ok),\"code\":\(res.code)}")
    }
    fflush(stdout)
    exit(Int32(res.code))
}

// MARK: - Path & Plist Connected Folder Helpers

func canonicalPath(_ raw: String) -> String {
    var s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    if s == "~" {
        s = NSHomeDirectory()
    } else if s.hasPrefix("~/") {
        s = NSHomeDirectory() + String(s.dropFirst(1))
    }
    if let resolved = realpath(s, nil) {
        defer { free(resolved) }
        return String(cString: resolved)
    }
    let url = URL(fileURLWithPath: s).standardizedFileURL.resolvingSymlinksInPath()
    return url.path
}

func plistPath() -> String {
    if let custom = ProcessInfo.processInfo.environment["GEMINI_APP_RUN_PLIST"], !custom.isEmpty {
        return canonicalPath(custom)
    }
    return NSHomeDirectory() + "/" + kDefaultPlistRelPath
}

func isAllowedMountRoot(_ path: String) -> Bool {
    if path == "/" || path == "/Users" || path == "/Volumes" || path == "/tmp" || path == "/private/tmp" {
        return false
    }
    return path.hasPrefix("/")
}

func isPath(_ targetCanonical: String, under rootCanonical: String) -> Bool {
    guard isAllowedMountRoot(rootCanonical) else { return false }
    if targetCanonical == rootCanonical { return true }
    let prefix = rootCanonical.hasSuffix("/") ? rootCanonical : (rootCanonical + "/")
    return targetCanonical.hasPrefix(prefix)
}

func accountConfigPath() -> String? {
    if let custom = ProcessInfo.processInfo.environment["GEMINI_APP_RUN_ACCOUNT_CONFIG"] {
        let trimmed = custom.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? nil : canonicalPath(trimmed)
    }
    if let customPlist = ProcessInfo.processInfo.environment["GEMINI_APP_RUN_PLIST"],
       !customPlist.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
        // 测试或自定义 plist 未显式指定 GEMINI_APP_RUN_ACCOUNT_CONFIG 时，不读取宿主机真实 account_config，避免跨环境串扰
        return nil
    }
    return NSHomeDirectory() + "/" + kDefaultAccountConfigRelPath
}

func readProtobufVarint(_ bytes: [UInt8], offset: inout Int) -> UInt64? {
    var result: UInt64 = 0
    var shift: UInt64 = 0
    while offset < bytes.count {
        let byte = bytes[offset]
        offset += 1
        if shift == 63 && byte > 1 {
            return nil
        }
        result |= UInt64(byte & 0x7F) << shift
        if (byte & 0x80) == 0 {
            return result
        }
        shift += 7
        if shift > 63 {
            return nil
        }
    }
    return nil
}

/// 解析 Gemini.app `account_config`（protobuf `argo.auth.AccountManagerConfig`）中的 field 4 (`active_user_alias`)。
func parseActiveUserAliasFromAccountConfigData(_ data: Data) -> String? {
    let bytes = [UInt8](data)
    var offset = 0
    var activeAlias: String? = nil

    while offset < bytes.count {
        guard let tag = readProtobufVarint(bytes, offset: &offset) else { return nil }
        let fieldNumber = tag >> 3
        let wireType = tag & 0x7
        guard fieldNumber > 0 else { return nil }

        switch wireType {
        case 0: // varint
            guard readProtobufVarint(bytes, offset: &offset) != nil else { return nil }
        case 1: // 64-bit
            guard bytes.count - offset >= 8 else { return nil }
            offset += 8
        case 2: // length-delimited
            guard let lenU64 = readProtobufVarint(bytes, offset: &offset),
                  lenU64 <= UInt64(bytes.count - offset) else { return nil }
            let len = Int(lenU64)
            let start = offset
            offset += len
            if fieldNumber == 4 {
                if len == 0 {
                    activeAlias = nil
                } else {
                    guard let raw = String(bytes: bytes[start..<offset], encoding: .utf8) else { return nil }
                    let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
                    guard !trimmed.isEmpty,
                          trimmed == raw,
                          trimmed.unicodeScalars.allSatisfy({ $0.value >= 0x21 && $0.value <= 0x7E }) else {
                        return nil
                    }
                    activeAlias = trimmed
                }
            }
        case 5: // 32-bit
            guard bytes.count - offset >= 4 else { return nil }
            offset += 4
        default:
            return nil
        }
    }
    return activeAlias
}

func fileStatSignature(_ path: String) -> String {
    var st = stat()
    if stat(path, &st) != 0 {
        return "missing"
    }
    return "\(st.st_ino):\(st.st_size):\(st.st_mtimespec.tv_sec):\(st.st_mtimespec.tv_nsec)"
}

func resolveActiveUserAlias() -> String? {
    if let raw = ProcessInfo.processInfo.environment["GEMINI_APP_RUN_USER_ALIAS"]?.trimmingCharacters(in: .whitespacesAndNewlines),
       !raw.isEmpty {
        return raw
    }
    guard let cfgPath = accountConfigPath() else {
        return nil
    }
    let plistEnv = ProcessInfo.processInfo.environment["GEMINI_APP_RUN_PLIST"] ?? ""
    let sig = fileStatSignature(cfgPath)
    if let cached = gAXCache.aliasCache,
       cached.cfgPath == cfgPath && cached.statSig == sig && cached.plistEnv == plistEnv {
        return cached.alias
    }
    var resolved: String? = nil
    if let data = try? Data(contentsOf: URL(fileURLWithPath: cfgPath)),
       let alias = parseActiveUserAliasFromAccountConfigData(data) {
        resolved = alias
    }
    gAXCache.aliasCache = AXSessionCache.CachedAliasEntry(
        cfgPath: cfgPath,
        statSig: sig,
        plistEnv: plistEnv,
        alias: resolved
    )
    return resolved
}

func connectedFolderBookmarkDicts(in dict: NSDictionary, activeUserAlias: String?) -> [[String: Data]] {
    if let alias = activeUserAlias, !alias.isEmpty {
        let key = alias + kConnectedFoldersPlistKeySuffix
        if let bms = dict[key] as? [String: Data] {
            return [bms]
        }
        return []
    }
    var out: [[String: Data]] = []
    let keys = (dict.allKeys as? [String] ?? []).sorted()
    for key in keys {
        let isBookmarkKey = (key.count > kConnectedFoldersPlistKeySuffix.count && key.hasSuffix(kConnectedFoldersPlistKeySuffix))
            || key == "connected_folders_bookmarks"
        guard isBookmarkKey, let bms = dict[key] as? [String: Data] else { continue }
        out.append(bms)
    }
    return out
}

func readAuthorizedConnectedFolders(activeUserAlias: String? = resolveActiveUserAlias()) -> [String] {
    let path = plistPath()
    let plistEnv = ProcessInfo.processInfo.environment["GEMINI_APP_RUN_PLIST"] ?? ""
    let aliasKey = activeUserAlias ?? ""
    let sig = fileStatSignature(path)
    if let cached = gAXCache.foldersCache,
       cached.plistPath == path && cached.activeUserAlias == aliasKey && cached.statSig == sig && cached.plistEnv == plistEnv {
        return cached.folders
    }
    guard let dict = NSDictionary(contentsOfFile: path) else {
        gAXCache.foldersCache = AXSessionCache.CachedFoldersEntry(
            plistPath: path,
            activeUserAlias: aliasKey,
            statSig: sig,
            plistEnv: plistEnv,
            folders: []
        )
        return []
    }
    var paths: Set<String> = []

    for bms in connectedFolderBookmarkDicts(in: dict, activeUserAlias: activeUserAlias) {
        for (_, data) in bms {
            var isStale = false
            if let url = try? URL(
                resolvingBookmarkData: data,
                options: [.withoutUI, .withoutMounting],
                relativeTo: nil,
                bookmarkDataIsStale: &isStale
            ), !isStale {
                let p = canonicalPath(url.path)
                if isAllowedMountRoot(p) {
                    paths.insert(p)
                }
            } else if let vals = URL.resourceValues(forKeys: [.pathKey], fromBookmarkData: data),
                      let rawPath = vals.path, !rawPath.isEmpty {
                let p = canonicalPath(rawPath)
                if isAllowedMountRoot(p) && FileManager.default.fileExists(atPath: p) {
                    paths.insert(p)
                }
            }
        }
    }
    if ProcessInfo.processInfo.environment["GEMINI_APP_RUN_PLIST"] != nil,
       let testArr = dict["test_connected_folders"] as? [String] {
        for raw in testArr {
            let p = canonicalPath(raw)
            if isAllowedMountRoot(p) {
                paths.insert(p)
            }
        }
    }
    let sorted = paths.sorted()
    gAXCache.foldersCache = AXSessionCache.CachedFoldersEntry(
        plistPath: path,
        activeUserAlias: aliasKey,
        statSig: sig,
        plistEnv: plistEnv,
        folders: sorted
    )
    return sorted
}

func findBestConnectedRoot(targetCanonical: String, roots: [String]) -> String? {
    var best: String? = nil
    for raw in roots {
        let r = canonicalPath(raw)
        guard isPath(targetCanonical, under: r) else { continue }
        if best == nil || r.count > best!.count {
            best = r
        }
    }
    return best
}

func recommendedRootsStatus(connected: [String]) -> [String: Bool] {
    var out: [String: Bool] = [:]
    for r in kRecommendedRoots {
        let canon = canonicalPath(r)
        out[canon] = connected.contains(canon)
    }
    return out
}

// MARK: - AX Helpers

func axMultiAttr(_ el: AXUIElement, _ names: [String]) -> [String: AnyObject] {
    var valuesRef: CFArray?
    let err = AXUIElementCopyMultipleAttributeValues(
        el,
        names as CFArray,
        AXCopyMultipleAttributeOptions(rawValue: 0),
        &valuesRef
    )
    guard err == .success || err == .attributeUnsupported,
          let rawList = valuesRef as [AnyObject]? else {
        return [:]
    }
    var out: [String: AnyObject] = [:]
    let axValType = AXValueGetTypeID()
    let count = min(names.count, rawList.count)
    for idx in 0..<count {
        let raw = rawList[idx]
        if CFGetTypeID(raw) == axValType {
            let axVal = raw as! AXValue
            if AXValueGetType(axVal) == .axError {
                continue
            }
        }
        out[names[idx]] = raw
    }
    return out
}

func axDictStr(_ d: [String: AnyObject], _ key: String) -> String {
    return d[key] as? String ?? ""
}

func axDictBool(_ d: [String: AnyObject], _ key: String) -> Bool? {
    if let b = d[key] as? Bool { return b }
    if let n = d[key] as? NSNumber { return n.boolValue }
    return nil
}

func axDictChildren(_ d: [String: AnyObject], _ key: String = kAXChildrenAttribute) -> [AXUIElement] {
    return d[key] as? [AXUIElement] ?? []
}

func axAttr(_ el: AXUIElement, _ name: String) -> AnyObject? {
    var val: AnyObject?
    let err = AXUIElementCopyAttributeValue(el, name as CFString, &val)
    return err == .success ? val : nil
}

func axString(_ el: AXUIElement, _ name: String) -> String {
    return axAttr(el, name) as? String ?? ""
}

func axBool(_ el: AXUIElement, _ name: String) -> Bool? {
    if let b = axAttr(el, name) as? Bool { return b }
    if let n = axAttr(el, name) as? NSNumber { return n.boolValue }
    return nil
}

func axActions(_ el: AXUIElement) -> [String] {
    var names: CFArray?
    if AXUIElementCopyActionNames(el, &names) == .success, let arr = names as? [String] {
        return arr
    }
    return []
}

func axChildren(_ el: AXUIElement) -> [AXUIElement] {
    return axAttr(el, kAXChildrenAttribute) as? [AXUIElement] ?? []
}

func axFrame(_ el: AXUIElement) -> CGRect? {
    let attrs = axMultiAttr(el, [kAXPositionAttribute, kAXSizeAttribute])
    guard let pObj = attrs[kAXPositionAttribute],
          let sObj = attrs[kAXSizeAttribute],
          CFGetTypeID(pObj) == AXValueGetTypeID(),
          CFGetTypeID(sObj) == AXValueGetTypeID() else { return nil }
    var pt = CGPoint.zero
    var sz = CGSize.zero
    guard AXValueGetValue(pObj as! AXValue, .cgPoint, &pt),
          AXValueGetValue(sObj as! AXValue, .cgSize, &sz) else { return nil }
    return CGRect(origin: pt, size: sz)
}

func axFind(
    _ el: AXUIElement,
    maxDepth: Int = kDefaultMaxAXDepth,
    depth: Int = 0,
    reverseChildren: Bool = false,
    skipRoles: Set<String> = [],
    pred: (AXUIElement) -> Bool
) -> AXUIElement? {
    let role = axString(el, kAXRoleAttribute)
    if depth > 0 && !skipRoles.isEmpty && skipRoles.contains(role) {
        return nil
    }
    if pred(el) { return el }
    if depth >= maxDepth || kAXLeafRoles.contains(role) { return nil }
    let children = axChildren(el)
    if reverseChildren {
        for c in children.reversed() {
            if let f = axFind(c, maxDepth: maxDepth, depth: depth + 1, reverseChildren: true, skipRoles: skipRoles, pred: pred) {
                return f
            }
        }
    } else {
        for c in children {
            if let f = axFind(c, maxDepth: maxDepth, depth: depth + 1, reverseChildren: false, skipRoles: skipRoles, pred: pred) {
                return f
            }
        }
    }
    return nil
}

func axFindAll(_ el: AXUIElement, maxDepth: Int = kDefaultMaxAXDepth, depth: Int = 0, pred: (AXUIElement) -> Bool, out: inout [AXUIElement]) {
    let role = axString(el, kAXRoleAttribute)
    if pred(el) { out.append(el) }
    if depth >= maxDepth || kAXLeafRoles.contains(role) { return }
    for c in axChildren(el) {
        axFindAll(c, maxDepth: maxDepth, depth: depth + 1, pred: pred, out: &out)
    }
}

@discardableResult
func axPress(_ el: AXUIElement) -> AXError {
    return AXUIElementPerformAction(el, kAXPressAction as CFString)
}

@discardableResult
func axCancel(_ el: AXUIElement) -> AXError {
    return AXUIElementPerformAction(el, kAXCancelAction as CFString)
}

func waitUntil(timeoutSec: Double, intervalMs: UInt32 = kDefaultPollIntervalMs, _ cond: () -> Bool) -> Bool {
    let deadline = Date().addingTimeInterval(timeoutSec)
    while Date() < deadline {
        if cond() { return true }
        usleep(intervalMs * 1000)
    }
    return cond()
}

// MARK: - Process Helper (Strictly Background, No Window Raising)

func runProcess(_ path: String, _ args: [String]) -> Int32 {
    let p = Process()
    p.executableURL = URL(fileURLWithPath: path)
    p.arguments = args
    p.standardOutput = FileHandle.nullDevice
    p.standardError = FileHandle.nullDevice
    do {
        try p.run()
        p.waitUntilExit()
        return p.terminationStatus
    } catch {
        return -1
    }
}

// MARK: - Gemini Window Helpers

func getGeminiApp() -> NSRunningApplication? {
    return NSRunningApplication.runningApplications(withBundleIdentifier: kGeminiBundleID).first
}

func ensureGeminiRunning() -> NSRunningApplication? {
    // 绝不恢复隐藏或激活窗口：实测隐藏/最小化状态下 AX 树和全部后台复用派发均可用。
    if let app = getGeminiApp() {
        return app
    }
    guard FileManager.default.fileExists(atPath: kGeminiAppPath) else { return nil }
    // -g 后台启动不激活，-j 隐藏启动不弹出窗口
    _ = runProcess("/usr/bin/open", ["-g", "-j", "-a", kGeminiAppPath])
    _ = waitUntil(timeoutSec: kAppLaunchTimeoutSec, intervalMs: 250) { getGeminiApp() != nil }
    usleep(800_000) // 依据: 冷启动后等待 AX 树初始化; 未验证: 极慢冷启是否需更久
    return getGeminiApp()
}

func isScreenLocked() -> Bool {
    guard let dict = CGSessionCopyCurrentDictionary() as? [String: Any] else { return false }
    if let locked = dict["CGSSessionScreenIsLocked"] as? Bool { return locked }
    if let num = dict["CGSSessionScreenIsLocked"] as? NSNumber { return num.boolValue }
    return false
}

let kScreenLockedError = "macOS 当前处于锁屏状态 (CGSSessionScreenIsLocked=1)，WindowServer 已暂停窗口辅助功能树；请先解锁屏幕后再派发"

func getMainWindow(_ axApp: AXUIElement) -> AXUIElement? {
    var pid: pid_t = 0
    if AXUIElementGetPid(axApp, &pid) == .success && pid > 0 {
        gAXCache.ensurePid(pid)
    }
    if let cached = gAXCache.mainWindow {
        let attrs = axMultiAttr(cached, [kAXRoleAttribute, kAXSubroleAttribute, "AXIdentifier", kAXSizeAttribute])
        let role = axDictStr(attrs, kAXRoleAttribute)
        let sub = axDictStr(attrs, kAXSubroleAttribute)
        let id = axDictStr(attrs, "AXIdentifier")
        var heightOk = true
        if let sObj = attrs[kAXSizeAttribute], CFGetTypeID(sObj) == AXValueGetTypeID() {
            var sz = CGSize.zero
            if AXValueGetValue(sObj as! AXValue, .cgSize, &sz) {
                heightOk = sz.height >= kMainWindowMinHeight
            }
        }
        if role == "AXWindow" && sub == "AXStandardWindow" && id != "open-panel" && heightOk {
            return cached
        }
        gAXCache.clearUIHandles()
    }
    let windows = axAttr(axApp, kAXWindowsAttribute) as? [AXUIElement] ?? []
    var candidates: [(el: AXUIElement, title: String)] = []
    for w in windows {
        let attrs = axMultiAttr(w, [kAXSubroleAttribute, "AXIdentifier", kAXSizeAttribute, kAXTitleAttribute])
        let sub = axDictStr(attrs, kAXSubroleAttribute)
        let id = axDictStr(attrs, "AXIdentifier")
        if sub != "AXStandardWindow" || id == "open-panel" { continue }
        if let sObj = attrs[kAXSizeAttribute], CFGetTypeID(sObj) == AXValueGetTypeID() {
            var sz = CGSize.zero
            if AXValueGetValue(sObj as! AXValue, .cgSize, &sz), sz.height < kMainWindowMinHeight {
                continue
            }
        }
        candidates.append((w, axDictStr(attrs, kAXTitleAttribute)))
    }
    let chosen = candidates.first(where: { $0.title == "Gemini" || $0.title.hasPrefix("Gemini -") || $0.title.hasPrefix("Gemini –") })?.el
        ?? candidates.first?.el
    if let mw = chosen {
        gAXCache.mainWindow = mw
    }
    return chosen
}

func getOpenPanel(_ axApp: AXUIElement) -> AXUIElement? {
    let windows = axAttr(axApp, kAXWindowsAttribute) as? [AXUIElement] ?? []
    return windows.first { axString($0, "AXIdentifier") == "open-panel" }
}

func ensureMainWindow(_ axApp: AXUIElement, app: NSRunningApplication) -> AXUIElement? {
    if isScreenLocked() { return nil }
    // 最小化、隐藏(⌘H)、压在别的窗口下、桌面最上但非前台四种状态均可直接拿到主窗口，严禁做任何恢复/抬升动作。
    if let mw = getMainWindow(axApp) { return mw }

    // 仅在真正完全没有主窗口（如用户 ⌘W 关窗或冷启动未建窗）时后台建窗，并立即保持隐藏或最小化，避免停留在屏幕上。
    let wasHidden = app.isHidden
    var created = false
    if let mb = axAttr(axApp, kAXMenuBarAttribute) {
        let openTitles = Set(["打开应用", "Open App", "Open Gemini"])
        if let openItem = axFind(mb as! AXUIElement, maxDepth: 4, pred: { openTitles.contains(axString($0, kAXTitleAttribute)) }) {
            axPress(openItem)
            created = waitUntil(timeoutSec: kWindowAppearTimeoutSec, intervalMs: 120) { getMainWindow(axApp) != nil }
        }
    }
    if !created {
        _ = runProcess("/usr/bin/open", ["-g", "googlegemini://newchat"])
        created = waitUntil(timeoutSec: 8.0, intervalMs: 150) { getMainWindow(axApp) != nil }
    }
    guard let mw = getMainWindow(axApp) else { return nil }
    if wasHidden {
        _ = AXUIElementSetAttributeValue(axApp, kAXHiddenAttribute as CFString, kCFBooleanTrue)
    } else {
        _ = AXUIElementSetAttributeValue(mw, kAXMinimizedAttribute as CFString, kCFBooleanTrue)
    }
    return getMainWindow(axApp) ?? mw
}

func findOpenNonSidebarMenu(_ mw: AXUIElement) -> AXUIElement? {
    return scanContentControls(mw).openMenu
}

func findAllNonSidebarMenus(_ root: AXUIElement, maxDepth: Int = 15) -> [AXUIElement] {
    var menus: [AXUIElement] = []
    func walk(_ el: AXUIElement, depth: Int) {
        let role = axString(el, kAXRoleAttribute)
        if role == "AXOutline" || kAXLeafRoles.contains(role) { return }
        if role == "AXMenu" {
            menus.append(el)
        }
        if depth >= maxDepth { return }
        for c in axChildren(el) {
            walk(c, depth: depth + 1)
        }
    }
    walk(root, depth: 0)
    return menus
}

func dismissStaleDialogs(_ axApp: AXUIElement) {
    _ = detectAndDismissDeviceChangeAlert(axApp, dismiss: true)
    if let mw = getMainWindow(axApp),
       let menu = findOpenNonSidebarMenu(mw) {
        axCancel(menu)
        _ = waitUntil(timeoutSec: 0.8, intervalMs: 50) {
            guard let w = getMainWindow(axApp) else { return true }
            return findOpenNonSidebarMenu(w) == nil
        }
    }
    if let panel = getOpenPanel(axApp) {
        if let cancelBtn = axFind(panel, maxDepth: 6, pred: { axString($0, "AXIdentifier") == "CancelButton" }) {
            axPress(cancelBtn)
            _ = waitUntil(timeoutSec: 2.0) { getOpenPanel(axApp) == nil }
        }
    }
    if let mw = getMainWindow(axApp) {
        if let sheet = findMainWindowSheet(mw) {
            if let cancelBtn = axFind(sheet, maxDepth: 6, pred: {
                axString($0, "AXIdentifier") == "action-button-2" ||
                axString($0, kAXDescriptionAttribute) == "取消" ||
                axString($0, kAXDescriptionAttribute) == "Cancel"
            }) {
                axPress(cancelBtn)
                _ = waitUntil(timeoutSec: 2.0) {
                    findMainWindowSheet(mw) == nil
                }
            }
        }
    }
}

struct ContentControlsSnapshot {
    var textArea: AXUIElement?
    var textAreaDesc: String = ""
    var sendButton: AXUIElement?
    var sendButtonEnabled: Bool = false
    var stopButton: AXUIElement?
    var modelSelector: AXUIElement?
    var modelSelectorRawLabel: String = ""
    var modelSelectorIsExactId: Bool = false
    var folderButton: AXUIElement?
    var removeFolderButton: AXUIElement?
    var folderChipButtons: [(el: AXUIElement, desc: String, help: String)] = []
    var taskModeToggle: AXUIElement?
    var taskModeToggleHelp: String = ""
    var openMenu: AXUIElement?
    var transcriptScrollArea: AXUIElement?
}

func scanContentControls(_ mw: AXUIElement, maxDepth: Int = kContentControlScanMaxDepth) -> ContentControlsSnapshot {
    var snap = ContentControlsSnapshot()
    let content = findContentContainer(mw)
    let root = content ?? mw
    let depthLimit = (content != nil) ? maxDepth : min(maxDepth + 4, 12)
    let sidebarEl = (content == nil) ? findSidebarContainer(mw) : nil
    let attrNames = [
        kAXRoleAttribute,
        "AXIdentifier",
        kAXDescriptionAttribute,
        kAXHelpAttribute,
        kAXTitleAttribute,
        kAXEnabledAttribute,
    ]

    func walk(_ el: AXUIElement, depth: Int) {
        if depth > 0, let sb = sidebarEl, CFEqual(el, sb) {
            return
        }
        let attrs = axMultiAttr(el, attrNames)
        let role = axDictStr(attrs, kAXRoleAttribute)
        if depth > 0 && role == "AXOutline" {
            return
        }
        let id = axDictStr(attrs, "AXIdentifier")
        let desc = axDictStr(attrs, kAXDescriptionAttribute)
        let help = axDictStr(attrs, kAXHelpAttribute)
        let title = axDictStr(attrs, kAXTitleAttribute)
        let enabled = axDictBool(attrs, kAXEnabledAttribute) ?? false

        if role == "AXTextArea" {
            let isPriority = desc.contains("分配任务") || desc.contains("接下来做什么") || desc.contains("问问") ||
                desc.contains("Assign") || desc.contains("Ask") || desc.lowercased().contains("what's next") ||
                help.contains("Gemini") || !desc.isEmpty
            if snap.textArea == nil || (isPriority && snap.textAreaDesc.isEmpty) {
                snap.textArea = el
                snap.textAreaDesc = desc
            }
            return
        }

        if role == "AXMenu" {
            if snap.openMenu == nil, let f = axFrame(el), f.size.width > 0 {
                snap.openMenu = el
            }
            return
        }

        if role == "AXScrollArea" {
            let children = axChildren(el)
            var isComposerScroll = false
            if snap.textArea == nil {
                let saVal = axString(el, kAXValueAttribute)
                if saVal.contains("接下来做什么") || saVal.contains("分配任务") || saVal.contains("Assign") || saVal.contains("Ask") {
                    isComposerScroll = true
                }
            }
            if !isComposerScroll && !children.isEmpty {
                var childRoles: [String] = []
                childRoles.reserveCapacity(children.count)
                for c in children {
                    childRoles.append(axString(c, kAXRoleAttribute))
                }
                if childRoles.contains("AXScrollBar") && childRoles.contains("AXGroup") && !childRoles.contains("AXTextArea") {
                    if snap.transcriptScrollArea == nil {
                        snap.transcriptScrollArea = el
                    }
                    return
                }
                if snap.transcriptScrollArea == nil && childRoles.contains("AXGroup") && !childRoles.contains("AXTextArea") {
                    snap.transcriptScrollArea = el
                }
            }
            if depth < depthLimit {
                for c in children {
                    walk(c, depth: depth + 1)
                }
            }
            return
        }

        if id == "stop_button" && snap.stopButton == nil {
            snap.stopButton = el
        } else if id == "send_button" && snap.sendButton == nil {
            snap.sendButton = el
            snap.sendButtonEnabled = enabled
        }

        if id == "tab_stop_model_selector" {
            let val = (desc.isEmpty && title.isEmpty) ? axString(el, kAXValueAttribute) : ""
            let raw = [desc, title, val].first { !$0.isEmpty } ?? id
            snap.modelSelector = el
            snap.modelSelectorRawLabel = raw
            snap.modelSelectorIsExactId = true
        } else if !snap.modelSelectorIsExactId && (role == "AXPopUpButton" || role == "AXMenuButton" || role == "AXButton") {
            let descLower = desc.lowercased()
            let helpLower = help.lowercased()
            let isModelFallback = descLower.contains("选择模型") || descLower.contains("select model") ||
                descLower.contains("choose model") || descLower.contains("選擇模型") || descLower.contains("選取模型") ||
                helpLower.contains("下一个模型") || helpLower.contains("next model") || helpLower.contains("下一個模型")
            if isModelFallback {
                let val = (desc.isEmpty && title.isEmpty) ? axString(el, kAXValueAttribute) : ""
                let raw = [desc, title, val].first { !$0.isEmpty } ?? id
                snap.modelSelector = el
                snap.modelSelectorRawLabel = raw
            }
        }

        if role == "AXButton" {
            if snap.folderButton == nil && isFolderMenuButton(desc: desc, help: help) {
                snap.folderButton = el
            }
            if snap.removeFolderButton == nil &&
               (help == "移除此选择" || help == "Remove this selection" || (desc == "移除" && help.contains("选择"))) {
                snap.removeFolderButton = el
            }
            if !desc.isEmpty {
                snap.folderChipButtons.append((el: el, desc: desc, help: help))
            }
            if snap.taskModeToggle == nil {
                let helpLower = help.lowercased()
                if id == "chat-input-mode-assign" || id == "chat-input-mode-toggle" || id.hasPrefix("chat-input-mode-") ||
                   ((desc == "任务" || desc == "Task" || desc == "任務") &&
                    (helpLower.contains("任务") || helpLower.contains("task") || helpLower.contains("任務") || helpLower.contains("对话") || helpLower.contains("chat"))) {
                    snap.taskModeToggle = el
                    snap.taskModeToggleHelp = help
                }
            }
            return
        }

        if snap.taskModeToggle == nil && (id == "chat-input-mode-assign" || id == "chat-input-mode-toggle" || id.hasPrefix("chat-input-mode-")) {
            snap.taskModeToggle = el
            snap.taskModeToggleHelp = help
        }

        if depth >= depthLimit || kAXLeafRoles.contains(role) || role == "AXRow" {
            return
        }
        for c in axChildren(el) {
            walk(c, depth: depth + 1)
        }
    }

    walk(root, depth: 0)
    return snap
}

func contentRoot(_ mw: AXUIElement, fallbackDepth: Int = 20) -> (AXUIElement, Int) {
    if let content = findContentContainer(mw) {
        return (content, min(fallbackDepth, 15))
    }
    return (mw, fallbackDepth)
}

func findComposerTextArea(_ mw: AXUIElement) -> AXUIElement? {
    return scanContentControls(mw).textArea
}

func isFolderMenuButton(desc: String, help: String = "") -> Bool {
    let d = desc.trimmingCharacters(in: .whitespacesAndNewlines)
    let h = help.trimmingCharacters(in: .whitespacesAndNewlines)
    if d == "附加" || d == "Attach" || h.contains("添加文件和工具") || h.lowercased().contains("add files") {
        return false
    }
    return d == "文件夹" || d == "Folders" || d == "Folder"
}

func findFolderButton(_ mw: AXUIElement) -> AXUIElement? {
    return scanContentControls(mw).folderButton
}

func hasRemoveFolderButton(_ mw: AXUIElement, snapshot: ContentControlsSnapshot? = nil) -> Bool {
    let snap = snapshot ?? scanContentControls(mw)
    return snap.removeFolderButton != nil
}

func hasExactFolderChip(_ mw: AXUIElement, expectedName: String, snapshot: ContentControlsSnapshot? = nil) -> Bool {
    let snap = snapshot ?? scanContentControls(mw)
    guard snap.removeFolderButton != nil else { return false }
    let expNorm = expectedName.precomposedStringWithCanonicalMapping
    return snap.folderChipButtons.contains { btn in
        let descNorm = btn.desc.precomposedStringWithCanonicalMapping
        let helpNorm = btn.help.precomposedStringWithCanonicalMapping
        return descNorm == expNorm && (helpNorm == expNorm || helpNorm.isEmpty || helpNorm.hasSuffix("/" + expNorm))
    }
}

func hasSelectedFolderChip(_ mw: AXUIElement, expectedName: String, snapshot: ContentControlsSnapshot? = nil) -> Bool {
    let snap = snapshot ?? scanContentControls(mw)
    if snap.removeFolderButton != nil { return true }
    return snap.folderChipButtons.contains { btn in
        btn.desc == expectedName && (btn.help == expectedName || btn.help.isEmpty || btn.help.hasSuffix("/" + expectedName))
    }
}

func findStopButton(_ mw: AXUIElement) -> AXUIElement? {
    return scanContentControls(mw).stopButton
}

func findSendButton(_ mw: AXUIElement) -> AXUIElement? {
    return scanContentControls(mw).sendButton
}

func isInTaskMode(_ mw: AXUIElement) -> Bool {
    let snap = scanContentControls(mw)
    if snap.folderButton != nil || snap.removeFolderButton != nil { return true }
    let d = snap.textAreaDesc
    if d.contains("分配任务") || d.contains("指派任務") || d.lowercased().contains("assign") || d.lowercased().contains("task") {
        return true
    }
    let h = snap.taskModeToggleHelp
    if h.contains("切换到对话") || h.contains("切換至對話") || h.lowercased().contains("switch to chat") {
        return true
    }
    return false
}

// MARK: - Zero-Popup Sidebar Mounted Conversation Reuse Engine

struct SidebarConvItem {
    var id: String
    var desc: String
    var element: AXUIElement
}

func findSplitGroupChildren(_ mw: AXUIElement) -> [AXUIElement] {
    guard let split = axFind(mw, maxDepth: 4, pred: { axString($0, kAXRoleAttribute) == "AXSplitGroup" }) else {
        return []
    }
    return axChildren(split).filter { axString($0, kAXRoleAttribute) != "AXSplitter" }
}

func validateContainerHandle(_ el: AXUIElement) -> Bool {
    let attrs = axMultiAttr(el, [kAXRoleAttribute, kAXSizeAttribute])
    guard axDictStr(attrs, kAXRoleAttribute) == "AXGroup" else { return false }
    if let sObj = attrs[kAXSizeAttribute], CFGetTypeID(sObj) == AXValueGetTypeID() {
        var sz = CGSize.zero
        if AXValueGetValue(sObj as! AXValue, .cgSize, &sz) {
            return sz.width > 1.0
        }
    }
    return true
}

func findSidebarContainer(_ mw: AXUIElement) -> AXUIElement? {
    if let cached = gAXCache.sidebarContainer, validateContainerHandle(cached) {
        return cached
    }
    gAXCache.sidebarContainer = nil
    let ch = findSplitGroupChildren(mw)
    if ch.count >= 2 {
        gAXCache.sidebarContainer = ch[0]
        gAXCache.contentContainer = ch[1]
        return ch[0]
    }
    return nil
}

func findContentContainer(_ mw: AXUIElement) -> AXUIElement? {
    if let cached = gAXCache.contentContainer, validateContainerHandle(cached) {
        return cached
    }
    gAXCache.contentContainer = nil
    let ch = findSplitGroupChildren(mw)
    if ch.count >= 2 {
        gAXCache.sidebarContainer = ch[0]
        gAXCache.contentContainer = ch[1]
        return ch[1]
    }
    if let first = ch.first {
        gAXCache.contentContainer = first
        return first
    }
    return nil
}

func findSidebarOutline(_ mw: AXUIElement) -> AXUIElement? {
    if let cached = gAXCache.sidebarOutline,
       axString(cached, kAXRoleAttribute) == "AXOutline" {
        return cached
    }
    gAXCache.sidebarOutline = nil
    let root = findSidebarContainer(mw) ?? mw
    let depth = (root === mw) ? 8 : 5
    if let outline = axFind(root, maxDepth: depth, pred: { axString($0, kAXRoleAttribute) == "AXOutline" }) {
        gAXCache.sidebarOutline = outline
        return outline
    }
    return nil
}

func extractConvButtonFromRow(_ row: AXUIElement) -> SidebarConvItem? {
    func walk(_ el: AXUIElement, depth: Int) -> SidebarConvItem? {
        let attrs = axMultiAttr(el, [kAXRoleAttribute, "AXIdentifier", kAXDescriptionAttribute])
        let role = axDictStr(attrs, kAXRoleAttribute)
        if role == "AXMenu" || kAXLeafRoles.contains(role) {
            return nil
        }
        if role == "AXButton" {
            let id = axDictStr(attrs, "AXIdentifier")
            if id.hasPrefix("sidebar.conversation.") {
                let desc = axDictStr(attrs, kAXDescriptionAttribute)
                gAXCache.convButtons[id] = el
                return SidebarConvItem(id: id, desc: desc, element: el)
            }
            return nil
        }
        if depth >= 3 { return nil }
        for c in axChildren(el) {
            if let hit = walk(c, depth: depth + 1) {
                return hit
            }
        }
        return nil
    }
    return walk(row, depth: 0)
}

func listSidebarConversations(_ mw: AXUIElement) -> [SidebarConvItem] {
    if let outline = findSidebarOutline(mw) {
        let visRows = axAttr(outline, kAXVisibleRowsAttribute) as? [AXUIElement] ?? []
        var items: [SidebarConvItem] = []
        var seen: Set<String> = []
        for row in visRows {
            if let item = extractConvButtonFromRow(row), !seen.contains(item.id) {
                seen.insert(item.id)
                items.append(item)
            }
        }
        return items
    }
    let root = findSidebarContainer(mw) ?? mw
    let depthLimit = (root === mw) ? 16 : 12
    var items: [SidebarConvItem] = []
    var seen: Set<String> = []
    func walk(_ el: AXUIElement, depth: Int) {
        let attrs = axMultiAttr(el, [kAXRoleAttribute, "AXIdentifier", kAXDescriptionAttribute])
        let role = axDictStr(attrs, kAXRoleAttribute)
        if role == "AXButton" {
            let id = axDictStr(attrs, "AXIdentifier")
            if id.hasPrefix("sidebar.conversation."), !seen.contains(id) {
                seen.insert(id)
                let desc = axDictStr(attrs, kAXDescriptionAttribute)
                gAXCache.convButtons[id] = el
                items.append(SidebarConvItem(id: id, desc: desc, element: el))
            }
            return
        }
        if depth >= depthLimit || kAXLeafRoles.contains(role) { return }
        for c in axChildren(el) {
            walk(c, depth: depth + 1)
        }
    }
    walk(root, depth: 0)
    return items
}

func findSidebarConversationById(_ mw: AXUIElement, convId: String, bypassCache: Bool = false) -> SidebarConvItem? {
    if gAXCache.convButtons.count > 200 {
        gAXCache.convButtons.removeAll()
    }
    // Tier 1: O(1) cached button handle validated with a single batch IPC
    if !bypassCache, let cachedBtn = gAXCache.convButtons[convId] {
        let attrs = axMultiAttr(cachedBtn, [kAXRoleAttribute, "AXIdentifier", kAXDescriptionAttribute, kAXSizeAttribute])
        var sizeOk = true
        if let sObj = attrs[kAXSizeAttribute], CFGetTypeID(sObj) == AXValueGetTypeID() {
            var sz = CGSize.zero
            if AXValueGetValue(sObj as! AXValue, .cgSize, &sz) {
                sizeOk = sz.height > 1.0
            }
        }
        if sizeOk && axDictStr(attrs, kAXRoleAttribute) == "AXButton" && axDictStr(attrs, "AXIdentifier") == convId {
            return SidebarConvItem(
                id: convId,
                desc: axDictStr(attrs, kAXDescriptionAttribute),
                element: cachedBtn
            )
        }
        gAXCache.convButtons.removeValue(forKey: convId)
    }

    // Tier 2: Scan visible rows only (never instantiate off-screen AXRows)
    if let outline = findSidebarOutline(mw) {
        let visRows = axAttr(outline, kAXVisibleRowsAttribute) as? [AXUIElement] ?? []
        var matched: SidebarConvItem? = nil
        for row in visRows {
            if let item = extractConvButtonFromRow(row), item.id == convId, matched == nil {
                matched = item
            }
        }
        return matched
    }

    let root = findSidebarContainer(mw) ?? mw
    let depthLimit = (root === mw) ? 16 : 12
    guard let btn = axFind(root, maxDepth: depthLimit, pred: { el in
        let attrs = axMultiAttr(el, [kAXRoleAttribute, "AXIdentifier"])
        return axDictStr(attrs, kAXRoleAttribute) == "AXButton" && axDictStr(attrs, "AXIdentifier") == convId
    }) else {
        return nil
    }
    gAXCache.convButtons[convId] = btn
    return SidebarConvItem(
        id: convId,
        desc: axString(btn, kAXDescriptionAttribute),
        element: btn
    )
}

func hasAnySidebarConversation(_ mw: AXUIElement) -> Bool {
    if let outline = findSidebarOutline(mw) {
        let visRows = axAttr(outline, kAXVisibleRowsAttribute) as? [AXUIElement] ?? []
        for row in visRows {
            if extractConvButtonFromRow(row) != nil {
                return true
            }
        }
        return false
    }
    let root = findSidebarContainer(mw) ?? mw
    let depthLimit = (root === mw) ? 16 : 12
    return axFind(root, maxDepth: depthLimit, pred: { el in
        axString(el, kAXRoleAttribute) == "AXButton" &&
        axString(el, "AXIdentifier").hasPrefix("sidebar.conversation.")
    }) != nil
}

func ensureSidebarVisible(_ axApp: AXUIElement) -> Bool {
    guard let mw = getMainWindow(axApp) else { return false }
    if hasAnySidebarConversation(mw) { return true }
    if let toggle = axFind(mw, maxDepth: 10, pred: { axString($0, "AXIdentifier") == "sidebar_toggle" }) {
        axPress(toggle)
        return waitUntil(timeoutSec: kSidebarToggleTimeoutSec, intervalMs: 80) {
            guard let w = getMainWindow(axApp) else { return false }
            return hasAnySidebarConversation(w)
        }
    }
    return false
}

func isSidebarItemNeedsAttention(_ desc: String) -> Bool {
    let lower = desc.lowercased()
    return desc.contains("需要注意") || lower.contains("needs attention")
}

func isSidebarItemBusy(_ desc: String) -> Bool {
    let lower = desc.lowercased()
    if desc.contains("进行中") || desc.contains("進行中") || desc.contains("正在") ||
       desc.contains("思考中") || desc.contains("生成中") {
        return true
    }
    if lower.contains("in progress") || lower.contains("running") ||
       lower.contains("working") || lower.contains("thinking") ||
       lower.contains("generating") || lower.contains("responding") {
        return true
    }
    return false
}

func isSidebarItemBusyOrNeedsAttention(_ desc: String) -> Bool {
    return isSidebarItemBusy(desc) || isSidebarItemNeedsAttention(desc)
}

// 未验证: maxDepth 20 沿用本文件其他 AX 遍历的深度,12-11 起看复用对话认错/漏认再调
func collectNonSidebarTexts(_ el: AXUIElement, maxDepth: Int = 20, depth: Int = 0, out: inout [String]) {
    if depth > maxDepth { return }
    let role = axString(el, kAXRoleAttribute)
    // 跳过侧边栏列表，避免把其他会话的标题误当成当前会话正文
    if role == "AXOutline" { return }
    if role == "AXHeading" || role == "AXStaticText" {
        let attrs = axMultiAttr(el, [kAXDescriptionAttribute, kAXValueAttribute])
        let d = axDictStr(attrs, kAXDescriptionAttribute)
        let v = axDictStr(attrs, kAXValueAttribute)
        if !d.isEmpty { out.append(d) }
        if !v.isEmpty && v != d { out.append(v) }
        return
    }
    if kAXLeafRoles.contains(role) { return }
    for c in axChildren(el) {
        collectNonSidebarTexts(c, maxDepth: maxDepth, depth: depth + 1, out: &out)
    }
}

func transcriptTailGroups(from scrollArea: AXUIElement, limit: Int = kTranscriptTailGroupLimit) -> [AXUIElement] {
    let topChildren = axChildren(scrollArea).filter {
        let r = axString($0, kAXRoleAttribute)
        return r != "AXScrollBar" && r != "AXColumn"
    }
    var groups = topChildren
    if topChildren.count == 1, let only = topChildren.first {
        let r = axString(only, kAXRoleAttribute)
        if r == "AXGroup" || r == "AXList" || r == "AXTable" || r == "AXOutline" {
            let inner = axChildren(only).filter {
                let cr = axString($0, kAXRoleAttribute)
                return cr != "AXScrollBar" && cr != "AXColumn"
            }
            if !inner.isEmpty {
                groups = inner
            }
        }
    }
    if limit > 0 && groups.count > limit {
        return Array(groups.suffix(limit))
    }
    return groups
}

struct TranscriptMarkerResult {
    var hasAutomationMarker: Bool = false
    var hasPositiveMountPath: Bool = false
    var hasOtherSameBasePath: Bool = false
    var sawAnyHostTag: Bool = false
    var matchedMyHost: Bool = false
    var visitedNodes: Int = 0

    func belongsToMachine(_ myMachineId: String) -> Bool {
        if myMachineId.isEmpty { return true }
        return matchedMyHost || !sawAnyHostTag
    }
}

func scanTranscriptMarkers(
    _ mw: AXUIElement,
    mountCanonical: String,
    sameBaseOthers: [String],
    myMachineId: String,
    requirePath: Bool,
    snapshot: ContentControlsSnapshot? = nil
) -> TranscriptMarkerResult {
    var res = TranscriptMarkerResult()
    let snap = snapshot ?? scanContentControls(mw)
    var tailRoots: [AXUIElement] = []
    var headRoots: [AXUIElement] = []
    if let sa = snap.transcriptScrollArea {
        let allGroups = transcriptTailGroups(from: sa, limit: 0)
        if allGroups.count > 8 {
            tailRoots = Array(allGroups.suffix(8).reversed())
            headRoots = Array(allGroups.prefix(4))
        } else {
            tailRoots = Array(allGroups.reversed())
        }
    } else if let content = findContentContainer(mw) {
        tailRoots = [content]
    } else {
        tailRoots = [mw]
    }

    let lowerMine = myMachineId.lowercased()
    let mountMarkers = mountCanonical.isEmpty ? [] : [
        mountCanonical + "/",
        mountCanonical + "）",
        mountCanonical + ")",
        "mount=" + mountCanonical,
    ]
    let otherMarkersList: [[String]] = sameBaseOthers.map { other in
        [other + "/", other + "）", other + ")", "mount=" + other]
    }

    func inspectText(_ text: String) {
        if text.isEmpty { return }
        if !res.hasAutomationMarker {
            if text.contains(".gemini-task/") ||
               text.contains(".geminidock-tasks/") ||
               text.contains("项目工作目录是 ") ||
               text.contains("[gapp-pool]") ||
               text.contains("绝对路径 ") {
                res.hasAutomationMarker = true
            }
        }
        if !res.hasPositiveMountPath && !mountMarkers.isEmpty {
            if mountMarkers.contains(where: { text.contains($0) }) {
                res.hasPositiveMountPath = true
            }
        }
        if !res.hasOtherSameBasePath && !otherMarkersList.isEmpty {
            for markers in otherMarkersList {
                if markers.contains(where: { text.contains($0) }) {
                    res.hasOtherSameBasePath = true
                    break
                }
            }
        }
        if !myMachineId.isEmpty && !res.matchedMyHost {
            let lower = text.lowercased()
            var searchStart = lower.startIndex
            while let range = lower.range(of: "[host=", range: searchStart..<lower.endIndex) {
                let after = lower[range.upperBound...]
                if let endIdx = after.firstIndex(of: "]") {
                    res.sawAnyHostTag = true
                    let tag = String(after[..<endIdx]).trimmingCharacters(in: .whitespacesAndNewlines)
                    if tag == lowerMine {
                        res.matchedMyHost = true
                        break
                    }
                    searchStart = after.index(after: endIdx)
                } else {
                    break
                }
            }
        }
    }

    func shouldEarlyStop() -> Bool {
        let hostOk = myMachineId.isEmpty || res.matchedMyHost
        let needPath = requirePath || !sameBaseOthers.isEmpty
        let pathOk = !needPath || res.hasPositiveMountPath
        return res.hasAutomationMarker && hostOk && pathOk
    }

    func walk(_ el: AXUIElement, depth: Int, budgetLimit: Int, reverseWalk: Bool) -> Bool {
        if res.visitedNodes >= budgetLimit || depth > 14 {
            return false
        }
        res.visitedNodes += 1
        let attrs = axMultiAttr(el, [kAXRoleAttribute, kAXDescriptionAttribute, kAXValueAttribute])
        let role = axDictStr(attrs, kAXRoleAttribute)
        if depth > 0 && role == "AXOutline" {
            return false
        }
        if role == "AXHeading" || role == "AXStaticText" {
            inspectText(axDictStr(attrs, kAXDescriptionAttribute))
            inspectText(axDictStr(attrs, kAXValueAttribute))
            return shouldEarlyStop()
        }
        if kAXLeafRoles.contains(role) {
            return false
        }
        let children = axChildren(el)
        let ordered = reverseWalk ? Array(children.reversed()) : children
        for c in ordered {
            if walk(c, depth: depth + 1, budgetLimit: budgetLimit, reverseWalk: reverseWalk) {
                return true
            }
            if res.visitedNodes >= budgetLimit {
                return false
            }
        }
        return false
    }

    for r in tailRoots {
        if walk(r, depth: 0, budgetLimit: kTranscriptMarkerNodeBudget, reverseWalk: true) || res.visitedNodes >= kTranscriptMarkerNodeBudget {
            break
        }
    }
    if !shouldEarlyStop() && !headRoots.isEmpty {
        let headBudget = res.visitedNodes + 300
        for r in headRoots {
            if walk(r, depth: 0, budgetLimit: headBudget, reverseWalk: false) || res.visitedNodes >= headBudget {
                break
            }
        }
    }
    return res
}

func conversationMatchesMountDir(_ mw: AXUIElement, mountCanonical: String, allConnected: [String], myMachineId: String = "", snapshot: ContentControlsSnapshot? = nil) -> Bool {
    let mountBase = URL(fileURLWithPath: mountCanonical).lastPathComponent
    let snap = snapshot ?? scanContentControls(mw)
    guard hasExactFolderChip(mw, expectedName: mountBase, snapshot: snap) else { return false }

    let sameBaseOthers = allConnected.filter { other in
        other != mountCanonical && URL(fileURLWithPath: other).lastPathComponent == mountBase
    }
    let markers = scanTranscriptMarkers(
        mw,
        mountCanonical: mountCanonical,
        sameBaseOthers: sameBaseOthers,
        myMachineId: myMachineId,
        requirePath: false,
        snapshot: snap
    )
    if !markers.belongsToMachine(myMachineId) {
        return false
    }
    if !markers.hasAutomationMarker {
        return false
    }
    if markers.hasOtherSameBasePath && !markers.hasPositiveMountPath {
        return false
    }
    if !sameBaseOthers.isEmpty {
        return markers.hasPositiveMountPath
    }
    return true
}

func conversationBodyHasMountPath(_ mw: AXUIElement, mountCanonical: String, snapshot: ContentControlsSnapshot? = nil) -> Bool {
    let markers = scanTranscriptMarkers(
        mw,
        mountCanonical: mountCanonical,
        sameBaseOthers: [],
        myMachineId: "",
        requirePath: true,
        snapshot: snapshot
    )
    return markers.hasPositiveMountPath
}

func conversationMatchesMountDirAndPath(_ mw: AXUIElement, mountCanonical: String, allConnected: [String], myMachineId: String = "", snapshot: ContentControlsSnapshot? = nil) -> Bool {
    let mountBase = URL(fileURLWithPath: mountCanonical).lastPathComponent
    let snap = snapshot ?? scanContentControls(mw)
    guard hasExactFolderChip(mw, expectedName: mountBase, snapshot: snap) else { return false }

    let sameBaseOthers = allConnected.filter { other in
        other != mountCanonical && URL(fileURLWithPath: other).lastPathComponent == mountBase
    }
    let markers = scanTranscriptMarkers(
        mw,
        mountCanonical: mountCanonical,
        sameBaseOthers: sameBaseOthers,
        myMachineId: myMachineId,
        requirePath: true,
        snapshot: snap
    )
    if !markers.belongsToMachine(myMachineId) {
        return false
    }
    if !markers.hasAutomationMarker {
        return false
    }
    return markers.hasPositiveMountPath
}

func isConversationIdleAndReady(_ mw: AXUIElement, snapshot: ContentControlsSnapshot? = nil) -> Bool {
    let snap = snapshot ?? scanContentControls(mw)
    // 若正在生成（存在 stop_button），绝不复用，防止串话
    if snap.stopButton != nil {
        return false
    }
    if findBackupLimitContinueButton(mw, snapshot: snap) != nil {
        return false
    }
    guard snap.textArea != nil else { return false }
    return true
}

func axDouble(_ el: AXUIElement, _ name: String) -> Double? {
    if let n = axAttr(el, name) as? NSNumber { return n.doubleValue }
    if let d = axAttr(el, name) as? Double { return d }
    if let s = axAttr(el, name) as? String, let d = Double(s) { return d }
    return nil
}

func axParent(_ el: AXUIElement) -> AXUIElement? {
    guard let obj = axAttr(el, kAXParentAttribute) else { return nil }
    return (obj as! AXUIElement)
}

func isElementOrRowSelected(_ btn: AXUIElement) -> (btnSelected: Bool, btnValueSelected: Bool, parentRowSelected: Bool) {
    let btnAttrs = axMultiAttr(btn, [kAXSelectedAttribute, kAXValueAttribute, kAXParentAttribute])
    let btnSel = (axDictBool(btnAttrs, kAXSelectedAttribute) == true)
    let valSel = (axDictBool(btnAttrs, kAXValueAttribute) == true) || (axDictStr(btnAttrs, kAXValueAttribute) == "1")
    var rowSel = false
    var curParent = btnAttrs[kAXParentAttribute]
    for _ in 0..<3 {
        guard let pObj = curParent else { break }
        let parent = pObj as! AXUIElement
        let pAttrs = axMultiAttr(parent, [kAXRoleAttribute, kAXSelectedAttribute, kAXParentAttribute])
        let role = axDictStr(pAttrs, kAXRoleAttribute)
        if role == "AXRow" || role == "AXCell" || role == "AXGroup" {
            if axDictBool(pAttrs, kAXSelectedAttribute) == true {
                rowSel = true
                break
            }
        }
        if role == "AXOutline" || role == "AXScrollArea" { break }
        curParent = pAttrs[kAXParentAttribute]
    }
    return (btnSel, valSel, rowSel)
}

/// 纯函数：当侧栏按钮 AXPress 失败（如 AXError -25205，常见于会话本就是当前选中项）时，判断是否已选中并可安全继续。
func shouldProceedAfterSidebarPressFailure(
    pressErrRaw: Int32,
    btnSelected: Bool,
    btnValueSelected: Bool,
    parentRowSelected: Bool,
    otherSidebarSelected: Bool,
    bodyMatchesMount: Bool
) -> Bool {
    if pressErrRaw == AXError.success.rawValue { return true }
    if btnSelected || btnValueSelected || parentRowSelected { return true }
    if !otherSidebarSelected && bodyMatchesMount { return true }
    return false
}

func isSidebarConversationAlreadySelected(
    _ btn: AXUIElement,
    convId: String,
    window mw: AXUIElement,
    mountCanonical: String,
    allConnected: [String]
) -> Bool {
    let sel = isElementOrRowSelected(btn)
    if sel.btnSelected || sel.btnValueSelected || sel.parentRowSelected {
        return true
    }
    let otherSelected = listSidebarConversations(mw).contains { item in
        if item.id == convId { return false }
        let other = isElementOrRowSelected(item.element)
        return other.btnSelected || other.btnValueSelected || other.parentRowSelected
    }
    let mountBase = URL(fileURLWithPath: mountCanonical).lastPathComponent
    let bodyMatches = findComposerTextArea(mw) != nil &&
        (hasExactFolderChip(mw, expectedName: mountBase) ||
         (conversationMatchesMountDir(mw, mountCanonical: mountCanonical, allConnected: allConnected) &&
          conversationBodyHasMountPath(mw, mountCanonical: mountCanonical)))
    return shouldProceedAfterSidebarPressFailure(
        pressErrRaw: AXError.actionUnsupported.rawValue,
        btnSelected: sel.btnSelected,
        btnValueSelected: sel.btnValueSelected,
        parentRowSelected: sel.parentRowSelected,
        otherSidebarSelected: otherSelected,
        bodyMatchesMount: bodyMatches
    )
}

func findSidebarScrollArea(_ mw: AXUIElement) -> AXUIElement? {
    if let sidebar = findSidebarContainer(mw) {
        if let area = axFind(sidebar, maxDepth: 6, pred: { axString($0, kAXRoleAttribute) == "AXScrollArea" }) {
            return area
        }
    }
    return axFind(mw, maxDepth: 14, pred: { el in
        guard axString(el, kAXRoleAttribute) == "AXScrollArea" else { return false }
        return axFind(el, maxDepth: 4, pred: { axString($0, kAXRoleAttribute) == "AXOutline" }) != nil
    })
}

func findSidebarVerticalScrollBar(_ mw: AXUIElement) -> AXUIElement? {
    guard let area = findSidebarScrollArea(mw) else { return nil }
    if let obj = axAttr(area, kAXVerticalScrollBarAttribute) {
        return (obj as! AXUIElement)
    }
    return axFind(area, maxDepth: 3, pred: { el in
        axString(el, kAXRoleAttribute) == "AXScrollBar" &&
        axString(el, kAXOrientationAttribute) == "AXVerticalOrientation"
    })
}

func readSidebarScrollPos(_ mw: AXUIElement) -> Double? {
    guard let sb = findSidebarVerticalScrollBar(mw) else { return nil }
    return axDouble(sb, kAXValueAttribute)
}

@discardableResult
func setSidebarScrollPos(_ mw: AXUIElement, value: Double) -> Bool {
    guard let sb = findSidebarVerticalScrollBar(mw) else { return false }
    let clamped = min(1.0, max(0.0, value))
    return AXUIElementSetAttributeValue(sb, kAXValueAttribute as CFString, NSNumber(value: clamped) as CFTypeRef) == .success
}

struct SidebarScrollSearchResult {
    var item: SidebarConvItem?
    var scrolled: Bool
    var scrollBefore: Double?
}

/// 在侧边栏查找目标会话：先查当前可视区；找不到时用 AXVerticalScrollBar 逐屏扫描（绝不截屏、不抢焦点、不切前台）。
/// 调用方结束操作后须调用 restoreSidebarScrollPosition 还原滚动位置。
func findSidebarConversationWithScroll(_ axApp: AXUIElement, convId: String) -> SidebarScrollSearchResult {
    guard let mw = getMainWindow(axApp) else {
        return SidebarScrollSearchResult(item: nil, scrolled: false, scrollBefore: nil)
    }
    if let direct = findSidebarConversationById(mw, convId: convId) {
        return SidebarScrollSearchResult(item: direct, scrolled: false, scrollBefore: nil)
    }
    let scrollBefore = readSidebarScrollPos(mw)
    guard let origPos = scrollBefore else {
        return SidebarScrollSearchResult(item: nil, scrolled: false, scrollBefore: nil)
    }

    // 生成全量扫描位置序列：先从当前位置向下到底，再从顶部回到当前位置，覆盖 [0.0, 1.0] 全范围
    var targets: [Double] = []
    var pos = origPos + kSidebarScrollStep
    while pos < 1.0 && targets.count < kSidebarMaxScrollSteps {
        targets.append(pos)
        pos += kSidebarScrollStep
    }
    if origPos < 1.0 && targets.count < kSidebarMaxScrollSteps {
        targets.append(1.0)
    }
    if origPos > 0.0 && targets.count < kSidebarMaxScrollSteps {
        var topPos = 0.0
        while topPos < origPos && targets.count < kSidebarMaxScrollSteps {
            targets.append(topPos)
            topPos += kSidebarScrollStep
        }
    }

    var didScroll = false
    for target in targets {
        guard let wNow = getMainWindow(axApp) else { break }
        if !setSidebarScrollPos(wNow, value: target) { break }
        didScroll = true
        usleep(kSidebarScrollSettleUs)
        guard let wAfter = getMainWindow(axApp) else { break }
        if let found = findSidebarConversationById(wAfter, convId: convId) {
            _ = AXUIElementPerformAction(found.element, "AXScrollToVisible" as CFString)
            usleep(50_000)
            let fresh = getMainWindow(axApp).flatMap { findSidebarConversationById($0, convId: convId) } ?? found
            return SidebarScrollSearchResult(item: fresh, scrolled: didScroll, scrollBefore: scrollBefore)
        }
    }
    return SidebarScrollSearchResult(item: nil, scrolled: didScroll, scrollBefore: scrollBefore)
}

func pressSidebarConversationWithRetry(
    _ axApp: AXUIElement,
    convId: String,
    initialItem: SidebarConvItem? = nil
) -> (err: AXError, item: SidebarConvItem?) {
    var lastErr: AXError = .failure
    var lastItem: SidebarConvItem? = initialItem
    for attempt in 0..<kSidebarPressMaxRetries {
        let curItem: SidebarConvItem?
        if attempt == 0, let initIt = initialItem {
            curItem = initIt
        } else {
            if attempt > 0 { usleep(80_000) }
            if let w = getMainWindow(axApp), let direct = findSidebarConversationById(w, convId: convId, bypassCache: true) {
                curItem = direct
            } else {
                curItem = findSidebarConversationWithScroll(axApp, convId: convId).item
            }
        }
        guard let target = curItem else {
            gAXCache.convButtons.removeValue(forKey: convId)
            lastErr = .invalidUIElement
            lastItem = nil
            continue
        }
        lastItem = target
        let err = axPress(target.element)
        if err == .success {
            return (.success, target)
        }
        gAXCache.convButtons.removeValue(forKey: convId)
        if err == .attributeUnsupported || err == .actionUnsupported {
            // AXError -25205/-25206: 句柄或操作受限，尝试父级 AXCell/AXRow 或设置选中属性后重试
            var curParent = axParent(target.element)
            for _ in 0..<2 {
                guard let p = curParent else { break }
                let role = axString(p, kAXRoleAttribute)
                if role == "AXCell" || role == "AXRow" {
                    if axPress(p) == .success {
                        return (.success, target)
                    }
                    if AXUIElementSetAttributeValue(p, kAXSelectedAttribute as CFString, kCFBooleanTrue) == .success {
                        return (.success, target)
                    }
                }
                if role == "AXOutline" || role == "AXScrollArea" { break }
                curParent = axParent(p)
            }
        }
        lastErr = err
        if err != .invalidUIElement &&
           err != .cannotComplete &&
           err != .failure &&
           err != .attributeUnsupported &&
           err != .actionUnsupported {
            return (err, target)
        }
    }
    return (lastErr, lastItem)
}

func restoreSidebarScrollPosition(_ axApp: AXUIElement, scrollBefore: Double?, didScroll: Bool) -> Double? {
    if !didScroll && scrollBefore == nil {
        return nil
    }
    guard let mw = getMainWindow(axApp) else { return nil }
    if didScroll, let orig = scrollBefore {
        _ = setSidebarScrollPos(mw, value: orig)
        usleep(kSidebarScrollRestoreUs)
        if let wAfter = getMainWindow(axApp) {
            return readSidebarScrollPos(wAfter)
        }
    }
    return readSidebarScrollPos(mw)
}

struct ReuseSelectionOutcome {
    var ok: Bool
    var convId: String?
    var skippedBusyCount: Int
    var preferredBusyCount: Int
    var invalidRegisteredConvIds: [String]
    var error: String?
}

/// 纯零弹窗复用已挂载指定父目录的空闲会话：只做 AXPress 侧边栏切换与 AX 校验，绝不触发 ConnectedFolderNSMenu。
func selectReusableMountedConversation(
    _ axApp: AXUIElement,
    mountCanonical: String,
    preferredConvIds: [String],
    excludedConvIds: Set<String>,
    myMachineId: String = "",
    cache: ServeSessionCache? = nil
) -> ReuseSelectionOutcome {
    guard ensureSidebarVisible(axApp), let mw = getMainWindow(axApp) else {
        return ReuseSelectionOutcome(
            ok: false,
            convId: nil,
            skippedBusyCount: 0,
            preferredBusyCount: 0,
            invalidRegisteredConvIds: [],
            error: "未能展开或读取 Gemini 侧边栏会话列表"
        )
    }

    let mountBase = URL(fileURLWithPath: mountCanonical).lastPathComponent
    let allConnected = readAuthorizedConnectedFolders()
    let allItems = listSidebarConversations(mw)
    var byId: [String: SidebarConvItem] = [:]
    for it in allItems { byId[it.id] = it }

    var skippedBusy = 0
    var preferredBusy = 0
    var invalidRegistered: [String] = []
    var orderedCandidates: [(item: SidebarConvItem, registered: Bool)] = []
    var seen: Set<String> = []

    // 1. 优先尝试池中已登记、空闲且轮数最少的会话
    for cid in preferredConvIds {
        if excludedConvIds.contains(cid) {
            continue
        }
        let foundIt = byId[cid] ?? findSidebarConversationWithScroll(axApp, convId: cid).item
        guard let it = foundIt else { continue }
        if isSidebarItemBusyOrNeedsAttention(it.desc) || isForeignMachineSidebarDesc(it.desc, myMachineId: myMachineId) {
            skippedBusy += 1
            preferredBusy += 1
            continue
        }
        orderedCandidates.append((it, true))
        seen.insert(cid)
    }

    // 2. 其次扫描侧边栏其他未排除的空闲自动化会话（仅限最多 kMaxReuseScanCandidates 条）
    var extraCount = 0
    for it in allItems {
        if seen.contains(it.id) { continue }
        if excludedConvIds.contains(it.id) {
            continue
        }
        if isSidebarItemBusyOrNeedsAttention(it.desc) || isForeignMachineSidebarDesc(it.desc, myMachineId: myMachineId) {
            skippedBusy += 1
            continue
        }
        orderedCandidates.append((it, false))
        seen.insert(it.id)
        extraCount += 1
        if extraCount >= kMaxReuseScanCandidates { break }
    }

    for cand in orderedCandidates {
        // 每次点击前重新定位该按钮，防止列表重排或 SwiftUI 虚拟化回收导致句柄失效
        guard let wNow = getMainWindow(axApp),
              let itemNow = findSidebarConversationById(wNow, convId: cand.item.id, bypassCache: true)
                ?? findSidebarConversationWithScroll(axApp, convId: cand.item.id).item else {
            continue
        }
        if isSidebarItemBusyOrNeedsAttention(itemNow.desc) || isForeignMachineSidebarDesc(itemNow.desc, myMachineId: myMachineId) {
            skippedBusy += 1
            if cand.registered { preferredBusy += 1 }
            continue
        }
        let selInit = isElementOrRowSelected(itemNow.element)
        let alreadySelectedInit = selInit.btnSelected || selInit.btnValueSelected || selInit.parentRowSelected
        if !alreadySelectedInit {
            let pressRes = pressSidebarConversationWithRetry(axApp, convId: cand.item.id, initialItem: itemNow)
            var fallbackSel = false
            if pressRes.err != .success {
                let wFallback = getMainWindow(axApp) ?? wNow
                let btnFallback = pressRes.item?.element ?? itemNow.element
                let alreadySelected = isSidebarConversationAlreadySelected(
                    btnFallback,
                    convId: cand.item.id,
                    window: wFallback,
                    mountCanonical: mountCanonical,
                    allConnected: allConnected
                )
                if !alreadySelected { continue }
                fallbackSel = true
            }

            let settled = waitUntil(timeoutSec: kConvSwitchTimeoutSec, intervalMs: 40) {
                guard let w2 = getMainWindow(axApp),
                      findComposerTextArea(w2) != nil else { return false }
                if fallbackSel { return true }
                if let curBtn = findSidebarConversationById(w2, convId: cand.item.id, bypassCache: true) {
                    let st = isElementOrRowSelected(curBtn.element)
                    return st.btnSelected || st.btnValueSelected || st.parentRowSelected
                }
                return false
            }
            if !settled { continue }
            usleep(80_000) // 依据: 等待右侧正文与目录芯片完成渲染; 实测: 80ms 稳定
        }

        guard let wCheck = getMainWindow(axApp) else { continue }
        let snapCheck = scanContentControls(wCheck)
        if !isConversationIdleAndReady(wCheck, snapshot: snapCheck) {
            skippedBusy += 1
            if cand.registered { preferredBusy += 1 }
            continue
        }
        if cand.registered {
            var chipSnap = snapCheck
            var chipOk = hasExactFolderChip(wCheck, expectedName: mountBase, snapshot: chipSnap)
            if !chipOk {
                chipOk = waitUntil(timeoutSec: 0.6, intervalMs: 40) {
                    guard let w3 = getMainWindow(axApp) else { return false }
                    chipSnap = scanContentControls(w3)
                    return hasExactFolderChip(w3, expectedName: mountBase, snapshot: chipSnap)
                }
            }
            if chipOk {
                if !myMachineId.isEmpty {
                    let lowerDesc = itemNow.desc.lowercased()
                    let lowerMine = myMachineId.lowercased()
                    let sidebarOwned = lowerDesc.contains("gd:\(lowerMine)#") || lowerDesc.contains("[host=\(lowerMine)]")
                    let cacheOwned = cache?.isSlotVerified(convId: cand.item.id, mountCanonical: mountCanonical, machineId: myMachineId) ?? false
                    if !sidebarOwned && !cacheOwned {
                        let markers = scanTranscriptMarkers(
                            wCheck,
                            mountCanonical: mountCanonical,
                            sameBaseOthers: [],
                            myMachineId: myMachineId,
                            requirePath: false,
                            snapshot: chipSnap
                        )
                        if !markers.belongsToMachine(myMachineId) {
                            invalidRegistered.append(cand.item.id)
                            continue
                        }
                    }
                }
                cache?.markSlotVerified(convId: cand.item.id, mountCanonical: mountCanonical, machineId: myMachineId)
                return ReuseSelectionOutcome(
                    ok: true,
                    convId: cand.item.id,
                    skippedBusyCount: skippedBusy,
                    preferredBusyCount: preferredBusy,
                    invalidRegisteredConvIds: invalidRegistered,
                    error: nil
                )
            }
            invalidRegistered.append(cand.item.id)
        } else {
            if conversationMatchesMountDirAndPath(wCheck, mountCanonical: mountCanonical, allConnected: allConnected, myMachineId: myMachineId, snapshot: snapCheck) {
                return ReuseSelectionOutcome(
                    ok: true,
                    convId: cand.item.id,
                    skippedBusyCount: skippedBusy,
                    preferredBusyCount: preferredBusy,
                    invalidRegisteredConvIds: invalidRegistered,
                    error: nil
                )
            }
        }
    }

    let invalidHint = invalidRegistered.isEmpty ? "" : "，已登记槽位目录不匹配 \(invalidRegistered.count) 个"
    return ReuseSelectionOutcome(
        ok: false,
        convId: nil,
        skippedBusyCount: skippedBusy,
        preferredBusyCount: preferredBusy,
        invalidRegisteredConvIds: invalidRegistered,
        error: "未找到已挂载 \(mountCanonical) 的空闲可复用会话（忙碌 \(skippedBusy) 个\(invalidHint)）。为避免弹出 ConnectedFolderNSMenu 导致浮窗与抢焦点，默认派发禁止弹窗建槽；请先一次性执行 `gemini-app-run prepare-pool --dir \(mountCanonical)` 预建会话槽位，或显式加 `--allow-folder-menu`。"
    )
}

// MARK: - Explicit Setup-Only New Task & Folder Menu (Never Called in Default Dispatch!)

func findMenuBarItem(_ axApp: AXUIElement, titles: Set<String>, requireEnabled: Bool = false) -> AXUIElement? {
    guard let mb = axAttr(axApp, kAXMenuBarAttribute) else { return nil }
    return axFind(mb as! AXUIElement, maxDepth: 5, pred: { el in
        guard axString(el, kAXRoleAttribute) == "AXMenuItem" else { return false }
        guard titles.contains(axString(el, kAXTitleAttribute)) else { return false }
        if requireEnabled && axBool(el, kAXEnabledAttribute) != true { return false }
        return true
    })
}

func findNewChatSidebarButton(_ mw: AXUIElement) -> AXUIElement? {
    let root = findSidebarContainer(mw) ?? mw
    let titles: Set<String> = ["发起新对话", "New chat", "New Chat", "新對話"]
    return axFind(root, maxDepth: 6, pred: { el in
        guard axString(el, kAXRoleAttribute) == "AXButton" else { return false }
        let d = axString(el, kAXDescriptionAttribute)
        let h = axString(el, kAXHelpAttribute)
        return titles.contains(d) || h.contains("发起新对话") || h.contains("New chat") || h.contains("新對話")
    })
}

func findTaskModeToggleButton(_ mw: AXUIElement) -> AXUIElement? {
    return scanContentControls(mw).taskModeToggle
}

func isNewChatComposerReady(_ axApp: AXUIElement, _ curWin: AXUIElement) -> Bool {
    if findTaskModeToggleButton(curWin) != nil { return true }
    if isInTaskMode(curWin) && (findFolderButton(curWin) != nil || hasRemoveFolderButton(curWin)) { return true }
    let modeMenuTitles: Set<String> = ["切换到任务", "Switch to Task", "切換至任務", "切换到对话", "Switch to Chat", "切換至對話"]
    if findMenuBarItem(axApp, titles: modeMenuTitles, requireEnabled: true) != nil { return true }
    if let ta = findComposerTextArea(curWin) {
        let d = axString(ta, kAXDescriptionAttribute)
        if d.contains("分配任务") || d.contains("指派任務") || d.contains("Assign a task") || d.contains("问问") || d.contains("Ask") {
            return true
        }
    }
    return false
}

func startNewTask(_ axApp: AXUIElement, _ mw: AXUIElement, preserveMountName: String? = nil) -> (ok: Bool, error: String?) {
    var ready = false

    // 策略 1: 侧边栏「发起新对话」按钮（优先后台直点）
    if let btn = findNewChatSidebarButton(mw), axPress(btn) == .success {
        ready = waitUntil(timeoutSec: 2.0, intervalMs: 80) {
            guard let curWin = getMainWindow(axApp) else { return false }
            return isNewChatComposerReady(axApp, curWin)
        }
    }

    // 策略 2: 菜单栏「文件 -> 发起新对话」
    if !ready {
        let titles: Set<String> = ["发起新对话", "New Chat", "New chat", "新對話"]
        if let item = findMenuBarItem(axApp, titles: titles, requireEnabled: true), axPress(item) == .success {
            ready = waitUntil(timeoutSec: 2.5, intervalMs: 80) {
                guard let curWin = getMainWindow(axApp) else { return false }
                return isNewChatComposerReady(axApp, curWin)
            }
        }
    }

    // 策略 3: 后台 URL scheme（-g 不抢前台）
    if !ready {
        _ = runProcess("/usr/bin/open", ["-g", "googlegemini://newchat"])
        ready = waitUntil(timeoutSec: 3.0, intervalMs: 100) {
            guard let curWin = getMainWindow(axApp) else { return false }
            return isNewChatComposerReady(axApp, curWin)
        }
    }

    guard ready, let curWin = getMainWindow(axApp) else {
        return (false, "未能新建对话（侧栏按钮/菜单栏/newchat URL 均未进入新对话输入区，请确认 Gemini 主窗口未卡死或被弹窗阻塞）")
    }

    if !isInTaskMode(curWin) {
        if let taskBtn = findTaskModeToggleButton(curWin) {
            _ = axPress(taskBtn)
            _ = waitUntil(timeoutSec: 2.5, intervalMs: 80) {
                guard let w = getMainWindow(axApp) else { return false }
                return isInTaskMode(w)
            }
        }
        if let wCheck = getMainWindow(axApp), !isInTaskMode(wCheck) {
            let swTitles: Set<String> = ["切换到任务", "Switch to Task", "切換至任務"]
            if let swItem = findMenuBarItem(axApp, titles: swTitles, requireEnabled: true) {
                _ = axPress(swItem)
                _ = waitUntil(timeoutSec: 2.5, intervalMs: 80) {
                    guard let w = getMainWindow(axApp) else { return false }
                    return isInTaskMode(w)
                }
            }
        }
        guard let wFinal = getMainWindow(axApp), isInTaskMode(wFinal) else {
            return (false, "已新建对话但未能切换到 Gemini 任务模式（未命中任务模式开关/菜单项「切换到任务」，请检查 Gemini.app → ⌘, → 常规 是否已开启任务模式）")
        }
    }

    if let w = getMainWindow(axApp) {
        if let keepName = preserveMountName, !keepName.isEmpty, hasExactFolderChip(w, expectedName: keepName) {
            return (true, nil)
        }
        let (cRoot, cDepth) = contentRoot(w, fallbackDepth: 18)
        if let rmBtn = axFind(cRoot, maxDepth: cDepth, reverseChildren: true, skipRoles: ["AXOutline"], pred: { el in
            guard axString(el, kAXRoleAttribute) == "AXButton" else { return false }
            let h = axString(el, kAXHelpAttribute)
            let d = axString(el, kAXDescriptionAttribute)
            return h == "移除此选择" || h == "Remove this selection" || (d == "移除" && h.contains("选择"))
        }) {
            if axPress(rmBtn) == .invalidUIElement, let wRetry = getMainWindow(axApp) {
                let (rRoot, rDepth) = contentRoot(wRetry, fallbackDepth: 18)
                if let rmRetry = axFind(rRoot, maxDepth: rDepth, reverseChildren: true, skipRoles: ["AXOutline"], pred: { el in
                    guard axString(el, kAXRoleAttribute) == "AXButton" else { return false }
                    let h = axString(el, kAXHelpAttribute)
                    return h == "移除此选择" || h == "Remove this selection"
                }) {
                    _ = axPress(rmRetry)
                }
            }
            _ = waitUntil(timeoutSec: 2.0, intervalMs: 60) {
                guard let w2 = getMainWindow(axApp) else { return false }
                return findFolderButton(w2) != nil || !hasRemoveFolderButton(w2)
            }
        }
    }

    return (true, nil)
}

func withBackgroundFolderMenu<T>(
    _ axApp: AXUIElement,
    _ handler: (AXUIElement, [AXUIElement]) -> (result: T, keepOpenForOpenPanel: Bool)
) -> (ok: Bool, value: T?, error: String?) {
    guard let mw = getMainWindow(axApp) else {
        return (false, nil, "未找到 Gemini 主窗口")
    }
    guard let folderBtn = findFolderButton(mw) else {
        return (false, nil, "未在任务模式界面找到「文件夹」按钮")
    }

    let sem = DispatchSemaphore(value: 0)
    DispatchQueue.global(qos: .userInteractive).async {
        AXUIElementSetMessagingTimeout(folderBtn, kFolderMenuPressTimeoutSec)
        _ = AXUIElementPerformAction(folderBtn, kAXPressAction as CFString)
        sem.signal()
    }

    var foundMenu: AXUIElement? = nil
    var items: [AXUIElement] = []
    let appeared = waitUntil(timeoutSec: kFolderMenuAppearTimeoutSec, intervalMs: kMenuPollIntervalMs) {
        guard let w = getMainWindow(axApp) else { return false }
        let menus = findAllNonSidebarMenus(w, maxDepth: 15)
        for m in menus {
            var curItems: [AXUIElement] = []
            axFindAll(m, maxDepth: 8, pred: { axString($0, kAXRoleAttribute) == "AXMenuItem" }, out: &curItems)
            let hasFolderContent = curItems.contains { it in
                !axString(it, kAXValueAttribute).isEmpty || axString(it, "AXIdentifier") == "performAction"
            }
            if hasFolderContent {
                foundMenu = m
                items = curItems
                return true
            }
        }
        return false
    }

    guard appeared, let menu = foundMenu else {
        if let w = getMainWindow(axApp),
           let staleMenu = findOpenNonSidebarMenu(w) {
            axCancel(staleMenu)
        }
        _ = sem.wait(timeout: .now() + kMenuCloseWaitSec)
        return (false, nil, "点击「文件夹」按钮后未出现已填充的文件夹菜单(AXMenu)")
    }

    let (val, keepOpen) = handler(menu, items)
    if !keepOpen {
        if let w = getMainWindow(axApp),
           let stillMenu = findOpenNonSidebarMenu(w) {
            axCancel(stillMenu)
        }
    }
    _ = sem.wait(timeout: .now() + kMenuCloseWaitSec)
    return (true, val, nil)
}

func handleAllowSheetIfPresent(_ axApp: AXUIElement, expectedBase: String) -> (ok: Bool, error: String?) {
    var sheetEl: AXUIElement? = nil
    _ = waitUntil(timeoutSec: 3.0, intervalMs: 60) {
        guard let w = getMainWindow(axApp) else { return false }
        if hasSelectedFolderChip(w, expectedName: expectedBase) { return true }
        if let sh = findMainWindowSheet(w) {
            sheetEl = sh
            return true
        }
        return false
    }

    if let sheet = sheetEl {
        var texts: [AXUIElement] = []
        axFindAll(sheet, maxDepth: 5, pred: { axString($0, kAXRoleAttribute) == "AXStaticText" }, out: &texts)
        let msg = texts.map { axString($0, kAXValueAttribute) }.filter { !$0.isEmpty }.joined(separator: " ")

        if let allowBtn = axFind(sheet, maxDepth: 6, pred: { el in
            let id = axString(el, "AXIdentifier")
            let d = axString(el, kAXDescriptionAttribute)
            return (id == "action-button-1" && (d == "允许" || d == "Allow")) || d == "允许" || d == "Allow"
        }) {
            axPress(allowBtn)
            _ = waitUntil(timeoutSec: 3.0, intervalMs: 60) {
                guard let w = getMainWindow(axApp) else { return false }
                return hasSelectedFolderChip(w, expectedName: expectedBase)
            }
        } else {
            if let okAlertBtn = axFind(sheet, maxDepth: 6, pred: { axString($0, kAXRoleAttribute) == "AXButton" }) {
                axPress(okAlertBtn)
            }
            return (false, "Gemini 拒绝挂载该文件夹：\(msg.isEmpty ? "未知弹窗提示" : msg)")
        }
    }

    guard let finalW = getMainWindow(axApp), hasSelectedFolderChip(finalW, expectedName: expectedBase) else {
        return (false, "选择文件夹「\(expectedBase)」后界面未确认挂载")
    }
    return (true, nil)
}

struct FolderConnectOutcome {
    var ok: Bool
    var mode: String
    var mountDir: String
    var foregroundSec: Double
    var prevAppName: String
    var error: String?
}

struct DesktopSnapshot {
    var geminiPrevState: String // minimized | hidden | behind | front
    var prevNonGeminiApp: NSRunningApplication?
    var prevFocusedElement: AXUIElement?
    var prevAppName: String
}

/// 捕获文件夹菜单建槽前的桌面状态：原前台非 Gemini 应用、其键盘焦点元素、Gemini 主窗口原态。
func captureDesktopSnapshot(app: NSRunningApplication, axApp: AXUIElement, mw: AXUIElement) -> DesktopSnapshot {
    let frontmost = NSWorkspace.shared.frontmostApplication
    let geminiState: String
    if axBool(mw, kAXMinimizedAttribute) == true {
        geminiState = "minimized"
    } else if app.isHidden {
        geminiState = "hidden"
    } else if frontmost?.bundleIdentifier == kGeminiBundleID || frontmost?.processIdentifier == app.processIdentifier {
        geminiState = "front"
    } else {
        geminiState = "behind"
    }

    var prevApp: NSRunningApplication? = nil
    var prevFocused: AXUIElement? = nil
    let prevName = frontmost?.localizedName ?? ""
    if let fm = frontmost,
       fm.bundleIdentifier != kGeminiBundleID,
       fm.processIdentifier != app.processIdentifier,
       !fm.isTerminated {
        prevApp = fm
        let prevAXApp = AXUIElementCreateApplication(fm.processIdentifier)
        if let focusedObj = axAttr(prevAXApp, kAXFocusedUIElementAttribute) {
            prevFocused = (focusedObj as! AXUIElement)
        }
    }
    return DesktopSnapshot(
        geminiPrevState: geminiState,
        prevNonGeminiApp: prevApp,
        prevFocusedElement: prevFocused,
        prevAppName: prevName
    )
}

/// 纯函数：根据原桌面快照计算需要执行的恢复步骤（便于单元测试覆盖全部 4 种窗口状态）。
func computeDesktopRestoreSteps(geminiPrevState: String, hasPrevNonGeminiApp: Bool, hasPrevFocus: Bool) -> [String] {
    var steps: [String] = []
    if geminiPrevState == "minimized" {
        steps.append("minimize_gemini")
    } else if geminiPrevState == "hidden" {
        steps.append("hide_gemini")
    }
    if hasPrevNonGeminiApp {
        steps.append("reactivate_prev_app")
        if hasPrevFocus {
            steps.append("restore_prev_focus")
        }
    }
    return steps
}

/// 唯一允许调用 activate 的隔离函数：严格校验目标绝非 Gemini.app 后，才把焦点还给原先的前台非 Gemini 应用。
func restorePreviousNonGeminiApp(_ prevApp: NSRunningApplication, geminiPID: pid_t) -> Bool {
    guard prevApp.bundleIdentifier != kGeminiBundleID,
          prevApp.processIdentifier != geminiPID,
          !prevApp.isTerminated else {
        return false
    }
    if #available(macOS 14.0, *) {
        return prevApp.activate()
    }
    // macOS 13 fallback (NSApplication.ActivationOptions.activateIgnoringOtherApps.rawValue == 2), avoids deprecation warning on macOS 14+
    return prevApp.activate(options: NSApplication.ActivationOptions(rawValue: 2))
}

/// 文件夹菜单建槽结束后立刻恢复桌面原状（目标打断 < 1s）：恢复 Gemini 原态 + 切回原非 Gemini 应用并恢复键盘焦点。
func restoreDesktopAfterFolderMenu(
    snapshot: DesktopSnapshot,
    app: NSRunningApplication,
    axApp: AXUIElement
) -> (restored: Bool, steps: [String], elapsedSec: Double) {
    let t0 = Date()
    let planned = computeDesktopRestoreSteps(
        geminiPrevState: snapshot.geminiPrevState,
        hasPrevNonGeminiApp: snapshot.prevNonGeminiApp != nil,
        hasPrevFocus: snapshot.prevFocusedElement != nil
    )
    var executed: [String] = []
    for step in planned {
        switch step {
        case "minimize_gemini":
            if let mw = getMainWindow(axApp) {
                if AXUIElementSetAttributeValue(mw, kAXMinimizedAttribute as CFString, kCFBooleanTrue) == .success {
                    executed.append(step)
                }
            }
        case "hide_gemini":
            if AXUIElementSetAttributeValue(axApp, kAXHiddenAttribute as CFString, kCFBooleanTrue) == .success {
                executed.append(step)
            }
        case "reactivate_prev_app":
            if let prevApp = snapshot.prevNonGeminiApp,
               restorePreviousNonGeminiApp(prevApp, geminiPID: app.processIdentifier) {
                executed.append(step)
            }
        case "restore_prev_focus":
            if let focusedEl = snapshot.prevFocusedElement {
                if AXUIElementSetAttributeValue(focusedEl, kAXFocusedAttribute as CFString, kCFBooleanTrue) == .success {
                    executed.append(step)
                }
            }
        default:
            break
        }
    }
    let elapsed = (Date().timeIntervalSince(t0) * 1000.0).rounded() / 1000.0
    return (!executed.isEmpty || planned.isEmpty, executed, elapsed)
}

/// 仅用于显式一次性 prepare-pool 建槽或显式传 --allow-folder-menu。
func formatFolderMenuMissingOutcome(
    targetCanonical: String,
    authorizedFolders: [String],
    menuPaths: [String],
    prevAppName: String
) -> FolderConnectOutcome {
    let authList = authorizedFolders.sorted().joined(separator: ", ")
    let menuList = menuPaths.joined(separator: ", ")
    let targetAuthorized = findBestConnectedRoot(targetCanonical: targetCanonical, roots: authorizedFolders) != nil
    if targetAuthorized && menuPaths.isEmpty {
        return FolderConnectOutcome(
            ok: false,
            mode: "menu_empty",
            mountDir: "",
            foregroundSec: 0,
            prevAppName: prevAppName,
            error: "目标目录 \(targetCanonical) 已在 Gemini 授权列表中（已授权：\(authList)），但文件夹菜单为空（菜单未就绪，常见于 Gemini.app 冷启动或主窗口尚未唤醒）。请切到 Gemini.app 主窗口点一次输入框或文件夹按钮后重试。"
        )
    }
    if targetAuthorized {
        return FolderConnectOutcome(
            ok: false,
            mode: "menu_mismatch",
            mountDir: "",
            foregroundSec: 0,
            prevAppName: prevAppName,
            error: "目标目录 \(targetCanonical) 已在 Gemini 授权列表中（已授权：\(authList)），但当前文件夹菜单未出现匹配项（菜单项：\(menuList)）。请切到 Gemini.app 确认当前登录账号及「设置 -> 任务 -> 关联的文件夹」状态，必要时重启 Gemini.app 后重试。"
        )
    }
    return FolderConnectOutcome(
        ok: false,
        mode: "unconnected",
        mountDir: "",
        foregroundSec: 0,
        prevAppName: prevAppName,
        error: "目标目录 \(targetCanonical) 不在任何已连接父目录内（当前已授权：\(authList.isEmpty ? "无" : authList)；菜单项：\(menuList.isEmpty ? "空" : menuList)）。请先运行 `geminidock connect-folder --dir \(targetCanonical)`（或直接从 Finder 将目录拖入 Gemini.app 窗口，或在「⌘,」搜索「关联的文件夹」）授权后重试。"
    )
}

func connectFolderViaMenu(_ axApp: AXUIElement, targetDir: String, preferredMountDir: String?) -> FolderConnectOutcome {
    let targetCanonical = canonicalPath(targetDir)
    let prevName = NSWorkspace.shared.frontmostApplication?.localizedName ?? ""
    let authorizedSet = Set(readAuthorizedConnectedFolders())

    let expectedMount: String
    if let pref = preferredMountDir, !pref.isEmpty {
        expectedMount = canonicalPath(pref)
    } else if let best = findBestConnectedRoot(targetCanonical: targetCanonical, roots: Array(authorizedSet)) {
        expectedMount = best
    } else {
        expectedMount = targetCanonical
    }
    let expectedBase = URL(fileURLWithPath: expectedMount).lastPathComponent
    if let mwNow = getMainWindow(axApp),
       !expectedBase.isEmpty,
       hasExactFolderChip(mwNow, expectedName: expectedBase),
       (authorizedSet.isEmpty || authorizedSet.contains(expectedMount)) {
        let mode = (expectedMount == targetCanonical) ? "exact" : "parent"
        return FolderConnectOutcome(ok: true, mode: mode, mountDir: expectedMount, foregroundSec: 0.0, prevAppName: prevName, error: nil)
    }
    if let mwNow = getMainWindow(axApp), findFolderButton(mwNow) == nil {
        return FolderConnectOutcome(
            ok: false,
            mode: "",
            mountDir: "",
            foregroundSec: 0,
            prevAppName: prevName,
            error: "未在任务模式界面找到「文件夹」按钮（Gemini 1.153+ 已将「附加」改为工具菜单，且当前输入区未挂载目标目录 chip「\(expectedBase)」）。建议：复用已有祖先槽位、执行 `geminidock release-slot --all-failed` 恢复冷却槽位，或在 Gemini.app 新建任务区先挂好该目录后重试。"
        )
    }

    struct MenuPick {
        var matchedPath: String?
        var pressErr: AXError = .failure
        var availablePaths: [String] = []
    }

    let menuRes = withBackgroundFolderMenu(axApp) { menu, items -> (MenuPick, Bool) in
        var pathToItem: [(path: String, item: AXUIElement)] = []
        for it in items {
            let val = axString(it, kAXValueAttribute)
            if val.isEmpty { continue }
            let canon = canonicalPath(val)
            pathToItem.append((canon, it))
        }

        var chosen: (path: String, item: AXUIElement)? = nil
        if let pref = preferredMountDir, !pref.isEmpty {
            let prefCanon = canonicalPath(pref)
            chosen = pathToItem.first(where: { $0.path == prefCanon })
        }
        if chosen == nil {
            let candidates: [(path: String, item: AXUIElement)] = pathToItem.filter { pair in
                guard isPath(targetCanonical, under: pair.path) else { return false }
                if !authorizedSet.isEmpty {
                    return authorizedSet.contains(pair.path)
                }
                return pair.path == targetCanonical
            }
            chosen = candidates.max(by: { $0.path.count < $1.path.count })
        }

        if let pick = chosen {
            let err = axPress(pick.item)
            return (MenuPick(matchedPath: pick.path, pressErr: err, availablePaths: pathToItem.map { $0.path }), true)
        } else {
            axCancel(menu)
            return (MenuPick(matchedPath: nil, pressErr: .failure, availablePaths: pathToItem.map { $0.path }), false)
        }
    }

    guard menuRes.ok, let pick = menuRes.value else {
        return FolderConnectOutcome(ok: false, mode: "", mountDir: "", foregroundSec: 0, prevAppName: prevName, error: menuRes.error)
    }

    guard let matchedPath = pick.matchedPath else {
        return formatFolderMenuMissingOutcome(
            targetCanonical: targetCanonical,
            authorizedFolders: Array(authorizedSet),
            menuPaths: pick.availablePaths,
            prevAppName: prevName
        )
    }

    if pick.pressErr != .success {
        return FolderConnectOutcome(ok: false, mode: "", mountDir: matchedPath, foregroundSec: 0, prevAppName: prevName, error: "点选文件夹菜单项失败（AXError \(pick.pressErr.rawValue)）")
    }

    let mountBase = URL(fileURLWithPath: matchedPath).lastPathComponent
    let confirm = handleAllowSheetIfPresent(axApp, expectedBase: mountBase)
    if !confirm.ok {
        return FolderConnectOutcome(ok: false, mode: "", mountDir: matchedPath, foregroundSec: 0, prevAppName: prevName, error: confirm.error)
    }

    let mode = (matchedPath == targetCanonical) ? "exact" : "parent"
    return FolderConnectOutcome(ok: true, mode: mode, mountDir: matchedPath, foregroundSec: 0.0, prevAppName: prevName, error: nil)
}

// MARK: - Background Backup Limit Prompt Dismissal

func isContinueActionButton(_ el: AXUIElement) -> Bool {
    guard axString(el, kAXRoleAttribute) == "AXButton" else { return false }
    let id = axString(el, "AXIdentifier")
    let d = axString(el, kAXDescriptionAttribute)
    return id == "tab_stop_继续" || id == "tab_stop_Continue" ||
           d == "继续" || d == "Continue" ||
           d.hasPrefix("继续，") || d.hasPrefix("继续,") ||
           d.hasPrefix("Continue,") || d.hasPrefix("Continue，")
}

func textIndicatesBackupLimit(_ text: String) -> Bool {
    if text.isEmpty { return false }
    let lower = text.lowercased()
    if lower.contains("backup can’t be completed") ||
       lower.contains("backup can't be completed") ||
       lower.contains("backup limit") ||
       lower.contains("failed backups") ||
       lower.contains("continue without a backup") {
        return true
    }
    if text.contains("无法完成备份") ||
       text.contains("备份上限") ||
       text.contains("备份失败") ||
       text.contains("不备份继续") {
        return true
    }
    return false
}

func isBackupLimitCardGroup(_ el: AXUIElement) -> Bool {
    guard axString(el, kAXRoleAttribute) == "AXGroup" else { return false }
    if textIndicatesBackupLimit(axString(el, kAXDescriptionAttribute)) {
        return true
    }
    let hasSettingsLink = axFind(el, maxDepth: 3, pred: { child in
        axString(child, kAXRoleAttribute) == "AXLink" &&
        axString(child, "AXIdentifier") == "gemini://settings/tasks"
    }) != nil
    if hasSettingsLink { return true }
    let hasBackupHeading = axFind(el, maxDepth: 2, pred: { child in
        let role = axString(child, kAXRoleAttribute)
        guard role == "AXHeading" || role == "AXStaticText" else { return false }
        return textIndicatesBackupLimit(axString(child, kAXDescriptionAttribute)) ||
               textIndicatesBackupLimit(axString(child, kAXValueAttribute))
    }) != nil
    return hasBackupHeading
}

func verifyBackupCardAncestor(_ btn: AXUIElement, stopAt mw: AXUIElement) -> Bool {
    var cur: AXUIElement? = btn
    for _ in 0..<3 {
        guard let parent = cur.flatMap({ axParent($0) }) else { break }
        if CFEqual(parent, mw) { break }
        let pAttrs = axMultiAttr(parent, [kAXRoleAttribute, kAXDescriptionAttribute])
        let pRole = axDictStr(pAttrs, kAXRoleAttribute)
        if pRole == "AXGroup" || pRole == "AXSheet" {
            if textIndicatesBackupLimit(axDictStr(pAttrs, kAXDescriptionAttribute)) {
                return true
            }
            var budget = 30
            func checkCard(_ el: AXUIElement, depth: Int) -> Bool {
                if budget <= 0 || depth > 2 { return false }
                budget -= 1
                let attrs = axMultiAttr(el, [kAXRoleAttribute, "AXIdentifier", kAXDescriptionAttribute, kAXValueAttribute])
                let r = axDictStr(attrs, kAXRoleAttribute)
                if r == "AXLink" && axDictStr(attrs, "AXIdentifier") == "gemini://settings/tasks" {
                    return true
                }
                if r == "AXHeading" || r == "AXStaticText" {
                    if textIndicatesBackupLimit(axDictStr(attrs, kAXDescriptionAttribute)) ||
                       textIndicatesBackupLimit(axDictStr(attrs, kAXValueAttribute)) {
                        return true
                    }
                    return false
                }
                if kAXLeafRoles.contains(r) { return false }
                for c in axChildren(el) {
                    if checkCard(c, depth: depth + 1) { return true }
                }
                return false
            }
            if checkCard(parent, depth: 0) {
                return true
            }
        }
        cur = parent
    }
    return false
}

func findBackupLimitContinueButton(_ mw: AXUIElement, snapshot: ContentControlsSnapshot? = nil) -> AXUIElement? {
    let snap = snapshot ?? scanContentControls(mw)
    var budget = kBackupScanNodeBudget

    func scanSubtree(_ el: AXUIElement, depth: Int, maxDepth: Int) -> AXUIElement? {
        if budget <= 0 || depth > maxDepth { return nil }
        budget -= 1
        let attrs = axMultiAttr(el, [kAXRoleAttribute, "AXIdentifier", kAXDescriptionAttribute])
        let role = axDictStr(attrs, kAXRoleAttribute)
        if depth > 0 && role == "AXOutline" { return nil }
        if role == "AXButton" {
            let id = axDictStr(attrs, "AXIdentifier")
            let d = axDictStr(attrs, kAXDescriptionAttribute)
            let isCont = id == "tab_stop_继续" || id == "tab_stop_Continue" ||
                d == "继续" || d == "Continue" ||
                d.hasPrefix("继续，") || d.hasPrefix("继续,") ||
                d.hasPrefix("Continue,") || d.hasPrefix("Continue，")
            if isCont && verifyBackupCardAncestor(el, stopAt: mw) {
                return el
            }
            return nil
        }
        if depth >= maxDepth || kAXLeafRoles.contains(role) { return nil }
        for c in axChildren(el).reversed() {
            if let hit = scanSubtree(c, depth: depth + 1, maxDepth: maxDepth) {
                return hit
            }
            if budget <= 0 { break }
        }
        return nil
    }

    // Stage 1: Shallow sheet / overlay check
    if let sheet = findMainWindowSheet(mw) {
        if let hit = scanSubtree(sheet, depth: 0, maxDepth: 4) {
            return hit
        }
    }

    // Stage 2: Reverse tail scan on transcriptScrollArea (last 16 message groups, bounded budget)
    if let sa = snap.transcriptScrollArea {
        let tailGroups = transcriptTailGroups(from: sa, limit: kTranscriptTailGroupLimit)
        for g in tailGroups.reversed() {
            if let hit = scanSubtree(g, depth: 0, maxDepth: 8) {
                return hit
            }
            if budget <= 0 { break }
        }
        return nil
    }

    // Fallback when transcriptScrollArea was not identified (e.g., empty/new view)
    if let content = findContentContainer(mw) {
        for c in axChildren(content).reversed() {
            if let hit = scanSubtree(c, depth: 0, maxDepth: 4) {
                return hit
            }
            if budget <= 0 { break }
        }
    }
    return nil
}

func dismissBackupLimitCardIfPresent(
    _ axApp: AXUIElement,
    waitTimeoutSec: Double = 0.0,
    prefoundButton: AXUIElement? = nil
) -> Bool {
    var targetBtn: AXUIElement? = prefoundButton
    if targetBtn == nil {
        if waitTimeoutSec > 0 {
            _ = waitUntil(timeoutSec: waitTimeoutSec, intervalMs: kDefaultPollIntervalMs) {
                guard let w = getMainWindow(axApp) else { return false }
                if let btn = findBackupLimitContinueButton(w) {
                    targetBtn = btn
                    return true
                }
                return false
            }
        } else if let w = getMainWindow(axApp) {
            targetBtn = findBackupLimitContinueButton(w)
        }
    }

    guard let btn = targetBtn else { return false }
    let err = axPress(btn)
    guard err == .success else { return false }

    _ = waitUntil(timeoutSec: kBackupPromptDismissWaitSec, intervalMs: kDefaultPollIntervalMs) {
        guard let w = getMainWindow(axApp) else { return true }
        return findBackupLimitContinueButton(w) == nil
    }
    return true
}

func evaluateSkipPostWaitSubmit(firstVerified: Bool, retryVerified: Bool) -> Bool {
    return firstVerified || retryVerified
}

// MARK: - Background Prompt Input & Send

func inputAndSendPromptBackground(_ axApp: AXUIElement, prompt: String, skipPostWait: Bool = false) -> (ok: Bool, backupSkipped: Bool, error: String?) {
    var writeOk = false
    var sendReady = false
    var sendBtnReady: AXUIElement? = nil
    var lastWriteErr: AXError = .failure
    for _ in 0..<2 {
        guard let mwNow = getMainWindow(axApp), let taNow = findComposerTextArea(mwNow) else {
            usleep(80_000)
            continue
        }
        let err = AXUIElementSetAttributeValue(taNow, kAXValueAttribute as CFString, prompt as CFTypeRef)
        lastWriteErr = err
        if err == .success {
            // 25ms 浅层轮询等待 send_button 就绪，替代固定 180ms 盲等
            let ready = waitUntil(timeoutSec: 1.2, intervalMs: 25) {
                guard let mwPoll = getMainWindow(axApp) else { return false }
                let snap = scanContentControls(mwPoll)
                if snap.sendButtonEnabled, let sb = snap.sendButton {
                    sendBtnReady = sb
                    return true
                }
                return false
            }
            if let mwRead = getMainWindow(axApp), let taRead = scanContentControls(mwRead).textArea {
                let readback = axString(taRead, kAXValueAttribute).trimmingCharacters(in: .whitespacesAndNewlines)
                if !readback.isEmpty {
                    writeOk = true
                    sendReady = ready
                    break
                }
            }
        }
        usleep(100_000)
    }
    if !writeOk {
        return (false, false, "后台通过 AXValue 向 Gemini 任务输入框写入提示词失败（AXError \(lastWriteErr.rawValue)）")
    }

    if !sendReady {
        sendReady = waitUntil(timeoutSec: kSendEnableTimeoutSec, intervalMs: 25) {
            guard let w = getMainWindow(axApp) else { return false }
            let snap = scanContentControls(w)
            if snap.sendButtonEnabled, let sb = snap.sendButton {
                sendBtnReady = sb
                return true
            }
            return false
        }
    }

    guard sendReady, let sendBtn = sendBtnReady ?? (getMainWindow(axApp).flatMap { findSendButton($0) }) else {
        return (false, false, "未找到可用的发送按钮(send_button)")
    }

    func verifySubmitted(timeout: Double) -> Bool {
        return waitUntil(timeoutSec: timeout, intervalMs: 40) {
            guard let w2 = getMainWindow(axApp) else { return false }
            let snap = scanContentControls(w2)
            if snap.stopButton != nil {
                return true
            }
            if let ta2 = snap.textArea {
                let v = axString(ta2, kAXValueAttribute).trimmingCharacters(in: .whitespacesAndNewlines)
                if v.isEmpty { return true }
            } else {
                return true
            }
            return false
        }
    }

    let pressErr = axPress(sendBtn)
    if pressErr == .invalidUIElement || pressErr == .cannotComplete {
        usleep(80_000)
        if let wRetrySend = getMainWindow(axApp), let sb2 = findSendButton(wRetrySend) {
            _ = axPress(sb2)
        }
    }

    var backupSkipped = false
    if skipPostWait {
        usleep(kSkipPostWaitSettleUs)
        if dismissBackupLimitCardIfPresent(axApp, waitTimeoutSec: 0.0) {
            backupSkipped = true
        }
        var submitted = verifySubmitted(timeout: kSkipPostWaitQuickVerifySec)
        if !submitted {
            if !backupSkipped && dismissBackupLimitCardIfPresent(axApp, waitTimeoutSec: 0.0) {
                backupSkipped = true
            }
            // 不再二次点击发送：首次点击可能已经发出、只是输入框还没刷新，延长单次确认窗口至总计 2.0s。
            submitted = verifySubmitted(timeout: 1.4)
        }
        if !submitted {
            return (false, backupSkipped, "后台点击发送按钮后输入框未清空（skip-post-wait），任务可能已发出（MAYBE_SENT），为避免重复发送不再重试")
        }
        return (true, backupSkipped, nil)
    }

    usleep(400_000) // 依据: 等待可能出现的备份提示卡片或一次性引导页渲染; 实测: 无弹窗时直接跳过
    if dismissBackupLimitCardIfPresent(axApp, waitTimeoutSec: 0.0) {
        backupSkipped = true
    } else if let wOnb = getMainWindow(axApp) {
        let (onbRoot, onbDepth) = contentRoot(wOnb, fallbackDepth: 15)
        if let contBtn = axFind(onbRoot, maxDepth: onbDepth, pred: { el in
            guard axString(el, kAXRoleAttribute) == "AXButton" else { return false }
            let id = axString(el, "AXIdentifier")
            let d = axString(el, kAXDescriptionAttribute)
            return id == "tab_stop_继续" || id == "tab_stop_Continue" || d == "继续" || d == "Continue"
        }) {
            axPress(contBtn)
            usleep(450_000)
        }
    }

    // 不再二次点击发送：延长单次确认窗口到原来两次的总和，仍未确认时携带 MAYBE_SENT 交由上层处理。
    let submitted = verifySubmitted(timeout: kSubmitVerifyHalfTimeoutSec * 2)

    if !submitted {
        return (false, backupSkipped, "后台点击发送按钮后输入框未清空，任务可能已发出（MAYBE_SENT），为避免重复发送不再重试")
    }

    if !backupSkipped && dismissBackupLimitCardIfPresent(axApp, waitTimeoutSec: kBackupPromptPostDispatchWaitSec) {
        backupSkipped = true
    }
    return (true, backupSkipped, nil)
}

// MARK: - Dump AX Tree

func dumpAXTree(_ el: AXUIElement, depth: Int = 0, maxDepth: Int = 18) {
    if depth > maxDepth { return }
    let indent = String(repeating: "  ", count: depth)
    let role = axString(el, kAXRoleAttribute)
    let sub = axString(el, kAXSubroleAttribute)
    let id = axString(el, "AXIdentifier")
    let title = axString(el, kAXTitleAttribute)
    let desc = axString(el, kAXDescriptionAttribute)
    let help = axString(el, kAXHelpAttribute)
    let val = axAttr(el, kAXValueAttribute).map { "\($0)".replacingOccurrences(of: "\n", with: "\\n") } ?? ""
    var parts = [role]
    if !sub.isEmpty { parts.append("sub=\(sub)") }
    if !id.isEmpty { parts.append("id=\(id)") }
    if !title.isEmpty { parts.append("title=\(title.prefix(60))") }
    if !desc.isEmpty { parts.append("desc=\(desc.prefix(60))") }
    if !help.isEmpty { parts.append("help=\(help.prefix(40))") }
    if !val.isEmpty && !val.hasPrefix("<AX") { parts.append("val=\(val.prefix(60))") }
    let acts = axActions(el).filter { !$0.contains("\n") }
    if !acts.isEmpty { parts.append("acts=\(acts.joined(separator: ","))") }
    print("\(indent)- \(parts.joined(separator: " | "))")
    for c in axChildren(el) {
        dumpAXTree(c, depth: depth + 1, maxDepth: maxDepth)
    }
}

// MARK: - Model Reading & Pure-Background Switching

func extractModelName(fromLabel raw: String) -> String {
    var s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    if s.isEmpty { return "" }
    let suffixes = [
        "，选择模型", ", Choose model", "，選擇模型", "，選取模型",
        ", choose model", " 选择模型", " Choose model", " 選擇模型", " 選取模型",
    ]
    for suf in suffixes {
        if s.lowercased().hasSuffix(suf.lowercased()) {
            s = String(s.dropLast(suf.count)).trimmingCharacters(in: .whitespacesAndNewlines)
            break
        }
    }
    for sep in ["，", ","] {
        if let idx = s.range(of: sep) {
            let tail = String(s[idx.upperBound...]).lowercased()
            if tail.contains("模型") || tail.contains("model") {
                s = String(s[..<idx.lowerBound]).trimmingCharacters(in: .whitespacesAndNewlines)
                break
            }
        }
    }
    return s
}

func parseModelAndEffort(_ raw: String) -> (base: String, effortRank: Int?, explicitEffort: Bool) {
    let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    if trimmed.isEmpty { return ("", nil, false) }

    func effortRankForToken(_ tok: String) -> Int? {
        switch tok {
        case "xhigh", "extra_high", "extra-high", "extra high", "extra", "highest", "max", "deep_think", "deep think", "超高", "极高", "最高", "深度思考":
            return 5
        case "high", "extended", "高":
            return 4
        case "medium", "med", "standard", "中", "中等", "标准":
            return 3
        case "default", "normal", "默认":
            return 2
        case "low", "低":
            return 1
        case "minimal", "min", "最低", "极低":
            return 0
        default:
            return nil
        }
    }

    if let colonIdx = trimmed.lastIndex(of: ":") {
        let base = String(trimmed[..<colonIdx]).trimmingCharacters(in: .whitespacesAndNewlines)
        let suffix = String(trimmed[trimmed.index(after: colonIdx)...]).trimmingCharacters(in: .whitespacesAndNewlines)
        if !base.isEmpty, let r = effortRankForToken(suffix) {
            return (base, r, true)
        }
        if !base.isEmpty, ["thinking", "fast"].contains(suffix) {
            return (base, suffix == "fast" ? 1 : 4, true)
        }
    }

    // 处理空格/下划线分隔的思考等级，如 "Neon xhigh" / "Neon Extra High" / "Neon 高" / "Neon 中" / "Neon 超高"
    let twoWordSuffixes = ["extra high", "deep think"]
    for tw in twoWordSuffixes {
        if trimmed.hasSuffix(" " + tw) {
            let base = String(trimmed.dropLast(tw.count + 1)).trimmingCharacters(in: .whitespacesAndNewlines)
            if !base.isEmpty, let r = effortRankForToken(tw) {
                return (base, r, true)
            }
        }
    }
    if let spaceIdx = trimmed.lastIndex(of: " ") {
        let base = String(trimmed[..<spaceIdx]).trimmingCharacters(in: .whitespacesAndNewlines)
        let suffix = String(trimmed[trimmed.index(after: spaceIdx)...]).trimmingCharacters(in: .whitespacesAndNewlines)
        if !base.isEmpty, let r = effortRankForToken(suffix) {
            return (base, r, true)
        }
    }
    return (trimmed, nil, false)
}

func desiredEffortForSpec(_ rawSpec: String) -> (targetRank: Int, preferMax: Bool) {
    let trimmed = rawSpec.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    let parsed = parseModelAndEffort(trimmed)
    if ["strongest", "heavy", "highest", "max", "best", "最强", "最高"].contains(parsed.base) {
        return (5, true)
    }
    if ["fast", "light", "quick", "快速", "轻量"].contains(parsed.base) {
        return (2, false)
    }
    if parsed.explicitEffort, let r = parsed.effortRank {
        return (r, r >= 5)
    }
    // 裸传模型名（如 "neon" / "carbon"）默认选该模型最高思考等级（如 xhigh / 高）
    return (5, true)
}

func stripModelReasoningSuffix(_ raw: String) -> String {
    return parseModelAndEffort(raw).base
}

func expandModelPreferenceList(_ rawSpec: String) -> [String] {
    let rawLower = rawSpec.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    if rawLower.isEmpty { return [] }
    if rawLower.contains(",") {
        return rawLower.split(separator: ",")
            .map { stripModelReasoningSuffix(String($0)) }
            .filter { !$0.isEmpty }
    }
    let spec = stripModelReasoningSuffix(rawLower)
    if ["strongest", "heavy", "highest", "max", "best", "最强", "最高"].contains(spec) {
        if let envList = ProcessInfo.processInfo.environment["GEMINI_DOCK_STRONGEST_MODELS"],
           !envList.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            let parsed = envList.split(separator: ",")
                .map { stripModelReasoningSuffix(String($0)) }
                .filter { !$0.isEmpty }
            if !parsed.isEmpty { return parsed }
        }
        return ["neon", "carbon", "ultra", "pro", "thinking"]
    }
    if ["fast", "light", "quick", "快速", "轻量"].contains(spec) {
        return ["hydrogen", "fast", "flash", "auto"]
    }
    return [spec]
}

func normalizeModelAlias(_ text: String) -> String {
    var s = stripModelReasoningSuffix(text)
    s = s.replacingOccurrences(of: "自动", with: "auto")
    s = s.replacingOccurrences(of: "自動", with: "auto")
    s = s.replacingOccurrences(of: "思考", with: "thinking")
    s = s.replacingOccurrences(of: "快速", with: "fast")
    return s
}

func modelNameMatchesToken(_ modelName: String, token: String) -> Bool {
    let m = normalizeModelAlias(modelName)
    let t = normalizeModelAlias(token)
    if m.isEmpty || t.isEmpty { return false }
    if m == t { return true }
    if m.contains(t) { return true }
    let parts = m.split { !$0.isLetter && !$0.isNumber }.map(String.init)
    return parts.contains(t)
}

func fallbackModelPreferenceList(_ rawSpec: String) -> [String] {
    let spec = stripModelReasoningSuffix(rawSpec)
    if spec.hasPrefix("neon") {
        return ["carbon", "ultra", "pro", "thinking", "hydrogen", "auto"]
    }
    if spec.hasPrefix("carbon") {
        return ["neon", "ultra", "pro", "thinking", "hydrogen", "auto"]
    }
    if ["hydrogen", "fast", "light", "quick", "flash", "快速", "轻量"].contains(spec) {
        return ["flash", "fast", "auto", "neon"]
    }
    return ["neon", "carbon", "ultra", "pro", "thinking", "hydrogen", "auto"]
}

func pickBestModel(candidates: [String], targetSpec: String) -> String? {
    let prefs = expandModelPreferenceList(targetSpec)
    let desire = desiredEffortForSpec(targetSpec)
    for token in prefs {
        let matching = candidates.filter { modelNameMatchesToken($0, token: token) }
        if matching.isEmpty { continue }
        if matching.count == 1 { return matching[0] }
        let ranked = matching.enumerated().sorted { a, b in
            let ra = parseModelAndEffort(a.element).effortRank ?? 2
            let rb = parseModelAndEffort(b.element).effortRank ?? 2
            if desire.preferMax {
                if ra != rb { return ra > rb }
                return a.offset < b.offset
            }
            let da = abs(ra - desire.targetRank)
            let db = abs(rb - desire.targetRank)
            if da != db { return da < db }
            if ra != rb { return ra < rb }
            return a.offset < b.offset
        }
        return ranked.first?.element
    }
    return nil
}

func pickBestModelWithFallback(
    candidates: [String],
    targetSpec: String,
    allowFallback: Bool
) -> (picked: String?, degraded: Bool) {
    if let exact = pickBestModel(candidates: candidates, targetSpec: targetSpec) {
        return (exact, false)
    }
    if allowFallback {
        for token in fallbackModelPreferenceList(targetSpec) {
            if let hit = candidates.first(where: { modelNameMatchesToken($0, token: token) }) {
                return (hit, true)
            }
        }
    }
    return (nil, false)
}

func findModelSelectorButton(_ mw: AXUIElement) -> AXUIElement? {
    return scanContentControls(mw).modelSelector
}

func readCurrentModel(_ axApp: AXUIElement, cache: ServeSessionCache? = nil, forceFresh: Bool = false) -> (readable: Bool, rawLabel: String, cleanName: String) {
    let now = CFAbsoluteTimeGetCurrent()
    if !forceFresh, let c = cache, !c.cachedModelName.isEmpty, (now - c.cachedModelAt) < kModelReadCacheTTLSec {
        return (true, c.cachedModelRaw, c.cachedModelName)
    }
    guard let mw = getMainWindow(axApp) else {
        return (false, "", "")
    }
    let snap = scanContentControls(mw)
    guard snap.modelSelector != nil else {
        return (false, "", "")
    }
    let rawLabel = snap.modelSelectorRawLabel
    let clean = extractModelName(fromLabel: rawLabel)
    if !rawLabel.isEmpty, let c = cache {
        c.cachedModelRaw = rawLabel
        c.cachedModelName = clean
        c.cachedModelAt = now
    }
    return (!rawLabel.isEmpty, rawLabel, clean)
}

func switchModelViaPopoverFallback(
    _ axApp: AXUIElement,
    targetSpec: String,
    initialRaw: String,
    initialName: String,
    initialAvailable: [String],
    allowFallback: Bool = true,
    cache: ServeSessionCache? = nil
) -> (ok: Bool, switched: Bool, currentRaw: String, currentName: String, available: [String], warning: String?) {
    guard let app = getGeminiApp(), let mw = getMainWindow(axApp), let selectorBtn = findModelSelectorButton(mw) else {
        return (false, false, initialRaw, initialName, initialAvailable, "Popover 兜底未能定位模型选择按钮")
    }
    let snapshot = captureDesktopSnapshot(app: app, axApp: axApp, mw: mw)
    defer {
        _ = restoreDesktopAfterFolderMenu(snapshot: snapshot, app: app, axApp: axApp)
    }

    let err = axPress(selectorBtn)
    guard err == .success else {
        return (false, false, initialRaw, initialName, initialAvailable, "点击模型选择按钮失败（AXError \(err.rawValue)）")
    }

    func collectModelMenuCandidates(_ root: AXUIElement) -> [(el: AXUIElement, name: String, enabled: Bool, quotaLimited: Bool)] {
        var found: [(el: AXUIElement, name: String, enabled: Bool, quotaLimited: Bool)] = []
        var visited = 0
        func walk(_ el: AXUIElement, depth: Int) {
            if depth > 8 || visited > 200 { return }
            visited += 1
            let role = axString(el, kAXRoleAttribute)
            if role == "AXMenuItem" || role == "AXButton" || role == "AXRadioButton" {
                let rawTitle = axString(el, kAXTitleAttribute)
                let rawDesc = axString(el, kAXDescriptionAttribute)
                let combined = (rawTitle.isEmpty ? rawDesc : rawTitle).trimmingCharacters(in: .whitespacesAndNewlines)
                let clean = extractModelName(fromLabel: combined)
                if !clean.isEmpty {
                    let isQuota = rawTitle.contains("已达到上限") || rawDesc.contains("已达到上限") ||
                        rawTitle.lowercased().contains("limit reached") || rawDesc.lowercased().contains("limit reached")
                    let enabled = (axBool(el, kAXEnabledAttribute) ?? true) && !isQuota
                    if !found.contains(where: { $0.name == clean }) {
                        found.append((el: el, name: clean, enabled: enabled, quotaLimited: isQuota))
                    }
                }
            }
            for child in axChildren(el) {
                walk(child, depth: depth + 1)
            }
        }
        walk(root, depth: 0)
        return found
    }

    var candidates: [(el: AXUIElement, name: String, enabled: Bool, quotaLimited: Bool)] = []
    _ = waitUntil(timeoutSec: 1.2, intervalMs: 50) {
        if let menu = findOpenNonSidebarMenu(mw) {
            candidates = collectModelMenuCandidates(menu)
            return !candidates.isEmpty
        }
        if let popover = axFind(mw, maxDepth: 6, pred: { axString($0, kAXRoleAttribute) == "AXPopover" }) {
            candidates = collectModelMenuCandidates(popover)
            return !candidates.isEmpty
        }
        return false
    }

    let allNames = candidates.map { $0.name }
    for item in candidates where item.quotaLimited {
        cache?.markModelQuotaLimited(item.name)
    }
    let enabledNames = candidates.filter { $0.enabled }.map { $0.name }
    let mergedAvailable = Array(Set(initialAvailable + allNames)).sorted()

    let pickRes = pickBestModelWithFallback(candidates: enabledNames, targetSpec: targetSpec, allowFallback: allowFallback)
    guard let best = pickRes.picked,
          let targetItem = candidates.first(where: { $0.name == best && $0.enabled }) else {
        if let m = findOpenNonSidebarMenu(mw) { _ = axCancel(m) }
        if let p = axFind(mw, maxDepth: 6, pred: { axString($0, kAXRoleAttribute) == "AXPopover" }) { _ = axCancel(p) }
        let cur = readCurrentModel(axApp, cache: cache, forceFresh: true)
        return (
            false,
            false,
            cur.rawLabel,
            cur.cleanName,
            mergedAvailable,
            "Popover 可用模型 [\(enabledNames.joined(separator: ", "))] 中未匹配目标「\(targetSpec)」"
        )
    }

    _ = axPress(targetItem.el)
    _ = waitUntil(timeoutSec: 1.5, intervalMs: 50) {
        let cur = readCurrentModel(axApp, cache: cache, forceFresh: true)
        return cur.readable && cur.cleanName == best
    }
    if let m = findOpenNonSidebarMenu(mw) {
        _ = axCancel(m)
    }
    if let p = axFind(mw, maxDepth: 6, pred: { axString($0, kAXRoleAttribute) == "AXPopover" }) {
        _ = axCancel(p)
    }
    let cur = readCurrentModel(axApp, cache: cache, forceFresh: true)
    let ok = cur.readable && cur.cleanName == best
    let warnMsg: String?
    if !ok {
        warnMsg = "Popover 兜底未能切换到目标模型「\(best)」（当前：\(cur.cleanName)）"
    } else if pickRes.degraded {
        warnMsg = "目标模型「\(targetSpec)」不可用或已达上限，已自动降级为「\(best)」"
    } else {
        warnMsg = nil
    }
    return (
        ok,
        cur.cleanName != initialName,
        cur.rawLabel,
        cur.cleanName,
        mergedAvailable,
        warnMsg
    )
}

func switchModelBackground(
    _ axApp: AXUIElement,
    targetSpec: String,
    allowFallback: Bool = true,
    cache: ServeSessionCache? = nil
) -> (ok: Bool, switched: Bool, currentRaw: String, currentName: String, available: [String], warning: String?) {
    let trimmedSpec = targetSpec.trimmingCharacters(in: .whitespacesAndNewlines)
    let initial = readCurrentModel(axApp, cache: cache, forceFresh: true)
    if trimmedSpec.isEmpty {
        return (initial.readable, false, initial.rawLabel, initial.cleanName, initial.cleanName.isEmpty ? [] : [initial.cleanName], nil)
    }
    guard initial.readable else {
        return (false, false, "", "", [], "AX 树未暴露模型选择按钮(tab_stop_model_selector)")
    }

    let prefs = expandModelPreferenceList(trimmedSpec)
    let desire = desiredEffortForSpec(trimmedSpec)
    func isAlreadyBestModel(_ name: String) -> Bool {
        guard let topPref = prefs.first, modelNameMatchesToken(name, token: topPref) else { return false }
        if let cachedOrder = cache?.modelCycleOrder, !cachedOrder.isEmpty {
            return pickBestModel(candidates: cachedOrder, targetSpec: trimmedSpec) == name
        }
        let rank = parseModelAndEffort(name).effortRank ?? 2
        return rank == desire.targetRank
    }
    if isAlreadyBestModel(initial.cleanName) {
        return (true, false, initial.rawLabel, initial.cleanName, cache?.modelCycleOrder ?? [initial.cleanName], nil)
    }

    let nextModelTitles: Set<String> = ["下一个模型", "Next Model", "下一個模型"]
    func pressNextModelOnce(prevName: String) -> (changed: Bool, raw: String, clean: String) {
        guard let nextItem = findMenuBarItem(axApp, titles: nextModelTitles, requireEnabled: true) else {
            let cur = readCurrentModel(axApp, cache: cache, forceFresh: true)
            return (false, cur.rawLabel, cur.cleanName)
        }
        var err = axPress(nextItem)
        if err == .invalidUIElement, let retryItem = findMenuBarItem(axApp, titles: nextModelTitles, requireEnabled: true) {
            err = axPress(retryItem)
        }
        guard err == .success else {
            let cur = readCurrentModel(axApp, cache: cache, forceFresh: true)
            return (false, cur.rawLabel, cur.cleanName)
        }
        let changed = waitUntil(timeoutSec: kModelSwitchWaitSec, intervalMs: 40) {
            let cur = readCurrentModel(axApp, cache: cache, forceFresh: true)
            return cur.readable && !cur.cleanName.isEmpty && cur.cleanName != prevName
        }
        let cur = readCurrentModel(axApp, cache: cache, forceFresh: true)
        return (changed && cur.cleanName != prevName, cur.rawLabel, cur.cleanName)
    }

    var seenOrder: [String] = initial.cleanName.isEmpty ? [] : [initial.cleanName]
    var curRaw = initial.rawLabel
    var curName = initial.cleanName

    for _ in 0..<kMaxModelCycleSteps {
        let step = pressNextModelOnce(prevName: curName)
        if !step.changed {
            curRaw = step.raw
            curName = step.clean
            break
        }
        curRaw = step.raw
        curName = step.clean
        if isAlreadyBestModel(curName) {
            if !seenOrder.contains(curName) { seenOrder.append(curName) }
            if let c = cache, c.modelCycleOrder.isEmpty { c.modelCycleOrder = seenOrder }
            return (true, curName != initial.cleanName, curRaw, curName, seenOrder, nil)
        }
        if curName == initial.cleanName {
            break
        }
        if !curName.isEmpty && !seenOrder.contains(curName) {
            seenOrder.append(curName)
        }
    }
    if let c = cache, !seenOrder.isEmpty {
        c.modelCycleOrder = seenOrder
    }

    let usableOrder = seenOrder.filter { !(allowFallback && (cache?.isModelQuotaLimited($0) ?? false)) }
    guard let best = pickBestModel(candidates: usableOrder.isEmpty ? seenOrder : usableOrder, targetSpec: trimmedSpec) else {
        let popRes = switchModelViaPopoverFallback(
            axApp,
            targetSpec: trimmedSpec,
            initialRaw: curRaw,
            initialName: curName,
            initialAvailable: seenOrder,
            allowFallback: allowFallback,
            cache: cache
        )
        if popRes.ok || !allowFallback {
            return popRes
        }
        let fb = pickBestModelWithFallback(candidates: usableOrder.isEmpty ? seenOrder : usableOrder, targetSpec: trimmedSpec, allowFallback: true)
        guard let fbModel = fb.picked else {
            return popRes
        }
        if curName != fbModel {
            for _ in 0..<max(seenOrder.count + 1, kMaxModelCycleSteps) {
                let step = pressNextModelOnce(prevName: curName)
                curRaw = step.raw
                curName = step.clean
                if curName == fbModel || !step.changed {
                    break
                }
            }
        }
        let okFb = (curName == fbModel)
        return (
            okFb,
            curName != initial.cleanName,
            curRaw,
            curName,
            seenOrder,
            okFb ? "目标模型「\(trimmedSpec)」不可用或已达上限，已自动降级为「\(fbModel)」" : popRes.warning
        )
    }

    if curName != best {
        for _ in 0..<max(seenOrder.count + 1, kMaxModelCycleSteps) {
            let step = pressNextModelOnce(prevName: curName)
            curRaw = step.raw
            curName = step.clean
            if curName == best || !step.changed {
                break
            }
        }
    }

    if curName == best {
        return (true, curName != initial.cleanName, curRaw, curName, seenOrder, nil)
    }
    return switchModelViaPopoverFallback(
        axApp,
        targetSpec: trimmedSpec,
        initialRaw: initial.rawLabel,
        initialName: curName,
        initialAvailable: seenOrder,
        allowFallback: allowFallback,
        cache: cache
    )
}

// MARK: - Command Executor & Persistent Serve Loop

func resolveGeminiApp(
    cachedApp: inout NSRunningApplication?,
    cachedAXApp: inout AXUIElement?,
    launchIfNeeded: Bool
) -> (NSRunningApplication, AXUIElement)? {
    if let app = cachedApp, !app.isTerminated, let ax = cachedAXApp {
        var roleObj: AnyObject?
        let err = AXUIElementCopyAttributeValue(ax, kAXRoleAttribute as CFString, &roleObj)
        if err != .invalidUIElement && err != .cannotComplete && err != .apiDisabled {
            return (app, ax)
        }
        cachedApp = nil
        cachedAXApp = nil
    }
    let found = launchIfNeeded ? ensureGeminiRunning() : getGeminiApp()
    guard let app = found, !app.isTerminated else {
        cachedApp = nil
        cachedAXApp = nil
        return nil
    }
    let ax = AXUIElementCreateApplication(app.processIdentifier)
    AXUIElementSetMessagingTimeout(ax, kAXMessagingTimeoutSec)
    gAXCache.ensurePid(app.processIdentifier)
    cachedApp = app
    cachedAXApp = ax
    return (app, ax)
}

func executeCommand(
    _ cmd: String,
    _ args: [String],
    cachedApp: inout NSRunningApplication?,
    cachedAXApp: inout AXUIElement?,
    cache: ServeSessionCache
) -> JSONResult {

    if cmd == "poll-tick" {
        var convId = ""
        var allowTool = false
        var dismissBackup = false
        var i = 1
        while i < args.count {
            if args[i] == "--conv-id", i + 1 < args.count {
                convId = normalizeConvId(args[i + 1])
                i += 2
            } else if args[i] == "--allow-tool-confirmation" {
                allowTool = true
                i += 1
            } else if args[i] == "--dismiss-backup" {
                dismissBackup = true
                i += 1
            } else {
                i += 1
            }
        }
        if convId.isEmpty {
            return JSONResult(ok: false, code: 2, error: "poll-tick 需要 --conv-id 参数")
        }
        guard let (app, axApp) = resolveGeminiApp(cachedApp: &cachedApp, cachedAXApp: &cachedAXApp, launchIfNeeded: false) else {
            return JSONResult(
                ok: true,
                code: 0,
                message: "Gemini.app 未运行",
                gemini_running: false,
                conv_id: convId,
                conv_found: false,
                in_progress: false,
                needs_attention: false
            )
        }
        let _ = app
        let tSidebar0 = CFAbsoluteTimeGetCurrent()
        guard ensureSidebarVisible(axApp), getMainWindow(axApp) != nil else {
            return JSONResult(ok: true, code: 0, message: "未能读取 Gemini 主窗口或侧边栏", gemini_running: true, conv_id: convId, conv_found: false, in_progress: false, needs_attention: false)
        }
        let ensureSidebarMs = round((CFAbsoluteTimeGetCurrent() - tSidebar0) * 10000.0) / 10.0
        let tFind0 = CFAbsoluteTimeGetCurrent()
        let search = findSidebarConversationWithScroll(axApp, convId: convId)
        let findConvMs = round((CFAbsoluteTimeGetCurrent() - tFind0) * 10000.0) / 10.0
        guard let item = search.item else {
            let tRestore0 = CFAbsoluteTimeGetCurrent()
            let scrollAfter = restoreSidebarScrollPosition(axApp, scrollBefore: search.scrollBefore, didScroll: search.scrolled)
            let restoreMs = round((CFAbsoluteTimeGetCurrent() - tRestore0) * 10000.0) / 10.0
            return JSONResult(
                ok: true,
                code: 0,
                message: "侧边栏未找到该会话",
                gemini_running: true,
                conv_id: convId,
                conv_found: false,
                in_progress: false,
                needs_attention: false,
                sidebar_scrolled: search.scrolled,
                sidebar_scroll_before: search.scrollBefore,
                sidebar_scroll_after: scrollAfter,
                step_timings_ms: [
                    "ensure_sidebar_ms": ensureSidebarMs,
                    "find_conv_ms": findConvMs,
                    "restore_scroll_ms": restoreMs,
                ]
            )
        }
        let needsAttention = isSidebarItemNeedsAttention(item.desc)
        let sidebarBusy = isSidebarItemBusy(item.desc)
        let sel = isElementOrRowSelected(item.element)
        var isSelected = sel.btnSelected || sel.btnValueSelected || sel.parentRowSelected
        var toolAllowed: String? = nil
        var backupSkipped = false
        if needsAttention && allowTool {
            if !isSelected {
                _ = pressSidebarConversationWithRetry(axApp, convId: convId, initialItem: item)
            }
            let selected = waitUntil(timeoutSec: kConvSwitchTimeoutSec) {
                guard let window = getMainWindow(axApp),
                      let current = findSidebarConversationById(window, convId: convId) else { return false }
                let state = isElementOrRowSelected(current.element)
                return state.btnSelected || state.btnValueSelected || state.parentRowSelected
            }
            if selected, let window = getMainWindow(axApp) {
                isSelected = true
                toolAllowed = allowToolConfirmation(window)
            }
        }
        let tStop0 = CFAbsoluteTimeGetCurrent()
        var hasStop = false
        if isSelected, let mwNow = getMainWindow(axApp) {
            let needStop = !sidebarBusy
            let needBackup = dismissBackup && !cache.isBackupNegativeCached(key: convId)
            if needStop || needBackup {
                let snapNow = scanContentControls(mwNow)
                if needStop {
                    hasStop = snapNow.stopButton != nil
                }
                if needBackup {
                    if let bBtn = findBackupLimitContinueButton(mwNow, snapshot: snapNow) {
                        backupSkipped = dismissBackupLimitCardIfPresent(axApp, waitTimeoutSec: 0.0, prefoundButton: bBtn)
                        cache.clearBackupNegativeCache(key: convId)
                    } else {
                        cache.setBackupNegativeCache(key: convId)
                    }
                }
            }
        }
        let stopCheckMs = round((CFAbsoluteTimeGetCurrent() - tStop0) * 10000.0) / 10.0
        let inProgress = sidebarBusy || hasStop
        let tRestore0 = CFAbsoluteTimeGetCurrent()
        let scrollAfter = restoreSidebarScrollPosition(axApp, scrollBefore: search.scrollBefore, didScroll: search.scrolled)
        let restoreMs = round((CFAbsoluteTimeGetCurrent() - tRestore0) * 10000.0) / 10.0
        return JSONResult(
            ok: true,
            code: 0,
            message: needsAttention ? "会话需要注意(等待确认)" : (inProgress ? "会话进行中" : "会话已停止"),
            gemini_running: true,
            backup_skipped: backupSkipped,
            conv_id: convId,
            conv_found: true,
            in_progress: inProgress,
            needs_attention: needsAttention,
            sidebar_busy: sidebarBusy,
            has_stop_button: hasStop,
            sidebar_desc: item.desc,
            sidebar_scrolled: search.scrolled,
            sidebar_scroll_before: search.scrollBefore,
            sidebar_scroll_after: scrollAfter,
            tool_allowed: toolAllowed,
            step_timings_ms: [
                "ensure_sidebar_ms": ensureSidebarMs,
                "find_conv_ms": findConvMs,
                "stop_button_ms": stopCheckMs,
                "restore_scroll_ms": restoreMs,
            ]
        )
    }

    if cmd == "batch-poll" {
        var convIds: [String] = []
        var allowTool = false
        var dismissBackup = false
        var checkBackupConvs: Set<String> = []
        var i = 1
        while i < args.count {
            if args[i] == "--conv-id", i + 1 < args.count {
                let norm = normalizeConvId(args[i + 1])
                if !norm.isEmpty && !convIds.contains(norm) {
                    convIds.append(norm)
                }
                i += 2
            } else if args[i] == "--allow-tool-confirmation" {
                allowTool = true
                i += 1
            } else if args[i] == "--dismiss-backup" {
                dismissBackup = true
                i += 1
            } else if args[i] == "--check-backup-conv", i + 1 < args.count {
                let norm = normalizeConvId(args[i + 1])
                if !norm.isEmpty {
                    checkBackupConvs.insert(norm)
                }
                i += 2
            } else {
                i += 1
            }
        }
        if convIds.isEmpty {
            return JSONResult(ok: false, code: 2, error: "batch-poll 需要至少一个 --conv-id 参数")
        }
        guard let (_, axApp) = resolveGeminiApp(cachedApp: &cachedApp, cachedAXApp: &cachedAXApp, launchIfNeeded: false) else {
            var emptyMap: [String: BatchConvPollItem] = [:]
            for cid in convIds {
                emptyMap[cid] = BatchConvPollItem(conv_found: false, in_progress: false, needs_attention: false, sidebar_busy: false, has_stop_button: false, sidebar_desc: nil, tool_allowed: nil, backup_skipped: false)
            }
            return JSONResult(ok: true, code: 0, message: "Gemini.app 未运行", gemini_running: false, batch_results: emptyMap)
        }
        guard ensureSidebarVisible(axApp), let mw = getMainWindow(axApp) else {
            var emptyMap: [String: BatchConvPollItem] = [:]
            for cid in convIds {
                emptyMap[cid] = BatchConvPollItem(conv_found: false, in_progress: false, needs_attention: false, sidebar_busy: false, has_stop_button: false, sidebar_desc: nil, tool_allowed: nil, backup_skipped: false)
            }
            return JSONResult(ok: true, code: 0, message: "未能读取 Gemini 主窗口或侧边栏", gemini_running: true, batch_results: emptyMap)
        }

        let scrollBefore = readSidebarScrollPos(mw)
        var didAnyScroll = false
        let visibleItems = listSidebarConversations(mw)
        var byId: [String: SidebarConvItem] = [:]
        for it in visibleItems { byId[it.id] = it }
        let initiallySelectedId = visibleItems.first(where: {
            let st = isElementOrRowSelected($0.element)
            return st.btnSelected || st.btnValueSelected || st.parentRowSelected
        })?.id

        var results: [String: BatchConvPollItem] = [:]
        var switchedForBackupCheck = false
        for cid in convIds {
            var itemOpt = byId[cid]
            if itemOpt == nil {
                let s = findSidebarConversationWithScroll(axApp, convId: cid)
                if s.scrolled { didAnyScroll = true }
                itemOpt = s.item
            }
            guard let item = itemOpt else {
                results[cid] = BatchConvPollItem(conv_found: false, in_progress: false, needs_attention: false, sidebar_busy: false, has_stop_button: false, sidebar_desc: nil, tool_allowed: nil, backup_skipped: false)
                continue
            }
            let needsAttention = isSidebarItemNeedsAttention(item.desc)
            let sidebarBusy = isSidebarItemBusy(item.desc)
            let sel = isElementOrRowSelected(item.element)
            var isSelected = sel.btnSelected || sel.btnValueSelected || sel.parentRowSelected
            var toolAllowed: String? = nil
            var backupSkipped = false
            if needsAttention && allowTool {
                if !isSelected {
                    _ = pressSidebarConversationWithRetry(axApp, convId: cid, initialItem: item)
                }
                let selected = waitUntil(timeoutSec: kConvSwitchTimeoutSec) {
                    guard let window = getMainWindow(axApp),
                          let current = findSidebarConversationById(window, convId: cid) else { return false }
                    let state = isElementOrRowSelected(current.element)
                    return state.btnSelected || state.btnValueSelected || state.parentRowSelected
                }
                if selected, let window = getMainWindow(axApp) {
                    isSelected = true
                    toolAllowed = allowToolConfirmation(window)
                }
            }
            var hasStop = false
            if isSelected, let mwNow = getMainWindow(axApp) {
                let needStop = !sidebarBusy
                let shouldCheckBackup = (dismissBackup || checkBackupConvs.contains(cid)) && !cache.isBackupNegativeCached(key: cid)
                if needStop || shouldCheckBackup {
                    let snapNow = scanContentControls(mwNow)
                    if needStop {
                        hasStop = snapNow.stopButton != nil
                    }
                    if shouldCheckBackup {
                        if let bBtn = findBackupLimitContinueButton(mwNow, snapshot: snapNow) {
                            backupSkipped = dismissBackupLimitCardIfPresent(axApp, waitTimeoutSec: 0.0, prefoundButton: bBtn)
                            cache.clearBackupNegativeCache(key: cid)
                        } else {
                            cache.setBackupNegativeCache(key: cid)
                        }
                    }
                }
            } else if !isSelected && checkBackupConvs.contains(cid) && !sidebarBusy && !cache.isBackupNegativeCached(key: cid) {
                // 对停滞中的后台未选中槽位短暂切入检查备份上限卡片，及时消弹卡死任务
                let swRes = pressSidebarConversationWithRetry(axApp, convId: cid, initialItem: item)
                if swRes.err == .success {
                    switchedForBackupCheck = true
                    usleep(80_000)
                    if let mwNow = getMainWindow(axApp) {
                        let snapNow = scanContentControls(mwNow)
                        if let bBtn = findBackupLimitContinueButton(mwNow, snapshot: snapNow) {
                            backupSkipped = dismissBackupLimitCardIfPresent(axApp, waitTimeoutSec: 0.0, prefoundButton: bBtn)
                            cache.clearBackupNegativeCache(key: cid)
                        } else {
                            cache.setBackupNegativeCache(key: cid)
                        }
                    }
                }
            }
            results[cid] = BatchConvPollItem(
                conv_found: true,
                in_progress: sidebarBusy || hasStop,
                needs_attention: needsAttention,
                sidebar_busy: sidebarBusy,
                has_stop_button: hasStop,
                sidebar_desc: item.desc,
                tool_allowed: toolAllowed,
                backup_skipped: backupSkipped
            )
        }
        if switchedForBackupCheck, let origCid = initiallySelectedId, !convIds.contains(origCid) {
            _ = pressSidebarConversationWithRetry(axApp, convId: origCid)
        }
        _ = restoreSidebarScrollPosition(axApp, scrollBefore: scrollBefore, didScroll: didAnyScroll)
        return JSONResult(ok: true, code: 0, message: "batch-poll 完成", gemini_running: true, batch_results: results)
    }



    if cmd == "resolve-mount" {
        var targetDir = ""
        var i = 1
        while i < args.count {
            if args[i] == "--dir", i + 1 < args.count {
                targetDir = args[i + 1]
                i += 2
            } else {
                i += 1
            }
        }
        if targetDir.isEmpty {
            return JSONResult(ok: false, code: 2, error: "resolve-mount 需要 --dir 参数")
        }
        let absDir = canonicalPath(targetDir)
        let activeUserAlias = resolveActiveUserAlias()
        let connected = readAuthorizedConnectedFolders(activeUserAlias: activeUserAlias)
        if let best = findBestConnectedRoot(targetCanonical: absDir, roots: connected) {
            let mode = (best == absDir) ? "exact" : "parent"
            return JSONResult(
                ok: true,
                code: 0,
                message: mode == "exact" ? "目标目录已直接连接" : "已命中预连父目录：\(best)",
                folder_mode: mode,
                mount_dir: best,
                target_dir: absDir,
                connected_folders: connected,
                active_user_alias: activeUserAlias,
                recommended_roots: recommendedRootsStatus(connected: connected)
            )
        }
        return JSONResult(
            ok: true,
            code: 0,
            message: "目标目录不在任何已连接父目录内",
            folder_mode: "unconnected",
            mount_dir: "",
            target_dir: absDir,
            connected_folders: connected,
            active_user_alias: activeUserAlias,
            recommended_roots: recommendedRootsStatus(connected: connected)
        )
    }

    if cmd == "plan-desktop-restore" {
        var geminiState = "behind"
        var hasPrevApp = false
        var hasPrevFocus = false
        var i = 1
        while i < args.count {
            if args[i] == "--gemini-state", i + 1 < args.count {
                geminiState = args[i + 1]
                i += 2
            } else if args[i] == "--has-prev-app" {
                hasPrevApp = true
                i += 1
            } else if args[i] == "--has-prev-focus" {
                hasPrevFocus = true
                i += 1
            } else {
                i += 1
            }
        }
        let validStates = Set(["minimized", "hidden", "behind", "front"])
        if !validStates.contains(geminiState) {
            return JSONResult(ok: false, code: 2, error: "无效的 --gemini-state：\(geminiState)")
        }
        let steps = computeDesktopRestoreSteps(
            geminiPrevState: geminiState,
            hasPrevNonGeminiApp: hasPrevApp,
            hasPrevFocus: hasPrevFocus
        )
        return JSONResult(
            ok: true,
            code: 0,
            message: "桌面恢复计划生成成功",
            desktop_restored: !steps.isEmpty,
            gemini_prev_state: geminiState,
            restore_steps: steps,
            restore_sec: 0.0
        )
    }

    if cmd == "self-test-allow-button" {
        var btnId = ""
        var btnTitle = ""
        var btnDesc = ""
        var i = 1
        while i < args.count {
            if args[i] == "--id", i + 1 < args.count {
                btnId = args[i + 1]
                i += 2
            } else if args[i] == "--title", i + 1 < args.count {
                btnTitle = args[i + 1]
                i += 2
            } else if args[i] == "--desc", i + 1 < args.count {
                btnDesc = args[i + 1]
                i += 2
            } else {
                i += 1
            }
        }
        let matched = isAllowConfirmationButton(id: btnId, title: btnTitle, desc: btnDesc)
        return JSONResult(
            ok: true,
            code: 0,
            message: matched ? "matched" : "not_matched",
            tool_allowed: matched ? "matched" : nil
        )
    }

    func isRenameMenuItem(title: String, desc: String) -> Bool {
        let t = title.trimmingCharacters(in: .whitespacesAndNewlines)
        let d = desc.trimmingCharacters(in: .whitespacesAndNewlines)
        let tl = t.lowercased()
        let dl = d.lowercased()
        return t == "重命名" || d == "重命名" || tl == "rename" || dl == "rename" ||
               t.contains("重命名") || d.contains("重命名") || tl.contains("rename") || dl.contains("rename")
    }

    func isRenameConfirmButton(id: String, title: String, desc: String, enabled: Bool?) -> Bool {
        if enabled == false { return false }
        let idTrim = id.trimmingCharacters(in: .whitespacesAndNewlines)
        if idTrim == "tab_stop_确认" || idTrim.lowercased() == "tab_stop_confirm" || idTrim.lowercased() == "tab_stop_save" {
            return true
        }
        let d = desc.trimmingCharacters(in: .whitespacesAndNewlines)
        let t = title.trimmingCharacters(in: .whitespacesAndNewlines)
        let vals = Set([d, t, d.lowercased(), t.lowercased()])
        return !vals.isDisjoint(with: ["确认", "重命名", "确定", "保存", "完成", "confirm", "rename", "ok", "save", "done"])
    }

    func isMatchingConversationContextMenu(
        menuId: String,
        hasRenameItem: Bool,
        frameWidth: Double,
        targetConvId: String,
        inTargetCell: Bool
    ) -> Bool {
        if inTargetCell {
            if !menuId.isEmpty && menuId != targetConvId { return false }
            return menuId == targetConvId || hasRenameItem
        }
        if menuId == targetConvId && hasRenameItem { return true }
        return frameWidth > 0 && hasRenameItem
    }

    if cmd == "self-test-rename-fixture" {
        var mode = ""
        var convId = ""
        var menuId = ""
        var hasRename = false
        var frameW: Double = 0
        var inCell = false
        var btnId = ""
        var btnTitle = ""
        var btnDesc = ""
        var btnEnabled: Bool? = nil
        var i = 1
        while i < args.count {
            if args[i] == "--mode", i + 1 < args.count {
                mode = args[i + 1]; i += 2
            } else if args[i] == "--conv-id", i + 1 < args.count {
                convId = args[i + 1]; i += 2
            } else if args[i] == "--menu-id", i + 1 < args.count {
                menuId = args[i + 1]; i += 2
            } else if args[i] == "--has-rename", i + 1 < args.count {
                hasRename = (args[i + 1] == "1" || args[i + 1] == "true"); i += 2
            } else if args[i] == "--frame-w", i + 1 < args.count {
                frameW = Double(args[i + 1]) ?? 0; i += 2
            } else if args[i] == "--in-cell", i + 1 < args.count {
                inCell = (args[i + 1] == "1" || args[i + 1] == "true"); i += 2
            } else if args[i] == "--id", i + 1 < args.count {
                btnId = args[i + 1]; i += 2
            } else if args[i] == "--title", i + 1 < args.count {
                btnTitle = args[i + 1]; i += 2
            } else if args[i] == "--desc", i + 1 < args.count {
                btnDesc = args[i + 1]; i += 2
            } else if args[i] == "--enabled", i + 1 < args.count {
                btnEnabled = (args[i + 1] == "1" || args[i + 1] == "true"); i += 2
            } else {
                i += 1
            }
        }
        let matched: Bool
        if mode == "menu" {
            matched = isMatchingConversationContextMenu(
                menuId: menuId,
                hasRenameItem: hasRename,
                frameWidth: frameW,
                targetConvId: convId,
                inTargetCell: inCell
            )
        } else if mode == "confirm" {
            matched = isRenameConfirmButton(id: btnId, title: btnTitle, desc: btnDesc, enabled: btnEnabled)
        } else {
            return JSONResult(ok: false, code: 2, error: "未知 self-test-rename-fixture mode: \(mode)", renamed: false)
        }
        return JSONResult(
            ok: true,
            code: 0,
            message: matched ? "matched" : "not_matched",
            renamed: matched
        )
    }

    if cmd == "self-test-model-match" {
        var label = ""
        var target = ""
        var candidatesRaw = ""
        var allowFallback = false
        var i = 1
        while i < args.count {
            if args[i] == "--label", i + 1 < args.count {
                label = args[i + 1]; i += 2
            } else if args[i] == "--target", i + 1 < args.count {
                target = args[i + 1]; i += 2
            } else if args[i] == "--candidates", i + 1 < args.count {
                candidatesRaw = args[i + 1]; i += 2
            } else if args[i] == "--allow-fallback" {
                allowFallback = true; i += 1
            } else {
                i += 1
            }
        }
        if !label.isEmpty {
            let clean = extractModelName(fromLabel: label)
            return JSONResult(ok: true, code: 0, message: "extracted", model_tier: label, model_name: clean)
        }
        let cands = candidatesRaw.split(separator: ",").map { String($0).trimmingCharacters(in: .whitespacesAndNewlines) }.filter { !$0.isEmpty }
        let pickRes = pickBestModelWithFallback(candidates: cands, targetSpec: target, allowFallback: allowFallback)
        return JSONResult(
            ok: pickRes.picked != nil,
            code: 0,
            message: pickRes.picked != nil ? "matched" : "not_matched",
            model_name: pickRes.picked,
            model_requested: target,
            model_warning: pickRes.degraded ? "fallback" : nil,
            available_models: cands
        )
    }

    if cmd == "self-test-machine-filter" {
        var machineIdArg = ""
        var sidebarDesc = ""
        var bodyText = ""
        var i = 1
        while i < args.count {
            if args[i] == "--machine-id", i + 1 < args.count {
                machineIdArg = args[i + 1]; i += 2
            } else if args[i] == "--sidebar-desc", i + 1 < args.count {
                sidebarDesc = args[i + 1]; i += 2
            } else if args[i] == "--body", i + 1 < args.count {
                bodyText = args[i + 1]; i += 2
            } else {
                i += 1
            }
        }
        let resolvedId = resolveMachineId(machineIdArg)
        let foreignSidebar = isForeignMachineSidebarDesc(sidebarDesc, myMachineId: resolvedId)
        let bodyAllowed = bodyBelongsToMachine(bodyText, myMachineId: resolvedId)
        let allowed = !foreignSidebar && bodyAllowed
        return JSONResult(
            ok: true,
            code: 0,
            message: allowed ? "belongs_to_machine" : "foreign_machine_filtered",
            conv_found: allowed,
            machine_id: resolvedId
        )
    }

    if cmd == "self-test-folder-button" {
        var btnDesc = ""
        var btnHelp = ""
        var i = 1
        while i < args.count {
            if args[i] == "--desc", i + 1 < args.count {
                btnDesc = args[i + 1]; i += 2
            } else if args[i] == "--help", i + 1 < args.count {
                btnHelp = args[i + 1]; i += 2
            } else {
                i += 1
            }
        }
        let matched = isFolderMenuButton(desc: btnDesc, help: btnHelp)
        return JSONResult(
            ok: true,
            code: 0,
            message: matched ? "matched" : "not_matched"
        )
    }

    if cmd == "self-test-folder-menu-error" {
        var targetDir = ""
        var authRaw = ""
        var menuRaw = ""
        var i = 1
        while i < args.count {
            if args[i] == "--dir", i + 1 < args.count {
                targetDir = args[i + 1]; i += 2
            } else if args[i] == "--authorized", i + 1 < args.count {
                authRaw = args[i + 1]; i += 2
            } else if args[i] == "--menu", i + 1 < args.count {
                menuRaw = args[i + 1]; i += 2
            } else {
                i += 1
            }
        }
        let auths = authRaw.split(separator: ",").map { canonicalPath(String($0)) }.filter { !$0.isEmpty }
        let menus = menuRaw.split(separator: ",").map { canonicalPath(String($0)) }.filter { !$0.isEmpty }
        let out = formatFolderMenuMissingOutcome(
            targetCanonical: canonicalPath(targetDir),
            authorizedFolders: auths,
            menuPaths: menus,
            prevAppName: ""
        )
        return JSONResult(
            ok: out.ok,
            code: 13,
            error: out.error,
            folder_mode: out.mode,
            target_dir: canonicalPath(targetDir)
        )
    }

    if cmd == "self-test-skip-post-wait-verify" {
        var firstOk = false
        var retryOk = false
        var i = 1
        while i < args.count {
            if args[i] == "--first", i + 1 < args.count {
                firstOk = (args[i + 1] == "1" || args[i + 1] == "true"); i += 2
            } else if args[i] == "--retry", i + 1 < args.count {
                retryOk = (args[i + 1] == "1" || args[i + 1] == "true"); i += 2
            } else {
                i += 1
            }
        }
        let ok = evaluateSkipPostWaitSubmit(firstVerified: firstOk, retryVerified: retryOk)
        return JSONResult(
            ok: ok,
            code: ok ? 0 : 14,
            message: ok ? "submitted" : nil,
            error: ok ? nil : "skip-post-wait 快速校验失败"
        )
    }

    let trusted = AXIsProcessTrusted()

    if cmd == "check" {
        let noUi = args.contains("--no-ui")
        let installed = FileManager.default.fileExists(atPath: kGeminiAppPath)
        let running = getGeminiApp() != nil
        let activeUserAlias = resolveActiveUserAlias()
        let connected = readAuthorizedConnectedFolders(activeUserAlias: activeUserAlias)
        let recStatus = recommendedRootsStatus(connected: connected)
        let locked = isScreenLocked()
        let machineId = resolveMachineId()
        if !trusted {
            return JSONResult(
                ok: false,
                code: 10,
                error: "缺少 macOS 辅助功能权限：请打开「系统设置 -> 隐私与安全性 -> 辅助功能」，启用当前终端/宿主应用以及 gemini-ax-helper 的权限后重试。",
                trusted: false,
                gemini_running: running,
                gemini_installed: installed,
                connected_folders: connected,
                active_user_alias: activeUserAlias,
                recommended_roots: recStatus,
                screen_locked: locked,
                machine_id: machineId
            )
        }
        var foreignDevice = false
        if !noUi && running, let (_, axAppCheck) = resolveGeminiApp(cachedApp: &cachedApp, cachedAXApp: &cachedAXApp, launchIfNeeded: false) {
            foreignDevice = detectAndDismissDeviceChangeAlert(axAppCheck, dismiss: false)
        }
        let okMsg = installed
            ? ("辅助功能权限与 Gemini.app 状态正常（纯后台零弹窗复用派发就绪）" + (locked ? "（注意：macOS 当前处于锁屏状态，需解锁屏幕后才能执行 AX 派发）" : ""))
            : "未找到 /Applications/Gemini.app"
        return JSONResult(
            ok: installed,
            code: installed ? 0 : 11,
            message: okMsg,
            error: installed ? nil : "未安装 /Applications/Gemini.app",
            trusted: true,
            gemini_running: running,
            gemini_installed: installed,
            connected_folders: connected,
            active_user_alias: activeUserAlias,
            recommended_roots: recStatus,
            screen_locked: locked,
            machine_id: machineId,
            foreign_device: foreignDevice
        )
    }

    if !trusted {
        return JSONResult(
            ok: false,
            code: 10,
            error: "缺少 macOS 辅助功能权限：请打开「系统设置 -> 隐私与安全性 -> 辅助功能」，允许当前终端或调用程序控制电脑后重试。",
            trusted: false
        )
    }

    if cmd == "composer-ready" {
        let includeDraft = args.contains("--include-draft")
        guard let (_, axApp) = resolveGeminiApp(cachedApp: &cachedApp, cachedAXApp: &cachedAXApp, launchIfNeeded: false) else {
            return JSONResult(
                ok: false,
                code: 11,
                error: "Gemini.app 未运行",
                gemini_running: false,
                composer_ready: false,
                composer_has_draft: false,
                composer_draft_len: 0
            )
        }
        guard let mw = getMainWindow(axApp) else {
            let locked = isScreenLocked()
            return JSONResult(
                ok: false,
                code: 11,
                error: locked ? kScreenLockedError : "未找到 Gemini 主窗口",
                gemini_running: true,
                composer_ready: false,
                composer_has_draft: false,
                composer_draft_len: 0,
                screen_locked: locked
            )
        }
        let composer = findComposerTextArea(mw)
        let hasComposer = (composer != nil)
        let draftRaw = composer.map { axString($0, kAXValueAttribute) } ?? ""
        let draftTrimmed = draftRaw.trimmingCharacters(in: .whitespacesAndNewlines)
        let hasDraft = !draftTrimmed.isEmpty
        return JSONResult(
            ok: hasComposer,
            code: hasComposer ? 0 : 11,
            message: hasComposer ? "主窗口输入框已就绪" : "主窗口输入框(AXTextArea)尚未就绪",
            error: hasComposer ? nil : "主窗口输入框(AXTextArea)尚未就绪",
            gemini_running: true,
            composer_ready: hasComposer,
            composer_has_draft: hasDraft,
            composer_draft_len: draftTrimmed.count,
            composer_draft_text: (includeDraft && hasDraft) ? draftRaw : nil
        )
    }


    if cmd == "connect-folder" {
        var targetDir = ""
        var waitSec: Double = 120.0
        var checkOnly = false
        var i = 1
        while i < args.count {
            if args[i] == "--dir", i + 1 < args.count {
                targetDir = args[i + 1]
                i += 2
            } else if args[i] == "--wait-sec", i + 1 < args.count {
                if let v = Double(args[i + 1]), v > 0 {
                    waitSec = v
                }
                i += 2
            } else if args[i] == "--check-only" {
                checkOnly = true
                i += 1
            } else {
                i += 1
            }
        }
        if targetDir.isEmpty {
            return JSONResult(ok: false, code: 2, error: "connect-folder 需要 --dir 参数")
        }
        var isDir: ObjCBool = false
        let absDir = canonicalPath(targetDir)
        guard FileManager.default.fileExists(atPath: absDir, isDirectory: &isDir), isDir.boolValue else {
            return JSONResult(ok: false, code: 2, error: "目标目录不存在：\(absDir)")
        }

        let activeUserAlias = resolveActiveUserAlias()
        let connected = readAuthorizedConnectedFolders(activeUserAlias: activeUserAlias)
        if let best = findBestConnectedRoot(targetCanonical: absDir, roots: connected) {
            let mode = (best == absDir) ? "already_connected" : "parent"
            return JSONResult(
                ok: true,
                code: 0,
                message: "目录已在 Gemini 关联文件夹中（\(best)），无需重复连接",
                folder_mode: mode,
                mount_dir: best,
                target_dir: absDir,
                foreground_sec: 0.0,
                connected_folders: connected,
                active_user_alias: activeUserAlias
            )
        }

        let manualGuidance = "请任选以下方式完成一次系统目录授权（授权后立即生效）：1) 直接从 Finder 将 \(absDir) 拖入 Gemini.app 主窗口；2) 在 Gemini.app 新建对话 → 切到「任务」模式 → 点左下角「文件夹」→「添加新文件夹…」选择 \(absDir) 并点「允许」；3) 在 Gemini.app 按 ⌘, 搜索「关联的文件夹」添加 \(absDir)。"

        if checkOnly {
            return JSONResult(
                ok: false,
                code: 13,
                error: "目录 \(absDir) 尚未加入 Gemini「关联的文件夹」。\(manualGuidance)",
                folder_mode: "unconnected",
                target_dir: absDir,
                foreground_sec: 0.0,
                connected_folders: connected,
                active_user_alias: activeUserAlias
            )
        }

        if isScreenLocked() {
            return JSONResult(
                ok: false,
                code: 11,
                error: kScreenLockedError,
                folder_mode: "unconnected",
                target_dir: absDir,
                connected_folders: connected,
                active_user_alias: activeUserAlias,
                screen_locked: true
            )
        }

        guard let (app, axApp) = resolveGeminiApp(cachedApp: &cachedApp, cachedAXApp: &cachedAXApp, launchIfNeeded: true) else {
            return JSONResult(ok: false, code: 11, error: "无法启动或连接 /Applications/Gemini.app", folder_mode: "unconnected", target_dir: absDir)
        }
        guard let mw = ensureMainWindow(axApp, app: app) else {
            let locked = isScreenLocked()
            return JSONResult(ok: false, code: 11, error: locked ? kScreenLockedError : "Gemini.app 已运行但未能获取主窗口", folder_mode: "unconnected", target_dir: absDir, screen_locked: locked)
        }
        dismissStaleDialogs(axApp)

        let newTaskRes = startNewTask(axApp, mw)
        guard newTaskRes.ok else {
            return JSONResult(
                ok: false,
                code: 12,
                error: newTaskRes.error ?? "未能切换到 Gemini「任务」模式以唤起文件夹选择器。请先打开 Gemini.app → ⌘, →「常规」确认已开启任务模式 / Mac 本地操作开关，或直接从 Finder 将 \(absDir) 拖入 Gemini.app 主窗口。",
                folder_mode: "unconnected",
                target_dir: absDir,
                connected_folders: connected,
                active_user_alias: activeUserAlias
            )
        }

        let addTitles = ["添加新文件夹", "添加文件夹", "新增資料夾", "Add new folder", "Add folder", "Choose folder", "Select folder"]
        let menuOutcome = withBackgroundFolderMenu(axApp) { _, items -> (Bool, Bool) in
            if let addItem = items.first(where: { it in
                if axString(it, "AXIdentifier") == "performAction" { return true }
                let t = axString(it, kAXTitleAttribute)
                let d = axString(it, kAXDescriptionAttribute)
                let v = axString(it, kAXValueAttribute)
                return addTitles.contains(where: { kw in t.contains(kw) || d.contains(kw) || v.contains(kw) })
            }) {
                return (axPress(addItem) == .success, true)
            }
            return (false, false)
        }

        if menuOutcome.ok && (menuOutcome.value == true) {
            _ = waitUntil(timeoutSec: 4.0, intervalMs: 100) {
                getOpenPanel(axApp) != nil || findBestConnectedRoot(targetCanonical: absDir, roots: readAuthorizedConnectedFolders(activeUserAlias: activeUserAlias)) != nil
            }
            fputs("[gemini-ax-helper] 已唤起 Gemini 官方「添加新文件夹」选择框，请在弹框中选中 \(absDir) 并点击「选择」→「允许」（等待授权最长 \(Int(waitSec))s；也可直接从 Finder 将该目录拖入 Gemini 窗口）...\n", stderr)
            fflush(stderr)
        } else {
            fputs("[gemini-ax-helper] 未能自动点开「添加新文件夹」菜单项；请直接从 Finder 将 \(absDir) 拖入 Gemini.app 窗口，或在 Gemini ⌘, 搜索「关联的文件夹」添加（等待授权最长 \(Int(waitSec))s）...\n", stderr)
            fflush(stderr)
        }

        var authorizedRoot: String? = nil
        var latestConnected = connected
        _ = waitUntil(timeoutSec: waitSec, intervalMs: 500) {
            latestConnected = readAuthorizedConnectedFolders(activeUserAlias: activeUserAlias)
            if let best = findBestConnectedRoot(targetCanonical: absDir, roots: latestConnected) {
                authorizedRoot = best
                return true
            }
            return false
        }

        if let best = authorizedRoot {
            let mode = (best == absDir) ? "added" : "parent"
            return JSONResult(
                ok: true,
                code: 0,
                message: "已完成目录关联授权（\(best)）",
                folder_mode: mode,
                mount_dir: best,
                target_dir: absDir,
                foreground_sec: 0.0,
                connected_folders: latestConnected,
                active_user_alias: activeUserAlias
            )
        }

        return JSONResult(
            ok: false,
            code: 13,
            error: "等待目录 \(absDir) 授权超时（\(Int(waitSec))s）。\(manualGuidance)",
            folder_mode: "unconnected",
            target_dir: absDir,
            foreground_sec: 0.0,
            connected_folders: latestConnected,
            active_user_alias: activeUserAlias
        )
    }

    if cmd == "prepare-pool-slot" {
        var targetDir = ""
        var machineIdArg = ""
        var i = 1
        while i < args.count {
            if args[i] == "--dir", i + 1 < args.count {
                targetDir = args[i + 1]
                i += 2
            } else if args[i] == "--machine-id", i + 1 < args.count {
                machineIdArg = args[i + 1]
                i += 2
            } else {
                i += 1
            }
        }
        let machineId = resolveMachineId(machineIdArg)
        if targetDir.isEmpty {
            return JSONResult(ok: false, code: 2, error: "prepare-pool-slot 需要 --dir 参数")
        }
        let absDir = canonicalPath(targetDir)
        let connected = readAuthorizedConnectedFolders()
        guard let bestRoot = findBestConnectedRoot(targetCanonical: absDir, roots: connected) else {
            return JSONResult(
                ok: false,
                code: 13,
                error: "目录 \(absDir) 未在 Gemini 已连接目录中，请先在 Gemini 设置里添加后再建槽。",
                folder_mode: "unconnected",
                target_dir: absDir
            )
        }
        guard let (app, axApp) = resolveGeminiApp(cachedApp: &cachedApp, cachedAXApp: &cachedAXApp, launchIfNeeded: true) else {
            return JSONResult(ok: false, code: 11, error: "无法启动或连接 /Applications/Gemini.app")
        }
        guard let mw = ensureMainWindow(axApp, app: app) else {
            let locked = isScreenLocked()
            return JSONResult(ok: false, code: 11, error: locked ? kScreenLockedError : "Gemini.app 已运行但未能获取主窗口", screen_locked: locked)
        }
        dismissStaleDialogs(axApp)
        let beforeIds = Set(listSidebarConversations(mw).map { $0.id })
        let snapshot = captureDesktopSnapshot(app: app, axApp: axApp, mw: mw)
        var restoreOutcome: (restored: Bool, steps: [String], elapsedSec: Double)? = nil
        func ensureRestored() -> (restored: Bool, steps: [String], elapsedSec: Double) {
            if let existing = restoreOutcome { return existing }
            let r = restoreDesktopAfterFolderMenu(snapshot: snapshot, app: app, axApp: axApp)
            restoreOutcome = r
            return r
        }

        let mountBaseForNew = URL(fileURLWithPath: bestRoot).lastPathComponent
        let newTaskRes = startNewTask(axApp, mw, preserveMountName: mountBaseForNew)
        guard newTaskRes.ok else {
            let r = ensureRestored()
            return JSONResult(ok: false, code: 12, error: newTaskRes.error ?? "未能新建对话或切换到任务模式", prev_app: snapshot.prevAppName, desktop_restored: r.restored, gemini_prev_state: snapshot.geminiPrevState, restore_steps: r.steps, restore_sec: r.elapsedSec)
        }
        let conn = connectFolderViaMenu(axApp, targetDir: bestRoot, preferredMountDir: bestRoot)
        let r = ensureRestored()
        if !conn.ok {
            return JSONResult(ok: false, code: 13, error: conn.error ?? "挂载父目录失败", target_dir: absDir, prev_app: snapshot.prevAppName, desktop_restored: r.restored, gemini_prev_state: snapshot.geminiPrevState, restore_steps: r.steps, restore_sec: r.elapsedSec)
        }
        let hostTag = machineId.isEmpty ? "" : " [host=\(machineId)]"
        let initPrompt = "[gapp-pool]\(hostTag) 初始化后台复用会话槽位（mount=\(bestRoot)），请只回复 OK，不要修改任何文件。"
        let sent = inputAndSendPromptBackground(axApp, prompt: initPrompt)
        if !sent.ok {
            return JSONResult(ok: false, code: 14, error: sent.error ?? "初始化槽位发送失败", mount_dir: bestRoot, prev_app: snapshot.prevAppName, desktop_restored: r.restored, gemini_prev_state: snapshot.geminiPrevState, restore_steps: r.steps, restore_sec: r.elapsedSec)
        }
        var newConvId = ""
        _ = waitUntil(timeoutSec: 5.0, intervalMs: 120) {
            guard let w2 = getMainWindow(axApp) else { return false }
            let items = listSidebarConversations(w2)
            if let added = items.first(where: { !beforeIds.contains($0.id) }) {
                newConvId = added.id
                return true
            }
            return false
        }
        var slotIdleReady = false
        if !newConvId.isEmpty {
            let idleWaitSec: Double = {
                if let raw = ProcessInfo.processInfo.environment["GEMINI_APP_RUN_PREPARE_IDLE_WAIT_SEC"],
                   let val = Double(raw.trimmingCharacters(in: .whitespacesAndNewlines)),
                   val >= 0.0 {
                    return val
                }
                return 25.0
            }()
            if idleWaitSec > 0.0 {
                usleep(350_000)
                slotIdleReady = waitUntil(timeoutSec: idleWaitSec, intervalMs: 250) {
                    guard let w3 = getMainWindow(axApp) else { return false }
                    guard let item = findSidebarConversationById(w3, convId: newConvId, bypassCache: true) else { return false }
                    if isSidebarItemBusyOrNeedsAttention(item.desc) { return false }
                    let sel = isElementOrRowSelected(item.element)
                    let isSelected = sel.btnSelected || sel.btnValueSelected || sel.parentRowSelected
                    if isSelected && scanContentControls(w3).stopButton != nil {
                        return false
                    }
                    return true
                }
            }
        }
        return JSONResult(
            ok: true,
            code: 0,
            message: slotIdleReady ? "已预建挂载 \(bestRoot) 的空闲复用会话槽位" : "已预建挂载 \(bestRoot) 的复用会话槽位（仍在等待初始化回复结束）",
            folder_mode: conn.mode,
            mount_dir: bestRoot,
            target_dir: absDir,
            foreground_sec: 0.0,
            prev_app: snapshot.prevAppName,
            conv_id: newConvId,
            dispatch_mode: "prepare_pool",
            desktop_restored: r.restored,
            gemini_prev_state: snapshot.geminiPrevState,
            restore_steps: r.steps,
            restore_sec: r.elapsedSec,
            slot_idle_ready: slotIdleReady,
            machine_id: machineId.isEmpty ? nil : machineId
        )
    }

    if cmd == "dismiss-backup-prompt" {
        guard let (_, axApp) = resolveGeminiApp(cachedApp: &cachedApp, cachedAXApp: &cachedAXApp, launchIfNeeded: false) else {
            return JSONResult(
                ok: true,
                code: 0,
                message: "Gemini.app 未运行，无需处理备份上限提示",
                gemini_running: false,
                backup_skipped: false
            )
        }
        guard getMainWindow(axApp) != nil else {
            return JSONResult(
                ok: true,
                code: 0,
                message: "Gemini 主窗口未打开，无需处理备份上限提示",
                gemini_running: true,
                backup_skipped: false
            )
        }
        let skipped = dismissBackupLimitCardIfPresent(axApp, waitTimeoutSec: 0.0)
        return JSONResult(
            ok: true,
            code: 0,
            message: skipped ? "已后台点击备份上限提示卡片的「继续」按钮" : "未发现备份上限提示卡片",
            gemini_running: true,
            backup_skipped: skipped
        )
    }

    if cmd == "dispatch" {
        var targetDir = ""
        var mountDir: String? = nil
        var prompt = ""
        var modelSpec = ""
        var machineIdArg = ""
        var strictModel = false
        var allowFolderMenu = false
        var skipPostWait = false
        var preferredConvIds: [String] = []
        var excludedConvIds: Set<String> = []
        var i = 1
        while i < args.count {
            if args[i] == "--dir", i + 1 < args.count {
                targetDir = args[i + 1]
                i += 2
            } else if args[i] == "--mount-dir", i + 1 < args.count {
                mountDir = args[i + 1]
                i += 2
            } else if args[i] == "--prompt", i + 1 < args.count {
                prompt = args[i + 1]
                i += 2
            } else if args[i] == "--model", i + 1 < args.count {
                modelSpec = args[i + 1].trimmingCharacters(in: .whitespacesAndNewlines)
                i += 2
            } else if args[i] == "--machine-id", i + 1 < args.count {
                machineIdArg = args[i + 1]
                i += 2
            } else if args[i] == "--strict-model" {
                strictModel = true
                i += 1
            } else if args[i] == "--preferred-conv", i + 1 < args.count {
                preferredConvIds.append(normalizeConvId(args[i + 1]))
                i += 2
            } else if args[i] == "--exclude-conv", i + 1 < args.count {
                excludedConvIds.insert(normalizeConvId(args[i + 1]))
                i += 2
            } else if args[i] == "--allow-folder-menu" {
                allowFolderMenu = true
                i += 1
            } else if args[i] == "--skip-post-wait" {
                skipPostWait = true
                i += 1
            } else if args[i] == "--allow-open-panel" {
                // 兼容旧 CLI 参数：不再走前台 open-panel
                i += 1
            } else {
                i += 1
            }
        }
        if targetDir.isEmpty || prompt.isEmpty {
            return JSONResult(ok: false, code: 2, error: "dispatch 需要 --dir 与 --prompt 参数")
        }
        var isDir: ObjCBool = false
        let absDir = canonicalPath(targetDir)
        guard FileManager.default.fileExists(atPath: absDir, isDirectory: &isDir), isDir.boolValue else {
            return JSONResult(ok: false, code: 2, error: "目标项目文件夹不存在：\(absDir)")
        }

        let connected = readAuthorizedConnectedFolders()
        let resolvedMount: String
        if let md = mountDir, !md.isEmpty {
            resolvedMount = canonicalPath(md)
        } else if let best = findBestConnectedRoot(targetCanonical: absDir, roots: connected) {
            resolvedMount = best
        } else {
            return JSONResult(
                ok: false,
                code: 13,
                error: "目标目录 \(absDir) 不在任何已连接父目录内。请先运行 `geminidock connect-folder --dir <父目录>`（或直接从 Finder 拖入 Gemini 窗口 / 在 ⌘, 搜索「关联的文件夹」）授权后，再执行 `gemini-app-run prepare-pool --dir <父目录>`。",
                folder_mode: "unconnected",
                target_dir: absDir,
                foreground_sec: 0.0
            )
        }

        let prevName = NSWorkspace.shared.frontmostApplication?.localizedName ?? ""
        guard let (app, axApp) = resolveGeminiApp(cachedApp: &cachedApp, cachedAXApp: &cachedAXApp, launchIfNeeded: true) else {
            return JSONResult(ok: false, code: 11, error: "无法启动或连接 /Applications/Gemini.app")
        }
        guard let mw = ensureMainWindow(axApp, app: app) else {
            let locked = isScreenLocked()
            return JSONResult(ok: false, code: 11, error: locked ? kScreenLockedError : "Gemini.app 已运行但未能获取主窗口", screen_locked: locked)
        }

        dismissStaleDialogs(axApp)

        var selectedConvId: String? = nil
        var dispatchMode = "reuse"
        var folderMode = (resolvedMount == absDir) ? "exact" : "parent"

        // 默认走纯零弹窗复用已挂载目录的空闲会话，不触发 ConnectedFolderNSMenu
        let machineId = resolveMachineId(machineIdArg)
        let reuse = selectReusableMountedConversation(
            axApp,
            mountCanonical: resolvedMount,
            preferredConvIds: preferredConvIds,
            excludedConvIds: excludedConvIds,
            myMachineId: machineId,
            cache: cache
        )
        if reuse.ok, let cid = reuse.convId {
            selectedConvId = cid
            dispatchMode = "reuse"
        } else if allowFolderMenu {
            // 仅在显式允许 --allow-folder-menu 时才走新建对话 + 文件夹菜单建槽；建槽前先拍桌面快照，菜单收尾后立刻恢复桌面（目标打断 < 1s）
            let beforeIds = Set(listSidebarConversations(mw).map { $0.id })
            let snapshot = captureDesktopSnapshot(app: app, axApp: axApp, mw: mw)
            var restoreOutcome: (restored: Bool, steps: [String], elapsedSec: Double)? = nil
            func ensureRestored() -> (restored: Bool, steps: [String], elapsedSec: Double) {
                if let existing = restoreOutcome { return existing }
                let r = restoreDesktopAfterFolderMenu(snapshot: snapshot, app: app, axApp: axApp)
                restoreOutcome = r
                return r
            }
            let mountBaseForNew = URL(fileURLWithPath: resolvedMount).lastPathComponent
            let newTaskRes = startNewTask(axApp, mw, preserveMountName: mountBaseForNew)
            guard newTaskRes.ok else {
                let r = ensureRestored()
                return JSONResult(
                    ok: false,
                    code: 12,
                    error: newTaskRes.error ?? "未能新建对话或切换到 Gemini 任务模式",
                    prev_app: snapshot.prevAppName,
                    desktop_restored: r.restored,
                    gemini_prev_state: snapshot.geminiPrevState,
                    restore_steps: r.steps,
                    restore_sec: r.elapsedSec
                )
            }
            let conn = connectFolderViaMenu(axApp, targetDir: absDir, preferredMountDir: resolvedMount)
            // 文件夹菜单选完即刻恢复桌面，再在后台写入提示词并发送，把窗口/焦点打断压到最低
            let r = ensureRestored()
            if !conn.ok {
                return JSONResult(
                    ok: false,
                    code: 13,
                    error: conn.error ?? "连接项目文件夹失败",
                    folder_mode: conn.mode,
                    mount_dir: conn.mountDir,
                    target_dir: absDir,
                    foreground_sec: 0.0,
                    prev_app: snapshot.prevAppName,
                    desktop_restored: r.restored,
                    gemini_prev_state: snapshot.geminiPrevState,
                    restore_steps: r.steps,
                    restore_sec: r.elapsedSec
                )
            }
            folderMode = conn.mode
            dispatchMode = "new_menu"
            var mTier: String? = nil
            var mName: String? = nil
            var mSwitched: Bool? = nil
            var mWarn: String? = nil
            var mAvail: [String]? = nil
            if !modelSpec.isEmpty {
                let sw = switchModelBackground(axApp, targetSpec: modelSpec, allowFallback: !strictModel, cache: cache)
                mTier = sw.currentRaw.isEmpty ? nil : sw.currentRaw
                mName = sw.currentName.isEmpty ? nil : sw.currentName
                mSwitched = sw.switched
                mWarn = sw.warning
                mAvail = sw.available.isEmpty ? nil : sw.available
                if !sw.ok && strictModel {
                    return JSONResult(
                        ok: false,
                        code: 14,
                        error: sw.warning ?? "模型切换失败",
                        folder_mode: folderMode,
                        mount_dir: conn.mountDir,
                        target_dir: absDir,
                        prev_app: snapshot.prevAppName,
                        dispatch_mode: dispatchMode,
                        model_tier: mTier,
                        model_name: mName,
                        model_requested: modelSpec,
                        model_switched: false,
                        model_warning: mWarn,
                        available_models: mAvail
                    )
                }
            }
            let sent = inputAndSendPromptBackground(axApp, prompt: prompt, skipPostWait: skipPostWait)
            if !sent.ok {
                return JSONResult(
                    ok: false,
                    code: 14,
                    error: sent.error ?? "发送任务失败",
                    folder_mode: folderMode,
                    mount_dir: conn.mountDir,
                    target_dir: absDir,
                    foreground_sec: 0.0,
                    prev_app: snapshot.prevAppName,
                    backup_skipped: sent.backupSkipped,
                    dispatch_mode: dispatchMode,
                    desktop_restored: r.restored,
                    gemini_prev_state: snapshot.geminiPrevState,
                    restore_steps: r.steps,
                    restore_sec: r.elapsedSec,
                    model_tier: mTier,
                    model_name: mName,
                    model_requested: modelSpec.isEmpty ? nil : modelSpec,
                    model_switched: mSwitched,
                    model_warning: mWarn,
                    available_models: mAvail
                )
            }
            var newCid = ""
            _ = waitUntil(timeoutSec: 3.0, intervalMs: 120) {
                guard let w2 = getMainWindow(axApp) else { return false }
                if let added = listSidebarConversations(w2).first(where: { !beforeIds.contains($0.id) }) {
                    newCid = added.id
                    return true
                }
                return false
            }
            let title = getMainWindow(axApp).map { axString($0, kAXTitleAttribute) } ?? ""
            return JSONResult(
                ok: true,
                code: 0,
                message: "任务已通过显式菜单建槽派发到 Gemini.app",
                folder_mode: folderMode,
                mount_dir: conn.mountDir,
                target_dir: absDir,
                foreground_sec: 0.0,
                prev_app: snapshot.prevAppName,
                window_title: title,
                backup_skipped: sent.backupSkipped,
                conv_id: newCid.isEmpty ? nil : newCid,
                dispatch_mode: dispatchMode,
                desktop_restored: r.restored,
                gemini_prev_state: snapshot.geminiPrevState,
                restore_steps: r.steps,
                restore_sec: r.elapsedSec,
                model_tier: mTier,
                model_name: mName,
                model_requested: modelSpec.isEmpty ? nil : modelSpec,
                model_switched: mSwitched,
                model_warning: mWarn,
                available_models: mAvail
            )
        } else {
            let allBusy = !preferredConvIds.isEmpty && reuse.preferredBusyCount > 0
            return JSONResult(
                ok: false,
                code: 13,
                error: reuse.error ?? "未找到可复用的空闲已挂载会话",
                folder_mode: folderMode,
                mount_dir: resolvedMount,
                target_dir: absDir,
                foreground_sec: 0.0,
                prev_app: prevName,
                dispatch_mode: "reuse_failed",
                pool_all_busy: allBusy,
                invalid_convs: reuse.invalidRegisteredConvIds.isEmpty ? nil : reuse.invalidRegisteredConvIds
            )
        }

        var reuseModelTier: String? = nil
        var reuseModelName: String? = nil
        var reuseModelSwitched: Bool? = nil
        var reuseModelWarn: String? = nil
        var reuseAvailModels: [String]? = nil
        if !modelSpec.isEmpty {
            let sw = switchModelBackground(axApp, targetSpec: modelSpec, allowFallback: !strictModel, cache: cache)
            reuseModelTier = sw.currentRaw.isEmpty ? nil : sw.currentRaw
            reuseModelName = sw.currentName.isEmpty ? nil : sw.currentName
            reuseModelSwitched = sw.switched
            reuseModelWarn = sw.warning
            reuseAvailModels = sw.available.isEmpty ? nil : sw.available
            if !sw.ok && strictModel {
                return JSONResult(
                    ok: false,
                    code: 14,
                    error: sw.warning ?? "模型切换失败",
                    folder_mode: folderMode,
                    mount_dir: resolvedMount,
                    target_dir: absDir,
                    prev_app: prevName,
                    conv_id: selectedConvId,
                    dispatch_mode: dispatchMode,
                    model_tier: reuseModelTier,
                    model_name: reuseModelName,
                    model_requested: modelSpec,
                    model_switched: false,
                    model_warning: reuseModelWarn,
                    available_models: reuseAvailModels
                )
            }
        } else {
            let curM = readCurrentModel(axApp, cache: cache, forceFresh: true)
            if curM.readable {
                reuseModelTier = curM.rawLabel
                reuseModelName = curM.cleanName
            }
        }

        let sent = inputAndSendPromptBackground(axApp, prompt: prompt, skipPostWait: skipPostWait)
        if !sent.ok {
            return JSONResult(
                ok: false,
                code: 14,
                error: sent.error ?? "发送任务失败",
                folder_mode: folderMode,
                mount_dir: resolvedMount,
                target_dir: absDir,
                foreground_sec: 0.0,
                prev_app: prevName,
                backup_skipped: sent.backupSkipped,
                conv_id: selectedConvId,
                dispatch_mode: dispatchMode,
                model_tier: reuseModelTier,
                model_name: reuseModelName,
                model_requested: modelSpec.isEmpty ? nil : modelSpec,
                model_switched: reuseModelSwitched,
                model_warning: reuseModelWarn,
                available_models: reuseAvailModels
            )
        }

        let title = getMainWindow(axApp).map { axString($0, kAXTitleAttribute) } ?? ""
        return JSONResult(
            ok: true,
            code: 0,
            message: sent.backupSkipped ? "任务已零弹窗复用会话后台派发（已自动跳过备份上限提示）" : "任务已零弹窗复用会话后台派发",
            folder_mode: folderMode,
            mount_dir: resolvedMount,
            target_dir: absDir,
            foreground_sec: 0.0,
            prev_app: prevName,
            window_title: title,
            backup_skipped: sent.backupSkipped,
            conv_id: selectedConvId,
            dispatch_mode: dispatchMode,
            model_tier: reuseModelTier,
            model_name: reuseModelName,
            model_requested: modelSpec.isEmpty ? nil : modelSpec,
            model_switched: reuseModelSwitched,
            model_warning: reuseModelWarn,
            available_models: reuseAvailModels
        )
    }

    // 匹配工具运行确认的完整标题，避免把「允许」通用按钮当作工具授权。
    func toolConfirmationName(_ text: String) -> String? {
        let title = text.trimmingCharacters(in: .whitespacesAndNewlines)
        if title.isEmpty { return nil }
        let nsRange = NSRange(title.startIndex..., in: title)
        for regex in kToolConfirmationRegexes {
            guard let match = regex.firstMatch(in: title, range: nsRange),
                  let range = Range(match.range(at: 1), in: title) else { continue }
            return String(title[range])
        }
        return nil
    }

    func isAllowConfirmationButtonLabel(_ text: String) -> Bool {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        for prefix in ["允许", "Allow"] {
            if trimmed == prefix { return true }
            if trimmed.hasPrefix(prefix) {
                let rest = trimmed.dropFirst(prefix.count)
                if rest.hasPrefix("，") || rest.hasPrefix(",") {
                    return true
                }
            }
        }
        return false
    }

    func isAllowConfirmationButton(id: String, title: String, desc: String) -> Bool {
        if id == "tab_stop_允许" || id == "tab_stop_Allow" {
            return true
        }
        return isAllowConfirmationButtonLabel(title) || isAllowConfirmationButtonLabel(desc)
    }

    func allowToolConfirmation(_ window: AXUIElement, snapshot: ContentControlsSnapshot? = nil) -> String? {
        // 依据: 仅逆序扫描最新 16 组与浅层浮层，避免全正文遍历与正则重复编译
        let snap = snapshot ?? scanContentControls(window)
        var matchedTitles: [(el: AXUIElement, name: String)] = []
        var budget = 220

        func scanTitles(_ el: AXUIElement, depth: Int, maxDepth: Int) {
            if budget <= 0 || depth > maxDepth { return }
            budget -= 1
            let attrs = axMultiAttr(el, [kAXRoleAttribute, kAXTitleAttribute, kAXValueAttribute, kAXDescriptionAttribute])
            let role = axDictStr(attrs, kAXRoleAttribute)
            if depth > 0 && role == "AXOutline" { return }
            if role == "AXStaticText" || role == "AXHeading" {
                for key in [kAXTitleAttribute, kAXValueAttribute, kAXDescriptionAttribute] {
                    if let n = toolConfirmationName(axDictStr(attrs, key)) {
                        matchedTitles.append((el, n))
                        break
                    }
                }
                return
            }
            if depth >= maxDepth || kAXLeafRoles.contains(role) { return }
            for c in axChildren(el).reversed() {
                scanTitles(c, depth: depth + 1, maxDepth: maxDepth)
                if matchedTitles.count > 1 || budget <= 0 { return }
            }
        }

        if let sheet = findMainWindowSheet(window) {
            scanTitles(sheet, depth: 0, maxDepth: 5)
        }
        if matchedTitles.isEmpty, let sa = snap.transcriptScrollArea {
            for g in transcriptTailGroups(from: sa, limit: kTranscriptTailGroupLimit).reversed() {
                scanTitles(g, depth: 0, maxDepth: 8)
                if matchedTitles.count > 1 || budget <= 0 { break }
            }
        } else if matchedTitles.isEmpty, let content = findContentContainer(window) {
            for c in axChildren(content).reversed() {
                scanTitles(c, depth: 0, maxDepth: 5)
                if matchedTitles.count > 1 || budget <= 0 { break }
            }
        }

        guard matchedTitles.count == 1 else { return nil }
        let (title, name) = matchedTitles[0]
        var container = axParent(title)
        // 依据: 标题、内容与操作区通常同卡或隔一层布局组；再向外可能碰到无关确认。
        let cardParentLimit = 3
        for _ in 0..<cardParentLimit {
            guard let card = container, !CFEqual(card, window) else { return nil }
            let role = axString(card, kAXRoleAttribute)
            if role != "AXGroup" && role != "AXSheet" { return nil }
            var buttons: [AXUIElement] = []
            axFindAll(card, maxDepth: cardParentLimit, pred: { el in
                let bAttrs = axMultiAttr(el, [kAXRoleAttribute, kAXEnabledAttribute, kAXIdentifierAttribute, kAXTitleAttribute, kAXDescriptionAttribute])
                guard axDictStr(bAttrs, kAXRoleAttribute) == "AXButton",
                      axDictBool(bAttrs, kAXEnabledAttribute) == true else { return false }
                return isAllowConfirmationButton(
                    id: axDictStr(bAttrs, kAXIdentifierAttribute),
                    title: axDictStr(bAttrs, kAXTitleAttribute),
                    desc: axDictStr(bAttrs, kAXDescriptionAttribute)
                )
            }, out: &buttons)
            guard buttons.count <= 1 else { return nil }
            if let button = buttons.first {
                return axPress(button) == .success ? name : nil
            }
            container = axParent(card)
        }
        return nil
    }



    if cmd == "conv-status" {
        var convId = ""
        var allowTool = false
        var i = 1
        while i < args.count {
            if args[i] == "--conv-id", i + 1 < args.count {
                convId = normalizeConvId(args[i + 1])
                i += 2
            } else if args[i] == "--allow-tool-confirmation" {
                allowTool = true
                i += 1
            } else {
                i += 1
            }
        }
        if convId.isEmpty {
            return JSONResult(ok: false, code: 2, error: "conv-status 需要 --conv-id 参数")
        }
        guard let (_, axApp) = resolveGeminiApp(cachedApp: &cachedApp, cachedAXApp: &cachedAXApp, launchIfNeeded: false) else {
            return JSONResult(
                ok: true,
                code: 0,
                message: "Gemini.app 未运行",
                gemini_running: false,
                conv_id: convId,
                conv_found: false,
                in_progress: false,
                needs_attention: false
            )
        }
        let tSidebar0 = CFAbsoluteTimeGetCurrent()
        guard ensureSidebarVisible(axApp), getMainWindow(axApp) != nil else {
            return JSONResult(ok: true, code: 0, message: "未能读取 Gemini 主窗口或侧边栏", gemini_running: true, conv_id: convId, conv_found: false, in_progress: false, needs_attention: false)
        }
        let ensureSidebarMs = round((CFAbsoluteTimeGetCurrent() - tSidebar0) * 10000.0) / 10.0
        let tFind0 = CFAbsoluteTimeGetCurrent()
        let search = findSidebarConversationWithScroll(axApp, convId: convId)
        let findConvMs = round((CFAbsoluteTimeGetCurrent() - tFind0) * 10000.0) / 10.0
        guard let item = search.item else {
            let tRestore0 = CFAbsoluteTimeGetCurrent()
            let scrollAfter = restoreSidebarScrollPosition(axApp, scrollBefore: search.scrollBefore, didScroll: search.scrolled)
            let restoreMs = round((CFAbsoluteTimeGetCurrent() - tRestore0) * 10000.0) / 10.0
            return JSONResult(
                ok: true,
                code: 0,
                message: "侧边栏未找到该会话",
                gemini_running: true,
                conv_id: convId,
                conv_found: false,
                in_progress: false,
                needs_attention: false,
                sidebar_scrolled: search.scrolled,
                sidebar_scroll_before: search.scrollBefore,
                sidebar_scroll_after: scrollAfter,
                step_timings_ms: [
                    "ensure_sidebar_ms": ensureSidebarMs,
                    "find_conv_ms": findConvMs,
                    "restore_scroll_ms": restoreMs,
                ]
            )
        }
        let needsAttention = isSidebarItemNeedsAttention(item.desc)
        let sidebarBusy = isSidebarItemBusy(item.desc)
        let sel = isElementOrRowSelected(item.element)
        let isSelected = sel.btnSelected || sel.btnValueSelected || sel.parentRowSelected
        var toolAllowed: String?
        if needsAttention && allowTool {
            if !isSelected {
                _ = pressSidebarConversationWithRetry(axApp, convId: convId, initialItem: item)
            }
            let selected = waitUntil(timeoutSec: kConvSwitchTimeoutSec) {
                guard let window = getMainWindow(axApp),
                      let current = findSidebarConversationById(window, convId: convId) else { return false }
                let state = isElementOrRowSelected(current.element)
                return state.btnSelected || state.btnValueSelected || state.parentRowSelected
            }
            if selected, let window = getMainWindow(axApp) {
                toolAllowed = allowToolConfirmation(window)
            }
        }
        let tStop0 = CFAbsoluteTimeGetCurrent()
        let hasStop = (isSelected && getMainWindow(axApp).map { scanContentControls($0).stopButton != nil } ?? false)
        let stopCheckMs = round((CFAbsoluteTimeGetCurrent() - tStop0) * 10000.0) / 10.0
        let inProgress = sidebarBusy || hasStop
        let tRestore0 = CFAbsoluteTimeGetCurrent()
        let scrollAfter = restoreSidebarScrollPosition(axApp, scrollBefore: search.scrollBefore, didScroll: search.scrolled)
        let restoreMs = round((CFAbsoluteTimeGetCurrent() - tRestore0) * 10000.0) / 10.0
        return JSONResult(
            ok: true,
            code: 0,
            message: needsAttention ? "会话需要注意(等待确认)" : (inProgress ? "会话进行中" : "会话已停止"),
            gemini_running: true,
            conv_id: convId,
            conv_found: true,
            in_progress: inProgress,
            needs_attention: needsAttention,
            sidebar_busy: sidebarBusy,
            has_stop_button: hasStop,
            sidebar_desc: item.desc,
            sidebar_scrolled: search.scrolled,
            sidebar_scroll_before: search.scrollBefore,
            sidebar_scroll_after: scrollAfter,
            tool_allowed: toolAllowed,
            step_timings_ms: [
                "ensure_sidebar_ms": ensureSidebarMs,
                "find_conv_ms": findConvMs,
                "stop_button_ms": stopCheckMs,
                "restore_scroll_ms": restoreMs,
            ]
        )
    }

    if cmd == "continue-conv" {
        var convId = ""
        var mountDir = ""
        var prompt = ""
        var modelSpec = ""
        var machineIdArg = ""
        var strictModel = false
        var skipPostWait = false
        var i = 1
        while i < args.count {
            if args[i] == "--conv-id", i + 1 < args.count {
                convId = normalizeConvId(args[i + 1])
                i += 2
            } else if args[i] == "--mount-dir", i + 1 < args.count {
                mountDir = args[i + 1]
                i += 2
            } else if args[i] == "--prompt", i + 1 < args.count {
                prompt = args[i + 1]
                i += 2
            } else if args[i] == "--model", i + 1 < args.count {
                modelSpec = args[i + 1].trimmingCharacters(in: .whitespacesAndNewlines)
                i += 2
            } else if args[i] == "--machine-id", i + 1 < args.count {
                machineIdArg = args[i + 1]
                i += 2
            } else if args[i] == "--strict-model" {
                strictModel = true
                i += 1
            } else if args[i] == "--skip-post-wait" {
                skipPostWait = true
                i += 1
            } else {
                i += 1
            }
        }
        if convId.isEmpty || mountDir.isEmpty || prompt.isEmpty {
            return JSONResult(ok: false, code: 2, error: "continue-conv 需要 --conv-id、--mount-dir 与 --prompt 参数")
        }
        let mountCanonical = canonicalPath(mountDir)
        guard let (_, axApp) = resolveGeminiApp(cachedApp: &cachedApp, cachedAXApp: &cachedAXApp, launchIfNeeded: false) else {
            return JSONResult(ok: false, code: 11, error: "Gemini.app 未运行，无法续跑", conv_id: convId, continued: false)
        }
        guard ensureSidebarVisible(axApp), getMainWindow(axApp) != nil else {
            let locked = isScreenLocked()
            return JSONResult(ok: false, code: 11, error: locked ? kScreenLockedError : "未能读取 Gemini 主窗口或侧边栏，无法续跑", conv_id: convId, continued: false, screen_locked: locked)
        }
        dismissStaleDialogs(axApp)

        let search = findSidebarConversationWithScroll(axApp, convId: convId)
        func finishContinue(_ res: JSONResult) -> JSONResult {
            var out = res
            let scrollAfter = restoreSidebarScrollPosition(axApp, scrollBefore: search.scrollBefore, didScroll: search.scrolled)
            out.sidebar_scrolled = search.scrolled
            out.sidebar_scroll_before = search.scrollBefore
            out.sidebar_scroll_after = scrollAfter
            return out
        }

        guard let foundItem = search.item else {
            return finishContinue(JSONResult(
                ok: false,
                code: 13,
                error: "防串话护栏拦截：侧边栏未找到本件租用的会话 \(convId)",
                mount_dir: mountCanonical,
                conv_id: convId,
                conv_found: false,
                continued: false
            ))
        }
        let btnNow = foundItem.element

        let machineId = resolveMachineId(machineIdArg)
        let descNow = axString(btnNow, kAXDescriptionAttribute)
        if !machineId.isEmpty && isForeignMachineSidebarDesc(descNow, myMachineId: machineId) {
            return finishContinue(JSONResult(
                ok: false,
                code: 13,
                error: "防串话护栏拦截：会话 \(convId) 属于其他设备（\(descNow)），拒绝发送续跑提示",
                mount_dir: mountCanonical,
                conv_id: convId,
                conv_found: true,
                in_progress: false,
                continued: false,
                machine_id: machineId,
                foreign_device: true
            ))
        }
        if isSidebarItemNeedsAttention(descNow) {
            return finishContinue(JSONResult(
                ok: true,
                code: 0,
                message: "侧边栏显示会话需要注意(等待确认)，跳过续跑",
                mount_dir: mountCanonical,
                conv_id: convId,
                conv_found: true,
                in_progress: false,
                needs_attention: true,
                sidebar_busy: false,
                sidebar_desc: descNow,
                continued: false
            ))
        }
        if isSidebarItemBusy(descNow) {
            return finishContinue(JSONResult(
                ok: true,
                code: 0,
                message: "侧边栏显示会话仍在进行中，跳过续跑",
                mount_dir: mountCanonical,
                conv_id: convId,
                conv_found: true,
                in_progress: true,
                needs_attention: false,
                sidebar_busy: true,
                sidebar_desc: descNow,
                continued: false
            ))
        }

        let allConnected = readAuthorizedConnectedFolders()
        var pressFallbackSelected = false
        let selInit = isElementOrRowSelected(btnNow)
        let alreadySelectedInit = selInit.btnSelected || selInit.btnValueSelected || selInit.parentRowSelected
        if alreadySelectedInit {
            pressFallbackSelected = true
        } else {
            let pressRes = pressSidebarConversationWithRetry(axApp, convId: convId, initialItem: foundItem)
            let activeBtn = pressRes.item?.element ?? btnNow
            if pressRes.err != .success {
                let alreadySelected: Bool
                if let wNow = getMainWindow(axApp) {
                    alreadySelected = isSidebarConversationAlreadySelected(
                        activeBtn,
                        convId: convId,
                        window: wNow,
                        mountCanonical: mountCanonical,
                        allConnected: allConnected
                    )
                } else {
                    alreadySelected = false
                }
                if alreadySelected {
                    pressFallbackSelected = true
                } else {
                    return finishContinue(JSONResult(
                        ok: false,
                        code: 14,
                        error: "后台切换到会话 \(convId) 失败（AXError \(pressRes.err.rawValue)）",
                        mount_dir: mountCanonical,
                        conv_id: convId,
                        conv_found: true,
                        continued: false,
                        press_fallback_selected: false
                    ))
                }
            }

            let settled = waitUntil(timeoutSec: kConvSwitchTimeoutSec, intervalMs: 40) {
                guard let w2 = getMainWindow(axApp),
                      findComposerTextArea(w2) != nil else { return false }
                if pressFallbackSelected { return true }
                if let curBtn = findSidebarConversationById(w2, convId: convId, bypassCache: true) {
                    let st = isElementOrRowSelected(curBtn.element)
                    return st.btnSelected || st.btnValueSelected || st.parentRowSelected
                }
                return false
            }
            guard settled else {
                return finishContinue(JSONResult(
                    ok: false,
                    code: 14,
                    error: "切换到会话 \(convId) 后等待输入框就绪超时",
                    mount_dir: mountCanonical,
                    conv_id: convId,
                    conv_found: true,
                    continued: false,
                    press_fallback_selected: pressFallbackSelected
                ))
            }
            usleep(80_000) // 依据: 等待右侧正文与目录芯片完成渲染; 实测: 80ms 稳定
        }

        guard let wCheck = getMainWindow(axApp) else {
            return finishContinue(JSONResult(ok: false, code: 11, error: "切换会话后主窗口句柄失效", conv_id: convId, continued: false))
        }
        let snapCheck = scanContentControls(wCheck)

        // 切入本件会话后二次核对正文 stop_button，防止侧边栏文案滞后导致向仍在跑的会话发续跑
        if snapCheck.stopButton != nil {
            return finishContinue(JSONResult(
                ok: true,
                code: 0,
                message: "正文检测到 stop_button，会话仍在进行中，跳过续跑",
                mount_dir: mountCanonical,
                conv_id: convId,
                conv_found: true,
                in_progress: true,
                sidebar_busy: false,
                has_stop_button: true,
                sidebar_desc: descNow,
                continued: false,
                press_fallback_selected: pressFallbackSelected
            ))
        }

        if let bBtn = findBackupLimitContinueButton(wCheck, snapshot: snapCheck) {
            let skipped = dismissBackupLimitCardIfPresent(axApp, waitTimeoutSec: 0.0, prefoundButton: bBtn)
            if skipped {
                cache.clearBackupNegativeCache(key: convId)
                return finishContinue(JSONResult(
                    ok: true,
                    code: 0,
                    message: "切入本件会话发现备份上限提示并已后台点击继续，暂不消耗续跑次数",
                    mount_dir: mountCanonical,
                    backup_skipped: true,
                    conv_id: convId,
                    conv_found: true,
                    in_progress: true,
                    sidebar_busy: false,
                    has_stop_button: false,
                    sidebar_desc: descNow,
                    continued: false,
                    press_fallback_selected: pressFallbackSelected
                ))
            }
        }

        // 防串话护栏：核对目录芯片与正文均含本件 mount_dir 完整路径（命中 serve 缓存则跳过全文扫描）
        let mountBaseContinue = URL(fileURLWithPath: mountCanonical).lastPathComponent
        let slotCached = cache.isSlotVerified(convId: convId, mountCanonical: mountCanonical, machineId: machineId) &&
            hasExactFolderChip(wCheck, expectedName: mountBaseContinue, snapshot: snapCheck)
        if !slotCached {
            if !conversationMatchesMountDirAndPath(wCheck, mountCanonical: mountCanonical, allConnected: allConnected, myMachineId: machineId, snapshot: snapCheck) {
                return finishContinue(JSONResult(
                    ok: false,
                    code: 13,
                    error: "防串话护栏拦截：会话 \(convId) 正文未包含本件挂载路径 \(mountCanonical) 或目录标签不匹配，拒绝发送续跑提示",
                    mount_dir: mountCanonical,
                    conv_id: convId,
                    conv_found: true,
                    in_progress: false,
                    continued: false,
                    press_fallback_selected: pressFallbackSelected
                ))
            }
            cache.markSlotVerified(convId: convId, mountCanonical: mountCanonical, machineId: machineId)
        }

        if !isConversationIdleAndReady(wCheck, snapshot: snapCheck) {
            return finishContinue(JSONResult(
                ok: false,
                code: 14,
                error: "会话 \(convId) 当前输入框不可用，无法发送续跑提示",
                mount_dir: mountCanonical,
                conv_id: convId,
                conv_found: true,
                in_progress: false,
                continued: false,
                press_fallback_selected: pressFallbackSelected
            ))
        }

        var contModelTier: String? = nil
        var contModelName: String? = nil
        var contModelSwitched: Bool? = nil
        var contModelWarn: String? = nil
        var contAvailModels: [String]? = nil
        if !modelSpec.isEmpty {
            let sw = switchModelBackground(axApp, targetSpec: modelSpec, allowFallback: !strictModel, cache: cache)
            contModelTier = sw.currentRaw.isEmpty ? nil : sw.currentRaw
            contModelName = sw.currentName.isEmpty ? nil : sw.currentName
            contModelSwitched = sw.switched
            contModelWarn = sw.warning
            contAvailModels = sw.available.isEmpty ? nil : sw.available
            if !sw.ok && strictModel {
                return finishContinue(JSONResult(
                    ok: false,
                    code: 14,
                    error: sw.warning ?? "模型切换失败",
                    mount_dir: mountCanonical,
                    conv_id: convId,
                    conv_found: true,
                    in_progress: false,
                    continued: false,
                    press_fallback_selected: pressFallbackSelected,
                    model_tier: contModelTier,
                    model_name: contModelName,
                    model_requested: modelSpec,
                    model_switched: false,
                    model_warning: contModelWarn,
                    available_models: contAvailModels
                ))
            }
        } else {
            let curM = readCurrentModel(axApp, cache: cache, forceFresh: true)
            if curM.readable {
                contModelTier = curM.rawLabel
                contModelName = curM.cleanName
            }
        }

        let sent = inputAndSendPromptBackground(axApp, prompt: prompt, skipPostWait: skipPostWait)
        if !sent.ok {
            return finishContinue(JSONResult(
                ok: false,
                code: 14,
                error: sent.error ?? "在原会话发送续跑提示失败",
                mount_dir: mountCanonical,
                backup_skipped: sent.backupSkipped,
                conv_id: convId,
                conv_found: true,
                in_progress: false,
                continued: false,
                press_fallback_selected: pressFallbackSelected,
                model_tier: contModelTier,
                model_name: contModelName,
                model_requested: modelSpec.isEmpty ? nil : modelSpec,
                model_switched: contModelSwitched,
                model_warning: contModelWarn,
                available_models: contAvailModels
            ))
        }

        return finishContinue(JSONResult(
            ok: true,
            code: 0,
            message: pressFallbackSelected ? "会话已处于选中态，已在原会话发送续跑提示" : "已在原会话发送续跑提示",
            mount_dir: mountCanonical,
            backup_skipped: sent.backupSkipped,
            conv_id: convId,
            conv_found: true,
            in_progress: false,
            sidebar_busy: false,
            has_stop_button: false,
            sidebar_desc: descNow,
            continued: true,
            press_fallback_selected: pressFallbackSelected,
            model_tier: contModelTier,
            model_name: contModelName,
            model_requested: modelSpec.isEmpty ? nil : modelSpec,
            model_switched: contModelSwitched,
            model_warning: contModelWarn,
            available_models: contAvailModels
        ))
    }

    if cmd == "stop-conv" || cmd == "click-stop" {
        var convId = ""
        // 依据: 点击停止按钮后等待 Gemini.app 收起 stop_button 的默认上限 10 秒，兼顾响应速度与慢停场景。
        var waitSec: Double = 10.0
        var i = 1
        while i < args.count {
            if args[i] == "--conv-id", i + 1 < args.count {
                convId = normalizeConvId(args[i + 1])
                i += 2
            } else if args[i] == "--wait-sec", i + 1 < args.count {
                if let v = Double(args[i + 1]), v > 0 {
                    waitSec = v
                }
                i += 2
            } else {
                i += 1
            }
        }
        if convId.isEmpty {
            return JSONResult(ok: false, code: 2, error: "\(cmd) 需要 --conv-id 参数", stopped: false)
        }
        guard let (_, axApp) = resolveGeminiApp(cachedApp: &cachedApp, cachedAXApp: &cachedAXApp, launchIfNeeded: false) else {
            return JSONResult(ok: false, code: 11, error: "Gemini.app 未运行，无法停止会话", conv_id: convId, stopped: false)
        }
        guard ensureSidebarVisible(axApp), getMainWindow(axApp) != nil else {
            return JSONResult(ok: false, code: 11, error: "未能读取 Gemini 主窗口或侧边栏，无法停止会话", conv_id: convId, stopped: false)
        }
        let search = findSidebarConversationWithScroll(axApp, convId: convId)
        func finishStop(_ res: JSONResult) -> JSONResult {
            var out = res
            let scrollAfter = restoreSidebarScrollPosition(axApp, scrollBefore: search.scrollBefore, didScroll: search.scrolled)
            out.sidebar_scrolled = search.scrolled
            out.sidebar_scroll_before = search.scrollBefore
            out.sidebar_scroll_after = scrollAfter
            return out
        }
        guard let foundItem = search.item else {
            return finishStop(JSONResult(
                ok: false,
                code: 13,
                error: "侧边栏未找到会话 \(convId)，无法停止",
                conv_id: convId,
                conv_found: false,
                in_progress: false,
                stopped: false
            ))
        }
        let btnNow = foundItem.element
        let sel0 = isElementOrRowSelected(btnNow)
        if !(sel0.btnSelected || sel0.btnValueSelected || sel0.parentRowSelected) {
            _ = pressSidebarConversationWithRetry(axApp, convId: convId, initialItem: foundItem)
            let selected = waitUntil(timeoutSec: kConvSwitchTimeoutSec) {
                guard let mw = getMainWindow(axApp),
                      let current = findSidebarConversationById(mw, convId: convId) else { return false }
                let state = isElementOrRowSelected(current.element)
                return state.btnSelected || state.btnValueSelected || state.parentRowSelected
            }
            guard selected else {
                return finishStop(JSONResult(ok: false, code: 14, error: "未确认已切到目标会话", conv_id: convId, stopped: false))
            }
        }
        guard let mw = getMainWindow(axApp) else {
            return finishStop(JSONResult(ok: false, code: 11, error: "切换会话后主窗口句柄失效", conv_id: convId, conv_found: true, stopped: false))
        }
        let stopBtn = scanContentControls(mw).stopButton
        let descBefore = findSidebarConversationById(mw, convId: convId)?.desc ?? foundItem.desc
        if stopBtn == nil && !isSidebarItemBusy(descBefore) {
            return finishStop(JSONResult(
                ok: true,
                code: 0,
                message: "会话已处于停止状态",
                conv_id: convId,
                conv_found: true,
                in_progress: false,
                sidebar_busy: false,
                has_stop_button: false,
                sidebar_desc: descBefore,
                stopped: true
            ))
        }
        if let sbtn = stopBtn {
            var perr = axPress(sbtn)
            if perr == .invalidUIElement || perr == .cannotComplete,
               let mwRetry = getMainWindow(axApp),
               let sb2 = scanContentControls(mwRetry).stopButton {
                perr = axPress(sb2)
            }
            if perr != .success {
                return finishStop(JSONResult(
                    ok: false,
                    code: 14,
                    error: "点击 stop_button 失败（AXError \(perr.rawValue)）",
                    conv_id: convId,
                    conv_found: true,
                    in_progress: true,
                    has_stop_button: true,
                    stopped: false
                ))
            }
        }
        // 依据: 每 120ms 轮询一次 stop_button 与侧边栏忙态，确认会话真正停下。
        let stoppedOk = waitUntil(timeoutSec: waitSec, intervalMs: 120) {
            guard let wNow = getMainWindow(axApp) else { return false }
            let hasStopNow = scanContentControls(wNow).stopButton != nil
            let descNow = findSidebarConversationById(wNow, convId: convId)?.desc ?? ""
            return !hasStopNow && !isSidebarItemBusy(descNow)
        }
        let descAfter = getMainWindow(axApp).flatMap { findSidebarConversationById($0, convId: convId)?.desc } ?? descBefore
        if stoppedOk {
            return finishStop(JSONResult(
                ok: true,
                code: 0,
                message: "已点击停止并确认会话停下",
                conv_id: convId,
                conv_found: true,
                in_progress: false,
                sidebar_busy: false,
                has_stop_button: false,
                sidebar_desc: descAfter,
                stopped: true
            ))
        }
        return finishStop(JSONResult(
            ok: false,
            code: 14,
            error: "点击停止后等待 \(String(format: "%.1f", waitSec))s 超时，会话仍在运行",
            conv_id: convId,
            conv_found: true,
            in_progress: true,
            sidebar_busy: isSidebarItemBusy(descAfter),
            has_stop_button: true,
            sidebar_desc: descAfter,
            stopped: false
        ))
    }

    if cmd == "rename-conv" {
        var convId = ""
        var newTitle = ""
        var i = 1
        while i < args.count {
            if args[i] == "--conv-id", i + 1 < args.count {
                convId = normalizeConvId(args[i + 1])
                i += 2
            } else if args[i] == "--title", i + 1 < args.count {
                newTitle = args[i + 1]
                i += 2
            } else {
                i += 1
            }
        }
        newTitle = newTitle.trimmingCharacters(in: .whitespacesAndNewlines)
        if convId.isEmpty || newTitle.isEmpty {
            return JSONResult(ok: false, code: 2, error: "rename-conv 需要 --conv-id 与 --title 参数", renamed: false)
        }
        guard let (_, axApp) = resolveGeminiApp(cachedApp: &cachedApp, cachedAXApp: &cachedAXApp, launchIfNeeded: false) else {
            return JSONResult(ok: false, code: 11, error: "Gemini.app 未运行，无法重命名会话", conv_id: convId, renamed: false)
        }
        guard ensureSidebarVisible(axApp), getMainWindow(axApp) != nil else {
            return JSONResult(ok: false, code: 11, error: "未能读取 Gemini 主窗口或侧边栏，无法重命名会话", conv_id: convId, renamed: false)
        }
        dismissStaleDialogs(axApp)
        let search = findSidebarConversationWithScroll(axApp, convId: convId)
        func finishRename(_ res: JSONResult) -> JSONResult {
            var out = res
            let scrollAfter = restoreSidebarScrollPosition(axApp, scrollBefore: search.scrollBefore, didScroll: search.scrolled)
            out.sidebar_scrolled = search.scrolled
            out.sidebar_scroll_before = search.scrollBefore
            out.sidebar_scroll_after = scrollAfter
            return out
        }
        guard let foundItem = search.item else {
            return finishRename(JSONResult(
                ok: false,
                code: 13,
                error: "侧边栏未找到会话 \(convId)，无法重命名",
                conv_id: convId,
                conv_found: false,
                renamed: false
            ))
        }
        let btnNow = foundItem.element

        func findRenameMenuItem(_ menu: AXUIElement) -> AXUIElement? {
            var items: [AXUIElement] = []
            axFindAll(menu, maxDepth: kRenameMenuItemDepth, pred: { axString($0, kAXRoleAttribute) == "AXMenuItem" }, out: &items)
            for it in items {
                let t = axString(it, kAXTitleAttribute)
                let d = axString(it, kAXDescriptionAttribute)
                if isRenameMenuItem(title: t, desc: d) {
                    return it
                }
            }
            return nil
        }

        func findOpenContextMenu() -> AXUIElement? {
            // 实测(v1.153): Gemini 侧栏每个会话 AXCell 内自带与按钮同级的 AXMenu（id=sidebar.conversation.<cid>），
            // 优先在 btnNow 同级/父节点内按 convId 精确匹配，避免误命中其他会话的隐藏 AXMenu。
            if let parent = axParent(btnNow) {
                for child in axChildren(parent) {
                    if axString(child, kAXRoleAttribute) == "AXMenu" {
                        let mid = axString(child, "AXIdentifier")
                        let hasRename = findRenameMenuItem(child) != nil
                        let fw = Double(axFrame(child)?.size.width ?? 0)
                        if isMatchingConversationContextMenu(
                            menuId: mid,
                            hasRenameItem: hasRename,
                            frameWidth: fw,
                            targetConvId: convId,
                            inTargetCell: true
                        ) {
                            return child
                        }
                    }
                }
            }
            if let mw = getMainWindow(axApp) {
                var menus: [AXUIElement] = []
                axFindAll(mw, maxDepth: kRenameMenuScanDepth, pred: { axString($0, kAXRoleAttribute) == "AXMenu" }, out: &menus)
                for m in menus {
                    let mid = axString(m, "AXIdentifier")
                    let hasRename = findRenameMenuItem(m) != nil
                    let fw = Double(axFrame(m)?.size.width ?? 0)
                    if isMatchingConversationContextMenu(
                        menuId: mid,
                        hasRenameItem: hasRename,
                        frameWidth: fw,
                        targetConvId: convId,
                        inTargetCell: false
                    ) {
                        return m
                    }
                }
            }
            for child in axChildren(axApp) {
                if axString(child, kAXRoleAttribute) == "AXMenu" {
                    let mid = axString(child, "AXIdentifier")
                    let hasRename = findRenameMenuItem(child) != nil
                    let fw = Double(axFrame(child)?.size.width ?? 0)
                    if isMatchingConversationContextMenu(
                        menuId: mid,
                        hasRenameItem: hasRename,
                        frameWidth: fw,
                        targetConvId: convId,
                        inTargetCell: false
                    ) {
                        return child
                    }
                }
                var subMenus: [AXUIElement] = []
                axFindAll(child, maxDepth: kRenameMenuItemDepth, pred: { axString($0, kAXRoleAttribute) == "AXMenu" }, out: &subMenus)
                for m in subMenus {
                    let mid = axString(m, "AXIdentifier")
                    let hasRename = findRenameMenuItem(m) != nil
                    let fw = Double(axFrame(m)?.size.width ?? 0)
                    if isMatchingConversationContextMenu(
                        menuId: mid,
                        hasRenameItem: hasRename,
                        frameWidth: fw,
                        targetConvId: convId,
                        inTargetCell: false
                    ) {
                        return m
                    }
                }
            }
            return nil
        }

        func findSidebarMoreButton(_ convBtn: AXUIElement) -> AXUIElement? {
            var cur: AXUIElement? = convBtn
            for _ in 0..<kRenameParentMaxHops {
                guard let parent = cur.flatMap({ axParent($0) }) else { break }
                let role = axString(parent, kAXRoleAttribute)
                if role == "AXOutline" || role == "AXScrollArea" { break }
                var candidates: [AXUIElement] = []
                axFindAll(parent, maxDepth: kRenameParentMaxHops, pred: { el in
                    if CFEqual(el, convBtn) { return false }
                    let r = axString(el, kAXRoleAttribute)
                    if r == "AXMenuButton" { return true }
                    guard r == "AXButton" else { return false }
                    let id = axString(el, "AXIdentifier").lowercased()
                    let desc = axString(el, kAXDescriptionAttribute).lowercased()
                    let title = axString(el, kAXTitleAttribute).lowercased()
                    let help = axString(el, kAXHelpAttribute).lowercased()
                    let all = "\(id) \(desc) \(title) \(help)"
                    return all.contains("more") || all.contains("menu") || all.contains("options") ||
                           all.contains("ellipsis") || all.contains("更多") || all.contains("选项") || all.contains("菜单")
                }, out: &candidates)
                if let first = candidates.first {
                    return first
                }
                cur = parent
            }
            return nil
        }

        var openedMenu: AXUIElement? = nil
        if let moreBtn = findSidebarMoreButton(btnNow) {
            _ = axPress(moreBtn)
            _ = waitUntil(timeoutSec: kRenameMenuAppearTimeoutSec, intervalMs: kRenamePollIntervalMs) {
                openedMenu = findOpenContextMenu()
                return openedMenu != nil
            }
        }
        if openedMenu == nil {
            // 实测(v1.153): 对侧栏按钮调用 AXShowMenu 可能返回 -25204，但同级 AXMenu 仍可被定位与点击。
            _ = AXUIElementPerformAction(btnNow, kAXShowMenuAction as CFString)
            _ = waitUntil(timeoutSec: kRenameMenuAppearTimeoutSec, intervalMs: kRenamePollIntervalMs) {
                openedMenu = findOpenContextMenu()
                return openedMenu != nil
            }
        }
        if openedMenu == nil, let parent = axParent(btnNow) {
            _ = AXUIElementPerformAction(parent, kAXShowMenuAction as CFString)
            _ = waitUntil(timeoutSec: kRenameMenuAppearTimeoutSec, intervalMs: kRenamePollIntervalMs) {
                openedMenu = findOpenContextMenu()
                return openedMenu != nil
            }
        }

        guard let menu = openedMenu else {
            return finishRename(JSONResult(
                ok: false,
                code: 14,
                error: "未能打开侧边栏会话菜单（未找到更多菜单按钮且 AXShowMenu 未弹出菜单）",
                conv_id: convId,
                conv_found: true,
                renamed: false
            ))
        }
        guard let renameItem = findRenameMenuItem(menu) else {
            _ = axCancel(menu)
            return finishRename(JSONResult(
                ok: false,
                code: 14,
                error: "侧边栏会话菜单未找到「重命名/Rename」菜单项，已取消不盲点",
                conv_id: convId,
                conv_found: true,
                renamed: false
            ))
        }

        let pressRenameErr = axPress(renameItem)
        if pressRenameErr != .success {
            _ = axCancel(menu)
            return finishRename(JSONResult(
                ok: false,
                code: 14,
                error: "点击重命名菜单项失败（AXError \(pressRenameErr.rawValue)）",
                conv_id: convId,
                conv_found: true,
                renamed: false
            ))
        }

        var renameContainer: AXUIElement? = nil
        var renameField: AXUIElement? = nil
        _ = waitUntil(timeoutSec: kRenameFieldAppearTimeoutSec, intervalMs: kRenamePollIntervalMs) {
            guard let mw = getMainWindow(axApp) else { return false }
            if let sheet = axFind(mw, maxDepth: kRenameMenuItemDepth, pred: {
                let r = axString($0, kAXRoleAttribute)
                return r == "AXSheet" || r == "AXDialog" || r == "AXPopover"
            }), let tf = axFind(sheet, maxDepth: kRenameMenuItemDepth, pred: {
                axString($0, kAXRoleAttribute) == "AXTextField"
            }) {
                renameContainer = sheet
                renameField = tf
                return true
            }
            if let area = findSidebarScrollArea(mw),
               let tf = axFind(area, maxDepth: kRenameMenuScanDepth, pred: {
                   axString($0, kAXRoleAttribute) == "AXTextField"
               }) {
                renameContainer = area
                renameField = tf
                return true
            }
            return false
        }

        guard let tf = renameField else {
            return finishRename(JSONResult(
                ok: false,
                code: 14,
                error: "点击重命名后未找到标题输入框(AXTextField)",
                conv_id: convId,
                conv_found: true,
                renamed: false
            ))
        }

        let setErr = AXUIElementSetAttributeValue(tf, kAXValueAttribute as CFString, newTitle as CFTypeRef)
        if setErr != .success {
            return finishRename(JSONResult(
                ok: false,
                code: 14,
                error: "写入重命名标题失败（AXError \(setErr.rawValue)）",
                conv_id: convId,
                conv_found: true,
                renamed: false
            ))
        }
        usleep(120_000) // 依据: 等待 SwiftUI AXTextField 绑定同步后再点击确认按钮

        var confirmed = false
        if let container = renameContainer,
           let confirmBtn = axFind(container, maxDepth: kRenameMenuItemDepth, pred: {
               guard axString($0, kAXRoleAttribute) == "AXButton" else { return false }
               return isRenameConfirmButton(
                   id: axString($0, "AXIdentifier"),
                   title: axString($0, kAXTitleAttribute),
                   desc: axString($0, kAXDescriptionAttribute),
                   enabled: axBool($0, kAXEnabledAttribute)
               )
           }) {
            if axPress(confirmBtn) == .success {
                confirmed = true
            }
        }
        if !confirmed {
            if AXUIElementPerformAction(tf, kAXConfirmAction as CFString) == .success {
                confirmed = true
            }
        }
        guard confirmed else {
            return finishRename(JSONResult(
                ok: false,
                code: 14,
                error: "未能确认提交重命名标题（未找到确认按钮且 AXConfirm 失败）",
                conv_id: convId,
                conv_found: true,
                renamed: false
            ))
        }

        _ = waitUntil(timeoutSec: kRenameConfirmWaitSec, intervalMs: kRenamePollIntervalMs) {
            guard let mw = getMainWindow(axApp) else { return false }
            if let current = listSidebarConversations(mw).first(where: { $0.id == convId }) {
                if current.desc.contains(newTitle) || axString(current.element, kAXTitleAttribute).contains(newTitle) {
                    return true
                }
            }
            let stillSheet = axFind(mw, maxDepth: kRenameMenuItemDepth, pred: { axString($0, kAXRoleAttribute) == "AXSheet" }) != nil
            return !stillSheet
        }

        let descAfter: String
        if let mw = getMainWindow(axApp), let current = listSidebarConversations(mw).first(where: { $0.id == convId }) {
            descAfter = current.desc
        } else {
            descAfter = axString(btnNow, kAXDescriptionAttribute)
        }
        return finishRename(JSONResult(
            ok: true,
            code: 0,
            message: "已重命名会话",
            conv_id: convId,
            conv_found: true,
            sidebar_desc: descAfter,
            renamed: true,
            conv_title: newTitle
        ))
    }

    if cmd == "read-model" {
        let forceFresh = args.contains("--fresh")
        guard let (_, axApp) = resolveGeminiApp(cachedApp: &cachedApp, cachedAXApp: &cachedAXApp, launchIfNeeded: false) else {
            return JSONResult(ok: false, code: 11, error: "Gemini.app 未运行，无法读取模型档位", model_readable: false)
        }
        guard getMainWindow(axApp) != nil else {
            return JSONResult(ok: false, code: 11, error: "未能读取 Gemini 主窗口，无法读取模型档位", model_readable: false)
        }
        let cur = readCurrentModel(axApp, cache: cache, forceFresh: forceFresh)
        if cur.readable {
            return JSONResult(
                ok: true,
                code: 0,
                message: "读取到模型档位控件",
                model_tier: cur.rawLabel,
                model_readable: true,
                model_name: cur.cleanName
            )
        }
        return JSONResult(ok: true, code: 0, message: "AX 树未暴露模型/思考档位控件，读不到", model_readable: false)
    }

    if cmd == "set-model" {
        var modelSpec = ""
        var strictModel = false
        var i = 1
        while i < args.count {
            if args[i] == "--model", i + 1 < args.count {
                modelSpec = args[i + 1].trimmingCharacters(in: .whitespacesAndNewlines)
                i += 2
            } else if args[i] == "--strict-model" {
                strictModel = true
                i += 1
            } else {
                i += 1
            }
        }
        if modelSpec.isEmpty {
            return JSONResult(ok: false, code: 2, error: "set-model 需要 --model 参数")
        }
        if isScreenLocked() {
            return JSONResult(ok: false, code: 11, error: kScreenLockedError, model_readable: false, model_requested: modelSpec, screen_locked: true)
        }
        guard let (app, axApp) = resolveGeminiApp(cachedApp: &cachedApp, cachedAXApp: &cachedAXApp, launchIfNeeded: true) else {
            return JSONResult(ok: false, code: 11, error: "无法启动或连接 /Applications/Gemini.app", model_readable: false, model_requested: modelSpec)
        }
        guard ensureMainWindow(axApp, app: app) != nil else {
            let locked = isScreenLocked()
            return JSONResult(ok: false, code: 11, error: locked ? kScreenLockedError : "Gemini.app 已运行但未能获取主窗口", model_readable: false, model_requested: modelSpec, screen_locked: locked)
        }
        let sw = switchModelBackground(axApp, targetSpec: modelSpec, allowFallback: !strictModel, cache: cache)
        return JSONResult(
            ok: sw.ok,
            code: sw.ok ? 0 : 14,
            message: sw.ok ? (sw.switched ? "已后台切换模型为 \(sw.currentName)" : "当前已处于目标模型 \(sw.currentName)") : nil,
            error: sw.ok ? nil : (sw.warning ?? "切换模型失败"),
            model_tier: sw.currentRaw.isEmpty ? nil : sw.currentRaw,
            model_readable: !sw.currentRaw.isEmpty,
            model_name: sw.currentName.isEmpty ? nil : sw.currentName,
            model_requested: modelSpec,
            model_switched: sw.switched,
            model_warning: sw.warning,
            available_models: sw.available.isEmpty ? nil : sw.available
        )
    }

    return JSONResult(ok: false, code: 2, error: "未知子命令：\(cmd)")
}

// MARK: - Main Entrypoint

let cliArgs = Array(CommandLine.arguments.dropFirst())
guard let cliCmd = cliArgs.first else {
    emitAndExit(JSONResult(
        ok: false,
        code: 2,
        error: "用法: gemini-ax-helper <check|dump|serve|poll-tick|batch-poll|resolve-mount|plan-desktop-restore|connect-folder|prepare-pool-slot|dispatch|dismiss-backup-prompt|conv-status|continue-conv|stop-conv|rename-conv|read-model|set-model> [--dir <路径>] [--mount-dir <路径>] [--conv-id <会话ID>] [--model <模型>] [--title <标题>] [--prompt <内容>] [--wait-sec <秒>]"
    ))
}

if cliCmd == "dump" {
    guard let app = ensureGeminiRunning() else {
        fputs("未找到或无法启动 /Applications/Gemini.app\n", stderr)
        exit(11)
    }
    let axApp = AXUIElementCreateApplication(app.processIdentifier)
    AXUIElementSetMessagingTimeout(axApp, kAXMessagingTimeoutSec)
    gAXCache.ensurePid(app.processIdentifier)
    guard let mw = ensureMainWindow(axApp, app: app) else {
        fputs("未找到 Gemini 主窗口\n", stderr)
        exit(11)
    }
    dumpAXTree(mw, depth: 0, maxDepth: 18)
    exit(0)
}

if cliCmd == "serve" {
    var cachedApp: NSRunningApplication? = nil
    var cachedAXApp: AXUIElement? = nil
    let serveCache = ServeSessionCache()
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.withoutEscapingSlashes]
    while let line = readLine(strippingNewline: true) {
        let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.isEmpty { continue }
        autoreleasepool {
            var reqId: Any = NSNull()
            var res = JSONResult(ok: false, code: 2, error: "invalid request")
            if let data = trimmed.data(using: .utf8),
               let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
                if let rid = obj["id"] {
                    reqId = rid
                }
                if let argv = obj["argv"] as? [String], let subCmd = argv.first {
                    if subCmd == "quit" || subCmd == "shutdown" {
                        let okRes = JSONResult(ok: true, code: 0, message: "bye")
                        if let rData = try? encoder.encode(okRes),
                           let rObj = try? JSONSerialization.jsonObject(with: rData),
                           let outData = try? JSONSerialization.data(withJSONObject: ["id": reqId, "result": rObj]),
                           let outStr = String(data: outData, encoding: .utf8) {
                            print(outStr)
                            fflush(stdout)
                        }
                        exit(0)
                    }
                    res = executeCommand(subCmd, argv, cachedApp: &cachedApp, cachedAXApp: &cachedAXApp, cache: serveCache)
                } else {
                    res = JSONResult(ok: false, code: 2, error: "serve request requires non-empty argv")
                }
            }
            if let rData = try? encoder.encode(res),
               let rObj = try? JSONSerialization.jsonObject(with: rData),
               let outData = try? JSONSerialization.data(withJSONObject: ["id": reqId, "result": rObj]),
               let outStr = String(data: outData, encoding: .utf8) {
                print(outStr)
                fflush(stdout)
            } else {
                print("{\"id\":null,\"result\":{\"ok\":false,\"code\":2,\"error\":\"encode_error\"}}")
                fflush(stdout)
            }
        }
    }
    exit(0)
}

var oneShotApp: NSRunningApplication? = nil
var oneShotAXApp: AXUIElement? = nil
let oneShotCache = ServeSessionCache()
emitAndExit(executeCommand(cliCmd, cliArgs, cachedApp: &oneShotApp, cachedAXApp: &oneShotAXApp, cache: oneShotCache))
