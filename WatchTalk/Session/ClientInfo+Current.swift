import Foundation

// MARK: - ClientInfo for this device

extension ClientInfo {
    /// This app and device, for `session.start` (SPEC §6.5).
    static func current(bundle: Bundle = .main, processInfo: ProcessInfo = .processInfo) -> ClientInfo {
        let os = processInfo.operatingSystemVersion
        let osVersion = os.patchVersion == 0
            ? "\(os.majorVersion).\(os.minorVersion)"
            : "\(os.majorVersion).\(os.minorVersion).\(os.patchVersion)"
        return ClientInfo(
            app: "WatchTalk",
            appVersion: bundle.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "0",
            platform: "watchOS",
            osVersion: osVersion,
            deviceModel: processInfo.environment["SIMULATOR_MODEL_IDENTIFIER"] ?? hardwareModel()
        )
    }

    /// The hardware model identifier, for example `Watch7,8`.
    private static func hardwareModel() -> String {
        var systemInfo = utsname()
        uname(&systemInfo)
        return withUnsafeBytes(of: &systemInfo.machine) { bytes in
            String(decoding: bytes.prefix { $0 != 0 }, as: UTF8.self)
        }
    }
}
