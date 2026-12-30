import Foundation

/// The collector's origin, and what may travel to it.
///
/// HTTPS is accepted anywhere. Plain HTTP is accepted only where the collector is on the operator's
/// own network: this device, a private LAN address, or a tailnet address (docs/mobile/PLAN.md D4).
/// It must be written as an address, or as `localhost` itself: any other name can resolve anywhere,
/// `fixture.localhost` included (a resolver need not keep `.localhost` on this device). App
/// Transport Security leaves addresses alone (`NSAllowsLocalNetworking`), so this rule is what
/// decides. An address typed without a scheme is HTTPS: `host3.example.ts.net:8443` is the
/// collector's tailnet name as a person types it.
///
/// The host is a name of letters, digits, hyphens and dots, or an address, and nothing else: no
/// percent-escape and no character a parser could read two ways (`URLComponents` hands the host
/// back decoded, so `evil.example%2f.localhost` would otherwise be judged by a name it is not).
/// The port is 1 to 65535. The Android type (`CollectorEndpoint.kt`) takes and refuses the same text.
///
/// A token is narrower (`carriesToken`): the collector's own operator transport
/// (`_operator_transport`) takes one over TLS, from loopback or from a private LAN address, and
/// nowhere else, so nowhere else is one sent.
public struct CollectorEndpoint: Equatable, Sendable {
    public enum Invalid: Error, Equatable, Sendable {
        case notAURL
        case needsHTTPS
    }

    /// How the origin is reached.
    public enum Reach: Equatable, Sendable {
        case https
        /// This device: the fixture beside a simulator.
        case loopback
        /// 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16 or fc00::/7 over plain HTTP: the collector's LAN.
        case privateLAN
        /// 100.64.0.0/10 over plain HTTP. The collector takes reads there and no token.
        case tailnet
    }

    public let base: URL
    public let reach: Reach

    public init(_ text: String) throws(Invalid) {
        var trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        // An escape in an origin is never needed and is where two parsers disagree about the host.
        guard !trimmed.contains("%") else { throw .notAURL }
        if !trimmed.isEmpty, !trimmed.contains("://") { trimmed = "https://" + trimmed }
        guard let components = URLComponents(string: trimmed), let scheme = components.scheme?.lowercased(),
              let host = components.host, Self.isHost(Self.bare(host)), components.user == nil,
              components.query == nil, components.fragment == nil,
              components.path.isEmpty || components.path == "/",
              components.port.map({ (1...65535).contains($0) }) ?? true else {
            throw .notAURL
        }
        switch scheme {
        case "https":
            reach = .https
        case "http":
            guard let plain = Self.plain(host) else { throw .needsHTTPS }
            reach = plain
        default:
            throw .notAURL
        }
        // An IPv6 address is written in brackets in an origin, whichever way the parser hands it back.
        let bare = Self.bare(host)
        guard var origin = URLComponents(string: "\(scheme)://" + (bare.contains(":") ? "[\(bare)]" : host)) else {
            throw .notAURL
        }
        origin.port = components.port
        guard let url = origin.url else { throw .notAURL }
        base = url
    }

    /// Whether the operator's token may be sent to this origin: the collector's `_operator_transport`.
    public var carriesToken: Bool { reach != .tailnet }

    /// How a host is reached over plain HTTP; nil where plain HTTP is not accepted.
    static func plain(_ host: String) -> Reach? {
        let name = bare(host)
        if isLoopback(name) { return .loopback }
        if let v4 = octets(name) {
            if v4[0] == 10 || (v4[0] == 172 && (16...31).contains(v4[1])) || (v4[0] == 192 && v4[1] == 168) { return .privateLAN }
            if v4[0] == 100, (64...127).contains(v4[1]) { return .tailnet }
            return nil
        }
        // fc00::/7, the unique local addresses: a first group of fc00 to fdff.
        guard name.contains(":"), let group = name.split(separator: ":", omittingEmptySubsequences: false).first,
              let first = Int(group, radix: 16), (0xfc00...0xfdff).contains(first) else { return nil }
        return .privateLAN
    }

    /// This device, written so that no resolver is asked: `localhost`, 127.0.0.0/8 or `::1`.
    static func isLoopback(_ host: String) -> Bool {
        let name = bare(host)
        if name == "localhost" || name == "::1" { return true }
        return octets(name)?[0] == 127
    }

    /// A host as an origin may name it, in lower case and without brackets: an IPv6 address
    /// (hexadecimal groups, with a dotted tail allowed), or dot-separated labels of letters, digits
    /// and inner hyphens, which a dotted IPv4 address also is.
    static func isHost(_ name: String) -> Bool {
        let digits = "0123456789", letters = "abcdefghijklmnopqrstuvwxyz"
        if name.contains(":") { return name.allSatisfy { (digits + "abcdef:.").contains($0) } }
        return name.count <= 253 && name.split(separator: ".", omittingEmptySubsequences: false).allSatisfy { label in
            (1...63).contains(label.count) && label.allSatisfy { (letters + digits + "-").contains($0) }
                && !label.hasPrefix("-") && !label.hasSuffix("-")
        }
    }

    /// A host in lower case, an IPv6 address without its brackets.
    private static func bare(_ host: String) -> String {
        let host = host.lowercased()
        return host.hasPrefix("[") && host.hasSuffix("]") ? String(host.dropFirst().dropLast()) : host
    }

    /// The four numbers of a dotted IPv4 address; nil for anything else.
    private static func octets(_ name: String) -> [Int]? {
        let parts = name.split(separator: ".", omittingEmptySubsequences: false)
        guard parts.count == 4, parts.allSatisfy({ !$0.isEmpty && $0.count <= 3 && $0.allSatisfy { $0.isASCII && $0.isNumber } }) else {
            return nil
        }
        let numbers = parts.compactMap { Int($0) }
        return numbers.count == 4 && numbers.allSatisfy { (0...255).contains($0) } ? numbers : nil
    }

    func url(_ path: String, query: [URLQueryItem] = []) -> URL {
        var components = URLComponents(url: base, resolvingAgainstBaseURL: false) ?? URLComponents()
        components.path = path
        components.queryItems = query.isEmpty ? nil : query
        return components.url ?? base
    }
}
