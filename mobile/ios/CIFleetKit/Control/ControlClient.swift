import Foundation

/// Who the collector says a token is (`POST /api/whoami`).
public struct Operator: Codable, Equatable, Sendable {
    public var login: String
    /// The account may operate the fleet; a read-only one signs in and is refused every control.
    public var canWrite: Bool
    public var org: String?
    /// The address the collector saw this device at.
    public var address: String?
    /// The collector takes controls from that address.
    public var addressAllowed: Bool?

    enum CodingKeys: String, CodingKey {
        case login, org, address
        case canWrite = "can_write"
        case addressAllowed = "address_allowed"
    }
}

/// The writes to one collector. Every one carries the operator's token, so every one goes only to
/// an HTTPS origin, to this device or to a private LAN address: the rule `CollectorEndpoint` is
/// built on, checked again here because this is where a token leaves.
public struct ControlClient: Sendable {
    public let endpoint: CollectorEndpoint
    private let transport: Transport

    /// - Parameter transport: writes wait longer than reads; cancelling a run asks the forge.
    public init(endpoint: CollectorEndpoint, transport: Transport = SessionTransport(timeout: 15)) {
        self.endpoint = endpoint
        self.transport = transport
    }

    /// Whether text can be a token at all: printable ASCII with no space in it. Anything else (a line
    /// break pasted with it, a letter outside ASCII) cannot be written in a header, so it is refused
    /// where it is typed and never kept.
    public static func isToken(_ text: String) -> Bool {
        !text.isEmpty && text.unicodeScalars.allSatisfy { (0x21...0x7e).contains($0.value) }
    }

    /// The collector's answer whatever its status; throws only when no answer arrived.
    public func post(_ path: String, body: [String: JSONValue], token: String) async throws(CollectorError) -> ControlAnswer {
        try await post(path, body: body, authorization: "token " + token)
    }

    /// A write with any credential the collector takes: the operator's (`token …`) or, for this
    /// device's own push registration, the device's (`Device …`). The same rule holds for both:
    /// neither is sent where the collector takes none.
    public func post(_ path: String, body: [String: JSONValue], authorization: String) async throws(CollectorError) -> ControlAnswer {
        guard endpoint.carriesToken else {
            throw .unreachable("A token is sent only over HTTPS, to this device or to a private LAN address: the collector takes one nowhere else.")
        }
        var request = URLRequest(url: endpoint.url(path))
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        request.setValue(authorization, forHTTPHeaderField: "Authorization")
        request.httpBody = try? JSONEncoder().encode(body)
        do {
            let (data, response) = try await transport.send(request)
            return ControlAnswer(status: response.statusCode, body: try? JSONDecoder().decode(JSONValue.self, from: data))
        } catch let error as URLError {
            throw CollectorError(error)
        } catch {
            throw .unreachable(error.localizedDescription)
        }
    }

    public func send(_ request: ControlRequest, token: String) async throws(CollectorError) -> ControlAnswer {
        try await post(request.path, body: request.payload, token: token)
    }

    /// Who the token is. A token the forge rejects is `.status(401)`.
    public func whoami(token: String) async throws(CollectorError) -> Operator {
        let answer = try await post("/api/whoami", body: [:], token: token)
        guard answer.status == 200, let body = answer.body, let data = try? JSONEncoder().encode(body),
              let who = try? JSONDecoder().decode(Operator.self, from: data) else {
            throw answer.status == 200 ? .undecodable("whoami") : .status(answer.status)
        }
        return who
    }

    /// Has the collector forget what the forge said about the token.
    public func signOut(token: String) async throws(CollectorError) {
        let answer = try await post("/api/signout", body: [:], token: token)
        if answer.status == 404 { throw .notServed }
        if answer.status != 200 { throw .status(answer.status) }
    }
}
