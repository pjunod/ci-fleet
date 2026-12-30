package tv.plurx.cifleet.releases

import tv.plurx.cifleet.control.Account
import tv.plurx.cifleet.control.ConfirmSpec
import tv.plurx.cifleet.control.ControlSpecs
import tv.plurx.cifleet.core.control.ControlRequest
import tv.plurx.cifleet.core.control.InputRefusal
import tv.plurx.cifleet.core.control.cancelRelease
import tv.plurx.cifleet.core.control.pauseRelease
import tv.plurx.cifleet.core.control.release
import tv.plurx.cifleet.core.model.ReleaseWords
import tv.plurx.cifleet.core.model.ReleasesView
import tv.plurx.cifleet.core.model.isHeld
import tv.plurx.cifleet.core.model.plan
import tv.plurx.cifleet.core.model.review
import tv.plurx.cifleet.core.model.since

/** The confirm sheets of Releases: the console's review sheet, pause and cancel. */
internal object ReleaseSpecs {
    fun build(view: ReleasesView, app: ReleasesView.App, only: List<String>?, account: Account, answered: () -> Unit): ConfirmSpec {
        val offered = app.plan(only).platforms
        fun ticked(values: Map<String, String>) = view.review(app, offered.map { it.id }.filter { values[it] == "1" })
        val first = view.review(app, offered.map { it.id })
        return ConfirmSpec(
            title = "Build ${app.name} now",
            explanation = first.explanation,
            fields = offered.map {
                ConfirmSpec.Field(it.id, ReleaseWords.platformInSheet(it.id), ConfirmSpec.Field.Kind.Check(it.since), "1")
            },
            footnote = "Shows as requested until the upload is recorded. The Journal records who asked.",
            choices = listOf(
                ConfirmSpec.Choice(first.confirm, fill = { reason, values ->
                    val review = ticked(values)
                    review.blocked?.let { throw InputRefusal(it) }
                    ControlRequest.release(app.id, app.name, review, reason, account.device)
                }),
            ),
            live = { values ->
                val review = ticked(values)
                ConfirmSpec.Live(
                    explanation = review.explanation,
                    facts = listOf(
                        ConfirmSpec.Fact("From", review.from),
                        ConfirmSpec.Fact("Goes to", review.goesTo),
                        ConfirmSpec.Fact("Wait", review.waiting),
                        ControlSpecs.signedAs(account),
                    ),
                    blocked = review.blocked,
                    confirm = review.confirm,
                    reasonRequired = review.rebuild,
                )
            },
            reasonLabel = "Reason (optional, recorded in the journal)",
            dismiss = "Cancel",
            answered = answered,
            told = { ConfirmSpec.Told("Requested", "It shows as requested until the upload is recorded.") },
        )
    }

    fun cancel(app: ReleasesView.App, id: Long, account: Account, answered: () -> Unit) = ConfirmSpec(
        title = "Cancel the ${app.name} build request",
        explanation = "It has not started, so nothing has been built.",
        facts = listOf(ControlSpecs.signedAs(account)),
        footnote = "",
        choices = listOf(ConfirmSpec.Choice("Cancel request") { ControlRequest.cancelRelease(id, app.name) }),
        keep = "Keep the request",
        asksReason = false,
        answered = answered,
        told = { ConfirmSpec.Told("Cancelled", "Nothing was built.") },
    )

    fun pause(app: ReleasesView.App, kind: String, account: Account, answered: () -> Unit): ConfirmSpec {
        val resume = app.pauses?.get(kind).isHeld
        val what = if (kind == "automatic") "automatic builds" else "sending to external testers"
        val title = "${if (resume) "Resume" else "Pause"} $what for ${app.name}"
        return ConfirmSpec(
            title = title,
            explanation = when {
                resume -> "What waited goes out on the next normal run."
                kind == "automatic" -> "Nothing is built on its own until you resume. You can still build from here."
                else -> "New builds still reach internal testers. A build Apple is already reviewing is not withdrawn."
            },
            facts = listOf(ControlSpecs.signedAs(account)),
            footnote = "Applies once the signing Mac confirms it, usually within a minute.",
            choices = listOf(
                ConfirmSpec.Choice(if (resume) "Resume" else "Pause") { ControlRequest.pauseRelease(app.id, kind, !resume, it, title) },
            ),
            reasonLabel = "Reason (optional, recorded in the journal)",
            dismiss = "Cancel",
            answered = answered,
            told = { ConfirmSpec.Told(if (resume) "Resuming" else "Pausing", "It applies once the signing Mac confirms it.") },
        )
    }
}
