package tv.plurx.cifleet

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import android.os.Build
import androidx.compose.runtime.compositionLocalOf
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.fragment.app.FragmentActivity
import java.lang.ref.WeakReference
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.launch
import tv.plurx.cifleet.control.Account
import tv.plurx.cifleet.control.Controls
import tv.plurx.cifleet.core.device.BiometricAuthorizer
import tv.plurx.cifleet.core.device.DeviceStore
import tv.plurx.cifleet.core.net.CollectorClient
import tv.plurx.cifleet.core.net.CollectorEndpoint
import tv.plurx.cifleet.core.state.Fleet
import tv.plurx.cifleet.core.state.Poller
import tv.plurx.cifleet.push.PushCenter
import tv.plurx.cifleet.shell.Navigator

/**
 * One collector's reads, their poller and who is signed in to it; replaced as a whole when the
 * address changes, and its reads again when the operator does.
 */
class Session(val endpoint: CollectorEndpoint, val account: Account, scope: CoroutineScope, private val push: PushCenter) {
    /** The login the in-flight list was read as. */
    val actor: String? = account.who?.login
    val fleet = Fleet(CollectorClient(endpoint), actor = actor)
    val poller = Poller(scope) {
        fleet.refreshWatched()
        account.refreshUnanswered()
        push.sync(fleet)
    }
}

/** Everything the screens share: where the collector is, the session on it, where the app is. */
class AppState(context: Context, val scope: CoroutineScope) {
    val store = DeviceStore(context)
    val navigator = Navigator()
    val controls = Controls(scope)
    val push = PushCenter(context.applicationContext, store, scope)

    /** Null until the kept address has been read. */
    var ready by mutableStateOf(false)
        private set
    var address by mutableStateOf("")
        private set
    var session by mutableStateOf<Session?>(null)
        private set

    /**
     * Whether Android lets this app reach addresses on the person's own networks, where a collector
     * is. From Android 17 that is a permission the person grants; before it, every app could.
     */
    var localNetwork by mutableStateOf(true)
        private set
    private var askForLocalNetwork: () -> Unit = {}

    private var visible = false
    private var host = WeakReference<FragmentActivity>(null)
    private val authorizer = BiometricAuthorizer { host.get() }

    /**
     * @param askForLocalNetwork puts up the system's question about the local network.
     * @param askForNotifications puts up the system's question about notifications.
     */
    fun attach(activity: FragmentActivity, askForLocalNetwork: () -> Unit, askForNotifications: () -> Unit) {
        host = WeakReference(activity)
        this.askForLocalNetwork = askForLocalNetwork
        push.attachActivity(askForNotifications)
        checkLocalNetwork()
    }

    /** Reads the grant again: the person can change it in Settings while the app is away. */
    fun checkLocalNetwork() {
        val activity = host.get() ?: return
        val granted = Build.VERSION.SDK_INT < LOCAL_NETWORK_SDK ||
            activity.checkSelfPermission(Manifest.permission.ACCESS_LOCAL_NETWORK) == PackageManager.PERMISSION_GRANTED
        push.refreshPermission()
        if (granted && !localNetwork) launch { session?.fleet?.refreshWatched() }
        localNetwork = granted
    }

    fun requestLocalNetwork() = askForLocalNetwork()

    /** @param collector an address handed to this launch, which replaces the kept one when valid. */
    suspend fun start(collector: String?) {
        if (collector != null) setAddress(collector)
        if (session == null) {
            val kept = store.collector()
            if (kept != null) {
                address = kept
                parse(kept)?.let { open(it) }
            }
        }
        ready = true
    }

    private fun parse(text: String): CollectorEndpoint? = try {
        CollectorEndpoint.parse(text)
    } catch (_: CollectorEndpoint.InvalidEndpoint) {
        null
    }

    /** Keeps a valid address; an invalid one is refused with the reason and changes nothing. */
    suspend fun setAddress(text: String): CollectorEndpoint.Invalid? {
        val parsed = try {
            CollectorEndpoint.parse(text)
        } catch (error: CollectorEndpoint.InvalidEndpoint) {
            return error.reason
        }
        address = parsed.base
        store.setCollector(parsed.base)
        if (session?.endpoint != parsed) open(parsed)
        // The person has just named a collector: this is when the question makes sense.
        if (!localNetwork) requestLocalNetwork()
        return null
    }

    private suspend fun open(endpoint: CollectorEndpoint) {
        replace(Session(endpoint, Account.open(endpoint, store, authorizer), scope, push))
    }

    /** The in-flight list is the signed-in operator's own, so the reads are made again as them. */
    fun operatorChanged() {
        val current = session ?: return
        if (current.actor != current.account.who?.login) replace(Session(current.endpoint, current.account, scope, push))
    }

    private fun replace(next: Session) {
        session?.poller?.setVisible(false)
        session = next
        // Push follows the collector in use, and who is signed in to it.
        push.attach(next.account)
        next.poller.setVisible(visible)
    }

    fun setVisible(visible: Boolean) {
        this.visible = visible
        session?.poller?.setVisible(visible)
    }

    fun launch(block: suspend () -> Unit) {
        scope.launch { block() }
    }
}

/** The first Android release that asks the person before an app reaches the local network. */
private const val LOCAL_NETWORK_SDK = 37

val LocalApp = compositionLocalOf<AppState> { error("no app state") }
