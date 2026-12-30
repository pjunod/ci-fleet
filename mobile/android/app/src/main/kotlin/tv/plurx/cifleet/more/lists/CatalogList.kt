package tv.plurx.cifleet.more.lists

import androidx.compose.runtime.Composable
import kotlinx.serialization.json.JsonElement
import tv.plurx.cifleet.core.nav.MoreList
import tv.plurx.cifleet.shell.collect
import tv.plurx.cifleet.theme.EmptyRow
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.SectionHeading
import tv.plurx.cifleet.theme.Tone

@Composable
internal fun CatalogList() {
    ListFrame(MoreList.catalog, needs = { listOf(it.catalog) }) { fleet, _ ->
        val catalog = fleet.catalog.collect().value
        if (catalog != null) {
            ReadLine("The job catalog, revision ${count(catalog.revision)}.")
            SectionHeading("Source")
            Fact("Repository", catalog.repo ?: "–")
            Fact("Branch", catalog.branch ?: "–")
            Fact("Editable here", catalog.editable?.let { if (it) "yes" else "no" } ?: "–", mono = false)
            Names("Jobs", catalog.jobs, "The catalog holds no job.")
            Names("Images", catalog.images, "The catalog holds no image.")
            val removed = catalog.removed
            if (removed != null && removed.isNotEmpty()) Names("Removed", removed, "")
            SectionHeading("Repositories", trailing = "${catalog.repos?.size ?: 0}")
            for (repo in catalog.repos ?: emptyList()) {
                val own = repo == catalog.repo
                ItemRow(
                    repo, glyph = if (own) Glyph.check else Glyph.ring, tone = if (own) Tone.blue else Tone.neutral,
                    mono = true, details = if (own) listOf("The catalog's repository.") else emptyList(),
                )
            }
        }
    }
}

@Composable
private fun Names(title: String, entries: Map<String, JsonElement>?, empty: String) {
    val keys = (entries ?: emptyMap()).keys.sorted()
    SectionHeading(title, trailing = "${keys.size}")
    if (keys.isEmpty()) EmptyRow(empty, Glyph.ring, Tone.neutral)
    for (key in keys) ItemRow(key, Glyph.ring, Tone.neutral, mono = true)
}
