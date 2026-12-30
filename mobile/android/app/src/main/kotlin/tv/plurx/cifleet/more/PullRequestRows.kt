package tv.plurx.cifleet.more

import android.content.ActivityNotFoundException
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Intent
import android.net.Uri
import android.widget.Toast
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.ui.platform.LocalContext
import androidx.compose.runtime.Composable
import java.net.URI
import tv.plurx.cifleet.core.model.PullRequest
import tv.plurx.cifleet.core.model.Snapshot
import tv.plurx.cifleet.core.nav.MoreList
import tv.plurx.cifleet.core.state.Freshness
import tv.plurx.cifleet.core.text.Format
import tv.plurx.cifleet.core.text.Span
import tv.plurx.cifleet.more.lists.ItemRow
import tv.plurx.cifleet.more.lists.ListFrame
import tv.plurx.cifleet.more.lists.SideNote
import tv.plurx.cifleet.more.lists.ReadLine
import tv.plurx.cifleet.more.lists.count
import tv.plurx.cifleet.shell.collect
import tv.plurx.cifleet.theme.Clock
import tv.plurx.cifleet.theme.EmptyRow
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.SectionHeading
import tv.plurx.cifleet.theme.Tone

/** More's pull request list: the rows under the age of the snapshot they were read from. */
@Composable
internal fun PullRequestList() {
    ListFrame(MoreList.prs, needs = { listOf(it.snapshot) }) { fleet, clock ->
        val feed = fleet.snapshot.collect()
        val snapshot = feed.value
        if (snapshot != null) {
            ReadLine("Read ${clock.since(snapshot.generated)} ago from the collector's snapshot.")
            PullRequestRows(snapshot, clock, feed.freshness)
        }
    }
}

/** The open pull requests and whether each repository's were loaded at all; Jobs shows them too. */
@Composable
fun PullRequestRows(snapshot: Snapshot, clock: Clock, freshness: Freshness) {
    val prs = snapshot.prs ?: emptyList()
    val repos = snapshot.forge?.repos ?: emptyList()
    val unloaded = repos.filter { it.pullsLoaded != true }
    SectionHeading("Pull requests", trailing = "${prs.size}")
    if (prs.isEmpty()) NoPullRequests(repos, unloaded)
    for (pr in prs) PullRequestRow(pr, clock, freshness)
    SectionHeading("Repositories", trailing = "${repos.size}")
    if (repos.isEmpty()) EmptyRow("No repository is watched.", Glyph.ring, Tone.neutral)
    for (repo in repos) {
        val loaded = repo.pullsLoaded == true
        ItemRow(
            repo.name, if (loaded) Glyph.check else Glyph.triangle, if (loaded) Tone.blue else Tone.orange, mono = true,
            details = listOf(
                if (loaded) "Pull requests loaded." else repo.pullsError?.takeIf { it.isNotEmpty() } ?: "Pull requests not loaded.",
            ),
        )
    }
}

@Composable
private fun NoPullRequests(repos: List<Snapshot.Repo>, unloaded: List<Snapshot.Repo>) {
    if (repos.isEmpty() || unloaded.isNotEmpty()) {
        EmptyRow(
            "Pull requests are not loaded for " +
                (if (repos.isEmpty()) "any repository." else unloaded.joinToString(", ") { Format.shortRepo(it.name) } + "; this is not a count of zero."),
            Glyph.triangle, Tone.orange,
        )
    } else {
        EmptyRow("No pull request is open in the watched repositories.")
    }
}

@Composable
private fun PullRequestRow(pr: PullRequest, clock: Clock, freshness: Freshness) {
    val state = pr.state ?: "unknown"
    val attention = pr.group == "attention"
    val checks = pr.checks?.let { "checks ${count(it.passed)} of ${count(it.total)} passed" }
    val eta = pr.eta?.let { "ETA ${Span.text(it)}" }
    val second = listOfNotNull(checks, eta).joinToString(" · ")
    ItemRow(
        "#${pr.number ?: 0} ${pr.title ?: ""}",
        glyph = if (attention) Glyph.triangle else if (pr.group == "ready") Glyph.check else Glyph.dot,
        tone = if (attention) Tone.orange else Tone.blue,
        details = listOf(
            Format.shortRepo(pr.repo) + " · " + state.replace("_", " ") +
                (if (pr.draft == true) " · draft" else "") + (if (pr.conflict == true) " · conflict" else ""),
        ) + (if (second.isEmpty()) emptyList() else listOf(second)),
        trailing = pr.updatedTS?.let { clock.since(it) },
    )
    EffortControls(pr.attribution, freshness)
}

@Composable
internal fun EffortControls(attribution: Snapshot.EffortAttribution?, freshness: Freshness) {
    val linksCurrent = freshness.isLive && freshness.missed == 0
    val efforts = attribution?.efforts.orEmpty().filter { it.id.matches(effortId) }
    val status = when (attribution?.state) {
        "ambiguous" -> "Effort ownership is ambiguous"
        "automated" -> "Automated pull request"
        "source-only" -> "Source reference only"
        else -> if (efforts.isEmpty()) "Effort · Unlinked" else null
    }
    if (status != null) SideNote(status)
    for (effort in efforts) EffortAction(effort, linksCurrent)
}

private val effortId = Regex("E-[0-9A-F]{10}")

@Composable
private fun EffortAction(effort: PullRequest.Effort, linksCurrent: Boolean) {
    val context = LocalContext.current
    val dashboard = effort.url?.takeIf { linksCurrent }?.let { runCatching { URI(it) }.getOrNull() }?.takeIf {
        it.scheme in setOf("http", "https") && it.host != null && it.rawUserInfo == null &&
            it.rawPath in listOf("", "/") && it.rawQuery == null && it.rawFragment == effort.id &&
            (it.port == -1 || it.port in 1..65535)
    }
    TextButton(onClick = {
        if (dashboard == null) {
            val clipboard = context.getSystemService(ClipboardManager::class.java)
            clipboard?.setPrimaryClip(ClipData.newPlainText("Effort ID", effort.id))
            val message = if (clipboard == null) "Clipboard unavailable" else "Copied ${effort.id}"
            Toast.makeText(context, message, Toast.LENGTH_SHORT).show()
        } else {
            val link = Uri.Builder().scheme("effort").authority("record").appendPath(effort.id)
                .appendQueryParameter("origin", "${dashboard.scheme}://${dashboard.rawAuthority}").build()
            try {
                context.startActivity(Intent(Intent.ACTION_VIEW, link).setPackage("com.operator.effort"))
            } catch (_: ActivityNotFoundException) {
                try {
                    context.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(dashboard.toString())))
                } catch (_: ActivityNotFoundException) {
                    Toast.makeText(context, "No browser available", Toast.LENGTH_SHORT).show()
                }
            }
        }
    }) { Text(if (dashboard == null) "Copy effort ID ${effort.id}" else "Open effort ${effort.id}") }
}
