package tv.plurx.cifleet.core.model

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

/** `GET /api/releases`: each app's test builds, as `cifleet/releases.py` `view` reduces them. */
@Serializable
data class ReleasesView(
    val generated: Long? = null,
    /** False when the collector has no apps set up. */
    val configured: Boolean? = null,
    val signing: Signing? = null,
    val testers: TesterRead? = null,
    val apps: List<App> = emptyList(),
) {
    @Serializable
    data class Signing(
        /** `online`, `silent` or `never`. */
        val state: String? = null,
        @SerialName("seen_at") val seenAt: Long? = null,
        val lane: List<Lane>? = null,
    )

    /** A release run the signing Mac has or is waiting to take. */
    @Serializable
    data class Lane(val name: String? = null, val state: String? = null)

    /** When Apple was last asked who has what. */
    @Serializable
    data class TesterRead(val checked: Long? = null)

    @Serializable
    data class App(
        val id: String,
        val name: String,
        val buildable: Boolean? = null,
        val blocked: String? = null,
        @SerialName("can_rebuild") val canRebuild: Boolean? = null,
        val error: String? = null,
        val platforms: List<Platform> = emptyList(),
        val head: String? = null,
        /** When the signing Mac last read this app's records. */
        @SerialName("read_at") val readAt: Long? = null,
        /** The listed changes; the list can be cut, so a platform's count is its own `waiting`. */
        val waiting: List<Change>? = null,
        /** How many wait, listed or not. */
        @SerialName("waiting_count") val waitingCount: Long? = null,
        val builds: List<Build>? = null,
        @SerialName("next_at") val nextAt: Long? = null,
        /** By kind (`automatic`, `external`): only what this app can pause has a key. */
        val pauses: Map<String, Pause>? = null,
        val main: Main? = null,
        val building: Run? = null,
        val request: BuildRequest? = null,
        @SerialName("last_request") val lastRequest: BuildRequest? = null,
        val failure: Failure? = null,
    )

    @Serializable
    data class Platform(
        val id: String,
        /** `waiting`, `current`, `failed` or `unknown`. */
        val state: String? = null,
        /** The upload records and main were read lately; false also beside `failed`. */
        val known: Boolean? = null,
        val waiting: Long? = null,
        @SerialName("oldest_at") val oldestAt: Long? = null,
        val version: String? = null,
        /** The newest build on record; null when nothing was ever recorded. */
        val build: Long? = null,
        val testers: String? = null,
    )

    @Serializable
    data class Change(
        val sha: String? = null,
        val pr: Long? = null,
        val title: String? = null,
        val at: Long? = null,
        val platforms: List<String>? = null,
        val url: String? = null,
    )

    @Serializable
    data class Build(
        val build: Long,
        val at: Long? = null,
        /** Platform to the build before it there, or null for the first on record. */
        val platforms: Map<String, Long?> = emptyMap(),
        val changes: List<Change>? = null,
        /** How many went in; `changes` can be cut. */
        @SerialName("change_count") val changeCount: Long? = null,
        /** The platforms all its changes are of, listed or not. */
        val touched: List<String>? = null,
    )

    @Serializable
    data class Pause(
        /** `on`, `pausing`, `paused` or `resuming`. */
        val state: String? = null,
        val actor: String? = null,
        val reason: String? = null,
    )

    /** The checks on `main`'s head. */
    @Serializable
    data class Main(val sha: String? = null, val state: String? = null, val failing: List<String>? = null)

    @Serializable
    data class Run(val started: Long? = null, val created: Long? = null)

    /** A build someone asked for. */
    @Serializable
    data class BuildRequest(
        val id: Long,
        val actor: String? = null,
        val state: String? = null,
        @SerialName("state_at") val stateAt: Long? = null,
        val detail: String? = null,
    )

    @Serializable
    data class Failure(
        val url: String? = null,
        val at: Long? = null,
        val line: String? = null,
        val platforms: List<String>? = null,
    )
}
