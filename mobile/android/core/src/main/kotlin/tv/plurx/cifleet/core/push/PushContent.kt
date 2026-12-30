package tv.plurx.cifleet.core.push

import tv.plurx.cifleet.core.model.Attention
import tv.plurx.cifleet.core.nav.Deeplink
import tv.plurx.cifleet.core.nav.Destination

/**
 * The notification categories ci-fleet-notifier names (`category` of an FCM data message,
 * cifleet/notifier.py) and the buttons each carries. A button only opens a screen: nothing is
 * approved or sent from a notification, so none of them needs more than opening the app.
 */
enum class PushCategory(val raw: String) {
    /** An incident nothing is waiting on. */
    incident("incident"),

    /** An incident holding jobs: the second button opens the job that has waited longest. */
    incidentWaiting("incident_waiting"),
    request("request"),

    /** A watched action reached its end. */
    action("action"),

    /** Cleared items and anything with nowhere to lead. */
    notice("notice");

    val actions: List<PushAction>
        get() = when (this) {
            incident -> listOf(PushAction.Open("Open incident"))
            incidentWaiting -> listOf(PushAction.Open("Open incident"), PushAction.Why("Why waiting"))
            request -> listOf(PushAction.Open("Open request"))
            action -> listOf(PushAction.Open("Open action"))
            notice -> emptyList()
        }

    companion object {
        fun of(raw: String?): PushCategory? = entries.firstOrNull { it.raw == raw }
    }
}

sealed interface PushAction {
    val title: String

    /** Opens what the notification is about. */
    data class Open(override val title: String) : PushAction

    /** Opens the second place the notification names: the job that waits longest. */
    data class Why(override val title: String) : PushAction
}

/** How hard a notification interrupts (`interruption`): the channel it is posted on. */
enum class Interruption(val raw: String) {
    timeSensitive("time_sensitive"),
    normal("normal"),

    /** Replaces the notification of the same id without sound ("Cleared: …"). */
    passive("passive");

    companion object {
        fun of(raw: String?): Interruption = entries.firstOrNull { it.raw == raw } ?: normal
    }
}

/**
 * An alert as the notifier sends it: the attention item it is about and where its buttons lead. No
 * credential and no command is ever in a message.
 */
data class PushAlert(
    /** The attention id, or `watch-<action>`: one notification per id, an update replaces it. */
    val id: String,
    val kind: String?,
    val title: String,
    val body: String,
    val category: PushCategory,
    val interruption: Interruption,
    val target: Attention.Target?,
    val why: Attention.Target?,
) {
    /** A passive alert replaces the notification of its id silently. */
    val isSilent: Boolean get() = interruption == Interruption.passive

    /**
     * Where a tap lands: the notification itself, or with `why` its "Why waiting" button, which falls
     * back to the main target. A message that leads nowhere this app knows opens Now.
     */
    fun link(why: Boolean = false): Deeplink {
        val chosen = if (why) (this.why ?: target) else target
        return chosen?.let(Deeplink::ofPush) ?: Deeplink(Destination.now)
    }
}

/** What an FCM data message asks the app to show. */
sealed interface PushContent {
    data class Alert(val alert: PushAlert) : PushContent

    /** The ongoing notification of one action in flight: `update` it, or `end` it. */
    data class Activity(val actionID: String, val ends: Boolean, val activity: ActionActivity) : PushContent {
        /** What the message asks of a device that follows the actions in `watched`. */
        fun step(watched: Set<String>): Step = when {
            // An end is always honoured: it can only take a notification away.
            ends || activity.isFinal -> Step.end
            // An ongoing notification is shown only for an action this device asked to follow. A message
            // about any other (a stale registration, a watch dropped while it was on its way) shows nothing.
            actionID in watched -> Step.show
            else -> Step.ignore
        }

        enum class Step { show, end, ignore }
    }

    companion object {
        /**
         * Reads the `data` of an FCM message (every value a string, an absent one empty). Null for a
         * message that is not one this app shows: another type, or one without what it needs.
         */
        fun parse(data: Map<String, String>): PushContent? {
            fun text(key: String): String? = data[key]?.takeIf { it.isNotEmpty() }
            fun place(route: String, id: String): Attention.Target? {
                val name = text(route) ?: return null
                return Attention.Target(name, text(id) ?: return null)
            }
            return when (data["type"]) {
                "alert" -> Alert(
                    PushAlert(
                        id = text("id") ?: return null,
                        kind = text("kind"),
                        title = text("title") ?: return null,
                        body = text("body") ?: "",
                        // A category this app does not know has no buttons.
                        category = PushCategory.of(text("category")) ?: PushCategory.notice,
                        interruption = Interruption.of(text("interruption")),
                        target = place("route", "route_id"),
                        why = place("why_route", "why_id"),
                    ),
                )
                "activity" -> Activity(
                    // It names the notification and the link it opens: an id as a link may carry one.
                    actionID = text("action_id")?.takeIf(Deeplink::isID) ?: return null,
                    ends = when (data["event"]) {
                        "update" -> false
                        "end" -> true
                        else -> return null
                    },
                    activity = ActionActivity.of(data) ?: return null,
                )
                else -> null
            }
        }
    }
}
