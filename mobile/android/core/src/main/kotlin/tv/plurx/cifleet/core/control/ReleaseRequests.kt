package tv.plurx.cifleet.core.control

import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonPrimitive
import tv.plurx.cifleet.core.model.BuildReview

// The three writes of Releases. None takes a request ID: the collector refuses a key it does not
// know, and a second request while one is going, a second cancel and a second pause change nothing.

/** Ask for a build of what the review showed. */
fun ControlRequest.Companion.release(
    app: String,
    name: String,
    review: BuildReview,
    reason: String,
    device: DeviceSession,
): ControlRequest = ControlRequest(
    path = "/api/releases/request",
    body = mapOf(
        "app" to JsonPrimitive(app), "platforms" to JsonArray(review.ids.map { JsonPrimitive(it) }),
        "rebuild" to JsonPrimitive(review.rebuild), "reason" to JsonPrimitive(reason),
        "session" to JsonPrimitive(device.session), "wait" to JsonPrimitive(review.wait),
    ),
    title = "Build $name",
)

/** Withdraw a build that has not started. */
fun ControlRequest.Companion.cancelRelease(id: Long, name: String): ControlRequest = ControlRequest(
    path = "/api/releases/cancel",
    body = mapOf("id" to JsonPrimitive(id)),
    title = "Cancel the $name build request",
)

/** Pause or resume one of an app's steps: `automatic` builds or `external` testers. */
fun ControlRequest.Companion.pauseRelease(app: String, kind: String, paused: Boolean, reason: String, title: String): ControlRequest =
    ControlRequest(
        path = "/api/releases/pause",
        body = mapOf(
            "app" to JsonPrimitive(app), "kind" to JsonPrimitive(kind), "paused" to JsonPrimitive(paused),
            "reason" to JsonPrimitive(reason),
        ),
        title = title,
    )
