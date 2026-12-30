import XCTest
@testable import CIFleetKit

/// A transport that answers from a script and records what it was asked.
final class Recorded: Transport, @unchecked Sendable {
    typealias Answer = Result<(Int, [String: String], Data), URLError>

    private let lock = NSLock()
    private var answers: [Answer]
    private(set) var requests: [URLRequest] = []

    init(_ answers: [Answer]) { self.answers = answers }

    func send(_ request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let answer: Answer = lock.withLock {
            requests.append(request)
            return answers.isEmpty ? .failure(URLError(.cannotConnectToHost)) : answers.removeFirst()
        }
        let (status, headers, data) = try answer.get()
        let response = HTTPURLResponse(url: request.url!, statusCode: status, httpVersion: "HTTP/1.1", headerFields: headers)!
        return (data, response)
    }

    var asked: [URLRequest] { lock.withLock { requests } }
}

final class EndpointTests: XCTestCase {
    func testHTTPSAnywhereAndHTTPOnlyOnTheOperatorsOwnNetwork() throws {
        XCTAssertEqual(try CollectorEndpoint(" https://fleet.example.ts.net:8443/ ").base.absoluteString,
                       "https://fleet.example.ts.net:8443")
        for local in ["http://127.0.0.1:8791", "http://localhost:8791", "http://[::1]:8791", "http://127.8.9.10", "http://LOCALHOST"] {
            XCTAssertEqual(try CollectorEndpoint(local).reach, .loopback, local)
        }
        // The collector's LAN, as its own operator transport lists it.
        for lan in ["http://192.168.50.25:8080", "http://10.0.2.2:8792", "http://172.16.0.1", "http://172.31.255.254",
                    "http://[fd7a:115c:a1e0::1]:8080"] {
            let endpoint = try CollectorEndpoint(lan)
            XCTAssertEqual(endpoint.reach, .privateLAN, lan)
            XCTAssertTrue(endpoint.carriesToken, lan)
        }
        XCTAssertEqual(try CollectorEndpoint("http://127.0.0.1:8790/").base.absoluteString, "http://127.0.0.1:8790")
        XCTAssertEqual(try CollectorEndpoint("http://[FD7A:115c:a1e0::1]:8080").base.absoluteString.lowercased(), "http://[fd7a:115c:a1e0::1]:8080")
        // A tailnet address is read over plain HTTP; the collector takes no token there, so none is sent.
        for tailnet in ["http://100.64.0.1:8080", "http://100.127.255.254"] {
            let endpoint = try CollectorEndpoint(tailnet)
            XCTAssertEqual(endpoint.reach, .tailnet, tailnet)
            XCTAssertFalse(endpoint.carriesToken, tailnet)
        }
        XCTAssertTrue(try CollectorEndpoint("https://100.64.0.1:8443").carriesToken)
        XCTAssertEqual(try CollectorEndpoint("https://fleet.example.ts.net:8443").reach, .https)
        for remote in ["http://8.8.8.8", "http://172.32.0.1", "http://172.15.0.1", "http://100.63.0.1", "http://100.128.0.1",
                       "http://192.169.0.1", "http://[2001:db8::1]", "http://[fe80::1]", "http://127.0.0.1.example.com",
                       "http://fleet.example.ts.net", "http://host3.local", "http://192.168.4", "http://192.0.2.256",
                       // A name under `.localhost` is a name: only `localhost` itself and the loopback addresses are this device.
                       "http://fixture.localhost", "http://evil.example.localhost:8791", "http://localhost.example.com"] {
            XCTAssertThrowsError(try CollectorEndpoint(remote), remote) { XCTAssertEqual($0 as? CollectorEndpoint.Invalid, .needsHTTPS) }
        }
        // A name typed without a scheme is HTTPS; nothing typed that way is ever plain HTTP.
        for (typed, origin) in [("host3.example.ts.net:8443", "https://host3.example.ts.net:8443"), ("host3", "https://host3"),
                                ("127.0.0.1:8791", "https://127.0.0.1:8791"), ("HTTPS://Fleet.Example.ts.net", "https://Fleet.Example.ts.net")] {
            XCTAssertEqual(try CollectorEndpoint(typed).base.absoluteString, origin, typed)
        }
        for junk in ["", "  ", "ftp://host", "https://user@host", "https://host/path", "https://host?x=1", "host/path", "user@host"] {
            XCTAssertThrowsError(try CollectorEndpoint(junk), junk) { XCTAssertEqual($0 as? CollectorEndpoint.Invalid, .notAURL) }
        }
        XCTAssertEqual(try CollectorEndpoint("https://fixture.localhost").reach, .https)
    }

    /// The same list as `EndpointTest.aHostIsANameOrAnAddressAndAPortIsAPort` on Android.
    func testAHostIsANameOrAnAddressAndAPortIsAPort() throws {
        // An escape, a character no host name has, or a port no client can dial: none is an address, over either scheme.
        let junk = ["http://evil.example%2f.localhost", "http://10.0.0.1%2f", "https://host%41", "http://[::1%25en0]:8791",
                    "http://10.0.0.1:99999", "http://10.0.0.1:0", "https://fleet.example.ts.net:65536", "http://10.0.0.1:99999999999",
                    "https://ex_ample.com", "https://-a.example", "https://a-.example", "https://exa mple.com", "https://höst.example", "https://a..b"]
        for text in junk {
            XCTAssertThrowsError(try CollectorEndpoint(text), text) { XCTAssertEqual($0 as? CollectorEndpoint.Invalid, .notAURL, text) }
        }
        XCTAssertEqual(try CollectorEndpoint("http://10.0.0.1:65535").base.absoluteString, "http://10.0.0.1:65535")
        XCTAssertEqual(try CollectorEndpoint("http://10.0.0.1:1").base.absoluteString, "http://10.0.0.1:1")
        XCTAssertEqual(try CollectorEndpoint("https://HOST3-b.tail1234.ts.net").base.absoluteString.lowercased(), "https://host3-b.tail1234.ts.net")
    }
}

final class TokenTextTests: XCTestCase {
    /// The same lists as `TransportTest.aTokenIsPrintableASCIIWithNoSpace` on Android.
    func testATokenIsPrintableASCIIWithNoSpace() {
        for token in ["fixture", "0123456789abcdef0123456789abcdef01234567", "a-b_c.d~e"] { XCTAssertTrue(ControlClient.isToken(token), token) }
        for junk in ["", "two words", "line\nbreak", "tab\there", "caf\u{e9}", "nul\u{0}", "del\u{7f}"] {
            XCTAssertFalse(ControlClient.isToken(junk), junk)
        }
    }
}

final class ConnectionFailureTests: XCTestCase {
    func testTheOffLANFailuresAreSaidAsWhatTheyAre() {
        func said(_ code: URLError.Code, _ host: String? = "host3.example.ts.net") -> String {
            CollectorError.reason(for: code, host: host, fallback: "the system's sentence")
        }
        XCTAssertEqual(said(.serverCertificateHasBadDate), "The collector's certificate has expired or is not valid yet.")
        XCTAssertEqual(said(.serverCertificateNotYetValid), said(.serverCertificateHasBadDate))
        XCTAssertEqual(said(.serverCertificateUntrusted), "The collector's certificate is not one this device trusts, or it is for another name.")
        XCTAssertEqual(said(.serverCertificateHasUnknownRoot), said(.serverCertificateUntrusted))
        XCTAssertTrue(said(.secureConnectionFailed).hasPrefix("No secure connection"))
        XCTAssertEqual(said(.cannotFindHost), "host3.example.ts.net was not found. It is a tailnet name: is Tailscale connected on this device?")
        XCTAssertEqual(said(.cannotFindHost, "fleet.example.com"), "the system's sentence")
        XCTAssertEqual(said(.cannotFindHost, nil), "the system's sentence")
        XCTAssertEqual(said(.cannotConnectToHost), "the system's sentence")
        // iOS reports a refused local-network grant as being offline; on the collector's LAN both are said.
        XCTAssertTrue(said(.notConnectedToInternet, "127.0.0.1").contains("Local Network"))
        XCTAssertEqual(said(.notConnectedToInternet), "the system's sentence")
        XCTAssertEqual(said(.notConnectedToInternet, "100.64.0.1"), "the system's sentence")
        XCTAssertEqual(CollectorError(URLError(.timedOut)), .timedOut)
        XCTAssertEqual(CollectorError(URLError(.serverCertificateUntrusted)),
                       .unreachable("The collector's certificate is not one this device trusts, or it is for another name."))
    }
}

/// The real session against the fixture's HTTPS listener (`tests/coordination_fixture.py --tls`,
/// docs/mobile/ACCESS.md). It runs when the listeners are named, and is skipped otherwise:
///
///     TEST_RUNNER_CIFLEET_TLS_URL=https://localhost:8794            # its authority trusted by the simulator
///     TEST_RUNNER_CIFLEET_TLS_UNTRUSTED_URL=https://localhost:8796  # a fixture under another authority
final class LiveTLSTests: XCTestCase {
    private func endpoint(_ name: String) throws -> CollectorEndpoint {
        guard let url = ProcessInfo.processInfo.environment[name], !url.isEmpty else {
            throw XCTSkip("no \(name): no TLS fixture to reach")
        }
        let endpoint = try CollectorEndpoint(url)
        XCTAssertEqual(endpoint.base.scheme, "https")
        return endpoint
    }

    func testReadsAndASignInArriveOverTLSUnderATrustedAuthority() async throws {
        let endpoint = try endpoint("CIFLEET_TLS_URL")
        let reading = try await CollectorClient(endpoint: endpoint).attention()
        XCTAssertNotNil(reading.value.counts)
        XCTAssertNotNil(reading.now, "the collector's own clock came with the answer")
        let who = try await ControlClient(endpoint: endpoint).whoami(token: "fixture")
        XCTAssertEqual([who.login, who.address], ["sam", "127.0.0.1"])
        XCTAssertTrue(who.canWrite)
    }

    func testAnAuthorityTheDeviceDoesNotTrustIsRefusedBeforeAnythingIsSent() async throws {
        let endpoint = try endpoint("CIFLEET_TLS_UNTRUSTED_URL")
        let untrusted = CollectorError.unreachable("The collector's certificate is not one this device trusts, or it is for another name.")
        do {
            _ = try await CollectorClient(endpoint: endpoint).attention()
            XCTFail("a certificate from an unknown authority was accepted")
        } catch {
            XCTAssertEqual(error, untrusted)
        }
        do {
            _ = try await ControlClient(endpoint: endpoint).whoami(token: "fixture")
            XCTFail("a token was sent to a collector whose certificate is not trusted")
        } catch {
            XCTAssertEqual(error, untrusted)
        }
    }
}

final class ClientTests: XCTestCase {
    private func client(_ answers: [Recorded.Answer]) throws -> (CollectorClient, Recorded) {
        let transport = Recorded(answers)
        return (CollectorClient(endpoint: try CollectorEndpoint("http://127.0.0.1:8791"), transport: transport), transport)
    }

    func testA304ReturnsTheHeldValueDatedByTheNewAnswer() async throws {
        let body = try Fixtures.data("attention")
        let (client, transport) = try client([
            .success((200, ["ETag": "W/\"abc\"", "X-CI-Fleet-Now": "1000", "X-CI-Fleet-Generated": "996"], body)),
            .success((304, ["ETag": "W/\"abc\"", "X-CI-Fleet-Now": "1005", "X-CI-Fleet-Generated": "1001"], Data())),
        ])
        let first = try await client.attention()
        let second = try await client.attention()

        XCTAssertEqual([first.unchanged, second.unchanged], [false, true])
        XCTAssertEqual(second.value, first.value)
        XCTAssertEqual([first.now, first.generated, second.now, second.generated], [1000, 996, 1005, 1001])
        XCTAssertNil(transport.asked[0].value(forHTTPHeaderField: "If-None-Match"))
        XCTAssertEqual(transport.asked[1].value(forHTTPHeaderField: "If-None-Match"), "W/\"abc\"")
        XCTAssertNil(transport.asked[1].value(forHTTPHeaderField: "Authorization"), "reads carry no credential")
        XCTAssertEqual(transport.asked[0].url?.absoluteString, "http://127.0.0.1:8791/api/attention")
    }

    func testGeneratedFallsBackToTheBodyAndTheActorIsAQuery() async throws {
        let (client, transport) = try client([.success((200, [:], try Fixtures.data("attention-actor")))])
        let reading = try await client.attention(actor: "sam")
        XCTAssertEqual(reading.generated, reading.value.generated)
        XCTAssertNil(reading.now)
        XCTAssertEqual(transport.asked[0].url?.query(), "actor=sam")
    }

    func testFailuresAreTheCasesTheScreenTellsApart() async throws {
        let outcomes: [(Recorded.Answer, CollectorError)] = [
            (.failure(URLError(.timedOut)), .timedOut),
            (.success((404, [:], Data())), .notServed),
            (.success((503, [:], Data())), .status(503)),
            (.success((304, [:], Data())), .status(304)),
        ]
        for (answer, expected) in outcomes {
            let (client, _) = try client([answer])
            do {
                _ = try await client.attention()
                XCTFail("expected \(expected)")
            } catch {
                XCTAssertEqual(error, expected)
            }
        }
        for (answer, check) in [(Recorded.Answer.failure(URLError(.cannotConnectToHost)), "unreachable"),
                                (.success((200, [:], Data("[]".utf8))), "undecodable")] {
            let (client, _) = try client([answer])
            do {
                _ = try await client.attention()
                XCTFail("expected \(check)")
            } catch {
                XCTAssertTrue(String(describing: error).hasPrefix(check), "\(error)")
            }
        }
    }
}
