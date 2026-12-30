package tv.plurx.cifleet.more.lists

import androidx.compose.runtime.Composable
import tv.plurx.cifleet.core.model.CapacityView
import tv.plurx.cifleet.core.model.OverflowStatus
import tv.plurx.cifleet.core.model.Snapshot
import tv.plurx.cifleet.core.text.Format
import tv.plurx.cifleet.core.text.Span
import tv.plurx.cifleet.core.nav.MoreList
import tv.plurx.cifleet.shell.collect
import tv.plurx.cifleet.theme.EmptyRow
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.Palette
import tv.plurx.cifleet.theme.SectionHeading
import tv.plurx.cifleet.theme.Tone

@Composable
internal fun CapacityList() {
    ListFrame(MoreList.capacity, needs = { listOf(it.capacity, it.snapshot, it.overflow) }) { fleet, clock ->
        val capacity = fleet.capacity.collect().value
        if (capacity != null) {
            ReadLine(
                "Capacity as observed ${clock.since(capacity.observedAt)} ago" +
                    (if (capacity.current == false) ", not current." else "."),
            )
            Totals(capacity)
        }
        fleet.snapshot.collect().value?.let { Pools(it.pools) }
        if (capacity != null) Selectors(capacity)
        fleet.overflow.collect().value?.let { OverflowSection(it) }
    }
}

@Composable
internal fun Totals(capacity: CapacityView) {
    SectionHeading("Fleet totals")
    val totals = capacity.totals
    if (totals != null) {
        Fact("Registered", count(totals.registered))
        Fact("Online registrations", count(totals.onlineRegistrations))
        Fact("Service slots observed", count(totals.observedServiceSlots))
        Fact("Slots known busy / free", "${count(totals.knownBusySlots)} / ${count(totals.knownFreeSlots)}")
    } else {
        EmptyRow("The collector sent no totals.", Glyph.ring, Tone.neutral)
    }
    capacity.nonadditive?.let { SideNote(it, Palette.tertiary) }
}

@Composable
internal fun Pools(pools: List<Snapshot.Pool>) {
    SectionHeading("Pools", trailing = "${pools.size}")
    if (pools.isEmpty()) EmptyRow("No runner pool is configured.", Glyph.ring, Tone.neutral)
    for (pool in pools) {
        val unsatisfiable = pool.unsatisfiable == true
        val none = (pool.registered ?: 0) > 0 && pool.online == 0L
        ItemRow(
            pool.name,
            glyph = if (unsatisfiable) Glyph.diamond else if (none) Glyph.triangle else Glyph.dot,
            tone = if (unsatisfiable || none) Tone.orange else Tone.blue,
            mono = true,
            details = listOf(
                "registered ${count(pool.registered)} · online ${count(pool.online)} · " +
                    "slots ${count(pool.busySlots)} busy of ${count(pool.onlineSlots)}" +
                    (if (unsatisfiable) " · unsatisfiable" else if (none) " · none online" else ""),
            ),
            trailing = if ((pool.waiting ?: 0) > 0) "${count(pool.waiting)} waiting · ${Span.text(pool.oldestWait ?: 0)}" else null,
        )
    }
}

@Composable
internal fun Selectors(capacity: CapacityView) {
    SectionHeading("Selectors", trailing = "${capacity.items.size}")
    if (capacity.items.isEmpty()) EmptyRow("No selector has been observed.", Glyph.ring, Tone.neutral)
    for (item in capacity.items) {
        val ready = (item.readyJobsObserved ?: 0) + (item.readyJobsUncertain ?: 0)
        ItemRow(
            (item.labels ?: emptyList()).joinToString(" · "),
            glyph = if (ready > 0) Glyph.ring else Glyph.dot,
            tone = if (ready > 0) Tone.orange else Tone.blue,
            mono = true,
            details = listOf(
                Format.shortRepo(item.repo) + " · registered ${count(item.registered)} · online " +
                    count(item.onlineRegistrations) +
                    " · ready jobs ${count(item.readyJobsObserved)} seen, ${count(item.readyJobsUncertain)} uncertain",
            ) + listOfNotNull(item.recommendation?.nextStep),
        )
    }
}

@Composable
internal fun OverflowSection(overflow: OverflowStatus) {
    SectionHeading("AWS overflow")
    val live = overflow.live == true
    ItemRow(
        overflow.state?.let { "Scaler status $it" } ?: "Scaler status not sent",
        glyph = if (live) Glyph.dot else Glyph.ring,
        tone = if (live) Tone.blue else Tone.neutral,
        details = listOfNotNull(overflow.reason),
        trailing = overflow.age?.let { Span.text(it) },
    )
}
