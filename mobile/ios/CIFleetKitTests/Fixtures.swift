import Foundation
import XCTest

/// The contract fixtures (mobile/contract/fixtures), bundled as a folder. The collector's own
/// test keeps them current; these tests fail when a field the apps need is gone or retyped.
enum Fixtures {
    static let folder: URL = {
        let bundle = Bundle(for: Marker.self)
        guard let url = bundle.url(forResource: "fixtures", withExtension: nil) else {
            fatalError("the contract fixtures are not in the test bundle")
        }
        return url
    }()

    static func data(_ name: String) throws -> Data {
        try Data(contentsOf: folder.appendingPathComponent(name + ".json"))
    }

    static func decode<Value: Decodable>(_ type: Value.Type, _ name: String) throws -> Value {
        try JSONDecoder().decode(type, from: data(name))
    }

    /// The scenario's pinned collector clock (index.json `now`).
    static func now() throws -> Int {
        struct Index: Decodable { let now: Int; let fixtures: [String: String] }
        return try decode(Index.self, "index").now
    }

    static func names() throws -> [String] {
        struct Index: Decodable { let fixtures: [String: String] }
        return try decode(Index.self, "index").fixtures.keys.sorted()
    }

    private final class Marker {}
}
