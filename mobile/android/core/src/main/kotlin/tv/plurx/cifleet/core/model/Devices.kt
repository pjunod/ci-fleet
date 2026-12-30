package tv.plurx.cifleet.core.model

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

/**
 * `GET /api/devices`: the devices registered for push, without their secrets, and whether push is
 * delivering (cifleet/devices.py).
 */
@Serializable
data class DeviceList(
    val devices: List<PushDevice>,
    val push: PushHealth? = null,
)

@Serializable
data class PushDevice(
    @SerialName("device_id") val deviceID: String,
    val name: String? = null,
    val platform: String? = null,
    val environment: String? = null,
    val login: String? = null,
    @SerialName("app_build") val appBuild: String? = null,
    val session: String? = null,
    @SerialName("registered_at") val registeredAt: Long? = null,
    @SerialName("refreshed_at") val refreshedAt: Long? = null,
    /**
     * False once it cannot be pushed to: the push service called its token dead, or its registration
     * lapsed ([lapsed]). It is told nothing until its app registers again.
     */
    @SerialName("has_token") val hasToken: Boolean? = null,
    @SerialName("dead_at") val deadAt: Long? = null,
    @SerialName("dead_reason") val deadReason: String? = null,
    @SerialName("last_delivery") val lastDelivery: Delivery? = null,
    /** Actions it asked to hear the end of. */
    val watching: Long? = null,
) {
    val id: String get() = deviceID

    /**
     * The registration lapsed: the forge has not confirmed its operator's token for 30 days, or
     * rejected it (cifleet/devices.py, "A registration lapses"). The collector refuses its device
     * token until the operator signs in on it and registers it again.
     */
    val lapsed: Boolean get() = hasToken == false && deadReason?.startsWith(LAPSED) == true

    /** Why it cannot be pushed to and what puts that right, as a sentence; null while it can. */
    val unreachable: String?
        get() = when {
            hasToken != false -> null
            lapsed -> "${deadReason?.replaceFirstChar(Char::uppercase)}."
            else -> "The push service no longer knows it (${deadReason ?: "no reason given"}). Open the app on it to register again."
        }

    companion object {
        /** How the collector starts the reason of a lapsed registration. */
        const val LAPSED = "Registration lapsed"
    }

    @Serializable
    data class Delivery(
        val at: Long? = null,
        val channel: String? = null,
        /** `delivered` (accepted by the push service), `failed` or `dead`. */
        val outcome: String? = null,
        val detail: String? = null,
    )
}

/**
 * Whether notifications reach the registered devices: `idle` (none registered), `delivering`, or
 * `not_delivering` with the collector's sentence for why.
 */
@Serializable
data class PushHealth(
    val state: String,
    val detail: String? = null,
    val since: Long? = null,
    /** The collector has a notifier credential configured. */
    val configured: Boolean? = null,
    val devices: Long? = null,
    val notifier: Notifier? = null,
) {
    @Serializable
    data class Notifier(
        @SerialName("reported_at") val reportedAt: Long? = null,
        val version: String? = null,
        val apns: Service? = null,
        val fcm: Service? = null,
    )

    @Serializable
    data class Service(
        val state: String,
        val detail: String? = null,
    )

    val isDelivering: Boolean get() = state == "delivering"
}
