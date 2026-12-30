package tv.plurx.cifleet.push

import android.content.Context
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.launch
import tv.plurx.cifleet.control.Account
import tv.plurx.cifleet.core.control.VaultError
import tv.plurx.cifleet.core.device.DeviceStore
import tv.plurx.cifleet.core.model.DeviceList
import tv.plurx.cifleet.core.net.CollectorError
import tv.plurx.cifleet.core.push.ActionActivity
import tv.plurx.cifleet.core.push.DeviceError
import tv.plurx.cifleet.core.push.DeviceRegistrar
import tv.plurx.cifleet.core.push.WatchedAction
import tv.plurx.cifleet.core.state.Fleet

/**
 * Push on this device: the permission, Firebase's token, this device's registration with the
 * collector, and the ongoing notifications that follow watched actions.
 *
 * Nothing here can act on the fleet. A notification's buttons open a screen; a decision is then made
 * in the app, through the confirm sheet and the device's biometrics, like any other.
 */
class PushCenter(private val context: Context, private val store: DeviceStore, private val scope: CoroutineScope) {
    private val registration = PushRegistration(context, store)

    /** A Firebase project's configuration is in this build: without it the push service gives no token. */
    val configured: Boolean get() = registration.configured

    /** What the person has allowed. */
    var allowed by mutableStateOf(Notifications.allowed(context))
        private set

    /** The push service's token for this install; null until it answers. */
    var pushToken by mutableStateOf<String?>(null)
        private set

    /** Why the push service gave no token, in its words. */
    var pushFailure by mutableStateOf<String?>(null)
        private set

    /** The key of this install's registration, as the collector's device list names it. */
    var ownID by mutableStateOf<String?>(null)
        private set

    /** Registered with the collector now in use. */
    var registered by mutableStateOf(false)
        private set

    /**
     * The collector let this device's registration lapse (it refuses the device token, or lists the
     * device as lapsed): its operator signs in again and registers it again.
     */
    var lapsed by mutableStateOf(false)
        private set

    /** The collector lists this install's device id under another login: a new id can be registered. */
    var ownedByAnother by mutableStateOf(false)
        private set

    /** Actions this device asked to hear the end of. */
    var watched by mutableStateOf<Set<String>>(emptySet())
        private set

    /** What became of the last attempt to watch each action, when it was not simply "yes". */
    val notes = mutableStateMapOf<String, String>()

    private var account: Account? = null
    private var asking: CompletableDeferred<Boolean>? = null
    private var askSystem: () -> Unit = {}

    /** What was last drawn for each followed action: an unchanged one is not posted again. */
    private val shown = mutableMapOf<String, String>()

    /** @param ask puts up the system's question about notifications. */
    fun attachActivity(ask: () -> Unit) {
        askSystem = ask
        refreshPermission()
    }

    /** Reads the grant again: the person can change it in Settings while the app is away. */
    fun refreshPermission() {
        allowed = Notifications.allowed(context)
    }

    /** The system's answer to the question [attachActivity]'s `ask` put up. */
    fun permissionAnswered(granted: Boolean) {
        refreshPermission()
        asking?.complete(granted)
        asking = null
    }

    private suspend fun askPermission(): Boolean {
        refreshPermission()
        if (allowed) return true
        val answer = CompletableDeferred<Boolean>().also { asking = it }
        askSystem()
        return answer.await()
    }

    // The collector in use

    /** The collector now in use changed, or who is signed in to it did. */
    fun attach(account: Account?) {
        this.account = account
        shown.clear()
        lapsed = false
        ownedByAnother = false
        if (account == null) {
            registered = false
            watched = emptySet()
            return
        }
        scope.launch {
            val registrar = registrar(account)
            ownID = store.deviceID()
            registered = registrar.isRegistered()
            watched = store.watched(account.endpoint)
            if (registered && configured && allowed) {
                // The app's build may have changed, and so may the token since the service last heard of it.
                try {
                    refresh(registrar, registration.pushToken())
                } catch (_: Exception) {
                    // Nothing to hand over yet: the push service answers when it can.
                }
            }
        }
    }

    /** This install's registration with the account's collector. */
    suspend fun registrar(account: Account): DeviceRegistrar = registration.registrar(account.endpoint)

    private suspend fun refresh(registrar: DeviceRegistrar, token: String) {
        pushToken = token
        try {
            registrar.refresh(token)
        } catch (_: DeviceError.NotRegistered) {
            refused()
        } catch (_: DeviceError) {
            // The next launch hands the token over again.
        }
    }

    /** The collector refused this device's own token: it was revoked there, or its registration lapsed. */
    private fun refused() {
        if (registered) lapsed = true
        registered = false
    }

    /**
     * The collector's device list was read: when it says this device's registration lapsed, the device
     * forgets the token the collector now refuses and says so, with the way to register again.
     */
    suspend fun reconcile(list: DeviceList?) {
        val account = account ?: return
        if (list != null && registrar(account).lapsed(list)) {
            registered = false
            lapsed = true
        }
    }

    // Turning notifications on and off

    /**
     * Asks for permission, gets the push service's token and registers this device with the
     * collector as the signed-in operator. Returns what stopped it, as a sentence, or null.
     */
    suspend fun enable(): String? {
        val account = account ?: return "Set the collector's address first."
        if (!askPermission()) return "Notifications are turned off for CI Fleet in Settings."
        if (!configured) return "This build has no Firebase project, so the push service gives this device no token. Add the project's google-services.json to app/ and build again."
        pushFailure = null
        val token = try {
            registration.pushToken().also { pushToken = it }
        } catch (error: Exception) {
            pushFailure = error.message ?: error.javaClass.simpleName
            return "The push service gave this device no token. ${pushFailure}"
        }
        if (!account.vault.holdsToken()) return "Sign in first: a device is registered by an operator, with their own token."
        val operatorToken = try {
            account.vault.read("Register this device for notifications")
        } catch (_: VaultError) {
            return "The token was not read, so nothing was registered."
        }
        return try {
            registrar(account).register(token, operatorToken)
            registered = true
            lapsed = false
            ownedByAnother = false
            null
        } catch (error: DeviceError) {
            ownedByAnother = error is DeviceError.OwnedByAnother
            error.words
        }
    }

    /**
     * Registers this install under a new device id: the one it had is listed under another login,
     * who alone may register or revoke it. Returns what stopped it, as a sentence, or null.
     */
    suspend fun enableAsNewDevice(): String? {
        ownID = store.newDeviceID()
        return enable()
    }

    /** Removes this device's registration at the collector. Returns what went wrong, or null. */
    suspend fun disable(): String? {
        val account = account ?: return null
        val registrar = registrar(account)
        for (id in watched) Notifications.endOngoing(context, id)
        setWatched(emptySet())
        return try {
            registrar.unregister()
            null
        } catch (_: DeviceError.NotRegistered) {
            null
        } catch (error: DeviceError) {
            "This device forgot its registration. The collector was not told: ${error.words} Revoke it from another device, or sign out."
        } finally {
            registered = registrar.isRegistered()
        }
    }

    /**
     * The account signed out, and with it this device's registration ([Account.signOut]): nothing is
     * followed any more, so the ongoing notifications go and the list of followed actions is emptied.
     */
    suspend fun signedOut() {
        val account = account ?: return
        for (id in watched) Notifications.endOngoing(context, id)
        setWatched(emptySet())
        registered = registrar(account).isRegistered()
        lapsed = false
        ownedByAnother = false
    }

    // Watching an action

    fun isWatching(actionID: String): Boolean = watched.contains(actionID)

    private suspend fun setWatched(ids: Set<String>) {
        watched = ids
        account?.let { store.setWatched(it.endpoint, ids) }
        shown.keys.retainAll(ids)
    }

    /**
     * "Tell me when it is confirmed": an ongoing notification now and, when this device is registered
     * for push, its updates and one notification at the end from the notifier.
     *
     * @param offset this device's clock minus the collector's, in seconds.
     */
    suspend fun watch(actionID: String, fleet: Fleet, offset: Long) {
        val account = account ?: return
        notes.remove(actionID)
        store.setClockOffset(offset)
        setWatched(watched + actionID)
        val said = mutableListOf<String>()
        if (!registered && account.vault.holdsToken()) {
            // The first watch sets this device up: permission, the push token, the registration.
            enable()?.let(said::add)
        }
        if (registered) {
            try {
                registrar(account).watch(actionID)
            } catch (error: DeviceError) {
                if (error is DeviceError.NotRegistered) refused()
                said.add("The collector was not asked to notify this device: ${error.words}")
            }
        } else if (said.isEmpty()) {
            said.add("This device is not registered for push, so nothing is sent when the app is closed. Turn notifications on in More.")
        }
        val state = read(actionID, fleet)
        if (state == null) {
            said.add("The action could not be read, so no ongoing notification was shown.")
            notes[actionID] = said.joinToString(" ")
            return
        }
        if (state.activity.isFinal) {
            said.clear()
            said.add("It has already ended: ${state.activity.state}.")
            setWatched(watched - actionID)
        } else if (!Notifications.ongoing(context, actionID, state.activity.shifted(offset))) {
            said.add("Notifications are turned off for CI Fleet in Settings, so the ongoing notification was not shown.")
        }
        if (said.isEmpty()) notes.remove(actionID) else notes[actionID] = said.joinToString(" ")
    }

    suspend fun unwatch(actionID: String) {
        notes.remove(actionID)
        setWatched(watched - actionID)
        Notifications.endOngoing(context, actionID)
        val account = account ?: return
        if (registered) {
            try {
                registrar(account).watch(actionID, watching = false)
            } catch (_: DeviceError) {
                // The collector tells nothing it is not asked to; at worst one notification more.
            }
        }
    }

    private suspend fun read(actionID: String, fleet: Fleet): WatchedAction? = try {
        fleet.client.read<WatchedAction>("/api/actions/$actionID/watched").value
    } catch (_: CollectorError) {
        null
    }

    /**
     * Once a poll: each watched action as the collector words it now. One that reached its end takes
     * its ongoing notification away and is no longer watched; the notifier sends the notification.
     */
    suspend fun sync(fleet: Fleet) {
        if (watched.isEmpty()) return
        val collectorNow = fleet.attention.state.value.collectorNow(System.currentTimeMillis())
        val offset = collectorNow?.let { System.currentTimeMillis() / 1000 - it } ?: store.clockOffset()
        for (actionID in watched) {
            val state = read(actionID, fleet) ?: continue
            if (state.activity.isFinal) {
                Notifications.endOngoing(context, actionID)
                setWatched(watched - actionID)
                continue
            }
            val content = state.activity.shifted(offset)
            // Its words change with the job's minutes as well as with the collector's state.
            val now = System.currentTimeMillis() / 1000
            val drawn = listOf(content.state, content.jobLine(now), content.progress(now)?.let { (it * 100).toInt() }).joinToString("|")
            if (shown[actionID] != drawn && Notifications.ongoing(context, actionID, content)) shown[actionID] = drawn
        }
    }
}
