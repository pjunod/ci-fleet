import XCTest
@testable import CIFleetKit

/// What the iPad screens derive on the device: the sidebar's places, the capacity matrix and the
/// per-host utilisation bars, from the contract fixtures.
final class PadTests: XCTestCase {
    func testEveryPlaceIsADestinationOrOneOfMoresLists() throws {
        XCTAssertEqual(Place.primary + Place.more, Place.allCases)
        for place in Place.allCases {
            XCTAssertEqual(Place(destination: place.link.destination, path: place.link.path), place, place.rawValue)
        }
        XCTAssertEqual(Set(Place.allCases.compactMap(\.list)), Set(MoreList.allCases), "every list has a place")
        XCTAssertNil(Place(destination: .more, path: []), "More's root is the account, not a place")
        // A link pushed further still belongs to its place.
        XCTAssertEqual(Place(destination: .fleet, path: [.host("host2"), .action("a")]), .fleet)
        XCTAssertEqual(Deeplink("more/capacity").flatMap { Place(destination: $0.destination, path: $0.path) }, .capacity)
        let counts = try Fixtures.decode(Attention.self, "attention").counts
        XCTAssertEqual(Place.allCases.map { $0.count(counts) },
                       [3, nil, nil, 7, nil, nil, 2, 1, nil, nil, nil, nil], "Now 3, Jobs 7, Operations 2, Coordination 1")
    }

    func testFleetsDetailFallsBackFromThreeColumnsToOneToPushing() {
        // The renderings' 1180 points less the 330-point sidebar: today's layout, 310 and 232.
        XCTAssertEqual(PadFleetLayout.resolve(width: 850), .init(mode: .beside, list: 310, aside: 232))
        XCTAssertEqual(PadFleetLayout.twoColumnMinimum, 844)
        XCTAssertEqual(PadFleetLayout.resolve(width: 844).aside, 232)
        XCTAssertEqual(PadFleetLayout.resolve(width: 843.5), .init(mode: .beside, list: 310, aside: nil), "the host in one column")
        XCTAssertEqual(PadFleetLayout.besideMinimum, 631)
        XCTAssertEqual(PadFleetLayout.resolve(width: 631).mode, .beside)
        XCTAssertEqual(PadFleetLayout.resolve(width: 630).mode, .pushed, "the list alone, the host pushed")
        XCTAssertEqual(PadFleetLayout.resolve(width: 0).mode, .pushed)
        // Sidebar put away: the renderings' 341 and 251.
        XCTAssertEqual(PadFleetLayout.resolve(width: 1180), .init(mode: .beside, list: 341, aside: 251))
        XCTAssertEqual(PadFleetLayout.resolve(width: 893).list, 310)
        XCTAssertEqual(PadFleetLayout.resolve(width: 894).list, 341)
        // Whatever is left to the host's first column is never under its minimum.
        for width in stride(from: 631.0, through: 1400.0, by: 1.0) {
            let layout = PadFleetLayout.resolve(width: width)
            let host = width - layout.list - 1 - (layout.aside.map { $0 + 1 } ?? 0)
            XCTAssertGreaterThanOrEqual(host, layout.aside == nil ? 320 : 300, "\(width)")
        }
    }

    private func matrix(_ capacity: String = "capacity") throws -> CapacityMatrix {
        CapacityMatrix(snapshot: try Fixtures.decode(Snapshot.self, "snapshot"),
                       overflow: try Fixtures.decode(OverflowStatus.self, "overflow"),
                       capacity: try Fixtures.decode(CapacityView.self, capacity))
    }

    func testTheMatrixReadsEachLaneOnEachHost() throws {
        let matrix = try matrix()
        XCTAssertEqual(matrix.columns.map(\.title), ["host1", "host2", "host3", "rack1", "ws1", "AWS"], "by name, the scaler's last")
        XCTAssertEqual(matrix.rows.map(\.id), ["ci-nonvoter-heavy-amd64", "general · incus", "ci-nonvoter-compile-amd64",
                                               "ci-nonvoter-store", "high-cpu"], "most runners first, then by name")
        func cell(_ lane: String, _ host: String) -> String? {
            matrix.rows.first { $0.id == lane }?.cells[host].map { "\($0.text) \($0.state.rawValue)" }
        }
        XCTAssertEqual(cell("general · incus", "host1"), "2/2 busy")
        XCTAssertEqual(cell("general · incus", "host2"), "0/1 drained")
        XCTAssertNil(cell("general · incus", "host3"), "a host that offers the lane nothing has no cell")
        XCTAssertEqual(cell("ci-nonvoter-heavy-amd64", "host2"), "1/1 drainRequested", "draining, and still busy")
        XCTAssertEqual(cell("ci-nonvoter-heavy-amd64", "host3"), "1/1 busy")
        XCTAssertEqual(cell("ci-nonvoter-compile-amd64", "host2"), "0/1 idle")
        XCTAssertEqual(cell("ci-nonvoter-store", "rack1"), "0/1 offline")
        XCTAssertEqual(cell("high-cpu", "ws1"), "? notObserved", "a silent host's forge-derived 0 is not shown as idle")
        // The scaler's pool carries the heavy and compile labels: one of its two VMs is busy, of four it may run.
        XCTAssertEqual(cell("ci-nonvoter-heavy-amd64", "aws"), "1/4 busy")
        XCTAssertEqual(cell("ci-nonvoter-compile-amd64", "aws"), "1/4 busy")
        XCTAssertNil(cell("general · incus", "aws"))
        XCTAssertEqual(matrix.rows.first { $0.id == "ci-nonvoter-store" }?.independence, .unknown,
                       "the morning's collector cannot name the host behind store-01")
    }

    func testIndependentHostsComeFromCapacityWhereItKnowsThem() throws {
        let store = try XCTUnwrap(try matrix("recovery-capacity").rows.first { $0.id == "ci-nonvoter-store" })
        XCTAssertEqual(store.independence, .partly(online: 0, known: 1), "hangs on one host, and it is offline")
    }

    func testAStaleStatusFromTheScalerLeavesItsColumnEmpty() throws {
        var overflow = try Fixtures.decode(OverflowStatus.self, "overflow")
        overflow.live = false
        let matrix = CapacityMatrix(snapshot: try Fixtures.decode(Snapshot.self, "snapshot"), overflow: overflow, capacity: nil)
        XCTAssertNil(matrix.rows.first { $0.id == "ci-nonvoter-heavy-amd64" }?.cells["aws"])
        XCTAssertNil(matrix.rows.first?.independence)
    }

    func testUtilisationIsTwentyFourHoursEndingNow() throws {
        let capacity = try Fixtures.decode(CapacityView.self, "capacity")
        let now = try Fixtures.now()
        let host1 = try XCTUnwrap(capacity.utilisation(host: "host1", now: now))
        XCTAssertEqual(host1.hours.count, 24)
        XCTAssertEqual(host1.from, now - now % 3600 - 23 * 3600)
        XCTAssertEqual(Array(host1.hours.suffix(3)), [0.0, 0.25, 1.0])
        XCTAssertEqual(Array(host1.full.suffix(3)), [false, false, true])
        XCTAssertEqual(host1.hoursAtCapacity, 1)
        XCTAssertNil(host1.hours[0], "nothing was sampled a day ago")
        let rack1 = try XCTUnwrap(capacity.utilisation(host: "rack1", now: now))
        XCTAssertNil(rack1.hours[23], "its only runner offered no slot this hour")
        XCTAssertEqual(rack1.hoursAtCapacity, 0, "an hour with no slot is not an hour at capacity")
        XCTAssertNil(capacity.utilisation(host: "nowhere", now: now))
    }

    func testTheScalersStatusForTheCapacityPanel() throws {
        let overflow = try Fixtures.decode(OverflowStatus.self, "overflow")
        XCTAssertEqual(overflow.pools?.first?.labels, ["ci-nonvoter-heavy-amd64", "ci-nonvoter-compile-amd64"])
        XCTAssertEqual(overflow.vms?.map(\.state), ["busy", "ready"])
        XCTAssertEqual(overflow.vms?.last?.idleSince.map { try! Fixtures.now() - Int($0) }, 360, "idle 6 min")
        XCTAssertEqual(overflow.config?.idleLimit, 1200)
        XCTAssertEqual(overflow.spend?.ceiling, 400)
        XCTAssertEqual(try Fixtures.decode(SupervisorView.self, "supervisor").policy?.mode, "observe")
    }
}
