package tv.plurx.cifleet.core.control

import java.util.UUID
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import tv.plurx.cifleet.core.model.RecoveryPlan

/**
 * One write to the collector: where it goes, what it says, and the ID that makes sending it twice
 * the same as sending it once.
 */
@Serializable
data class ControlRequest(
    /** The request ID, made on the device before anything is sent (32 hex digits). */
    val id: String = newID(),
    val path: String,
    val body: Map<String, JsonElement>,
    /** What it is, as the screens say it: "Drain runner 61". */
    val title: String,
) {
    /**
     * The body as sent. Routes that take a request ID get this request's; the decision and release
     * routes take none and are safe to repeat because the record's state refuses a second one.
     */
    val payload: JsonObject
        get() = JsonObject(if (takesRequestID(path)) body + ("request_id" to JsonPrimitive(id)) else body)

    companion object {
        fun newID(): String = UUID.randomUUID().toString().replace("-", "").lowercase()

        fun takesRequestID(path: String): Boolean =
            path in listOf("/api/control", "/api/recovery/start", "/api/claims", "/api/intents", "/api/requests")

        /** Drain, resume, start VM, cancel run: the collector's journaled controls. */
        fun control(action: String, target: String, reason: String, repo: String? = null, title: String): ControlRequest {
            val body = mutableMapOf<String, JsonElement>(
                "action" to JsonPrimitive(action), "target" to JsonPrimitive(target), "reason" to JsonPrimitive(reason),
            )
            if (repo != null) body["repo"] = JsonPrimitive(repo)
            return ControlRequest(path = "/api/control", body = body, title = title)
        }

        /** A guarded start of the plan that was read: the collector acts only if it is still that plan. */
        fun recovery(resourceID: String, plan: RecoveryPlan, reason: String, title: String): ControlRequest? {
            val hash = plan.planHash ?: return null
            val precondition = plan.precondition ?: return null
            val validUntil = plan.validUntil ?: return null
            return ControlRequest(
                path = "/api/recovery/start",
                body = mapOf(
                    "resource_id" to JsonPrimitive(resourceID), "plan_hash" to JsonPrimitive(hash),
                    "precondition" to precondition, "valid_until" to JsonPrimitive(validUntil),
                    "authorization_seconds" to JsonPrimitive(60), "reason" to JsonPrimitive(reason),
                ),
                title = title,
            )
        }

        /** Approve, queue or deny a request, as a person. */
        fun decision(verb: String, request: String, reason: String, device: DeviceSession, title: String): ControlRequest =
            ControlRequest(
                path = "/api/requests/$request/$verb",
                body = mapOf(
                    "session" to JsonPrimitive(device.session), "harness" to JsonPrimitive("human"),
                    "reason" to JsonPrimitive(reason),
                ),
                title = title,
            )

        /**
         * Release a host claim (or close an intent). This device ends its own hold as its holder; one
         * another session of the same login holds is ended with `force`, which the ledger records
         * with the reason.
         */
        fun release(
            id: String,
            intent: Boolean = false,
            heldBy: String?,
            reason: String,
            device: DeviceSession,
            title: String,
        ): ControlRequest {
            val body = mutableMapOf<String, JsonElement>("session" to JsonPrimitive(device.session))
            // The ledger takes a reason or none; ending another session's hold needs one, with force.
            if (reason.isNotEmpty()) body["reason"] = JsonPrimitive(reason)
            if (heldBy != device.session) body["force"] = JsonPrimitive(true)
            return ControlRequest(
                path = "/api/${if (intent) "intents" else "claims"}/$id/${if (intent) "close" else "release"}",
                body = body, title = title,
            )
        }
    }
}

/** Who this install is in the coordination ledger: a person, on one device. */
data class DeviceSession(
    /** `android-1a2b3c4d`: made once per install and kept, as the console keeps `console-xxxxxxxx`. */
    val session: String,
) {
    companion object {
        fun new(): DeviceSession = DeviceSession("android-" + ControlRequest.newID().take(8))
    }
}
