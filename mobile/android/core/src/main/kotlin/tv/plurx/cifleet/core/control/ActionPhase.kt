package tv.plurx.cifleet.core.control

import tv.plurx.cifleet.core.model.Action
import tv.plurx.cifleet.core.model.Snapshot
import tv.plurx.cifleet.core.model.get
import tv.plurx.cifleet.core.model.string

/**
 * What the journal says of an action, in the few phases the screens word differently.
 *
 * It is read from the collector's action and, for a drain, from what the runner's owner reports;
 * the app never moves an action forward itself.
 */
enum class ActionPhase {
    /** Recorded; the owning agent has not been offered it. */
    requested,

    /** Offered to the owning agent, which has not answered. */
    offered,

    /** The owner returned a receipt; the outcome is not observed. */
    reported,

    /** The owner's tool or the collector's evidence confirms the outcome. */
    confirmed,

    /** The collector refused it; nothing was done. */
    refused,

    /** The owning agent never collected it within its minute; nothing was done. */
    expired,

    /** An effect may have happened and the collector cannot say. */
    uncertain,

    /** The journal has closed it without a confirmation this app knows how to word. */
    closed;

    /** Still waiting on something nothing has observed. */
    val isOpen: Boolean get() = this == requested || this == offered || this == reported

    companion object {
        /** @param runner the runner a drain or resume names, as the snapshot has it now. */
        operator fun invoke(action: Action, runner: Snapshot.Runner? = null): ActionPhase {
            val level = action.verification["level"].string
            val fallback = if (action.protection == "potentially_active") reported else closed
            return when (action.state) {
                "refused" -> refused
                "expired_undelivered" -> expired
                "delivery_unknown" -> uncertain
                "requested", "queued_volatile", "issued" -> requested
                "offered_unacknowledged", "offered", "received", "claimed" -> offered
                "agent_reported", "owner_reported", "forge_request_returned" -> when (action.action) {
                    "drain" -> if (runner != null && runner.paused == true && runner.draining != true) confirmed else reported
                    "resume" -> if (runner != null && runner.paused != true) confirmed else reported
                    "start_vm" -> if (level == "service_restored" || level == "pickup_verified") confirmed else reported
                    "cancel_run", "delete_runner" -> if (action.state == "forge_request_returned") confirmed else reported
                    else -> fallback
                }
                else -> fallback
            }
        }
    }
}
