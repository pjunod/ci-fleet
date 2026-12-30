import Foundation

/// Why a read did not produce a value. The cases are the ones the screens treat differently.
public enum CollectorError: Error, Equatable, Sendable {
    /// No connection could be made: refused, no route, no such host, TLS failed.
    case unreachable(String)
    /// The collector did not answer in time.
    case timedOut
    /// This collector does not serve the route yet.
    case notServed
    /// It answered with an error status.
    case status(Int)
    /// It answered 200 with a body this app cannot read.
    case undecodable(String)

    init(_ error: URLError) {
        switch error.code {
        case .timedOut:
            self = .timedOut
        default:
            self = .unreachable(Self.reason(for: error.code, host: error.failingURL?.host(), fallback: error.localizedDescription))
        }
    }

    /// Why no connection was made, where the system's own sentence would mislead. Off the LAN the
    /// collector is a tailnet name with a renewed certificate (docs/mobile/ACCESS.md), and the
    /// failures that path has are these: the tailnet is not connected, or the certificate lapsed.
    /// On the LAN, iOS reports an app the person has not allowed on the local network as a device
    /// that is offline.
    static func reason(for code: URLError.Code, host: String?, fallback: String) -> String {
        switch code {
        case .serverCertificateHasBadDate, .serverCertificateNotYetValid:
            "The collector's certificate has expired or is not valid yet."
        case .serverCertificateUntrusted, .serverCertificateHasUnknownRoot:
            "The collector's certificate is not one this device trusts, or it is for another name."
        case .secureConnectionFailed:
            "No secure connection could be made. The address may not be the collector's HTTPS port."
        case .cannotFindHost, .dnsLookupFailed:
            if let host, host.lowercased().hasSuffix(".ts.net") {
                "\(host) was not found. It is a tailnet name: is Tailscale connected on this device?"
            } else {
                fallback
            }
        case .notConnectedToInternet:
            if let host, CollectorEndpoint.plain(host) == .privateLAN {
                "This device is offline, or CI Fleet is not allowed on the local network: Settings, Privacy & Security, Local Network."
            } else {
                fallback
            }
        default:
            fallback
        }
    }
}
