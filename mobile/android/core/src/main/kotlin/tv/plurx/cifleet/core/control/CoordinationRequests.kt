package tv.plurx.cifleet.core.control

import kotlin.math.abs
import kotlin.math.truncate
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import tv.plurx.cifleet.core.model.Claim
import tv.plurx.cifleet.core.model.FleetRequest
import tv.plurx.cifleet.core.model.Holder

/** What a person typed for a coordination write did not make a request; `message` says what to change. */
class InputRefusal(override val message: String) : Exception(message)

/**
 * The ledger's own limits (`cifleet/claims.py`), checked on the device so a slip is said before
 * the prompt instead of after it. The collector checks them again.
 */
object Ledger {
    val harnesses = listOf("claude", "codex", "human", "other")

    /** Seconds a hold may be asked for. */
    val ttl = 60L..43_200L

    /** How long a change that overlaps holds waits in the inbox for them to end. */
    const val wait = 43_200L
    val memoryMiB = 1L..1_048_576L
    val cpus = 0L..256L
    const val textLimit = 200

    fun isSession(text: String): Boolean = Regex("[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}").matches(text)
    fun isLogin(text: String): Boolean = Regex("[A-Za-z0-9][A-Za-z0-9_.-]{0,39}").matches(text)
    fun isHost(text: String): Boolean = Regex("[A-Za-z0-9][A-Za-z0-9_.-]{0,63}").matches(text)
}

/**
 * A cordon is a disruptive change intent on the host whose summary starts "Cordon:", as the
 * console declares and reads one (`ui/coordination-maintenance.js`).
 */
fun Claim.isCordon(host: String): Boolean =
    kind == "intent" && disruptive == true && (resources ?: emptyList()).contains("host:$host") &&
        (purpose ?: "").lowercase().startsWith("cordon:")

/** A cordon that overlaps holds and waits in the inbox for them to end. */
fun FleetRequest.isCordon(host: String): Boolean =
    kind == "intent" && (resources ?: emptyList()).contains("host:$host") && (summary ?: "").lowercase().startsWith("cordon:")

private fun holder(device: DeviceSession): JsonElement =
    JsonObject(mapOf("harness" to JsonPrimitive("human"), "session" to JsonPrimitive(device.session)))

/**
 * Cordon a host: a disruptive change intent on `host:<name>`. With nothing in its way it is
 * admitted at once; over active holds it waits in the controller inbox until they end.
 *
 * @throws InputRefusal
 */
fun ControlRequest.Companion.cordon(host: String, ttl: Long, reason: String, device: DeviceSession): ControlRequest {
    if (!Ledger.isHost(host)) throw InputRefusal("That is not a host name.")
    if (ttl !in Ledger.ttl) throw InputRefusal("A cordon lasts between 1 minute and 12 hours.")
    if (reason.isEmpty()) throw InputRefusal("Say why; the cordon's summary carries it.")
    return ControlRequest(
        path = "/api/intents",
        body = mapOf(
            "holder" to holder(device), "ttl" to JsonPrimitive(ttl),
            "summary" to JsonPrimitive(("Cordon: $reason").take(Ledger.textLimit)),
            "resources" to JsonArray(listOf(JsonPrimitive("host:$host"))), "disruptive" to JsonPrimitive(true),
            "wait" to JsonPrimitive(Ledger.wait),
        ),
        title = "Cordon $host",
    )
}

/** Withdraw a request this device filed (a queued cordon) before it is admitted. */
fun ControlRequest.Companion.withdraw(request: String, reason: String = "", device: DeviceSession, title: String): ControlRequest {
    val body = mutableMapOf<String, JsonElement>("session" to JsonPrimitive(device.session))
    if (reason.isNotEmpty()) body["reason"] = JsonPrimitive(reason)
    return ControlRequest(path = "/api/requests/$request/withdraw", body = body, title = title)
}

/**
 * A person hands the controller role to a named session. Without a login it goes to the login
 * signed in here.
 *
 * @throws InputRefusal
 */
fun ControlRequest.Companion.handover(
    toSession: String,
    harness: String,
    login: String,
    current: Holder?,
    signedIn: String?,
    reason: String,
    device: DeviceSession,
): ControlRequest {
    if (!Ledger.isSession(toSession)) {
        throw InputRefusal("The receiving session is 1 to 128 letters, digits, _ . : or -, starting with a letter or digit.")
    }
    if (harness !in Ledger.harnesses) throw InputRefusal("The harness is one of ${Ledger.harnesses.joinToString(", ")}.")
    if (!(login.isEmpty() || Ledger.isLogin(login))) throw InputRefusal("That is not a forge login.")
    if (current != null && current.session == toSession && current.harness == harness &&
        (if (login.isEmpty()) signedIn else login) == current.login
    ) {
        throw InputRefusal("That session already holds the role.")
    }
    val to = mutableMapOf<String, JsonElement>("harness" to JsonPrimitive(harness), "session" to JsonPrimitive(toSession))
    if (login.isNotEmpty()) to["login"] = JsonPrimitive(login)
    val body = mutableMapOf<String, JsonElement>(
        "session" to JsonPrimitive(device.session), "harness" to JsonPrimitive("human"), "to" to JsonObject(to),
    )
    if (reason.isNotEmpty()) body["reason"] = JsonPrimitive(reason)
    return ControlRequest(path = "/api/controller/handover", body = body, title = "Hand over the controller role")
}

/** A person ends the controller's tenure; the role stays vacant until a session takes it. */
fun ControlRequest.Companion.revokeRole(reason: String, device: DeviceSession): ControlRequest = ControlRequest(
    path = "/api/controller/revoke",
    body = mapOf("session" to JsonPrimitive(device.session), "harness" to JsonPrimitive("human"), "reason" to JsonPrimitive(reason)),
    title = "Revoke the controller role",
)

/**
 * Ask for room on a host, held by this device as a person. `host` null lets admission choose the
 * host with the most memory left.
 *
 * @throws InputRefusal
 */
fun ControlRequest.Companion.claim(
    host: String?,
    memoryGiB: String,
    cpus: String,
    ttl: Long,
    purpose: String,
    device: DeviceSession,
): ControlRequest {
    // Digits and one decimal mark only: `toDouble` alone would also take "8f", "0x1p3" and "Infinity".
    val gib = memoryGiB.replace(",", ".").takeIf { Regex("""\d+(\.\d*)?|\.\d+""").matches(it) }?.toDoubleOrNull()?.takeIf { it > 0 }
    // Half away from zero, as the iOS app rounds.
    val mib = gib?.let { (it * 1024).let { value -> truncate(value).toLong() + if (abs(value - truncate(value)) >= 0.5) 1 else 0 } }
    if (mib == null || mib !in Ledger.memoryMiB) throw InputRefusal("Memory is a number of GiB, up to 1024.")
    val cores = cpus.toLongOrNull()?.takeIf { it in Ledger.cpus } ?: throw InputRefusal("CPUs is a whole number from 0 to 256.")
    if (ttl !in Ledger.ttl) throw InputRefusal("A claim lasts between 1 minute and 12 hours.")
    if (purpose.isEmpty()) throw InputRefusal("Say what the host is for; the ledger records the purpose.")
    if (host != null && !Ledger.isHost(host)) throw InputRefusal("That is not a host name.")
    val body = mutableMapOf(
        "holder" to holder(device), "ttl" to JsonPrimitive(ttl), "purpose" to JsonPrimitive(purpose.take(Ledger.textLimit)),
        "need" to JsonObject(mapOf("memory_mib" to JsonPrimitive(mib), "cpus" to JsonPrimitive(cores))),
    )
    if (host != null) body["host"] = JsonPrimitive(host)
    return ControlRequest(path = "/api/claims", body = body, title = "Request a host claim")
}
