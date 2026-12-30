package tv.plurx.cifleet.core.control

import kotlinx.serialization.Serializable

/**
 * A control that was sent and has no answer yet, kept on the device so that closing the app does
 * not lose the fact that it may have been recorded.
 */
@Serializable
data class PendingControl(
    val request: ControlRequest,
    /** The device's clock (milliseconds) when it was first sent. */
    val sentAt: Long,
    val attempts: Int,
) {
    val id: String get() = request.id
}

/** The kept controls, per collector. A request holds no credential. */
interface PendingControlStore {
    suspend fun all(): List<PendingControl>
    suspend fun put(control: PendingControl)
    suspend fun remove(id: String)
}
