import XCTest
@testable import CIFleetKit

/// The facts the read screens show, decoded from the contract fixtures, and the rules the screens
/// apply to them.
final class ReadScreenModelTests: XCTestCase {
    func testAttentionCarriesHostsWorstFirstAndTheLinksFromAnItemToItsJobs() throws {
        let attention = try Fixtures.decode(Attention.self, "attention")
        XCTAssertEqual(attention.hosts?.map(\.name), ["rack1", "host2", "ws1", "host1", "host3", "aws"])
        let host2 = try XCTUnwrap(attention.hosts?.first { $0.name == "host2" })
        XCTAssertEqual([host2.label, host2.glyph, host2.tone], ["drain requested", "dashed_ring", "violet"])
        XCTAssertEqual(host2.detail, ["1 claim", "1 waiting change", "runner 60 draining", "1 of 3 runners busy"])
        XCTAssertEqual(attention.hosts?.first { $0.name == "host3" }?.detail, ["1 of 1 runner busy", "overflow scaler"])
        XCTAssertEqual(attention.hosts?.first { $0.name == "ws1" }?.observed, false)
        XCTAssertEqual(try Fixtures.now() - XCTUnwrap(attention.committedAt), 4)
        let store = try XCTUnwrap(attention.items.first { $0.kind == "pool_offline" })
        XCTAssertEqual(store.headline, "No runner online for `ci-nonvoter-store`")
        XCTAssertEqual(store.pool, "ci-nonvoter-store")
        XCTAssertEqual(store.jobIDs, [81, 84, 85])
        XCTAssertEqual(store.control, Attention.Control(action: "start_vm", target: "api-store-01", runner: "store-01",
                                                        title: "Start VM store-01"))
        let job = try XCTUnwrap(attention.waiting.jobs.first { $0.jobID == 81 })
        XCTAssertEqual(job.headline, "An eligible runner exists, but it is offline. Nothing will pick this job up until `store-01` is back.")
        XCTAssertEqual(job.advice, "Start the VM, or repair the runner. The same cause holds 3 jobs; the incident tracks all of them.")
    }

    func testRunnersCarryTheirFormAndWhatIsKnownOfAPause() throws {
        let snapshot = try Fixtures.decode(Snapshot.self, "snapshot")
        let runners = Dictionary(uniqueKeysWithValues: snapshot.runners.map { ($0.name, $0) })
        let draining = try XCTUnwrap(runners["runner 60"])
        XCTAssertEqual(draining.form, "Incus VM api-heavy-60")
        XCTAssertEqual(draining.pause?.by, "sam")
        XCTAssertEqual(draining.pause?.reason, "kernel update")
        XCTAssertEqual(draining.pause?.actionID?.prefix(6), "52c9b7")
        XCTAssertNil(draining.pause?.confirmedAt, "a drain not confirmed has no stop time")
        XCTAssertNotNil(runners["g-03"]?.pause?.confirmedAt)
        XCTAssertNil(runners["runner 61"]?.pause)
        XCTAssertEqual(["runner 60", "g-03", "store-01", "runner 74", "runner 61"].map { runners[$0]?.state },
                       [.drainRequested, .drained, .offline, .busy, .idle])
        XCTAssertNil(runners["gha-ws1-highcpu"]?.form, "an agent that does not report says nothing of the form")
        XCTAssertEqual(draining.pause?.receipt, "draining: marker written at /var/lib/plurx-runner-watchdog/paused/"
            + "api-heavy-60; the runner stops once its current job is done")
        XCTAssertEqual(runners["store-01"]?.deferral(zone: TimeZone(identifier: "UTC")!),
                       "Watchdog declined its last start at 14:03: insufficient host memory.")
        XCTAssertNil(runners["runner 74"]?.deferral())
    }

    func testEveryRunnerStateHasItsOwnWord() {
        XCTAssertEqual(Set(RunnerState.allCases.map(\.label)).count, RunnerState.allCases.count)
        var runner = try! JSONDecoder().decode(Snapshot.Runner.self, from: Data(#"{"id": 1, "name": "r"}"#.utf8))
        XCTAssertEqual(runner.state, .offline, "nothing reported is not online")
        runner.online = true
        XCTAssertEqual(runner.state, .idle)
        runner.busy = 1
        XCTAssertEqual(runner.state, .busy)
        runner.paused = true
        XCTAssertEqual(runner.state, .drained)
        runner.draining = true
        XCTAssertEqual(runner.state, .drainRequested, "a drain not confirmed outranks the pause")
    }

    func testBriefGivesMemorySpokenForAndARowForAHostThatTakesNoClaim() throws {
        let brief = try Fixtures.decode(Brief.self, "brief")
        let host2 = try XCTUnwrap(brief.hosts.first { $0.host == "host2" })
        XCTAssertEqual(Format.percent(try XCTUnwrap(host2.memCommitted), of: host2.memTotal), "78%")
        XCTAssertEqual(Format.gib(try XCTUnwrap(host2.memCommitted), unit: false), "50")
        XCTAssertEqual(Format.gib(try XCTUnwrap(host2.leftMemory)), "6.8 GiB")
        let silent = try XCTUnwrap(brief.hosts.first { $0.host == "ws1" })
        XCTAssertNil(silent.memCommitted)
        XCTAssertNil(silent.leftMemory)
        XCTAssertEqual(silent.blocked?.string, "no fresh agent report")
        XCTAssertEqual(brief.controller?.limits, CoordinationLimits(holds: 64, requests: 32))
        XCTAssertEqual(try Fixtures.decode(ControllerView.self, "controller").limits?.requests, 32)
    }

    func testCoordinationReadsDecode() throws {
        XCTAssertEqual(try Fixtures.decode(AccessView.self, "access").fleet?.mode, "off")
        let activity = try Fixtures.decode(ActivityView.self, "activity")
        XCTAssertEqual(activity.complete, false)
        XCTAssertEqual(activity.hosts?.first { $0.host == "ws1" }?.coverage, "no_agent")
        XCTAssertEqual(try Fixtures.decode(FinishedPage.self, "finished").items, [])
        let overflow = try Fixtures.decode(OverflowStatus.self, "overflow")
        XCTAssertEqual(overflow.host, "host3")
        XCTAssertEqual(overflow.pools?.map { [$0.liveVMs, $0.maxVMs] }, [[2, 4]])
        let hours = try XCTUnwrap(Fixtures.decode(CapacityView.self, "capacity").hostHours)
        XCTAssertEqual(hours.keys.sorted(), ["aws", "host1", "host2", "host3", "rack1", "ws1"])
        XCTAssertEqual(hours["host1"]?.last?.busy, 1)
        XCTAssertNil(hours["rack1"]?.last?.busy, "a host that offered no slot has no share busy")
        XCTAssertEqual(try Fixtures.decode(IncidentDetail.self, "incident").plans, [])
        let plans = try JSONDecoder().decode(IncidentDetail.self, from: Data(
            #"{"incident": {"incident_id": "i", "kind": "pool_offline"}, "plans": [{"resource_id": "r", "operation": "start_vm", "name": "vm"}]}"#.utf8)).plans
        XCTAssertEqual(plans, [IncidentDetail.Plan(resourceID: "r", operation: "start_vm", name: "vm")])
    }

    func testJournalStepsAreTheRecordedEventsThenWhatNothingHasObserved() throws {
        let events = try Fixtures.decode(JournalPage.self, "journal-action").events
        let action = try Fixtures.decode(ActionDetail.self, "action").action
        let steps = JournalStep.steps(events: events, action: action)
        XCTAssertEqual(steps.map(\.name), ["requested", "queued_volatile", "offered_unacknowledged", "agent_reported",
                                           "confirmed stopped"])
        XCTAssertEqual(steps.map(\.observed), [true, true, true, true, false])
        XCTAssertEqual(steps[0].detail, "Persisted intent, signed by sam. Not execution.")
        XCTAssertEqual(steps[2].detail, "Offered to the host2 host agent in its poll.")
        XCTAssertNil(steps[4].at, "the app never dates what it did not see recorded")
        XCTAssertEqual(action.title, "Drain runner 60")

        var start = action
        start.action = "start_vm"
        XCTAssertEqual(JournalStep.pending(start).map(\.observed), [false, false])
        start.verification = .object(["level": .string("service_restored")])
        XCTAssertEqual(JournalStep.pending(start).map(\.observed), [true, false])
        var settled = action
        settled.protection = "history_only"
        XCTAssertEqual(JournalStep.pending(settled), [], "a settled drain waits for nothing")
    }

    func testAnInFlightDrainListsTheReceiptThenWhatOnlyItsOwnerCanSay() throws {
        let events = try Fixtures.decode(JournalPage.self, "journal-action").events
        let action = try Fixtures.decode(ActionDetail.self, "action").action
        let runner = try XCTUnwrap(Fixtures.decode(Snapshot.self, "snapshot").runners.first { $0.name == "runner 60" })
        let steps = JournalStep.runnerControl(events: events, action: action, runner: runner, receipt: runner.pause?.receipt,
                                              busy: "Busy at last probe: api #1352 heavy-test, 11 min in, p50 17 min.")
        XCTAssertEqual(steps.map(\.name), ["requested", "agent_reported", "unit stop", "confirmed stopped"])
        XCTAssertEqual(steps.map(\.observed), [true, true, false, false])
        XCTAssertEqual(steps[1].detail, "Receipt: draining: marker written at /var/lib/plurx-runner-watchdog/paused/api-heavy-60; "
            + "the runner stops once its current job is done.")
        XCTAssertEqual(steps[2].detail, "Busy at last probe: api #1352 heavy-test, 11 min in, p50 17 min. A busy runner is not stopped.")
        XCTAssertEqual(ActionPhase(action: action, runner: runner), .reported)

        // The owner stops the unit: only then is anything ticked, and dated by the collector.
        var stopped = runner
        stopped.draining = false
        stopped.pause?.confirmedAt = 1_795_875_600
        let after = JournalStep.runnerControl(events: events, action: action, runner: stopped, receipt: nil, busy: nil)
        XCTAssertEqual(after.suffix(2).map(\.observed), [true, true])
        XCTAssertEqual(after.last?.at, 1_795_875_600)

        var resume = action
        resume.action = "resume"
        XCTAssertEqual(JournalStep.runnerControl(events: events, action: resume, runner: stopped, receipt: nil, busy: nil).last?.name,
                       "confirmed resumed")
    }

    func testAGuardedStartIsItsRequestOfferAndReceiptThenTheEvidenceItWaitsFor() throws {
        let events = try Fixtures.decode(JournalPage.self, "recovery-journal").events
        let action = try Fixtures.decode(ActionDetail.self, "recovery-action").action
        let brief = JournalStep.steps(events: events, action: action, brief: true)
        XCTAssertEqual(brief.map(\.name), ["requested", "offered", "owner_reported", "runner online", "independent pickup"])
        XCTAssertEqual(brief.map(\.observed), [true, true, true, false, false])
        XCTAssertEqual(brief[2].detail, "Its owner (rack1-owner) returned a receipt: started. A receipt is not the outcome.")
        let full = JournalStep.steps(events: events, action: action)
        XCTAssertEqual(full.filter { $0.name == "postcondition checked" }.count, 1, "the collector's repeated checks are one line")
        XCTAssertEqual(events.filter { $0.kind == "guarded_postcondition_observed" }.count, 5)
        XCTAssertTrue(full.map(\.name).starts(with: ["requested", "offered", "received", "claimed", "owner_reported"]))
    }

    func testTheRecoveryScenarioGivesTheIncidentItsPlanItsActionAndItsCoverage() throws {
        let detail = try Fixtures.decode(IncidentDetail.self, "recovery-incident")
        let action = try Fixtures.decode(ActionDetail.self, "recovery-action").action
        XCTAssertEqual(detail.plans?.map(\.name), ["api-store-01"])
        XCTAssertEqual(detail.actions?.map(\.actionID), [action.actionID])
        XCTAssertEqual(Format.shortAction(action.actionID), "a-7d41e0")
        let plan = try Fixtures.decode(RecoveryPlan.self, "recovery-plan")
        XCTAssertEqual([plan.operation, plan.mode], ["start_vm", "manual"])
        XCTAssertEqual(plan.eligible, true)
        let store = try XCTUnwrap(Fixtures.decode(CapacityView.self, "recovery-capacity").items.first {
            $0.repo == "acme/api" && $0.labels == ["ci-nonvoter-store"]
        })
        XCTAssertEqual(store.knownPhysicalHosts, 1)
        XCTAssertEqual(store.hostExcerpt, ["rack1"])
        let runner = try XCTUnwrap(Fixtures.decode(Attention.self, "recovery-attention").waiting.jobs.first)
        XCTAssertNotNil(runner.why)
    }
}

final class FormatTests: XCTestCase {
    func testQuantitiesReadAsTheRenderingsWriteThem() {
        XCTAssertEqual([Format.gib(64 << 30), Format.gib(7_301_444_404), Format.gib(12 << 30, unit: false)],
                       ["64 GiB", "6.8 GiB", "12"])
        XCTAssertEqual(Format.need(memoryMiB: 32768, cpus: 8), "mem=32G cpu=8")
        XCTAssertEqual(Format.need(memoryMiB: 2048, cpus: 0), "mem=2G")
        XCTAssertNil(Format.percent(1, of: nil))
        XCTAssertNil(Format.percent(1, of: 0))
        let utc = TimeZone(identifier: "UTC")!
        XCTAssertEqual([Format.clock(1_795_875_320, zone: utc), Format.clock(1_795_875_320, seconds: true, zone: utc)],
                       ["14:15", "14:15:20"])
        XCTAssertEqual(Format.shortClaim("81d2e08137f33a08"), "c-81d2")
        XCTAssertEqual(Format.shortAction("52c9b76ae2e1"), "a-52c9b7")
        XCTAssertEqual(Format.holder(Holder(login: "p", harness: "claude", session: "7f3a91c2-claude-session", effort: nil)),
                       "claude · 7f3a91c2")
        XCTAssertEqual(Format.holder(nil), "unknown holder")
        // A device's session names what it is first; its eight characters follow that word.
        XCTAssertEqual(Format.holder(Holder(login: "p", harness: "human", session: "android-301a18d9", effort: nil)), "human · android-301a18d9")
        XCTAssertEqual(Format.shortSession("ios-0a1b2c3d"), "ios-0a1b2c3d")
        XCTAssertEqual(Format.shortSession("41b0e7d2-codex-thread"), "41b0e7d2")
        XCTAssertEqual(Format.shortSession("deadbeef-cafe"), "deadbeef", "an ID that happens to be all letters is still an ID")
        XCTAssertEqual(Format.shortSession("a-"), "a-")
        XCTAssertEqual(Format.shortSession("console-0123456789abcdef"), "console-01234567")
        XCTAssertEqual(Format.shortSession(""), "")
        XCTAssertEqual(Format.pool(labels: ["general", "incus", "self-hosted"]), "general · incus")
        XCTAssertEqual(Format.shortRepo("acme/api"), "api")
    }
}

final class DeeplinkTests: XCTestCase {
    func testAPathNamesADestinationWhatIsPushedOnItAndItsSegment() {
        XCTAssertEqual(Deeplink("fleet"), Deeplink(destination: .fleet))
        XCTAssertEqual(Deeplink("fleet/host/host2"), Deeplink(destination: .fleet, path: [.host("host2")]))
        XCTAssertEqual(Deeplink("now/incident/abc/action/def"),
                       Deeplink(destination: .now, path: [.incident("abc"), .action("def")]))
        XCTAssertEqual(Deeplink("jobs/job/81"), Deeplink(destination: .jobs, path: [.job(81)]))
        XCTAssertEqual(Deeplink("fleet/host/host2/action/def/journal/def"),
                       Deeplink(destination: .fleet, path: [.host("host2"), .action("def"), .journal("def")]))
        XCTAssertEqual(Deeplink("more/capacity"), Deeplink(destination: .more, path: [.list(.capacity)]))
        XCTAssertEqual(Deeplink("fleet#runners"), Deeplink(destination: .fleet, segment: "runners"))
        XCTAssertEqual(MoreList.allCases.compactMap { Deeplink("more/\($0.rawValue)")?.path }, MoreList.allCases.map { [.list($0)] })
    }

    func testALinkThatDoesNotParseOpensNothing() {
        for junk in ["", "nowhere", "fleet/host", "jobs/job/x", "fleet/capacity", "now/thing/1"] {
            XCTAssertNil(Deeplink(junk), junk)
        }
    }

    /// The same lists as `DeeplinkTest.anIDInALinkCannotReachAnotherPath` on Android.
    func testAnIDInALinkCannotReachAnotherPath() throws {
        for id in ["host2", "52c9b76ae2e12a945b3a5a89cad3eb60", "api-store-01", "a.b_c-D", String(repeating: "x", count: 128)] {
            XCTAssertTrue(Deeplink.isID(id), id)
            XCTAssertEqual(Deeplink("now/action/\(id)"), Deeplink(destination: .now, path: [.action(id)]), id)
        }
        // What an id is put into is a path the collector is asked for: nothing in a link may add to it.
        let junk = ["..", "a..b", "%2e%2e", "a%2Fb", "a?x=1", "a&b", "a b", "a\\b", "a:b", "a;b", "a@b", "caf\u{e9}", "a\nb",
                    String(repeating: "x", count: 129)]
        for id in junk {
            XCTAssertFalse(Deeplink.isID(id), id)
            for kind in ["host", "incident", "action", "journal"] {
                XCTAssertNil(Deeplink("now/\(kind)/\(id)"), "\(kind)/\(id)")
                if let url = URL(string: "cifleet://now/\(kind)/\(id)") { XCTAssertNil(Deeplink(url: url), "\(kind)/\(id)") }
            }
            for route in ["incident", "action", "host"] {
                XCTAssertNil(Deeplink(target: .init(route: route, id: id), from: .now), "\(route) \(id)")
                XCTAssertNil(Deeplink(push: .init(route: route, id: id)), "\(route) \(id)")
            }
        }
        XCTAssertFalse(Deeplink.isID(""))
        XCTAssertNil(Deeplink("now/action/../../api/signout"))
        XCTAssertNil(Deeplink("now/action/x/journal/.."), "every id of a path, not the first alone")
        XCTAssertNil(Deeplink(url: try XCTUnwrap(URL(string: "cifleet://now/action/%2e%2e%2fsignout"))), "an escape is not unescaped into a path")
    }

    func testAnAttentionTargetOpensWhereItWasTapped() {
        XCTAssertEqual(Deeplink(target: .init(route: "incident", id: "abc"), from: .now),
                       Deeplink(destination: .now, path: [.incident("abc")]))
        XCTAssertEqual(Deeplink(target: .init(route: "request", id: "r"), from: .now), Deeplink(destination: .coordination),
                       "a request is decided in Coordination")
        XCTAssertNil(Deeplink(target: .init(route: "later", id: "x"), from: .now))
    }
}

@MainActor
final class FleetTests: XCTestCase {
    private func fleet(_ answers: [Recorded.Answer]) throws -> (Fleet, Recorded) {
        let transport = Recorded(answers)
        return (Fleet(client: CollectorClient(endpoint: try CollectorEndpoint("http://127.0.0.1:8791"), transport: transport)),
                transport)
    }

    func testOnlyWatchedFeedsArePolledAndTheAttentionViewAlways() async throws {
        let attention = try Fixtures.data("attention")
        let (fleet, transport) = try fleet([.success((200, [:], attention))])
        _ = fleet.snapshot
        await fleet.refreshWatched()
        XCTAssertEqual(transport.asked.map { $0.url?.path }, ["/api/attention"])

        XCTAssertTrue(fleet.snapshot === fleet.snapshot, "one feed per route")

        let (watching, both) = try self.fleet([])
        watching.snapshot.watchers = 1
        await watching.refreshWatched()
        XCTAssertEqual(Set(both.asked.compactMap { $0.url?.path }), ["/api/attention", "/api/snapshot"])
        XCTAssertFalse(watching.snapshot.hasValue)
        XCTAssertEqual(watching.snapshot.freshness.missed, 1)
    }

    func testAFeedKeepsWhatItReadWhenTheNextReadFailsAndSaysWhatItCouldNotRead() async throws {
        let (fleet, _) = try fleet([.success((200, ["X-CI-Fleet-Now": "1000"], try Fixtures.data("brief"))),
                                    .success((404, [:], Data()))])
        let brief = fleet.brief
        await brief.refresh()
        XCTAssertTrue(brief.freshness.isLive, "a read with no freshness word of its own is as fresh as its answer")
        XCTAssertEqual(brief.value?.hosts.count, 5)
        await brief.refresh()
        XCTAssertEqual(brief.freshness.link, .unavailable("This collector does not serve host room yet."))
        XCTAssertEqual(brief.value?.hosts.count, 5, "what was read stays, to be shown as old")
    }

    func testDetailReadsAreKeyedByWhatTheyRead() async throws {
        let (fleet, transport) = try fleet([.success((200, [:], try Fixtures.data("journal-action")))])
        XCTAssertFalse(fleet.journal(action: "a") === fleet.journal(action: "b"))
        await fleet.journal(action: "a").refresh()
        XCTAssertEqual(transport.asked.first?.url?.absoluteString, "http://127.0.0.1:8791/api/journal?action_id=a")
        XCTAssertEqual(fleet.journal(action: "a").value?.events.count, 4)
    }
}
