package tv.plurx.cifleet.core.model

import tv.plurx.cifleet.core.control.ActionPhase

/**
 * One line of an action's journal as the screens show it: what was recorded, when, and the fixed
 * sentence for what that record does and does not establish.
 *
 * The journal is the collector's; this only names its events. A step that nothing has observed
 * yet is listed as not observed, never left out and never ticked.
 */
data class JournalStep(
    val id: String,
    /** The journal's own word, set in the monospaced face: `requested`, `agent_reported`. */
    val name: String,
    val at: Long?,
    val detail: String,
    val observed: Boolean,
) {
    companion object {
        /**
         * The recorded events, oldest first, then what the action still waits for.
         *
         * The collector re-checks a guarded action's postcondition on every pass and journals each
         * check; only the latest is listed. `brief` keeps the request, the offer and the owner's
         * answer, which is what a summary shows; the journal screen lists everything.
         */
        fun steps(events: List<JournalEvent>, action: Action?, brief: Boolean = false): List<JournalStep> {
            val ordered = events.sortedBy { it.seq }
            val lastCheck = ordered.lastOrNull { it.kind == "guarded_postcondition_observed" }?.seq
            var offered = false
            val steps = mutableListOf<JournalStep>()
            for (event in ordered) {
                if (event.kind == "guarded_postcondition_observed" && (brief || event.seq != lastCheck)) continue
                if (brief) {
                    when {
                        event.kind == "control_offered_unacknowledged" || event.kind == "guarded_offer_committed" -> {
                            if (offered) continue
                            offered = true
                        }
                        event.kind == "control_queued_volatile" || event.kind == "guarded_claim_committed" ||
                            event.kind == "guarded_terminal_disposition" ||
                            event.kind == "guarded_terminal_acknowledged" -> continue
                        event.kind == "guarded_owner_receipt" && event.payload["state"].string == "received" -> continue
                        else -> {}
                    }
                }
                steps.add(recorded(event, action = action))
            }
            if (action != null && (action.protection == "potentially_active" || steps.isEmpty() == false)) {
                steps.addAll(pending(action))
            }
            return steps
        }

        internal fun recorded(event: JournalEvent, action: Action? = null): JournalStep {
            val agent = event.sourceID ?: "host"
            val state = event.payload["state"].string
            val name: String
            val detail: String
            when {
                event.kind == "control_request_observed" -> {
                    name = "requested"
                    detail = "Persisted intent, signed by ${event.actor ?: "an operator"}. Not execution."
                }
                event.kind == "control_queued_volatile" -> {
                    name = "queued_volatile"
                    detail = "Held for the host agent's next poll. Lost if the collector restarts first."
                }
                event.kind == "control_offered_unacknowledged" -> {
                    name = "offered_unacknowledged"
                    detail = "Offered to the $agent host agent in its poll."
                }
                event.kind == "agent_result_observed" -> {
                    name = "agent_reported"
                    detail = "The $agent agent returned a receipt. A receipt is not the outcome."
                }
                event.kind == "control_refused" -> {
                    name = "refused"
                    detail = "The collector refused it. Nothing was done."
                }
                event.kind == "control_expired_undelivered" -> {
                    name = "expired_undelivered"
                    detail = "No agent collected it within its minute. Nothing was done."
                }
                event.kind == "control_delivery_unknown" -> {
                    name = "delivery_unknown"
                    detail = "An effect may have happened and the collector cannot say. It is not replayed."
                }
                event.kind == "forge_result_observed" -> {
                    name = "forge_returned"
                    detail = "The forge answered the request."
                }
                event.kind == "guarded_offer_committed" -> {
                    name = "offered"
                    detail = "Offered to the resource's owner in its report."
                }
                event.kind == "guarded_claim_committed" -> {
                    name = "claimed"
                    detail = "The owner claimed it: it may be carried out once, by that owner."
                }
                event.kind == "guarded_owner_receipt" && state == "received" -> {
                    name = "received"
                    detail = "Its owner ($agent) has the command."
                }
                event.kind == "guarded_owner_receipt" -> {
                    name = state ?: "owner_reported"
                    val said = action?.evidence["reason"].string
                    detail = "Its owner ($agent) returned a receipt" + (said?.let { ": $it" } ?: "") +
                        ". A receipt is not the outcome."
                }
                event.kind == "guarded_terminal_disposition" -> {
                    name = "disposition recorded"
                    detail = "The collector recorded the owner's answer as final for this command."
                }
                event.kind == "guarded_terminal_acknowledged" -> {
                    name = "acknowledged"
                    detail = "The owner acknowledged the collector's record."
                }
                event.kind == "guarded_postcondition_observed" -> {
                    name = "postcondition checked"
                    detail = "Evidence now: ${(event.payload["current_evidence"].string ?: "unknown").replace("_", " ")}; " +
                        "level ${event.payload["level"].string ?: "unverified"}."
                }
                else -> {
                    name = state ?: event.kind
                    detail = ""
                }
            }
            return JournalStep(id = "event-${event.seq}", name = name, at = event.observedAt, detail = detail, observed = true)
        }

        /**
         * What is known of a drain or a resume (png/IOSInFlight.png): the request, the agent's receipt,
         * then what only the runner's owner can say. `receipt` is the agent's own sentence and `busy`
         * what the last probe found the runner doing. Once the agent has answered, the offer it
         * answered is left to the full journal.
         */
        fun runnerControl(
            events: List<JournalEvent>,
            action: Action,
            runner: Snapshot.Runner?,
            receipt: String?,
            busy: String?,
        ): List<JournalStep> {
            val steps = steps(events = events, action = null, brief = true).toMutableList()
            val index = steps.indexOfFirst { it.name == "agent_reported" }
            if (index >= 0) {
                if (receipt != null) steps[index] = steps[index].copy(detail = "Receipt: $receipt.")
                steps.removeAll { it.name == "offered_unacknowledged" }
            }
            val phase = ActionPhase(action = action, runner = runner)
            if (!(phase.isOpen || phase == ActionPhase.confirmed)) return steps
            val done = phase == ActionPhase.confirmed
            if (action.action == "resume") {
                steps.add(
                    JournalStep(
                        id = "pending-resume", name = "confirmed resumed", at = null,
                        detail = if (done) {
                            "Its owner reports the marker gone. The runner takes jobs again."
                        } else {
                            "Set when the runner's owner reports the marker gone, never by this app."
                        },
                        observed = done,
                    ),
                )
                return steps
            }
            val at = if (done) runner?.pause?.confirmedAt else null
            steps.add(
                JournalStep(
                    id = "pending-unit", name = "unit stop", at = at,
                    detail = if (done) {
                        "The runner unit is stopped."
                    } else {
                        busy?.let { "$it A busy runner is not stopped." }
                            ?: "Idle at the last probe. The unit stops on the owner's next pass."
                    },
                    observed = done,
                ),
            )
            steps.add(
                JournalStep(
                    id = "pending-stop", name = "confirmed stopped", at = at,
                    detail = if (done) {
                        "Its owner reports the marker no longer reads draining. The slot is free."
                    } else {
                        "Set by the owning tool, never by this app. Until then the slot is not free and may " +
                            "take one more job."
                    },
                    observed = done,
                ),
            )
            return steps
        }

        /** What an action's outcome still needs, from its verification level (cifleet/recovery.py). */
        internal fun pending(action: Action): List<JournalStep> {
            val level = action.verification["level"].string ?: "unverified"
            val target = action.target["target"].string ?: "the target"
            when (action.action) {
                "drain" -> {
                    if (!(level == "unverified" && action.protection == "potentially_active")) return emptyList()
                    return listOf(
                        JournalStep(
                            id = "pending-stop", name = "confirmed stopped", at = null,
                            detail = "Set by the owning tool when the unit stops, never by this app.", observed = false,
                        ),
                    )
                }
                "start_vm" -> {
                    val online = level != "unverified"
                    val pickup = level == "pickup_verified"
                    return listOf(
                        JournalStep(
                            id = "pending-online", name = "runner online", at = null,
                            detail = if (online) "$target is registered online again." else "Nothing here proves $target booted.",
                            observed = online,
                        ),
                        JournalStep(
                            id = "pending-pickup", name = "independent pickup", at = null,
                            detail = if (pickup) "It took a waiting job." else "Resolved only when it takes a waiting job.",
                            observed = pickup,
                        ),
                    )
                }
                else -> {
                    if (!(level == "unverified" && action.protection == "potentially_active")) return emptyList()
                    return listOf(
                        JournalStep(
                            id = "pending-outcome", name = "outcome", at = null,
                            detail = "Nothing has observed the outcome.", observed = false,
                        ),
                    )
                }
            }
        }
    }
}

/** "Drain runner 60": the control and what it was sent to. */
val Action.title: String
    get() {
        val verbs = mapOf(
            "drain" to "Drain", "resume" to "Resume", "start_vm" to "Start VM", "cancel_run" to "Cancel run",
            "delete_runner" to "Delete runner",
        )
        val name = action ?: ""
        val verb = verbs[name] ?: (name.take(1).uppercase() + name.drop(1).replace("_", " "))
        return listOf(verb, target["target"].string ?: "").filter { it.isNotEmpty() }.joinToString(" ")
    }
