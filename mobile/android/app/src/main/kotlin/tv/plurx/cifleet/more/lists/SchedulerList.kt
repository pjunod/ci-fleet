package tv.plurx.cifleet.more.lists

import androidx.compose.runtime.Composable
import tv.plurx.cifleet.core.model.SchedulerView
import tv.plurx.cifleet.core.nav.MoreList
import tv.plurx.cifleet.core.text.Format
import tv.plurx.cifleet.shell.collect
import tv.plurx.cifleet.theme.Clock
import tv.plurx.cifleet.theme.EmptyRow
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.SectionHeading
import tv.plurx.cifleet.theme.Tone

@Composable
internal fun SchedulerList() {
    ListFrame(MoreList.scheduler, needs = { listOf(it.scheduler) }) { fleet, clock ->
        val view = fleet.scheduler.collect().value
        if (view != null) {
            val controller = view.controller
            if (!view.configured) {
                EmptyRow("No Firecracker scheduler is configured on this collector.", Glyph.ring, Tone.neutral)
            } else if (controller != null) {
                ReadLine("The controller last reported ${clock.since(view.received)} ago.")
                SectionHeading("Controller")
                Fact("Mode", controller.mode ?: "–", mono = false)
                Fact("Generation", count(controller.generation))
                controller.lease?.phase?.let { Fact("Lease", it, mono = false) }
                controller.decision?.status?.let { Fact("Last decision", it.replace("_", " "), mono = false) }
                Hosts(controller.hosts ?: emptyList(), clock)
                Queue(controller.queueStatus, clock)
            } else {
                ReadLine("A scheduler is configured.")
                EmptyRow("The controller has not reported yet.", Glyph.ring, Tone.neutral)
            }
        }
    }
}

@Composable
private fun Hosts(hosts: List<SchedulerView.Host>, clock: Clock) {
    SectionHeading("Hosts", trailing = "${hosts.size}")
    if (hosts.isEmpty()) EmptyRow("The controller reports no host.", Glyph.ring, Tone.neutral)
    for (host in hosts) {
        val ready = host.health == "reachable" && host.enabled == true
        ItemRow(
            host.name, if (ready) Glyph.dot else Glyph.triangle, if (ready) Tone.blue else Tone.orange, mono = true,
            details = listOf(
                listOfNotNull(host.health, if (host.enabled == false) "disabled" else null, host.drain?.takeIf { it != "none" })
                    .joinToString(" · "),
                "available " + vector(host.available),
                "reserved " + vector(host.reserved),
            ),
            trailing = host.validUntil?.let { "valid ${clock.until(it)}" },
        )
    }
}

private fun vector(value: SchedulerView.Vector?): String {
    if (value == null) return "not reported"
    val memory = value.memoryMiB?.let { Format.gibMiB(it) } ?: "–"
    return "${count(value.vcpus)} vCPU · $memory"
}

@Composable
private fun Queue(status: SchedulerView.QueueStatus?, clock: Clock) {
    SectionHeading("Queue", trailing = status?.observedAt?.let { "observed ${clock.since(it)} ago" })
    val attempts = status?.attempts
    if (attempts != null) {
        if (attempts.isEmpty()) EmptyRow("No attempt is waiting on the scheduler.")
        val byState = attempts.groupBy { it.state ?: "unknown" }
        for (state in byState.keys.sorted()) Fact(state.replace("_", " "), count(byState[state]?.size?.toLong()))
    } else {
        EmptyRow("The controller sent no queue observation.", Glyph.ring, Tone.neutral)
    }
}
