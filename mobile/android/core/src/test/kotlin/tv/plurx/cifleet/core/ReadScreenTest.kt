package tv.plurx.cifleet.core

import java.util.TimeZone
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertNotNull
import kotlin.test.assertNull
import kotlin.test.assertTrue
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import tv.plurx.cifleet.core.control.ActionPhase
import tv.plurx.cifleet.core.model.*
import tv.plurx.cifleet.core.text.Format

/**
 * The facts the read screens show, decoded from the contract fixtures, and the rules the screens
 * apply to them.
 */
class ReadScreenTest {
    @Test
    fun attentionCarriesHostsWorstFirstAndTheLinksFromAnItemToItsJobs() {
        val attention = Fixtures.decode<Attention>("attention")
        assertEquals(listOf("rack1", "host2", "ws1", "host1", "host3", "aws"), attention.hosts?.map { it.name })
        val host2 = assertNotNull(attention.hosts?.firstOrNull { it.name == "host2" })
        assertEquals(listOf<String?>("drain requested", "dashed_ring", "violet"), listOf(host2.label, host2.glyph, host2.tone))
        assertEquals(listOf("1 claim", "1 waiting change", "runner 60 draining", "1 of 3 runners busy"), host2.detail)
        assertEquals(listOf("1 of 1 runner busy", "overflow scaler"), attention.hosts?.firstOrNull { it.name == "host3" }?.detail)
        assertEquals(false, attention.hosts?.firstOrNull { it.name == "ws1" }?.observed)
        assertEquals(4L, Fixtures.now() - assertNotNull(attention.committedAt))
        val store = assertNotNull(attention.items.firstOrNull { it.kind == "pool_offline" })
        assertEquals("No runner online for `ci-nonvoter-store`", store.headline)
        assertEquals("ci-nonvoter-store", store.pool)
        assertEquals(listOf(81L, 84L, 85L), store.jobIDs)
        assertEquals(
            Attention.Control(action = "start_vm", target = "api-store-01", runner = "store-01", title = "Start VM store-01"),
            store.control,
        )
        val job = assertNotNull(attention.waiting.jobs.firstOrNull { it.jobID == 81L })
        assertEquals(
            "An eligible runner exists, but it is offline. Nothing will pick this job up until `store-01` is back.",
            job.headline,
        )
        assertEquals(
            "Start the VM, or repair the runner. The same cause holds 3 jobs; the incident tracks all of them.",
            job.advice,
        )
    }

    @Test
    fun runnersCarryTheirFormAndWhatIsKnownOfAPause() {
        val snapshot = Fixtures.decode<Snapshot>("snapshot")
        val runners = snapshot.runners.associateBy { it.name }
        val draining = assertNotNull(runners["runner 60"])
        assertEquals("Incus VM api-heavy-60", draining.form)
        assertEquals("sam", draining.pause?.by)
        assertEquals("kernel update", draining.pause?.reason)
        assertEquals("52c9b7", draining.pause?.actionID?.take(6))
        assertNull(draining.pause?.confirmedAt, "a drain not confirmed has no stop time")
        assertNotNull(runners["g-03"]?.pause?.confirmedAt)
        assertNull(runners["runner 61"]?.pause)
        assertEquals(
            listOf<RunnerState?>(
                RunnerState.drainRequested, RunnerState.drained, RunnerState.offline, RunnerState.busy, RunnerState.idle,
            ),
            listOf("runner 60", "g-03", "store-01", "runner 74", "runner 61").map { runners[it]?.state },
        )
        assertNull(runners["gha-ws1-highcpu"]?.form, "an agent that does not report says nothing of the form")
        assertEquals(
            "draining: marker written at /var/lib/plurx-runner-watchdog/paused/" +
                "api-heavy-60; the runner stops once its current job is done",
            draining.pause?.receipt,
        )
        assertEquals(
            "Watchdog declined its last start at 14:03: insufficient host memory.",
            runners["store-01"]?.deferral(zone = TimeZone.getTimeZone("UTC")),
        )
        assertNull(runners["runner 74"]?.deferral())
    }

    @Test
    fun everyRunnerStateHasItsOwnWord() {
        assertEquals(RunnerState.entries.size, RunnerState.entries.map { it.label }.toSet().size)
        var runner = FleetJson.decodeFromString<Snapshot.Runner>("""{"id": 1, "name": "r"}""")
        assertEquals(RunnerState.offline, runner.state, "nothing reported is not online")
        runner = runner.copy(online = true)
        assertEquals(RunnerState.idle, runner.state)
        runner = runner.copy(busy = 1)
        assertEquals(RunnerState.busy, runner.state)
        runner = runner.copy(paused = true)
        assertEquals(RunnerState.drained, runner.state)
        runner = runner.copy(draining = true)
        assertEquals(RunnerState.drainRequested, runner.state, "a drain not confirmed outranks the pause")
    }

    @Test
    fun briefGivesMemorySpokenForAndARowForAHostThatTakesNoClaim() {
        val brief = Fixtures.decode<Brief>("brief")
        val host2 = assertNotNull(brief.hosts.firstOrNull { it.host == "host2" })
        assertEquals("78%", Format.percent(assertNotNull(host2.memCommitted), of = host2.memTotal))
        assertEquals("50", Format.gib(assertNotNull(host2.memCommitted), unit = false))
        assertEquals("6.8 GiB", Format.gib(assertNotNull(host2.leftMemory)))
        val silent = assertNotNull(brief.hosts.firstOrNull { it.host == "ws1" })
        assertNull(silent.memCommitted)
        assertNull(silent.leftMemory)
        assertEquals("no fresh agent report", silent.blocked.string)
        assertEquals(CoordinationLimits(holds = 64, requests = 32), brief.controller?.limits)
        assertEquals(32L, Fixtures.decode<ControllerView>("controller").limits?.requests)
    }

    @Test
    fun coordinationReadsDecode() {
        assertEquals("off", Fixtures.decode<AccessView>("access").fleet?.mode)
        val activity = Fixtures.decode<ActivityView>("activity")
        assertEquals(false, activity.complete)
        assertEquals("no_agent", activity.hosts?.firstOrNull { it.host == "ws1" }?.coverage)
        assertEquals(emptyList<FinishedPage.Item>(), Fixtures.decode<FinishedPage>("finished").items)
        val overflow = Fixtures.decode<OverflowStatus>("overflow")
        assertEquals("host3", overflow.host)
        assertEquals(listOf(listOf<Long?>(2L, 4L)), overflow.pools?.map { listOf(it.liveVMs, it.maxVMs) })
        val hours = assertNotNull(Fixtures.decode<CapacityView>("capacity").hostHours)
        assertEquals(listOf("aws", "host1", "host2", "host3", "rack1", "ws1"), hours.keys.sorted())
        assertEquals(1.0, hours["host1"]?.lastOrNull()?.busy)
        assertNull(hours["rack1"]?.lastOrNull()?.busy, "a host that offered no slot has no share busy")
        assertEquals(emptyList<IncidentDetail.Plan>(), Fixtures.decode<IncidentDetail>("incident").plans)
        val plans = FleetJson.decodeFromString<IncidentDetail>(
            """{"incident": {"incident_id": "i", "kind": "pool_offline"}, "plans": [{"resource_id": "r", "operation": "start_vm", "name": "vm"}]}""",
        ).plans
        assertEquals(listOf(IncidentDetail.Plan(resourceID = "r", operation = "start_vm", name = "vm")), plans)
    }

    @Test
    fun journalStepsAreTheRecordedEventsThenWhatNothingHasObserved() {
        val events = Fixtures.decode<JournalPage>("journal-action").events
        val action = Fixtures.decode<ActionDetail>("action").action
        val steps = JournalStep.steps(events = events, action = action)
        assertEquals(
            listOf("requested", "queued_volatile", "offered_unacknowledged", "agent_reported", "confirmed stopped"),
            steps.map { it.name },
        )
        assertEquals(listOf(true, true, true, true, false), steps.map { it.observed })
        assertEquals("Persisted intent, signed by sam. Not execution.", steps[0].detail)
        assertEquals("Offered to the host2 host agent in its poll.", steps[2].detail)
        assertNull(steps[4].at, "the app never dates what it did not see recorded")
        assertEquals("Drain runner 60", action.title)

        var start = action.copy(action = "start_vm")
        assertEquals(listOf(false, false), JournalStep.pending(start).map { it.observed })
        start = start.copy(verification = JsonObject(mapOf("level" to JsonPrimitive("service_restored"))))
        assertEquals(listOf(true, false), JournalStep.pending(start).map { it.observed })
        val settled = action.copy(protection = "history_only")
        assertEquals(emptyList<JournalStep>(), JournalStep.pending(settled), "a settled drain waits for nothing")
    }

    @Test
    fun anInFlightDrainListsTheReceiptThenWhatOnlyItsOwnerCanSay() {
        val events = Fixtures.decode<JournalPage>("journal-action").events
        val action = Fixtures.decode<ActionDetail>("action").action
        val runner = assertNotNull(Fixtures.decode<Snapshot>("snapshot").runners.firstOrNull { it.name == "runner 60" })
        val steps = JournalStep.runnerControl(
            events = events, action = action, runner = runner, receipt = runner.pause?.receipt,
            busy = "Busy at last probe: api #1352 heavy-test, 11 min in, p50 17 min.",
        )
        assertEquals(listOf("requested", "agent_reported", "unit stop", "confirmed stopped"), steps.map { it.name })
        assertEquals(listOf(true, true, false, false), steps.map { it.observed })
        assertEquals(
            "Receipt: draining: marker written at /var/lib/plurx-runner-watchdog/paused/api-heavy-60; " +
                "the runner stops once its current job is done.",
            steps[1].detail,
        )
        assertEquals(
            "Busy at last probe: api #1352 heavy-test, 11 min in, p50 17 min. A busy runner is not stopped.",
            steps[2].detail,
        )
        assertEquals(ActionPhase.reported, ActionPhase(action = action, runner = runner))

        // The owner stops the unit: only then is anything ticked, and dated by the collector.
        val stopped = runner.copy(
            draining = false,
            pause = runner.pause?.copy(confirmedAt = 1_795_875_600),
        )
        val after = JournalStep.runnerControl(events = events, action = action, runner = stopped, receipt = null, busy = null)
        assertEquals(listOf(true, true), after.takeLast(2).map { it.observed })
        assertEquals(1_795_875_600L, after.lastOrNull()?.at)

        val resume = action.copy(action = "resume")
        assertEquals(
            "confirmed resumed",
            JournalStep.runnerControl(events = events, action = resume, runner = stopped, receipt = null, busy = null)
                .lastOrNull()?.name,
        )
    }

    @Test
    fun aGuardedStartIsItsRequestOfferAndReceiptThenTheEvidenceItWaitsFor() {
        val events = Fixtures.decode<JournalPage>("recovery-journal").events
        val action = Fixtures.decode<ActionDetail>("recovery-action").action
        val brief = JournalStep.steps(events = events, action = action, brief = true)
        assertEquals(
            listOf("requested", "offered", "owner_reported", "runner online", "independent pickup"),
            brief.map { it.name },
        )
        assertEquals(listOf(true, true, true, false, false), brief.map { it.observed })
        assertEquals("Its owner (rack1-owner) returned a receipt: started. A receipt is not the outcome.", brief[2].detail)
        val full = JournalStep.steps(events = events, action = action)
        assertEquals(1, full.count { it.name == "postcondition checked" }, "the collector's repeated checks are one line")
        assertEquals(5, events.count { it.kind == "guarded_postcondition_observed" })
        val names = full.map { it.name }
        val prefix = listOf("requested", "offered", "received", "claimed", "owner_reported")
        assertTrue(names.size >= prefix.size && names.take(prefix.size) == prefix)
    }

    @Test
    fun theRecoveryScenarioGivesTheIncidentItsPlanItsActionAndItsCoverage() {
        val detail = Fixtures.decode<IncidentDetail>("recovery-incident")
        val action = Fixtures.decode<ActionDetail>("recovery-action").action
        assertEquals(listOf("api-store-01"), detail.plans?.map { it.name })
        assertEquals(listOf(action.actionID), detail.actions?.map { it.actionID })
        assertEquals("a-7d41e0", Format.shortAction(action.actionID))
        val plan = Fixtures.decode<RecoveryPlan>("recovery-plan")
        assertEquals(listOf<String?>("start_vm", "manual"), listOf(plan.operation, plan.mode))
        assertEquals(true, plan.eligible)
        val store = assertNotNull(
            Fixtures.decode<CapacityView>("recovery-capacity").items.firstOrNull {
                it.repo == "acme/api" && it.labels == listOf("ci-nonvoter-store")
            },
        )
        assertEquals(1L, store.knownPhysicalHosts)
        assertEquals(listOf("rack1"), store.hostExcerpt)
        val runner = assertNotNull(Fixtures.decode<Attention>("recovery-attention").waiting.jobs.firstOrNull())
        assertNotNull(runner.why)
    }
}
