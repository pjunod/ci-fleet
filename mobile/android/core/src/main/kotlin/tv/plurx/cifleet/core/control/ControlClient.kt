package tv.plurx.cifleet.core.control

import java.io.IOException
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import tv.plurx.cifleet.core.model.FleetJson
import tv.plurx.cifleet.core.net.CollectorEndpoint
import tv.plurx.cifleet.core.net.CollectorError
import tv.plurx.cifleet.core.net.HttpRequest
import tv.plurx.cifleet.core.net.OkHttpTransport
import tv.plurx.cifleet.core.net.Transport

/** Who the collector says a token is (`POST /api/whoami`). */
@Serializable
data class Operator(
    val login: String,
    /** The account may operate the fleet; a read-only one signs in and is refused every control. */
    @SerialName("can_write") val canWrite: Boolean,
    val org: String? = null,
    /** The address the collector saw this device at. */
    val address: String? = null,
    /** The collector takes controls from that address. */
    @SerialName("address_allowed") val addressAllowed: Boolean? = null,
)

/**
 * The writes to one collector. Every one carries the operator's token, so every one goes only to
 * an HTTPS origin, to this machine or to a private LAN address: the rule [CollectorEndpoint] is built on, checked again here
 * because this is where a token leaves.
 *
 * @param transport writes wait longer than reads; cancelling a run asks the forge.
 */
class ControlClient(val endpoint: CollectorEndpoint, private val transport: Transport = OkHttpTransport(timeoutSeconds = 15)) {
    /**
     * The collector's answer whatever its status.
     *
     * @throws CollectorError only when no answer arrived.
     */
    suspend fun post(path: String, body: JsonObject, token: String): ControlAnswer = postAuthorized(path, body, "token $token")

    /**
     * A write with any credential the collector takes: the operator's (`token …`) or, for this
     * device's own push registration, the device's (`Device …`). The same rule holds for both:
     * neither is sent where the collector takes none.
     *
     * @throws CollectorError only when no answer arrived.
     */
    suspend fun postAuthorized(path: String, body: JsonObject, authorization: String): ControlAnswer {
        if (!endpoint.carriesToken) {
            throw CollectorError.Unreachable("A token is sent only over HTTPS, to this device or to a private LAN address: the collector takes one nowhere else.")
        }
        val request = HttpRequest(
            "POST", endpoint.url(path),
            mapOf("Content-Type" to "application/json", "Accept" to "application/json", "Authorization" to authorization),
            FleetJson.encodeToString(JsonObject.serializer(), body).encodeToByteArray(),
        )
        val response = try {
            transport.send(request)
        } catch (error: IOException) {
            throw CollectorError.of(error, endpoint.host)
        }
        val parsed = try {
            FleetJson.decodeFromString(JsonElement.serializer(), response.body.decodeToString())
        } catch (_: Exception) {
            null
        }
        return ControlAnswer(response.status, parsed)
    }

    suspend fun send(request: ControlRequest, token: String): ControlAnswer = post(request.path, request.payload, token)

    /** Who the token is. A token the forge rejects is `Status(401)`. */
    suspend fun whoami(token: String): Operator {
        val answer = post("/api/whoami", JsonObject(emptyMap()), token)
        if (answer.status != 200) throw CollectorError.Status(answer.status)
        return try {
            FleetJson.decodeFromJsonElement(Operator.serializer(), answer.body ?: throw CollectorError.Undecodable("whoami"))
        } catch (_: Exception) {
            throw CollectorError.Undecodable("whoami")
        }
    }

    /** Has the collector forget what the forge said about the token. */
    suspend fun signOut(token: String) {
        val answer = post("/api/signout", JsonObject(emptyMap()), token)
        if (answer.status == 404) throw CollectorError.NotServed
        if (answer.status != 200) throw CollectorError.Status(answer.status)
    }

    companion object {
        /**
         * Whether text can be a token at all: printable ASCII with no space in it. Anything else (a
         * line break pasted with it, a letter outside ASCII) cannot be written in a header, so it is
         * refused where it is typed and never kept.
         */
        fun isToken(text: String): Boolean = text.isNotEmpty() && text.all { it.code in 0x21..0x7e }
    }
}
