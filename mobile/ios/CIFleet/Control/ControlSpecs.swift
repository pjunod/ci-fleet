import CIFleetKit
import SwiftUI

/// The confirm sheet for each control: its question, what it does in the owner's terms, the facts
/// the collector has about its target now, and the request each button makes.
@MainActor
enum ControlSpecs {
    /// "operator · 127.0.0.1", and in orange what will make the collector refuse.
    static func signedAs(_ account: Account) -> ConfirmSpec.Fact {
        guard let who = account.who else { return .init(name: "Signed as", value: "not signed in", tone: .orange) }
        let trouble = !who.canWrite ? " · read-only" : who.addressAllowed == false ? " · address not allowed" : ""
        return .init(name: "Signed as", value: (account.signedAs ?? who.login) + trouble, tone: trouble.isEmpty ? .neutral : .orange)
    }

    private static let journaled = "You get an action ID and a journal entry. "

    private static func target(_ runner: Snapshot.Runner) -> ConfirmSpec.Fact {
        .init(name: "Target", value: [runner.name, runner.alias ?? "", runner.vm ?? ""].filter { !$0.isEmpty }.joined(separator: " · "))
    }

    private static func now(_ runner: Snapshot.Runner, probeAge: Int?) -> ConfirmSpec.Fact {
        let state = runner.state
        return .init(name: "Now", value: state.label + (probeAge.map { " · probe \(Span.text($0)) ago" } ?? ""),
                     glyph: state.glyph, tone: state.tone)
    }

    // MARK: - Runners

    static func drain(_ runner: Snapshot.Runner, pool: Snapshot.Pool?, probeAge: Int?, account: Account) -> ConfirmSpec {
        var facts = [target(runner), now(runner, probeAge: probeAge)]
        if let pool, let online = pool.online, let registered = pool.registered {
            facts.append(.init(name: "Pool after",
                               value: "`\(pool.name)` \(max(0, online - (runner.online == true ? 1 : 0))) of \(registered)"))
        }
        facts.append(signedAs(account))
        return ConfirmSpec(
            title: "Drain \(runner.name)?",
            explanation: runner.kind == "incus"
                ? "Writes the pause marker now, so the watchdog leaves the VM alone. The unit is stopped once the guest has "
                    + "no `ACTIONS-TASK` container and no runner child process."
                : "Writes the pause marker now. The runner unit is stopped once its current job is done.",
            facts: facts,
            footnote: journaled + "The runner reads requested until the owning tool confirms it stopped.",
            choices: [.init(title: "Request drain", systemImage: "arrow.down.to.line") {
                .control("drain", target: runner.name, reason: $0, title: "Drain \(runner.name)")
            }])
    }

    static func resume(_ runner: Snapshot.Runner, probeAge: Int?, account: Account) -> ConfirmSpec {
        let cancelling = runner.draining == true
        return ConfirmSpec(
            title: cancelling ? "Cancel the drain of \(runner.name)?" : "Resume \(runner.name)?",
            explanation: cancelling
                ? "Removes the marker. The runner keeps taking jobs; nothing is restarted."
                : "Removes the pause marker and starts the runner unit. Its own start conditions still apply: a hold on "
                    + "the unit keeps it stopped, and the receipt says so.",
            facts: [target(runner), now(runner, probeAge: probeAge), signedAs(account)],
            footnote: journaled + "The runner reads paused until its owner reports the marker gone.",
            choices: [.init(title: cancelling ? "Request resume (cancel drain)" : "Request resume", systemImage: "play") {
                .control("resume", target: runner.name, reason: $0, title: "Resume \(runner.name)")
            }])
    }

    /// The unguarded start of a stopped VM that its host offers.
    static func startVM(_ vm: String, runner: Snapshot.Runner?, account: Account) -> ConfirmSpec {
        var facts = [ConfirmSpec.Fact(name: "Target", value: [runner?.name ?? "", runner?.alias ?? "", vm]
            .filter { !$0.isEmpty }.joined(separator: " · "))]
        if let runner {
            facts.append(.init(name: "Now", value: ["offline", runner.offlineReason ?? ""].filter { !$0.isEmpty }.joined(separator: " · "),
                               glyph: .slashed, tone: .orange))
            if let deferred = runner.startDeferred {
                facts.append(.init(name: "Watchdog", value: "declined" + (deferred.at.map { " \(Format.clock($0))" } ?? "")
                    + (deferred.reason.map { ": \($0)" } ?? ""), tone: .orange))
            }
        }
        facts.append(signedAs(account))
        return ConfirmSpec(
            title: "Start VM \(vm)?",
            explanation: "Asks the host's watchdog to boot the stopped VM. This control is unguarded: no plan checks its "
                + "preconditions, and the watchdog may decline again for the reason it gave.",
            facts: facts,
            footnote: journaled + "A receipt from the watchdog is not the runner online, and the runner online is not a job picked up.",
            choices: [.init(title: "Request start", systemImage: "play") {
                .control("start_vm", target: vm, reason: $0, title: "Start VM \(vm)")
            }])
    }

    /// What `/api/attention` offers on an item: today a VM start.
    static func offered(_ control: Attention.Control, snapshot: Snapshot?, account: Account) -> ConfirmSpec? {
        guard control.action == "start_vm" else { return nil }
        return startVM(control.target, runner: snapshot?.runners.first { $0.name == control.runner }, account: account)
    }

    /// A guarded start. The request quotes the plan as it reads when the button is pressed, so the
    /// collector acts only if nothing changed since.
    static func guardedStart(_ plan: IncidentDetail.Plan, feed: Feed<RecoveryPlan>, clock: Clock, account: Account) -> ConfirmSpec {
        let current = feed.value
        let name = plan.name ?? plan.resourceID
        let refusals = (current?.refusals ?? []).compactMap(\.string)
        return ConfirmSpec(
            title: "Start \(name)?",
            explanation: current?.effect ?? "The plan could not be read, so there is nothing to start.",
            facts: [.init(name: "Plan", value: current.map { "current for \(clock.until($0.validUntil))" } ?? "not read",
                          tone: current == nil ? .orange : .neutral),
                    .init(name: "Policy", value: current?.mode ?? "unknown"),
                    .init(name: "Refusals", value: refusals.isEmpty ? "none" : refusals.joined(separator: ", "),
                          tone: refusals.isEmpty ? .neutral : .orange),
                    signedAs(account)],
            reasonLabel: "Reason (required, journaled with the start)",
            footnote: journaled + "The collector acts only if the plan is unchanged when your request arrives; "
                + "a receipt is not recovery.",
            choices: [.init(title: "Request guarded start", systemImage: "play", needsReason: true) { reason in
                feed.value.flatMap { .recovery(resourceID: plan.resourceID, plan: $0, reason: reason, title: "Start \(name)") }
            }])
    }

    // MARK: - Runs

    static func cancelRun(_ job: Attention.Job, account: Account) -> ConfirmSpec? {
        guard let run = job.runID else { return nil }
        return ConfirmSpec(
            title: "Cancel run \(run)?",
            explanation: "Asks the forge to cancel the run and every job in it, waiting or running. It cannot be undone; "
                + "the run has to be started again.",
            facts: [.init(name: "Run", value: [Format.shortRepo(job.repo), job.pr ?? "", "run \(run)"].filter { !$0.isEmpty }
                        .joined(separator: " · ")),
                    .init(name: "This job", value: job.name),
                    signedAs(account)],
            footnote: journaled + "The forge's answer is the outcome; the jobs leave the queue on the next poll.",
            choices: [.init(title: "Cancel the run", kind: .caution) {
                .control("cancel_run", target: String(run), reason: $0, repo: job.repo, title: "Cancel run \(run)")
            }],
            keep: "Keep the run")
    }

    // MARK: - Coordination

    /// One sheet for a request's three decisions. Where approving would override a live hold, waiting
    /// for that hold to end is the filled button and approving is the caution.
    static func decide(_ request: FleetRequest, clock: Clock, account: Account) -> ConfirmSpec {
        let who = Format.holder(request.requester)
        let conflicts = request.conflicts ?? []
        let intent = request.detail?["intent"]
        let ttl = intent?["ttl"]?.int.map { Span.text($0) }
        let decision: (String, String) -> @MainActor (String) -> ControlRequest? = { verb, title in
            { .decision(verb, request: request.id, reason: $0, as: account.device, title: title) }
        }
        let approve = ConfirmSpec.Choice(title: conflicts.isEmpty ? "Approve" : "Approve now", kind: conflicts.isEmpty ? .primary : .caution,
                                         needsReason: true, make: decision("approve", "Approve the request"))
        // It waits for every hold in its way, so for the last of them to end.
        let last = conflicts.compactMap(\.expiresAt).max()
        let holds = conflicts.allSatisfy { $0.kind == "host" } ? "claim" : "hold"
        let queue = ConfirmSpec.Choice(
            title: conflicts.isEmpty ? "Queue"
                : "Queue until the \(holds)\(conflicts.count == 1 ? " ends" : "s end") (\(clock.until(last)))",
            kind: conflicts.isEmpty ? .tonal : .primary, needsReason: true, make: decision("queue", "Queue the request"))
        let deny = ConfirmSpec.Choice(title: "Deny", kind: .outline, needsReason: true, make: decision("deny", "Deny the request"))
        let question = request.kind == "question"
        return ConfirmSpec(
            title: question ? "Answer this question?" : "Approve this change?",
            explanation: question
                ? "\(request.summary ?? "") Asked by \(who). The decision and its reason are the answer."
                : "The ledger admits it under the requester, \(who)."
                    + (ttl.map { " Its \($0) starts at admission" } ?? "")
                    + (conflicts.isEmpty ? (ttl == nil ? "" : ".") : (ttl == nil ? " The" : ", and the") + " hold it overrides is recorded."),
            facts: [.init(name: "Request", value: "`\(request.id.prefix(8))` · \(request.state) \(clock.since(request.createdAt))"),
                    .init(name: "Resources", value: (request.resources ?? []).map { "`\($0)`" }.joined(separator: " ")),
                    signedAs(account)].filter { !$0.value.isEmpty },
            notes: conflicts.map {
                .init(glyph: .diamond, tone: .orange,
                      title: "Overrides \($0.kind == "host" ? "claim" : "hold") `\(Format.shortClaim($0.id))`",
                      detail: "Approval ends the record, not the running work. What \(Format.holder($0.holder)) runs there "
                          + "keeps running until someone stops it.")
            },
            reasonLabel: "Reason (required, journaled with the decision)",
            footnote: "Decided as \(account.who?.login ?? "you"), harness human, session \(account.device.session). "
                + "The requester sees the decision and this reason.",
            choices: conflicts.isEmpty ? [approve, queue, deny] : [queue, approve, deny])
    }

    static func release(_ claim: Claim, clock: Clock, account: Account) -> ConfirmSpec {
        let short = Format.shortClaim(claim.id)
        let intent = claim.kind != "host"
        let cordon = intent && (claim.purpose ?? "").lowercased().hasPrefix("cordon:")
        // Its own holder ends it; anyone else of the same login ends it with force and a reason.
        let own = claim.holder?.session == account.device.session
        let what = cordon ? "the cordon" : intent ? "the change" : "the claim"
        return ConfirmSpec(
            title: cordon ? "Cancel cordon \(short)?" : intent ? "Close change \(short)?" : "Release claim \(short)?",
            explanation: (intent ? "Ends the record in the ledger, so the host takes claims again. "
                    : "Ends the record in the ledger, so the host's room is offered again. ")
                + (own ? "It stops nothing that is running there."
                    : "It does not stop what \(Format.holder(claim.holder)) is running there."),
            facts: [.init(name: "Holder", value: Format.holder(claim.holder) + (own ? " · this device" : "")),
                    .init(name: "For", value: [claim.purpose ?? "", (claim.resources ?? []).map { "`\($0)`" }.joined(separator: " "),
                                               Format.need(memoryMiB: claim.need?.memoryMiB, cpus: claim.need?.cpus)]
                        .filter { !$0.isEmpty }.joined(separator: " · ")),
                    .init(name: "Ends on its own", value: "in \(clock.until(claim.expiresAt))"),
                    signedAs(account)],
            reasonLabel: own ? "Reason (optional, recorded in the journal)"
                : "Reason (required: this device is not the session that holds it)",
            footnote: own ? "The ledger records who ended it and when."
                : "The ledger records who ended it, that it was forced, and this reason.",
            choices: [.init(title: cordon ? "Cancel the cordon" : intent ? "Close the change" : "Release the claim", kind: .caution,
                            needsReason: !own) {
                .release(claim.id, intent: intent, heldBy: claim.holder?.session, reason: $0, as: account.device,
                         title: cordon ? "Cancel cordon \(short)" : intent ? "Close change \(short)" : "Release claim \(short)")
            }],
            keep: "Keep \(what)")
    }

    // MARK: - Cordon

    private static let terms: [(value: String, title: String)] = [("3600", "1 h"), ("14400", "4 h"), ("43200", "12 h")]

    /// Cordon a host. What is in its way now decides whether it holds the host at once or waits.
    static func cordon(_ host: String, holds: [Claim], waiting: [FleetRequest], runners: Int, account: Account) -> ConfirmSpec {
        let resource = "host:\(host)"
        // A disruptive change conflicts with every hold on the host, and with a change waiting for it.
        let behind = holds.filter { ($0.resources ?? []).contains(resource) }.count
            + waiting.filter { ($0.resources ?? []).contains(resource) }.count
        return ConfirmSpec(
            title: "Cordon \(host)?",
            explanation: "Declares a disruptive change on `\(resource)` that closes the host to new claims. "
                + (behind == 0 ? "Nothing holds the host, so it is admitted at once. "
                    : "\(behind) \(behind == 1 ? "hold is" : "holds are") in its way, so it waits in the controller inbox, "
                        + "up to 12 h, and is admitted when \(behind == 1 ? "it ends" : "they end"). ")
                + "It stops no job" + (runners > 0 ? "; drain the host's runners separately." : "."),
            facts: [.init(name: "Target", value: "`\(resource)`"),
                    .init(name: "In its way", value: behind == 0 ? "nothing" : "\(behind) \(behind == 1 ? "hold" : "holds")",
                          glyph: behind == 0 ? nil : .diamond, tone: behind == 0 ? .neutral : .orange),
                    signedAs(account)],
            fields: [.init(id: "ttl", label: "Cordon for", kind: .options(terms), initial: "14400")],
            reasonLabel: "Why (required: the cordon's summary reads \u{201C}Cordon: <this>\u{201D})",
            footnote: "Held as \(account.who?.login ?? "you"), harness human, session \(account.device.session). "
                + "Cancel it here or under Maintenance.",
            choices: [.init(title: "Cordon \(host)", systemImage: "lock", needsReason: true, make: { _ in nil },
                            fill: { reason, values throws(InputRefusal) in
                                try .cordon(host: host, ttl: Int(values["ttl"] ?? "") ?? 0, reason: reason, as: account.device)
                            })],
            told: { outcome in
                if outcome.record?["state"]?.string == "pending" {
                    return .init(title: "Cordon queued",
                                 detail: "The collector says: \(outcome.result ?? "it overlaps active holds"). It waits in the "
                                     + "controller inbox and holds \(host) once they end, or once the controller or a person approves it.",
                                 glyph: .dashedRing, tone: .violet)
                }
                let until = outcome.record?["expires_at"]?.int.map { " until \(Format.clock($0))" } ?? ""
                return .init(title: "Cordoned", detail: "\(host) takes no new claim\(until). No job was stopped.")
            })
    }

    /// A cordon that waits in the inbox, taken back by the device that filed it.
    static func withdrawCordon(_ request: FleetRequest, host: String, clock: Clock, account: Account) -> ConfirmSpec {
        ConfirmSpec(
            title: "Withdraw the cordon of \(host)?",
            explanation: "Takes the waiting change out of the controller inbox; it will not be admitted. Nothing holds "
                + "\(host) for it yet.",
            facts: [.init(name: "Request", value: "`\(request.id.prefix(8))` · \(request.state) \(clock.since(request.createdAt))"),
                    .init(name: "Filed by", value: Format.holder(request.requester)),
                    signedAs(account)],
            reasonLabel: "Reason (optional, recorded on the request)",
            footnote: "Only the session that filed it may withdraw it; this device is \(account.device.session).",
            choices: [.init(title: "Withdraw", kind: .caution) {
                .withdraw(request: request.id, reason: $0, as: account.device, title: "Withdraw the cordon of \(host)")
            }],
            keep: "Keep it waiting",
            told: { _ in .init(title: "Withdrawn", detail: "The cordon of \(host) is out of the inbox and will not be admitted.") })
    }

    // MARK: - The controller role

    static func handover(_ role: ControllerRole, clock: Clock, account: Account) -> ConfirmSpec {
        let harnesses = Ledger.harnesses.map { (value: $0, title: $0) }
        let grace = role.timeout.map { Span.text($0) } ?? "its timeout"
        return ConfirmSpec(
            title: "Hand over the controller role?",
            explanation: "Moves the role from \(Format.holder(role.holder)) to the session you name. That session must "
                + "heartbeat within \(grace) or the role lapses. Open requests stay in the inbox.",
            facts: [.init(name: "Held by", value: Format.holder(role.holder)),
                    .init(name: "Lapses in", value: clock.until(role.lapsesAt)),
                    signedAs(account)],
            fields: [.init(id: "session", label: "To session", kind: .text(placeholder: "the receiving session's ID", mono: true)),
                     .init(id: "harness", label: "To harness", kind: .options(harnesses), initial: "claude"),
                     .init(id: "login", label: "To login (optional: yours when empty)",
                           kind: .text(placeholder: account.who?.login ?? "your login", mono: true))],
            reasonLabel: "Reason (optional, recorded in the journal)",
            footnote: "Handed over as \(account.who?.login ?? "you"), harness human, session \(account.device.session). "
                + "The journal ends this tenure and opens the next.",
            choices: [.init(title: "Hand over", make: { _ in nil }, fill: { reason, values throws(InputRefusal) in
                try .handover(toSession: values["session"] ?? "", harness: values["harness"] ?? "", login: values["login"] ?? "",
                              current: role.holder, signedIn: account.who?.login, reason: reason, as: account.device)
            })],
            told: { outcome in
                let holder = outcome.record?["holder"]
                let who = [holder?["harness"]?.string, holder?["session"]?.string.map(Format.shortSession)]
                    .compactMap(\.self).joined(separator: " · ")
                return .init(title: "Handed over", detail: "The role is held by \(who.isEmpty ? "the session named" : who)"
                    + (outcome.record?["epoch"]?.int.map { ", epoch \($0)" } ?? "")
                    + ". It lapses unless that session heartbeats within \(grace).")
            })
    }

    static func revoke(_ role: ControllerRole, open: Int, clock: Clock, account: Account) -> ConfirmSpec {
        ConfirmSpec(
            title: "Revoke the controller role?",
            explanation: "Ends the tenure of \(Format.holder(role.holder)) now. The role stays vacant until a session takes "
                + "it; \(open == 0 ? "requests filed meanwhile wait" : "the \(open) open \(open == 1 ? "request waits" : "requests wait")") "
                + "for a person.",
            facts: [.init(name: "Held by", value: Format.holder(role.holder)),
                    .init(name: "Held for", value: clock.since(role.takenAt)),
                    .init(name: "Heartbeat", value: "\(clock.since(role.heartbeatAt)) ago"),
                    signedAs(account)],
            reasonLabel: "Reason (required, recorded in the journal)",
            footnote: "Revoked as \(account.who?.login ?? "you"), harness human, session \(account.device.session). "
                + "It does not stop what that session is doing.",
            choices: [.init(title: "Revoke the role", kind: .caution, needsReason: true) {
                .revokeRole(reason: $0, as: account.device)
            }],
            keep: "Keep the role held",
            told: { _ in .init(title: "Role vacant", detail: "The tenure is ended. Requests wait until a session takes the "
                + "role, or a person decides them here.") })
    }

    // MARK: - A host claim

    private static let spans: [(value: String, title: String)] = [("1800", "30 min"), ("3600", "1 h"), ("7200", "2 h"), ("14400", "4 h")]

    /// Ask for room on a host for work outside CI, held by this device as a person.
    static func claim(brief: Brief, account: Account) -> ConfirmSpec {
        let open = brief.hosts.filter { $0.blocked?.string == nil && $0.leftMemory != nil }
        let hosts: [(value: String, title: String)] = [("", "Best fit")] + open.map { ($0.host, $0.host) }
        let most = open.max { ($0.leftMemory ?? 0) < ($1.leftMemory ?? 0) }
        return ConfirmSpec(
            title: "Request a host claim?",
            explanation: "Asks the ledger for memory and CPUs on a host for work outside CI. Admission counts what each host "
                + "has already promised; best fit takes the host with the most memory left. Nothing is started for you.",
            facts: [.init(name: "Most room", value: most.map { "`\($0.host)` \(Format.gib(max(0, $0.leftMemory ?? 0)))"
                        + ($0.leftCPUs.map { " · \(max(0, $0)) CPU" } ?? "") } ?? "no host takes a claim now",
                          tone: most == nil ? .orange : .neutral),
                    signedAs(account)],
            fields: [.init(id: "host", label: "Host", kind: .options(hosts)),
                     .init(id: "memory", label: "Memory, GiB", kind: .text(placeholder: "8", numeric: true), initial: "8"),
                     .init(id: "cpus", label: "CPUs", kind: .text(placeholder: "4", numeric: true), initial: "4"),
                     .init(id: "ttl", label: "For", kind: .options(spans), initial: "3600")],
            reasonLabel: "Purpose (required, recorded in the ledger)",
            footnote: "Held as \(account.who?.login ?? "you"), harness human, session \(account.device.session). "
                + "It ends on its own; release it under Maintenance when the work is done.",
            choices: [.init(title: "Request claim", needsReason: true, make: { _ in nil }, fill: { purpose, values throws(InputRefusal) in
                try .claim(host: (values["host"] ?? "").isEmpty ? nil : values["host"], memoryGiB: values["memory"] ?? "",
                           cpus: values["cpus"] ?? "", ttl: Int(values["ttl"] ?? "") ?? 0, purpose: purpose, as: account.device)
            })],
            told: { outcome in
                let host = (outcome.record?["resources"]).flatMap { value -> String? in
                    if case .array(let items) = value { return items.first?.string?.replacingOccurrences(of: "host:", with: "") }
                    return nil
                }
                let need = outcome.record?["need"]
                return .init(title: "Granted" + (host.map { " on \($0)" } ?? ""),
                             detail: [Format.need(memoryMiB: need?["memory_mib"]?.int, cpus: need?["cpus"]?.int),
                                      outcome.record?["expires_at"]?.int.map { "held until \(Format.clock($0))" } ?? "",
                                      "claim \(Format.shortClaim(outcome.record?["id"]?.string ?? ""))"]
                                 .filter { !$0.isEmpty }.joined(separator: " · ") + ". The room is yours; nothing was started.")
            })
    }

    /// A control kept from before whose answer never arrived.
    static func unanswered(_ kept: PendingControl) -> ConfirmSpec {
        ConfirmSpec(title: kept.request.title, explanation: "", footnote: "", choices: [], resuming: kept)
    }
}
