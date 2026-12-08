import Darwin
import Foundation
import Network

// MARK: - NetworkPath

/// Which network a call's connection used, without any address. On
/// its own Wi-Fi the Watch's address is on `en0`; through the iPhone it is
/// on another interface.
struct NetworkPath: Equatable, Sendable {
    /// The interface holding the connection's local address, such as `en0`.
    var interface: String?
    /// `ipv4` or `ipv6`.
    var addressFamily: String?
    var isCellular = false
    var isExpensive = false
    var isConstrained = false
    var isProxy = false
    /// Opened by `DirectSocket`, which may use only the Watch's own Wi-Fi
    /// or cellular (SPEC §9.3).
    var isDirect = false
    /// Interfaces with a usable address when the call connected, such as
    /// `en0,ipsec2`.
    var interfaces = ""

    /// Reads the last transaction of a finished request's metrics.
    init(_ metrics: URLSessionTaskMetrics) {
        let transaction = metrics.transactionMetrics.last
        if let local = transaction?.localAddress {
            interface = NetworkInterfaces.name(owning: local)
            addressFamily = local.contains(":") ? "ipv6" : "ipv4"
        }
        isCellular = transaction?.isCellular ?? false
        isExpensive = transaction?.isExpensive ?? false
        isConstrained = transaction?.isConstrained ?? false
        isProxy = transaction?.isProxyConnection ?? false
        interfaces = NetworkInterfaces.namesWithAddresses().joined(separator: ",")
    }

    /// Reads a ready `DirectSocket` connection's path.
    init(direct path: NWPath) {
        if case let .hostPort(host, _) = path.localEndpoint {
            let address = "\(host)"
            interface = NetworkInterfaces.name(owning: address)
            addressFamily = address.contains(":") ? "ipv6" : "ipv4"
        }
        interface = interface ?? path.availableInterfaces.first?.name
        isCellular = path.usesInterfaceType(.cellular)
        isExpensive = path.isExpensive
        isConstrained = path.isConstrained
        isDirect = true
        interfaces = NetworkInterfaces.namesWithAddresses().joined(separator: ",")
    }

    init(interface: String?, addressFamily: String?, interfaces: String = "") {
        self.interface = interface
        self.addressFamily = addressFamily
        self.interfaces = interfaces
    }
}

// MARK: - NetworkInterfaces

enum NetworkInterfaces {
    /// The interface that holds `address`, such as `en0`.
    static func name(owning address: String) -> String? {
        let wanted = withoutScope(address)
        return entries().first { $0.address == wanted }?.name
    }

    /// Interfaces with an IPv4 address or a non-link-local IPv6 address, in
    /// order, each once. Loopback is left out.
    static func namesWithAddresses() -> [String] {
        var names: [String] = []
        for entry in entries() where entry.name != "lo0" && !entry.address.lowercased().hasPrefix("fe80") {
            if !names.contains(entry.name) { names.append(entry.name) }
        }
        return names
    }

    private static func entries() -> [(name: String, address: String)] {
        var head: UnsafeMutablePointer<ifaddrs>?
        guard getifaddrs(&head) == 0, let first = head else { return [] }
        defer { freeifaddrs(head) }
        var result: [(name: String, address: String)] = []
        for pointer in sequence(first: first, next: { $0.pointee.ifa_next }) {
            guard let socketAddress = pointer.pointee.ifa_addr else { continue }
            let family = Int32(socketAddress.pointee.sa_family)
            guard family == AF_INET || family == AF_INET6 else { continue }
            let length = socklen_t(family == AF_INET ? MemoryLayout<sockaddr_in>.size : MemoryLayout<sockaddr_in6>.size)
            var host = [CChar](repeating: 0, count: Int(NI_MAXHOST))
            guard getnameinfo(socketAddress, length, &host, socklen_t(host.count), nil, 0, NI_NUMERICHOST) == 0 else { continue }
            let address = withoutScope(String(decoding: host.prefix { $0 != 0 }.map { UInt8(bitPattern: $0) }, as: UTF8.self))
            result.append((String(cString: pointer.pointee.ifa_name), address))
        }
        return result
    }

    /// `fe80::1%en0` -> `fe80::1`.
    private static func withoutScope(_ address: String) -> String {
        String(address.split(separator: "%", maxSplits: 1).first ?? "")
    }
}
