package tv.plurx.cifleet.core.push

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

/**
 * `GET /api/actions/<id>/watched`: one action as the lock screen words it now (cifleet/attention.py
 * `watched`). The app follows its own ongoing notification with it while it is open;
 * ci-fleet-notifier pushes the same words when it is not.
 */
@Serializable
data class WatchedAction(
    @SerialName("action_id") val actionID: String? = null,
    /** `in_flight`, `confirmed` or `ended`. */
    val phase: String,
    val title: String? = null,
    val body: String? = null,
    val activity: ActionActivity,
)
