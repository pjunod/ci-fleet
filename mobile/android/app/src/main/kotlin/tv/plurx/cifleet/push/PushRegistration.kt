package tv.plurx.cifleet.push

import android.content.Context
import android.os.Build
import com.google.firebase.FirebaseApp
import com.google.firebase.messaging.FirebaseMessaging
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException
import kotlinx.coroutines.suspendCancellableCoroutine
import tv.plurx.cifleet.core.control.ControlClient
import tv.plurx.cifleet.core.device.DeviceStore
import tv.plurx.cifleet.core.net.CollectorEndpoint
import tv.plurx.cifleet.core.push.DeviceIdentity
import tv.plurx.cifleet.core.push.DeviceRegistrar

/**
 * This install's push registration with the collector now in use, built from what is kept on the
 * device alone. The app and the messaging service (which can be started with no screen open, when
 * Firebase rotates the token) both make it here.
 */
class PushRegistration(private val context: Context, private val store: DeviceStore) {
    /** Whether a Firebase project is configured in this build (its `google-services.json`). */
    val configured: Boolean get() = FirebaseApp.getApps(context).isNotEmpty()

    /** The registrar for one collector, which names this install as the ledger knows it. */
    suspend fun registrar(endpoint: CollectorEndpoint): DeviceRegistrar =
        DeviceRegistrar(ControlClient(endpoint), store.deviceToken(endpoint), identity())

    private suspend fun identity(): DeviceIdentity {
        val info = context.packageManager.getPackageInfo(context.packageName, 0)
        return DeviceIdentity(
            deviceID = store.deviceID(),
            name = Build.MODEL,
            appBuild = "${info.versionName ?: "?"} (${info.longVersionCode})",
            session = store.session().session,
        )
    }

    /** Hands the collector a new push token, when this install is registered with it. Returns whether it was. */
    suspend fun refresh(pushToken: String): Boolean {
        val endpoint = store.collector()?.let {
            try {
                CollectorEndpoint.parse(it)
            } catch (_: CollectorEndpoint.InvalidEndpoint) {
                null
            }
        } ?: return false
        val registrar = registrar(endpoint)
        if (!registrar.isRegistered()) return false
        // A failure here is not lost: the app hands the token over again whenever it is opened.
        registrar.refresh(pushToken)
        return true
    }

    /** Firebase's registration token for this install. Fails with the push service's own words. */
    suspend fun pushToken(): String {
        check(configured) { "No Firebase project is configured in this build." }
        return suspendCancellableCoroutine { continuation ->
            FirebaseMessaging.getInstance().token.addOnCompleteListener { task ->
                if (task.isSuccessful && task.result != null) {
                    continuation.resume(task.result)
                } else {
                    continuation.resumeWithException(task.exception ?: IllegalStateException("Firebase gave no token."))
                }
            }
        }
    }
}
