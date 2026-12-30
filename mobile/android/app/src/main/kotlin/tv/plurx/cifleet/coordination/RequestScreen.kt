package tv.plurx.cifleet.coordination

import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import tv.plurx.cifleet.control.Account
import tv.plurx.cifleet.control.ConfirmSpec
import tv.plurx.cifleet.shell.LocalTick
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import kotlinx.serialization.json.JsonPrimitive
import tv.plurx.cifleet.LocalApp
import tv.plurx.cifleet.control.ControlOffer
import tv.plurx.cifleet.control.ControlSpecs
import tv.plurx.cifleet.core.model.ClaimsView
import tv.plurx.cifleet.core.model.FleetRequest
import tv.plurx.cifleet.core.model.Snapshot
import tv.plurx.cifleet.core.model.get
import tv.plurx.cifleet.core.model.long
import tv.plurx.cifleet.core.text.Format
import tv.plurx.cifleet.core.text.Span
import tv.plurx.cifleet.shell.FleetBar
import tv.plurx.cifleet.shell.ScreenFrame
import tv.plurx.cifleet.shell.collect
import tv.plurx.cifleet.theme.ButtonKind
import tv.plurx.cifleet.theme.Clock
import tv.plurx.cifleet.theme.CodeText
import tv.plurx.cifleet.theme.EmptyRow
import tv.plurx.cifleet.theme.FactRow
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.Hairline
import tv.plurx.cifleet.theme.Notice
import tv.plurx.cifleet.theme.Palette
import tv.plurx.cifleet.theme.PlainRow
import tv.plurx.cifleet.theme.SectionHeading
import tv.plurx.cifleet.theme.Tone
import tv.plurx.cifleet.theme.Type

private fun kindWord(request: FleetRequest): String = when (request.kind) {
    "intent" -> "change intent"
    else -> request.kind.replace("_", " ")
}

/** The hosts a request names (`host:host2`), as the snapshot's runners name theirs. */
private fun hosts(request: FleetRequest): List<String> =
    (request.resources ?: emptyList()).filter { it.startsWith("host:") }.map { it.removePrefix("host:") }

/**
 * One request waiting for a decision (png/AndroidRequest.png): what is asked, by whom, for how long,
 * and what stands in its way now. It arrives with the decision sheet up, as rendered; nothing is decided
 * from the screen itself. A sheet that was put away comes back with Decide, under the conflicts.
 */
@Composable
fun RequestScreen(id: String) {
    val app = LocalApp.current
    val reads = app.session?.fleet
    val open = reads?.request(id)?.collect()?.value?.request?.takeIf { it.state == "pending" || it.state == "queued" }
    val snapshot = reads?.snapshot?.collect()?.value
    val now = reads?.attention?.collect()?.collectorNow(LocalTick.current)
    fun sheet(request: FleetRequest, clock: Clock, account: Account): ConfirmSpec {
        val named = hosts(request)
        return ControlSpecs.decide(
            request, clock, account,
            undrained = (snapshot?.runners ?: emptyList()).filter { it.alias in named && it.draining == true },
            running = { runner -> snapshot?.jobs?.running?.firstOrNull { it.runner == runner.name } },
            facts = false,
        )
    }
    // Once per arrival, when the request and what it conflicts with have been read.
    var offered by remember(id) { mutableStateOf(false) }
    LaunchedEffect(open?.id, snapshot != null) {
        val account = app.session?.account
        if (!offered && open != null && snapshot != null && account != null && app.controls.sheet == null) {
            offered = true
            app.controls.ask(sheet(open, Clock(System.currentTimeMillis(), now), account), account)
        }
    }
    ScreenFrame(
        bar = { fleet, clock ->
            val request = fleet?.request(id)?.collect()?.value?.request
            FleetBar(
                "Request ${id.take(8)}",
                request?.let { "${kindWord(it).replaceFirstChar(Char::uppercase)} · ${it.state} ${clock.since(it.createdAt)}" },
                back = true,
            )
        },
        needs = { listOf(it.request(id), it.claims, it.snapshot) },
        footer = { fleet, clock ->
            val request = fleet.request(id).collect().value?.request ?: return@ScreenFrame
            if (request.state != "pending" && request.state != "queued") return@ScreenFrame
            Hairline()
            Column(Modifier.fillMaxWidth().background(Palette.canvas).padding(horizontal = 16.dp, vertical = 10.dp)) {
                ControlOffer("Decide", Modifier.fillMaxWidth().testTag("request.decide"), kind = ButtonKind.primary, height = 48.dp) { account ->
                    sheet(request, clock, account)
                }
                Text(
                    "Approve, queue or deny. Nothing is sent until you choose in the sheet.",
                    Modifier.fillMaxWidth().padding(top = 6.dp), style = Type.legend, textAlign = TextAlign.Center,
                )
            }
        },
    ) { fleet, clock ->
        val feed = fleet.request(id).collect()
        val request = feed.value?.request
        if (request == null) {
            if (feed.freshness.missed > 0) {
                Notice(Glyph.triangle, "The request could not be read", "The collector did not answer for request ${id.take(8)}.")
            }
            return@ScreenFrame
        }
        val intent = request.detail["intent"]
        FactRow("Kind", kindWord(request) + if (intent["disruptive"] == JsonPrimitive(true)) ", disruptive" else "")
        FactRow("Requester", Format.holder(request.requester))
        FactRow("Resources", (request.resources ?: emptyList()).joinToString(" ") { "`$it`" })
        intent["ttl"].long?.let { FactRow("Wants", "${Span.text(it)}, when clear") }
        FactRow(
            "Filed",
            listOfNotNull(request.createdAt?.let { Format.clock(it) }, request.expiresAt?.let { "expires in ${clock.until(it)}" }).joinToString(" · "),
        )
        if (request.state != "pending") {
            FactRow(
                "Now",
                request.state + (request.decidedBy?.login?.let { " by $it" } ?: "") + (request.reason?.let { ": $it" } ?: ""),
                color = if (request.state == "queued") Palette.violetText else Palette.text,
            )
        }
        Conflicts(request, fleet.claims.collect().value, fleet.snapshot.collect().value, clock)
    }
}

/** What stands in the request's way as the ledger and the snapshot have it now. */
@Composable
private fun Conflicts(request: FleetRequest, claims: ClaimsView?, snapshot: Snapshot?, clock: Clock) {
    val conflicts = request.conflicts ?: emptyList()
    val named = hosts(request)
    val jobs = (snapshot?.jobs?.running ?: emptyList()).filter { job -> snapshot?.runners?.firstOrNull { it.name == job.runner }?.alias in named }
    SectionHeading("Conflicts", "live")
    if (conflicts.isEmpty() && jobs.isEmpty()) EmptyRow("Nothing holds what it asks for.", Glyph.ring, Tone.neutral)
    for (conflict in conflicts) {
        val claim = claims?.active?.firstOrNull { it.id == conflict.id }
        val where = (conflict.resources ?: emptyList()).filter { it.startsWith("host:") }.joinToString(", ") { it.removePrefix("host:") }
        PlainRow(Glyph.dot, Tone.blue, Modifier.semantics(mergeDescendants = true) {}) {
            CodeText(
                "${if (conflict.kind == "host") "Claim" else "Hold"} `${Format.shortClaim(conflict.id)}`" + if (where.isEmpty()) "" else " on $where",
                style = Type.rowTitle,
            )
            Text(
                listOf(
                    Format.holder(conflict.holder), claim?.purpose ?: "", Format.need(claim?.need?.memoryMiB, claim?.need?.cpus),
                    "ends on its own in ${clock.until(conflict.expiresAt)}",
                ).filter(String::isNotEmpty).joinToString(" · "),
                style = Type.detail,
            )
        }
    }
    for (job in jobs) {
        val runner = snapshot?.runners?.firstOrNull { it.name == job.runner }
        PlainRow(Glyph.ring, Tone.blue, Modifier.semantics(mergeDescendants = true) {}) {
            Text("CI job running on ${job.runner ?: "a runner"}", style = Type.rowTitle)
            Text(
                listOf(Format.shortRepo(job.repo), job.pr ?: "", job.name).filter(String::isNotEmpty).joinToString(" ") +
                    ". A change intent does not stop jobs" + if (runner?.draining == true) "; the drain is still only requested." else ".",
                style = Type.detail,
            )
        }
    }
}
