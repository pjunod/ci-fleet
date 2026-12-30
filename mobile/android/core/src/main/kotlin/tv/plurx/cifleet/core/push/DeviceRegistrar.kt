package tv.plurx.cifleet.core.push

import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import tv.plurx.cifleet.core.control.ControlAnswer
import tv.plurx.cifleet.core.control.ControlClient
import tv.plurx.cifleet.core.model.DeviceList
import tv.plurx.cifleet.core.model.FleetJson
import tv.plurx.cifleet.core.model.PushDevice
import tv.plurx.cifleet.core.model.get
import tv.plurx.cifleet.core.model.string
import tv.plurx.cifleet.core.net.CollectorError

/**
 * Where this device's own token for the collector lives: the secret a registration answers
 * (`POST /api/devices`), good only for this device's push token, its watches and its removal.
 */
interface DeviceTokenStore {
    suspend fun token(): String?
    suspend fun store(token: String)
    suspend fun remove()
}

/** What this install tells the collector about itself when it registers. */
data class DeviceIdentity(
    /** Made once per install and kept: the registration's key (`android-5f6a7b8c9d0e`). */
    val deviceID: String,
    val name: String,
    val appBuild: String,
    /** The coordination session (`android-1a2b3c4d`), so a device in More → Devices is the one in the ledger. */
    val session: String,
)

sealed class DeviceError(message: String) : Exception(message) {
    /** This device is not registered with the collector (or its registration was removed there). */
    data object NotRegistered : DeviceError("not registered") {
        private fun readResolve(): Any = NotRegistered
    }

    /**
     * The collector did not accept the operator's token (401): the forge rejects it, so what is kept
     * on this device is no sign-in any more.
     */
    data class NotSignedIn(val said: String) : DeviceError(said)

    /** Another login owns this device's registration (403): only they register it again, or revoke it. */
    data class OwnedByAnother(val said: String) : DeviceError(said)

    /** The collector's own sentence for a refusal. */
    data class Refused(val said: String) : DeviceError(said)

    data class Collector(val error: CollectorError) : DeviceError(error.message ?: "collector")

    /** As a sentence for the screen. */
    val words: String
        get() = when (this) {
            NotRegistered -> "This device is not registered with the collector."
            is NotSignedIn -> "The collector did not accept the token kept on this device ($said). Sign out and sign in again under More, then turn notifications on."
            is OwnedByAnother -> "The collector says: $said. To be told under your own login, register this install as a new device."
            is Refused -> said
            is Collector -> when (error) {
                CollectorError.NotServed -> "This collector does not serve push registrations yet."
                is CollectorError.Unreachable -> "The collector cannot be reached. ${error.reason}"
                CollectorError.TimedOut -> "The collector did not answer in time."
                else -> "The collector did not answer."
            }
        }
}

/**
 * This device's push registration with one collector: registering it (the operator's token, once),
 * then keeping its push token current, watching actions and removing itself with the device token.
 *
 * Both kinds of token go through [ControlClient.postAuthorized], which sends one only where the
 * collector takes one.
 */
class DeviceRegistrar(val client: ControlClient, val store: DeviceTokenStore, val identity: DeviceIdentity) {
    suspend fun isRegistered(): Boolean = store.token() != null

    /**
     * Registers the device, or registers it again, as the operator whose token this is.
     *
     * @throws DeviceError
     */
    suspend fun register(pushToken: String, operatorToken: String): PushDevice {
        val body = obj(
            "device_id" to identity.deviceID, "platform" to "android", "push_token" to pushToken,
            "name" to identity.name, "app_build" to identity.appBuild, "session" to identity.session,
        )
        val answer = send("/api/devices", body, "token $operatorToken")
        val secret = answer.body["device_token"].string
        val device = device(answer)
        if (secret == null || device == null) throw DeviceError.Collector(CollectorError.Undecodable("device registration"))
        store.store(secret)
        return device
    }

    /**
     * Whether the collector's device list says this device's registration lapsed. When it does, the
     * device token, which the collector now refuses, is forgotten: the device is not registered until
     * its operator signs in and registers it again.
     */
    suspend fun lapsed(list: DeviceList): Boolean {
        if (list.devices.none { it.deviceID == identity.deviceID && it.lapsed }) return false
        store.remove()
        return true
    }

    /**
     * The push service gave this device a new token, or the app was updated.
     *
     * @throws DeviceError
     */
    suspend fun refresh(pushToken: String): PushDevice {
        val answer = own("push", obj("push_token" to pushToken, "app_build" to identity.appBuild))
        return device(answer) ?: throw DeviceError.Collector(CollectorError.Undecodable("device"))
    }

    /**
     * Asks to be told when the action is confirmed or ends. `watching = false` stops.
     *
     * @throws DeviceError
     */
    suspend fun watch(actionID: String, watching: Boolean = true) {
        val body = mutableMapOf<String, JsonElement>("action_id" to JsonPrimitive(actionID))
        if (!watching) body["watch"] = JsonPrimitive(false)
        own("watch", JsonObject(body))
    }

    /**
     * Removes this device's registration and forgets its token.
     *
     * @throws DeviceError
     */
    suspend fun unregister() {
        try {
            own("revoke", JsonObject(emptyMap()))
        } finally {
            store.remove()
        }
    }

    private suspend fun own(verb: String, body: JsonObject): ControlAnswer {
        val secret = store.token() ?: throw DeviceError.NotRegistered
        try {
            return send("/api/devices/${identity.deviceID}/$verb", body, "Device $secret")
        } catch (error: DeviceError.NotRegistered) {
            // The registration was removed at the collector (a sign-out, a revoke from another device).
            store.remove()
            throw error
        }
    }

    private suspend fun send(path: String, body: JsonObject, authorization: String): ControlAnswer {
        val answer = try {
            client.postAuthorized(path, body, authorization)
        } catch (error: CollectorError) {
            throw DeviceError.Collector(error)
        }
        if (answer.status == 200) return answer
        val said = answer.body["error"].string
        // The collector does not know this device's token, or its registration lapsed: it is no longer registered there.
        if (answer.status == 401 && authorization.startsWith("Device ")) throw DeviceError.NotRegistered
        if (answer.status == 401) throw DeviceError.NotSignedIn(said ?: "it answered 401")
        if (answer.status == 403 && said?.startsWith(OWNED) == true) throw DeviceError.OwnedByAnother(said)
        if (answer.status == 404 && answer.body["error"].string == "not found") throw DeviceError.Collector(CollectorError.NotServed)
        throw DeviceError.Refused(answer.body["error"].string ?: "The collector answered ${answer.status}.")
    }

    private fun device(answer: ControlAnswer): PushDevice? {
        val body = answer.body["device"] ?: return null
        return try {
            FleetJson.decodeFromJsonElement(PushDevice.serializer(), body)
        } catch (_: Exception) {
            null
        }
    }

    private companion object {
        /** How the collector starts its refusal of a device id another login registered. */
        const val OWNED = "this device is registered to "
    }

    private fun obj(vararg members: Pair<String, String>): JsonObject = JsonObject(members.associate { (key, value) -> key to JsonPrimitive(value) })
}
