// Hongwai Mac Hotkey — 语音控制红外发射系统的 macOS 手动保底客户端
//
// 菜单栏常驻 + 全局快捷键(Carbon RegisterEventHotKey, 无需辅助功能权限),
// 通过 HTTP 调用 Windows 侧 FastAPI 服务(默认 35789, 同 35788 数据互通):
//   GET  /api/users                    {"users": [..]}
//   GET  /api/ir_codes/<user>          {"ir_codes": {提示词: 红外hex码}}
//   POST /api/test_ir                  {"ir_code": hex}     → 发射
//   POST /api/ppt/next_step|prev_step                       → PPT 翻页
//
// 默认快捷键(全局, 任何 App 前台时都生效):
//   ⌘⌥← / ⌘⌥→   PPT 上一页 / 下一页
//   ⌘⌥1 … ⌘⌥9  发射当前用户第 1..9 个红外指令(按名称排序, 菜单中带编号)
//   ⌘⌥R         刷新用户/指令列表
//
// 构建: cd mac_hotkey && swift build -c release && .build/release/MacHotkey

import AppKit
import Carbon.HIToolbox

// MARK: - API 客户端

struct UsersResponse: Decodable { let users: [String]? }
struct IRCodesResponse: Decodable { let ir_codes: [String: String]? }
struct SimpleResponse: Decodable { let status: String?; let message: String?; let detail: String? }

enum ApiError: LocalizedError {
    case badStatus(Int, String)

    var errorDescription: String? {
        switch self {
        case let .badStatus(code, msg): return "HTTP \(code)\(msg.isEmpty ? "" : ": \(msg)")"
        }
    }
}

final class ApiClient {
    let baseURL: URL
    private let session: URLSession

    init(baseURL: URL) {
        self.baseURL = baseURL
        let cfg = URLSessionConfiguration.default
        cfg.timeoutIntervalForRequest = 5   // 手动保底讲究即时反馈, 快速失败
        cfg.timeoutIntervalForResource = 8
        session = URLSession(configuration: cfg)
    }

    private func url(_ path: String) -> URL { baseURL.appendingPathComponent(path) }

    private func decodeError(_ data: Data) -> String {
        (try? JSONDecoder().decode(SimpleResponse.self, from: data))?.detail ?? ""
    }

    func getUsers() async throws -> [String] {
        let (data, resp) = try await session.data(from: url("api/users"))
        guard (resp as? HTTPURLResponse)?.statusCode ?? 0 < 400 else {
            throw ApiError.badStatus((resp as? HTTPURLResponse)?.statusCode ?? -1, decodeError(data))
        }
        return (try JSONDecoder().decode(UsersResponse.self, from: data)).users ?? []
    }

    func getIRCodes(user: String) async throws -> [String: String] {
        let (data, resp) = try await session.data(from: url("api/ir_codes/\(user.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? user)"))
        guard (resp as? HTTPURLResponse)?.statusCode ?? 0 < 400 else {
            throw ApiError.badStatus((resp as? HTTPURLResponse)?.statusCode ?? -1, decodeError(data))
        }
        return (try JSONDecoder().decode(IRCodesResponse.self, from: data)).ir_codes ?? [:]
    }

    /// POST JSON, 返回服务端 message; 非 2xx 抛错
    func post(_ path: String, body: [String: Any]? = nil) async throws -> String {
        var req = URLRequest(url: url(path))
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = body.flatMap { try? JSONSerialization.data(withJSONObject: $0) }
        let (data, resp) = try await session.data(for: req)
        guard (resp as? HTTPURLResponse)?.statusCode ?? 0 < 400 else {
            throw ApiError.badStatus((resp as? HTTPURLResponse)?.statusCode ?? -1, decodeError(data))
        }
        return (try? JSONDecoder().decode(SimpleResponse.self, from: data))?.message ?? ""
    }
}

// MARK: - 全局快捷键 (Carbon RegisterEventHotKey)

final class HotKeyCenter {
    private var handlers: [UInt32: () -> Void] = [:]
    private var hotKeyRefs: [EventHotKeyRef?] = []
    private var eventHandler: EventHandlerRef?

    private func fourCC(_ s: String) -> OSType {
        var result: UInt32 = 0
        for ch in s.prefix(4).unicodeScalars { result = (result << 8) &+ UInt32(ch.value) }
        return result
    }

    init() {
        var spec = EventTypeSpec(eventClass: OSType(kEventClassKeyboard),
                                 eventKind: UInt32(kEventHotKeyPressed))
        let selfPtr = Unmanaged.passUnretained(self).toOpaque()
        // C 函数指针不能捕获上下文, self 通过 userData 传回
        InstallEventHandler(GetApplicationEventTarget(), { _, event, userData in
            guard let event, let userData else { return OSStatus(eventNotHandledErr) }
            var hkID = EventHotKeyID()
            guard GetEventParameter(event,
                                    EventParamName(kEventParamDirectObject),
                                    EventParamType(typeEventHotKeyID),
                                    nil,
                                    MemoryLayout<EventHotKeyID>.size,
                                    nil,
                                    &hkID) == noErr else { return OSStatus(eventNotHandledErr) }
            let center = Unmanaged<HotKeyCenter>.fromOpaque(userData).takeUnretainedValue()
            center.dispatch(id: hkID.id)
            return noErr
        }, 1, &spec, selfPtr, &eventHandler)
    }

    func register(id: UInt32, keyCode: Int, carbonModifiers: Int, handler: @escaping () -> Void) {
        handlers[id] = handler
        var ref: EventHotKeyRef?
        let hkID = EventHotKeyID(signature: fourCC("MHK1"), id: id)
        RegisterEventHotKey(UInt32(keyCode), UInt32(carbonModifiers), hkID,
                            GetApplicationEventTarget(), 0, &ref)
        hotKeyRefs.append(ref)
    }

    fileprivate func dispatch(id: UInt32) {
        guard let handler = handlers[id] else { return }
        DispatchQueue.main.async(execute: handler)
    }
}

// MARK: - 菜单栏应用

final class AppDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate {
    private var statusItem: NSStatusItem!
    private let hotKeys = HotKeyCenter()
    private var refreshTimer: Timer?

    // 状态
    // Mac 是局域网设备, 没有可用的默认地址 — 留空并在首次启动时弹设置框
    private var serverURLString: String {
        get { UserDefaults.standard.string(forKey: "serverURL") ?? "" }
        set { UserDefaults.standard.set(newValue, forKey: "serverURL") }
    }
    private var currentUser: String? {
        get { UserDefaults.standard.string(forKey: "userName") }
        set { UserDefaults.standard.set(newValue, forKey: "userName") }
    }
    private var users: [String] = []
    /// 排序后的 (提示词, 红外码) — 排序保证 ⌘⌥1..9 的槽位稳定
    private var irEntries: [(prompt: String, hex: String)] = []
    private var lastError: String?
    private var flashTimer: Timer?

    private var apiClient: ApiClient!

    private func makeClient() -> ApiClient {
        ApiClient(baseURL: URL(string: serverURLString) ?? URL(string: "http://127.0.0.1:35789")!)
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        statusItem.button?.title = "IR"
        apiClient = makeClient()
        let menu = NSMenu()
        menu.delegate = self
        statusItem.menu = menu
        rebuildMenu()
        registerHotKeys()
        if serverURLString.isEmpty { editServer() }   // 首次启动引导填 Windows 局域网地址
        refresh()
        refreshTimer = Timer.scheduledTimer(withTimeInterval: 30, repeats: true) { [weak self] _ in
            self?.refresh()
        }
    }

    // MARK: 菜单

    func menuNeedsUpdate(_ menu: NSMenu) { refresh() }   // 打开菜单即同步(与网页端 5s 同步同理)

    private func rebuildMenu() {
        let menu = statusItem.menu!
        menu.removeAllItems()

        let statusText: String
        if serverURLString.isEmpty {
            statusText = "⚠️ 未设置服务器地址 — 点击「设置服务器地址…」填 Windows 局域网 IP"
        } else if let err = lastError {
            statusText = "⚠️ \(serverURLString) — \(err)"
        } else {
            let count = irEntries.isEmpty ? "无指令" : "指令 \(irEntries.count) 条"
            statusText = "✅ \(serverURLString) · \(currentUser.map { "用户: \($0)" } ?? "未选用户") · \(count)"
        }
        menu.addItem(with: statusText, action: nil, enabled: false)

        menu.addItem(.separator())

        // 用户子菜单(单选)
        let userItem = menu.addItem(with: "用户", action: nil, enabled: !users.isEmpty)
        let userMenu = NSMenu()
        for u in users {
            let item = NSMenuItem(title: u, action: #selector(pickUser(_:)), keyEquivalent: "")
            item.target = self
            item.representedObject = u
            item.state = (u == currentUser) ? .on : .off
            userMenu.addItem(item)
        }
        if users.isEmpty { userMenu.addItem(with: "（无法获取用户列表）", action: nil, enabled: false) }
        userItem.submenu = userMenu

        // 红外指令子菜单(编号 = 快捷键槽位)
        let irItem = menu.addItem(with: "红外指令", action: nil, enabled: !irEntries.isEmpty)
        let irMenu = NSMenu()
        for (idx, entry) in irEntries.enumerated() {
            let title = idx < 9 ? "\(idx + 1). \(entry.prompt)   ⌘⌥\(idx + 1)" : entry.prompt
            let item = NSMenuItem(title: title, action: #selector(fireIRMenu(_:)), keyEquivalent: "")
            item.target = self
            item.representedObject = idx
            irMenu.addItem(item)
        }
        if irEntries.isEmpty { irMenu.addItem(with: "（该用户暂无绑定的红外提示词）", action: nil, enabled: false) }
        irItem.submenu = irMenu

        menu.addItem(.separator())

        menu.addItem(with: "◀ 上一页   ⌘⌥←", action: #selector(pptPrev)).target = self
        menu.addItem(with: "▶ 下一页   ⌘⌥→", action: #selector(pptNext)).target = self
        menu.addItem(with: "刷新列表   ⌘⌥R", action: #selector(refreshMenu)).target = self

        menu.addItem(.separator())

        menu.addItem(with: "设置服务器地址…", action: #selector(editServer)).target = self
        menu.addItem(with: "打开网页控制台", action: #selector(openConsole)).target = self
        menu.addItem(.separator())
        menu.addItem(with: "退出", action: #selector(NSApplication.terminate(_:)) )
    }

    // MARK: 动作

    @objc private func pickUser(_ sender: NSMenuItem) {
        guard let name = sender.representedObject as? String else { return }
        currentUser = name
        refresh()
    }

    @objc private func fireIRMenu(_ sender: NSMenuItem) {
        guard let idx = sender.representedObject as? Int else { return }
        fireIRSlot(idx)
    }

    @objc private func pptPrev() { fireSimple("api/ppt/prev_step", ok: "⏪", fail: "◀") }
    @objc private func pptNext() { fireSimple("api/ppt/next_step", ok: "⏩", fail: "▶") }
    @objc private func refreshMenu() { refresh() }

    @objc private func editServer() {
        let alert = NSAlert()
        alert.messageText = "Windows 服务器地址（局域网）"
        alert.informativeText = "在 Windows 上运行 ipconfig 查其 IPv4 地址, 填入:\nhttp://<IPv4>:35789\n(35788 与 35789 是同一服务, 任填其一)"
        let input = NSTextField(frame: NSRect(x: 0, y: 0, width: 300, height: 24))
        input.placeholderString = "http://192.168.1.100:35789"
        input.stringValue = serverURLString
        alert.accessoryView = input
        alert.addButton(withTitle: "确定")
        alert.addButton(withTitle: "取消")
        if alert.runModal() == .alertFirstButtonReturn {
            let value = input.stringValue.trimmingCharacters(in: .whitespaces)
            if !value.isEmpty, URL(string: value) != nil {
                serverURLString = value
                apiClient = makeClient()
                lastError = nil
                refresh()
            }
        }
    }

    @objc private func openConsole() {
        if let url = URL(string: serverURLString) { NSWorkspace.shared.open(url) }
    }

    // MARK: 快捷键

    private func registerHotKeys() {
        let mod = cmdKey | optionKey   // Carbon 修饰键
        hotKeys.register(id: 1, keyCode: kVK_LeftArrow, carbonModifiers: mod) { [weak self] in self?.pptPrev() }
        hotKeys.register(id: 2, keyCode: kVK_RightArrow, carbonModifiers: mod) { [weak self] in self?.pptNext() }
        hotKeys.register(id: 3, keyCode: kVK_ANSI_R, carbonModifiers: mod) { [weak self] in self?.refreshMenu() }
        let numberKeys = [kVK_ANSI_1, kVK_ANSI_2, kVK_ANSI_3, kVK_ANSI_4, kVK_ANSI_5,
                          kVK_ANSI_6, kVK_ANSI_7, kVK_ANSI_8, kVK_ANSI_9]
        for (i, key) in numberKeys.enumerated() {
            hotKeys.register(id: UInt32(100 + i), keyCode: key, carbonModifiers: mod) { [weak self] in
                self?.fireIRSlot(i)
            }
        }
    }

    private func fireIRSlot(_ idx: Int) {
        guard irEntries.indices.contains(idx) else {
            flash("∅")   // 槽位没有指令
            NSSound.beep()
            return
        }
        let entry = irEntries[idx]
        let client = apiClient
        Task {
            do {
                _ = try await client.post("api/test_ir", body: ["ir_code": entry.hex])
                DispatchQueue.main.async { self.flash("✅") }
            } catch {
                DispatchQueue.main.async {
                    self.flash("❌")
                    NSSound.beep()
                }
            }
        }
    }

    private func fireSimple(_ path: String, ok: String, fail: String) {
        let client = apiClient
        Task {
            do {
                _ = try await client.post(path)
                DispatchQueue.main.async { self.flash(ok) }
            } catch {
                DispatchQueue.main.async {
                    self.flash(fail)
                    NSSound.beep()
                }
            }
        }
    }

    // MARK: 数据同步

    /// 拉取用户列表 + 当前用户红外指令; 与 35789 主控台保持同步(同一后端数据)
    func refresh() {
        guard !serverURLString.isEmpty else {
            lastError = "未设置服务器地址"
            rebuildMenu()
            return
        }
        let client = apiClient
        Task {
            do {
                let users = try await client.getUsers()
                var user = currentUser
                if user == nil || !users.contains(user!) { user = users.first }
                var entries: [(prompt: String, hex: String)] = []
                if let user {
                    let codes = try await client.getIRCodes(user: user)
                    entries = codes.keys
                        .sorted { $0.localizedStandardCompare($1) == .orderedAscending }
                        .map { ($0, codes[$0]!) }
                }
                DispatchQueue.main.async {
                    self.users = users
                    self.currentUser = user
                    self.irEntries = entries
                    self.lastError = nil
                    self.rebuildMenu()
                }
            } catch {
                let msg = "\(error.localizedDescription)"
                DispatchQueue.main.async {
                    self.lastError = msg
                    self.rebuildMenu()
                }
            }
        }
    }

    // MARK: 状态闪烁反馈

    private func flash(_ symbol: String) {
        statusItem.button?.title = symbol
        flashTimer?.invalidate()
        flashTimer = Timer.scheduledTimer(withTimeInterval: 1.2, repeats: false) { [weak self] _ in
            self?.statusItem.button?.title = "IR"
        }
    }
}

private extension NSMenu {
    /// 便捷构造: 无 action 的项(状态行/带子菜单的标题)指向自身 noop 并保持可禁用;
    /// 有 action 的项不设 target, 由调用方显式指定(自定义动作设 target=self, 系统动作走响应链)
    func addItem(with title: String, action: Selector? = nil, enabled: Bool = true) -> NSMenuItem {
        if action == nil {
            let item = NSMenuItem(title: title, action: #selector(noop(_:)), keyEquivalent: "")
            item.isEnabled = enabled
            item.target = self
            addItem(item)
            return item
        }
        let item = NSMenuItem(title: title, action: action!, keyEquivalent: "")
        item.isEnabled = enabled
        addItem(item)
        return item
    }

    @objc private func noop(_ sender: Any?) {}
}

// MARK: - 启动

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.accessory)   // 纯菜单栏应用, 不占 Dock
app.run()
