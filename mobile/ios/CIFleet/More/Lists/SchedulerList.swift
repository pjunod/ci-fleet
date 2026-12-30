import CIFleetKit
import SwiftUI

struct SchedulerList: View {
    var body: some View {
        FleetScreen(needs: { fleet in [fleet.scheduler] }) { fleet, clock in
            if let view = fleet.scheduler.value {
                if !view.configured {
                    EmptyRow(text: "No Firecracker scheduler is configured on this collector.", glyph: .ring,
                             tone: .neutral)
                } else if let controller = view.controller {
                    ReadLine(text: "The controller last reported \(clock.since(view.received)) ago.")
                    SectionHeading(title: "Controller")
                    Fact(name: "Mode", value: controller.mode ?? "–", mono: false)
                    Fact(name: "Generation", value: count(controller.generation))
                    if let phase = controller.lease?.phase { Fact(name: "Lease", value: phase, mono: false) }
                    if let status = controller.decision?.status {
                        Fact(name: "Last decision", value: status.replacingOccurrences(of: "_", with: " "), mono: false)
                    }
                    hosts(controller.hosts ?? [], clock)
                    queue(controller.queueStatus, clock)
                } else {
                    ReadLine(text: "A scheduler is configured.")
                    EmptyRow(text: "The controller has not reported yet.", glyph: .ring, tone: .neutral)
                }
            }
        }
    }

    @ViewBuilder
    private func hosts(_ hosts: [SchedulerView.Host], _ clock: Clock) -> some View {
        SectionHeading(title: "Hosts", trailing: "\(hosts.count)")
        if hosts.isEmpty { EmptyRow(text: "The controller reports no host.", glyph: .ring, tone: .neutral) }
        ForEach(hosts) { host in
            let ready = host.health == "reachable" && host.enabled == true
            ItemRow(glyph: ready ? .dot : .triangle, tone: ready ? .blue : .orange, title: host.name, mono: true,
                    details: [[host.health, host.enabled == false ? "disabled" : nil,
                               host.drain.flatMap { $0 == "none" ? nil : $0 }]
                        .compactMap { $0 }.joined(separator: " · "),
                              "available " + vector(host.available), "reserved " + vector(host.reserved)],
                    trailing: host.validUntil.map { "valid \(clock.until($0))" })
        }
    }

    private func vector(_ value: SchedulerView.Vector?) -> String {
        guard let value else { return "not reported" }
        let memory = value.memoryMiB.map { Format.gib(mib: $0) } ?? "–"
        return "\(count(value.vcpus)) vCPU · \(memory)"
    }

    @ViewBuilder
    private func queue(_ status: SchedulerView.QueueStatus?, _ clock: Clock) -> some View {
        SectionHeading(title: "Queue", trailing: status?.observedAt.map { "observed \(clock.since($0)) ago" })
        if let attempts = status?.attempts {
            if attempts.isEmpty { EmptyRow(text: "No attempt is waiting on the scheduler.") }
            let byState = Dictionary(grouping: attempts) { $0.state ?? "unknown" }
            ForEach(byState.keys.sorted(), id: \.self) { state in
                Fact(name: state.replacingOccurrences(of: "_", with: " "), value: count(byState[state]?.count))
            }
        } else {
            EmptyRow(text: "The controller sent no queue observation.", glyph: .ring, tone: .neutral)
        }
    }
}
