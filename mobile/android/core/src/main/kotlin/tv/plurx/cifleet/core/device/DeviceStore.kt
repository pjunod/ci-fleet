package tv.plurx.cifleet.core.device

import android.content.Context
import androidx.datastore.core.DataStore
import androidx.datastore.preferences.core.Preferences
import androidx.datastore.preferences.core.edit
import androidx.datastore.preferences.core.stringPreferencesKey
import androidx.datastore.preferences.preferencesDataStore
import java.util.UUID
import kotlinx.coroutines.flow.first
import kotlinx.serialization.builtins.ListSerializer
import tv.plurx.cifleet.core.control.DeviceSession
import tv.plurx.cifleet.core.control.PendingControl
import tv.plurx.cifleet.core.control.PendingControlStore
import tv.plurx.cifleet.core.model.FleetJson
import tv.plurx.cifleet.core.net.CollectorEndpoint
import tv.plurx.cifleet.core.push.DeviceTokenStore

private val Context.fleetStore: DataStore<Preferences> by preferencesDataStore(name = "cifleet")

/**
 * What the app keeps on the device between launches: which collector it reads, who this install is in
 * the ledger, the login last signed in, the sealed token and the controls with no answer yet. The operator's
 * token is ciphertext only the Keystore key opens; the one credential kept in the clear is the device token
 * of the push registration, which can operate nothing.
 *
 * None of it leaves the device: the file is kept out of cloud backup and out of a transfer to a new
 * device (`res/xml/data_extraction_rules.xml`), where the sealed token could not be opened, and the
 * session, the device token and the kept controls would name an install they are not.
 *
 * Whatever is read and then written back is changed in one DataStore transaction ([change]), so two
 * writers cannot each put back a value without the other's change.
 */
class DeviceStore internal constructor(internal val store: DataStore<Preferences>) {
    constructor(context: Context) : this(context.applicationContext.fleetStore)

    private suspend fun get(key: String): String? = store.data.first()[stringPreferencesKey(key)]

    private suspend fun set(key: String, value: String?) {
        change(key) { value }
    }

    /** Replaces a value by what `next` makes of the one now kept (null for none), atomically; returns the new one. */
    private suspend fun change(key: String, next: (String?) -> String?): String? {
        val name = stringPreferencesKey(key)
        var made: String? = null
        store.edit {
            made = next(it[name])
            val value = made
            if (value == null) it.remove(name) else it[name] = value
        }
        return made
    }

    suspend fun collector(): String? = get("collector")
    suspend fun setCollector(base: String) = set("collector", base)

    /** The session this install decides and releases under, made on first use and kept. */
    suspend fun session(): DeviceSession = DeviceSession(change("session") { it ?: DeviceSession.new().session }!!)

    /** The login `/api/whoami` last gave for this collector, shown without a prompt. */
    suspend fun operator(endpoint: CollectorEndpoint): String? = get("operator.${endpoint.base}")
    suspend fun setOperator(endpoint: CollectorEndpoint, json: String?) = set("operator.${endpoint.base}", json)

    /**
     * The key of this install's push registration, made on first use and kept (`android-5f6a7b8c9d0e`).
     * It is not the coordination session: the collector's device list names both.
     */
    suspend fun deviceID(): String =
        change("pushDeviceID") { it ?: ("android-" + UUID.randomUUID().toString().replace("-", "").take(12)) }!!

    /**
     * A new key for this install's registration: the collector lists the one it had under another
     * login, who alone may register it again. Nothing else names the old key, so nothing else changes.
     */
    suspend fun newDeviceID(): String = change("pushDeviceID") { "android-" + UUID.randomUUID().toString().replace("-", "").take(12) }!!

    /**
     * The device token one collector answered this install's registration with. It is kept here
     * and not behind the Keystore key's prompt: the push service rotates a push token in the
     * background and nobody is there to touch the sensor. It can change nothing on the fleet: it
     * refreshes this device's push token, sets its watches and removes it.
     */
    fun deviceToken(endpoint: CollectorEndpoint): DeviceTokenStore = object : DeviceTokenStore {
        private val key = "deviceToken.${endpoint.base}"
        override suspend fun token(): String? = get(key)
        override suspend fun store(token: String) = set(key, token)
        override suspend fun remove() = set(key, null)
    }

    /** The actions this install asked one collector to tell it the end of. */
    suspend fun watched(endpoint: CollectorEndpoint): Set<String> = watched(endpoint.base)

    /** The actions followed at the collector now in use; none while no collector is named. */
    suspend fun watchedHere(): Set<String> = collector()?.let { watched(it) } ?: emptySet()

    private suspend fun watched(base: String): Set<String> =
        get("watched.$base")?.split(",")?.filter(String::isNotEmpty)?.toSet() ?: emptySet()

    suspend fun setWatched(endpoint: CollectorEndpoint, actions: Set<String>) =
        set("watched.${endpoint.base}", actions.sorted().joinToString(",").ifEmpty { null })

    /** This device's clock minus the collector's, in seconds, as last measured: what words an ongoing notification's timers. */
    suspend fun clockOffset(): Long = get("clockOffset")?.toLongOrNull() ?: 0
    suspend fun setClockOffset(seconds: Long) = set("clockOffset", seconds.toString())

    internal suspend fun sealedToken(account: String): String? = get("token.$account")
    internal suspend fun setSealedToken(account: String, sealed: String?) = set("token.$account", sealed)

    fun pending(endpoint: CollectorEndpoint): PendingControlStore = object : PendingControlStore {
        private val key = "pendingControls.${endpoint.base}"
        private val list = ListSerializer(PendingControl.serializer())

        private fun decode(text: String?): List<PendingControl> = text?.let {
            try {
                FleetJson.decodeFromString(list, it)
            } catch (_: Exception) {
                emptyList()
            }
        } ?: emptyList()

        override suspend fun all(): List<PendingControl> = decode(get(key))

        // Two controls can be answered at the same moment (one sheet, one kept from earlier): each
        // change is made on the list as it stands, inside the transaction.
        override suspend fun put(control: PendingControl) = save { kept -> kept.filter { it.id != control.id } + control }
        override suspend fun remove(id: String) = save { kept -> kept.filter { it.id != id } }

        private suspend fun save(next: (List<PendingControl>) -> List<PendingControl>) {
            change(key) { FleetJson.encodeToString(list, next(decode(it))) }
        }
    }
}
