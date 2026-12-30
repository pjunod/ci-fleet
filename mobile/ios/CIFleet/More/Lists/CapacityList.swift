import CIFleetKit
import SwiftUI

struct CapacityList: View {
    var body: some View {
        FleetScreen(needs: { fleet in [fleet.capacity, fleet.snapshot, fleet.overflow] }) { fleet, clock in
            let capacity = fleet.capacity.value
            if let capacity {
                ReadLine(text: "Capacity as observed \(clock.since(capacity.observedAt)) ago"
                    + (capacity.current == false ? ", not current." : "."))
                CapacitySections.totals(capacity)
            }
            if let snapshot = fleet.snapshot.value { CapacitySections.pools(snapshot.pools) }
            if let capacity { CapacitySections.selectors(capacity) }
            if let overflow = fleet.overflow.value { CapacitySections.overflow(overflow, clock) }
        }
    }
}

/// Capacity's sections, shared by the phone's list and the iPad screen's segments.
@MainActor
enum CapacitySections {

    @ViewBuilder
    static func totals(_ capacity: CapacityView) -> some View {
        SectionHeading(title: "Fleet totals")
        if let totals = capacity.totals {
            Fact(name: "Registered", value: count(totals.registered))
            Fact(name: "Online registrations", value: count(totals.onlineRegistrations))
            Fact(name: "Service slots observed", value: count(totals.observedServiceSlots))
            Fact(name: "Slots known busy / free",
                 value: "\(count(totals.knownBusySlots)) / \(count(totals.knownFreeSlots))")
        } else {
            EmptyRow(text: "The collector sent no totals.", glyph: .ring, tone: .neutral)
        }
        if let note = capacity.nonadditive {
            Text(note).fleetFont(.detail).foregroundStyle(Palette.tertiary)
                .padding(.horizontal, 16).padding(.vertical, 10)
        }
    }

    @ViewBuilder
    static func pools(_ pools: [Snapshot.Pool]) -> some View {
        SectionHeading(title: "Pools", trailing: "\(pools.count)")
        if pools.isEmpty { EmptyRow(text: "No runner pool is configured.", glyph: .ring, tone: .neutral) }
        ForEach(pools) { pool in
            let unsatisfiable = pool.unsatisfiable == true
            let none = (pool.registered ?? 0) > 0 && pool.online == 0
            ItemRow(glyph: unsatisfiable ? .diamond : none ? .triangle : .dot,
                    tone: unsatisfiable || none ? .orange : .blue, title: pool.name, mono: true,
                    details: ["registered \(count(pool.registered)) · online \(count(pool.online)) · "
                        + "slots \(count(pool.busySlots)) busy of \(count(pool.onlineSlots))"
                        + (unsatisfiable ? " · unsatisfiable" : none ? " · none online" : "")],
                    trailing: (pool.waiting ?? 0) > 0
                        ? "\(count(pool.waiting)) waiting · \(Span.text(pool.oldestWait ?? 0))" : nil)
        }
    }

    @ViewBuilder
    static func selectors(_ capacity: CapacityView) -> some View {
        SectionHeading(title: "Selectors", trailing: "\(capacity.items.count)")
        if capacity.items.isEmpty { EmptyRow(text: "No selector has been observed.", glyph: .ring, tone: .neutral) }
        ForEach(capacity.items) { item in
            let ready = (item.readyJobsObserved ?? 0) + (item.readyJobsUncertain ?? 0)
            ItemRow(glyph: ready > 0 ? .ring : .dot, tone: ready > 0 ? .orange : .blue,
                    title: (item.labels ?? []).joined(separator: " · "), mono: true,
                    details: [Format.shortRepo(item.repo) + " · registered \(count(item.registered)) · online "
                        + count(item.onlineRegistrations)
                        + " · ready jobs \(count(item.readyJobsObserved)) seen, \(count(item.readyJobsUncertain)) uncertain"]
                        + (item.recommendation?.nextStep.map { [$0] } ?? []))
        }
    }

    @ViewBuilder
    static func overflow(_ overflow: OverflowStatus, _ clock: Clock) -> some View {
        SectionHeading(title: "AWS overflow")
        let live = overflow.live == true
        ItemRow(glyph: live ? .dot : .ring, tone: live ? .blue : .neutral,
                title: overflow.state.map { "Scaler status \($0)" } ?? "Scaler status not sent",
                details: overflow.reason.map { [$0] } ?? [],
                trailing: overflow.age.map { Span.text($0) })
    }
}
