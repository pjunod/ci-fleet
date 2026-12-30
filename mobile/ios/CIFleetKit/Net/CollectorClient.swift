import Foundation

/// One answer from the collector, with the two instants that date it.
public struct Reading<Value: Sendable>: Sendable {
    public var value: Value
    /// The collector's clock when it answered (`X-CI-Fleet-Now`).
    public var now: Int?
    /// When the collector built what it reduced the value from (`X-CI-Fleet-Generated`).
    public var generated: Int?
    /// The collector answered 304: the value is the one already held.
    public var unchanged: Bool
}

/// What carries a request. `URLSession` in the app; a recorded exchange in tests.
public protocol Transport: Sendable {
    func send(_ request: URLRequest) async throws -> (Data, HTTPURLResponse)
}

public struct SessionTransport: Transport {
    let session: URLSession

    /// The collector answers every route itself and redirects nowhere. Plain HTTP was allowed only
    /// when its address was accepted (`CollectorEndpoint`), and a redirect would leave that rule
    /// behind, so none is followed: the 3xx is the answer, an error status like any other.
    private final class NoRedirects: NSObject, URLSessionTaskDelegate {
        func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                        newRequest request: URLRequest) async -> URLRequest? {
            nil
        }
    }

    /// - Parameter timeout: shorter than the poll interval, so a hung collector is a missed poll
    ///   and not a queue of requests.
    public init(timeout: TimeInterval = 4) {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.timeoutIntervalForRequest = timeout
        configuration.timeoutIntervalForResource = timeout
        configuration.waitsForConnectivity = false
        // The client revalidates itself (If-None-Match) and keeps the decoded value, so nothing
        // the collector says is written to disk and no stale copy is ever served for a failure.
        configuration.urlCache = nil
        configuration.requestCachePolicy = .reloadIgnoringLocalCacheData
        configuration.httpCookieStorage = nil
        session = URLSession(configuration: configuration, delegate: NoRedirects(), delegateQueue: nil)
    }

    public func send(_ request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let (data, response) = try await session.data(for: request)
        guard let http = response as? HTTPURLResponse else { throw URLError(.badServerResponse) }
        return (data, http)
    }
}

/// Reads from one collector. Reads carry no credential.
public actor CollectorClient {
    public let endpoint: CollectorEndpoint
    private let transport: Transport
    private var held: [URL: (tag: String, value: any Sendable, generated: Int?)] = [:]

    public init(endpoint: CollectorEndpoint, transport: Transport = SessionTransport()) {
        self.endpoint = endpoint
        self.transport = transport
    }

    /// What needs a person now. `actor` narrows the in-flight controls to one operator's.
    public func attention(actor: String? = nil) async throws(CollectorError) -> Reading<Attention> {
        let query = actor.map { [URLQueryItem(name: "actor", value: $0)] } ?? []
        var reading: Reading<Attention> = try await get(endpoint.url("/api/attention", query: query))
        reading.generated = reading.generated ?? reading.value.generated
        return reading
    }

    /// Any JSON read the collector serves, by its path. Reads carry no credential.
    public func read<Value: Decodable & Sendable>(_ path: String, query: [URLQueryItem] = [],
                                                   as type: Value.Type = Value.self) async throws(CollectorError)
        -> Reading<Value> {
        try await get(endpoint.url(path, query: query))
    }

    /// A JSON read with a validator: a 304 returns the value already held, dated by the new answer.
    func get<Value: Decodable & Sendable>(_ url: URL) async throws(CollectorError) -> Reading<Value> {
        var request = URLRequest(url: url)
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        let cached = held[url]
        if let cached, cached.value is Value {
            request.setValue(cached.tag, forHTTPHeaderField: "If-None-Match")
        }
        let data: Data, response: HTTPURLResponse
        do {
            (data, response) = try await transport.send(request)
        } catch let error as URLError {
            throw CollectorError(error)
        } catch {
            throw .unreachable(error.localizedDescription)
        }
        let now = response.value(forHTTPHeaderField: "X-CI-Fleet-Now").flatMap(Int.init)
        let generated = response.value(forHTTPHeaderField: "X-CI-Fleet-Generated").flatMap(Int.init)
        switch response.statusCode {
        case 304:
            guard let cached, let value = cached.value as? Value else { throw .status(304) }
            held[url] = (cached.tag, cached.value, generated ?? cached.generated)
            return Reading(value: value, now: now, generated: generated ?? cached.generated, unchanged: true)
        case 200:
            let value: Value
            do {
                value = try JSONDecoder().decode(Value.self, from: data)
            } catch {
                throw .undecodable(String(describing: error))
            }
            if let tag = response.value(forHTTPHeaderField: "ETag") {
                held[url] = (tag, value, generated)
            } else {
                held[url] = nil
            }
            return Reading(value: value, now: now, generated: generated, unchanged: false)
        case 404:
            throw .notServed
        default:
            throw .status(response.statusCode)
        }
    }
}
