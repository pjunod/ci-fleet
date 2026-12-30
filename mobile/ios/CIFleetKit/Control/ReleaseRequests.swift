import Foundation

extension ControlRequest {
    /// Ask for a build of `platforms`. `wait` lets the request wait for a signing Mac that is not reporting.
    public static func releaseBuild(app: String, name: String, platforms: [String], rebuild: Bool, reason: String, wait: Bool,
                                    as device: DeviceSession) -> ControlRequest {
        ControlRequest(path: "/api/releases/request", body: [
            "app": .string(app), "platforms": .array(platforms.map(JSONValue.string)), "rebuild": .bool(rebuild),
            "reason": .string(reason), "session": .string(device.session), "wait": .bool(wait),
        ], title: "Build \(name)")
    }

    /// Withdraw a build request that has not started.
    public static func releaseCancel(id: Int, name: String, reason: String = "") -> ControlRequest {
        ControlRequest(path: "/api/releases/cancel", body: ["id": .number(Double(id))].merging(reason.isEmpty ? [:] : ["reason": .string(reason)]) { $1 },
                       title: "Cancel the \(name) build request")
    }

    /// Pause or resume one of an app's steps: `automatic` builds or `external` testers.
    public static func releasePause(app: String, name: String, kind: String, paused: Bool, reason: String) -> ControlRequest {
        ControlRequest(path: "/api/releases/pause",
                       body: ["app": .string(app), "kind": .string(kind), "paused": .bool(paused), "reason": .string(reason)],
                       title: "\(paused ? "Pause" : "Resume") \(kind == "automatic" ? "automatic builds" : "external testers") for \(name)")
    }
}

extension ReleaseApp {
    /// What a build of this app would be: which platforms, and whether it repeats an unchanged one.
    public struct Plan: Equatable, Sendable {
        public var platforms: [Platform]
        public var rebuild: Bool
    }

    /// - Parameter only: the platforms chosen; nil takes those with changes or no upload yet.
    public func plan(only: [String]? = nil) -> Plan {
        let chosen = platforms.filter { platform in
            only?.contains(platform.id) ?? ((platform.waiting ?? 0) > 0 || platform.build == nil)
        }
        return Plan(platforms: chosen, rebuild: chosen.contains { $0.build != nil && ($0.waiting ?? 0) == 0 })
    }
}

/// What the review sheet says about a build before it is asked for (ui/page-releases.js `reviewBuild`).
public struct ReleaseReview: Equatable, Sendable {
    public var plan: ReleaseApp.Plan
    /// Why this is not an ordinary build; empty when it is.
    public var lead: String
    public var from: String
    public var goesTo: String
    public var wait: String
    /// Why it cannot be asked for; nil when it can.
    public var blocked: String?
    public var confirm: String
    public var reasonRequired: Bool
    /// The signing Mac is not reporting: the request is to wait for it.
    public var waitsForSigning: Bool

    public init(app: ReleaseApp, view: ReleasesView, only: [String]?) {
        let plan = app.plan(only: only)
        let signing = view.signingWords
        self.plan = plan
        waitsForSigning = !signing.online
        lead = plan.platforms.contains(where: \.isUnsure)
            ? "It is not known whether anything has changed, so a new build may be identical."
                + (app.canRebuild == true ? " To build without knowing, give a reason." : "")
            : plan.rebuild
            ? "A new build would be identical. Testers would be told to update for nothing. To replace a broken build, give a reason."
            : signing.online ? ""
            : "Your request can wait for the signing Mac. If it is not back within 2 hours, the request expires and nothing is built."
        from = "main at " + ((app.main?.sha ?? app.head).map { String($0.prefix(10)) } ?? "its newest commit")
        let external = app.pauses?["external"]
        let apple = plan.platforms.contains { $0.id != "android" }
        let play = plan.platforms.contains { $0.id == "android" }
        var goes = [apple ? "TestFlight" : nil, play ? "Play internal testers" : nil].compactMap(\.self).joined(separator: " and ")
        if apple, let external {
            goes += external.isPaused ? "; sending to external testers is paused" : ", then external TestFlight testers automatically"
        }
        goesTo = goes
        wait = !signing.online ? signing.word
            : signing.busy.map { "The signing Mac is building \($0). Yours starts after it." }
            ?? "The signing Mac is free. Starts within a minute."
        blocked = app.main?.state == "failure" ? "Tests on main are failing: \((app.main?.failing ?? []).prefix(3).joined(separator: ", "))."
            : plan.platforms.isEmpty ? "Choose at least one platform."
            : plan.rebuild && app.canRebuild != true ? "\(app.name) cannot be rebuilt unchanged."
            : nil
        reasonRequired = plan.rebuild
        confirm = !signing.online ? "Wait for it" : plan.rebuild ? "Build anyway"
            : "Build \(ReleaseText.plural(plan.platforms.count, "platform"))"
    }

    public func request(app: ReleaseApp, reason: String, as device: DeviceSession) -> ControlRequest {
        .releaseBuild(app: app.id, name: app.name, platforms: plan.platforms.map(\.id), rebuild: plan.rebuild,
                      reason: reason, wait: waitsForSigning, as: device)
    }
}
