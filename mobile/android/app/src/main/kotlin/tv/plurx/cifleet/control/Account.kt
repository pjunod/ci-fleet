package tv.plurx.cifleet.control

import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import tv.plurx.cifleet.core.control.ControlClient
import tv.plurx.cifleet.core.control.DeviceSession
import tv.plurx.cifleet.core.control.Operator
import tv.plurx.cifleet.core.control.PendingControl
import tv.plurx.cifleet.core.control.PendingControlStore
import tv.plurx.cifleet.core.control.SignedOut
import tv.plurx.cifleet.core.control.TokenVault
import tv.plurx.cifleet.core.control.VaultError
import tv.plurx.cifleet.core.control.signOut
import tv.plurx.cifleet.core.device.CipherAuthorizer
import tv.plurx.cifleet.core.device.DeviceStore
import tv.plurx.cifleet.core.device.KeystoreVault
import tv.plurx.cifleet.core.model.FleetJson
import tv.plurx.cifleet.core.net.CollectorEndpoint
import tv.plurx.cifleet.core.net.CollectorError
import tv.plurx.cifleet.core.push.DeviceRegistrar

/**
 * Who is signed in to one collector, and what a control needs to be sent: the vault that holds the
 * token, the client that sends it, the controls sent without an answer, and this install's name
 * in the coordination ledger. Reads need none of it.
 */
class Account private constructor(
    val endpoint: CollectorEndpoint,
    private val store: DeviceStore,
    val vault: TokenVault,
    val device: DeviceSession,
) {
    val client = ControlClient(endpoint)
    val pending: PendingControlStore = store.pending(endpoint)

    /**
     * Who the collector said the token is, when it was last asked. Kept so the screens can say who
     * a control will be signed as without reading the token; it is no credential.
     */
    var who by mutableStateOf<Operator?>(null)
        private set

    /** Controls sent with no answer, kept until the collector says what became of them. */
    var unanswered by mutableStateOf<List<PendingControl>>(emptyList())
        private set

    /**
     * Asks the collector who the token is and, when it is someone, seals it. Returns what went
     * wrong, as a sentence, or null.
     */
    suspend fun signIn(token: String): String? {
        val trimmed = token.trim()
        if (trimmed.isEmpty()) return "Paste a Forgejo token."
        if (!ControlClient.isToken(trimmed)) return NOT_A_TOKEN
        val answer = try {
            client.whoami(trimmed)
        } catch (error: CollectorError.Status) {
            return if (error.status == 401) "The forge rejected that token." else "The collector did not answer the sign-in."
        } catch (error: CollectorError.Unreachable) {
            return "The collector cannot be reached. ${error.reason}"
        } catch (_: CollectorError) {
            return "The collector did not answer the sign-in."
        }
        try {
            vault.store(trimmed, "Keep the token for ${answer.login}")
        } catch (_: VaultError.NoScreenLock) {
            return "This device has no screen lock, so nothing can guard a token. Set one, then sign in."
        } catch (error: VaultError.Denied) {
            return "The token was not kept. ${error.reason}"
        } catch (_: VaultError) {
            return "The Keystore did not keep the token."
        }
        remember(answer)
        return null
    }

    /**
     * Signs out ([tv.plurx.cifleet.core.control.signOut]): this device's push registration is removed
     * at the collector first, with its own token; when the person passes the prompt, the collector is
     * told to forget the operator's token too, and otherwise its cache of it lapses on its own within
     * five minutes. Both tokens are dropped from this device either way.
     */
    suspend fun signOut(registrar: DeviceRegistrar): SignedOut {
        val out = signOut(client, vault, registrar)
        remember(null)
        return out
    }

    suspend fun refreshUnanswered() {
        unanswered = pending.all()
    }

    private suspend fun remember(answer: Operator?) {
        who = answer
        store.setOperator(endpoint, answer?.let { FleetJson.encodeToString(Operator.serializer(), it) })
    }

    /** "operator · 10.0.2.2": the login and the address the collector saw it at. */
    val signedAs: String?
        get() = who?.let { listOf(it.login, it.address ?: "").filter(String::isNotEmpty).joinToString(" · ") }

    companion object {
        const val NOT_A_TOKEN = "That is not a token: it has a space, a line break or a character outside ASCII in it."

        suspend fun open(endpoint: CollectorEndpoint, store: DeviceStore, authorizer: CipherAuthorizer): Account {
            val account = Account(endpoint, store, KeystoreVault(endpoint, store, authorizer), store.session())
            account.unanswered = account.pending.all()
            // The remembered name is shown only while the token it names is still kept.
            if (account.vault.holdsToken()) {
                account.who = store.operator(endpoint)?.let {
                    try {
                        FleetJson.decodeFromString(Operator.serializer(), it)
                    } catch (_: Exception) {
                        null
                    }
                }
            }
            return account
        }
    }
}
